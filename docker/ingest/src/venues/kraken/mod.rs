//! Kraken spot, WebSocket v2 (`wss://ws.kraken.com/v2`), channels `trade`, `ticker` and `book`.
//!
//! Docs, read on 2026-12-19:
//! * book: <https://docs.kraken.com/api/docs/websocket-v2/book> (depth 10, 25, 100, 500 or 1000; one ack per
//!   symbol; `snapshot` then `update` messages with `checksum` and `timestamp`; `qty` 0 removes a level)
//! * checksum: <https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2.md> (see [`kraken_checksum`];
//!   "after each update, truncate your local book to your subscribed depth": levels pushed out of the
//!   subscription are never deleted by the venue, so [`Kraken::tune`] sets `book.max_depth` to the subscribed depth)
//! * ticker: <https://docs.kraken.com/api/docs/websocket-v2/ticker>
//! * trade: <https://docs.kraken.com/api/docs/websocket-v2/trade>
//! * status: <https://docs.kraken.com/api/docs/websocket-v2/status>
//!
//! **Taker side.** `trade.side` is "the side of the taker order" (docs), stored as is. `trade_id` is an integer
//! sequence number, unique per book; it is stored as its decimal text (the rows stored by the Python feed read
//! the same, e.g. `122543803`). `qty` is in base coin.
//!
//! **bbo** comes from `ticker` subscribed with `event_trigger: "bbo"` (default is `trades`: an update per
//! trade). Measured on 2026-12-19 for BTC/USD over 60 s against a depth-10 book kept from the `book` channel:
//! 504 changes of (best bid, bid qty, best ask, ask qty) and 504 ticker updates, while the best *prices* alone
//! changed only 81 times (422 of 503 consecutive ticker updates repeat both prices). So `bbo` fires on every
//! change of the best level, size changes included, and that is the trigger used: every best bid/offer change
//! arrives. The stored Python rows were written with the default trigger: one bbo row per trade message
//! (bbo rows carry the trade's timestamp as `exchange_timestamp`; 10 minutes of BTC-USD: 335 bbo rows against
//! 705 trades, trades of one message share one ticker), so they miss every change that is not a trade.
//!
//! **Subscribe**: one message per channel (`trade` with `snapshot` off, `ticker`, `book` per depth) over all
//! symbols of the connection. A refusal (`success: false`) disables the named symbol only. **Keepalive**: the
//! server sends `{"channel":"heartbeat"}` while idle (counted as alive); no client ping is needed. A `status`
//! frame other than `online` is logged (`cancel_only` / `post_only`: no matching, the book may be crossed).
//! There is no reconnect request message.
//!
//! One book is resubscribed with `unsubscribe` + `subscribe` of that symbol; the venue answers with a new snapshot.

mod checksum;
mod wire;

pub use checksum::kraken_checksum;

use super::iso::parse_ns;
use super::{Adapter, Connection, Ctx, Member, Natives, Stream, Streams, Venue};
use crate::book::rules::{ChecksumRule, Integrity};
use crate::config::BookFacts;
use crate::derive::pipeline::PipelineConfig;
use crate::events::{BookDelta, BookSnapshot, Level, Marks, QuoteEvent, Stamp, TradeEvent};
use crate::instrument::{Instrument, InstrumentId};
use crate::rows::{Nanos, Side};
use compact_str::format_compact;
use serde::Deserialize;
use serde::de::{Deserializer, IgnoredAny, MapAccess, Visitor};
use std::fmt;
use wire::{AckResult, Elem, Envelope, Levels, RawTicker, RawTrade, each, number};

pub struct Kraken;

pub static KRAKEN: Kraken = Kraken;

/// The depths the `book` channel accepts. TEMPORARY: replaced by `BookFacts::depths` (the exchange file) as
/// soon as rust/config-loader has the field.
const FALLBACK_DEPTHS: [u32; 5] = [10, 25, 100, 500, 1000];

/// Checksums cover 10 levels, so a book is never subscribed below it.
const MIN_DEPTH: u32 = 10;

fn accepted_depths(_facts: &BookFacts) -> &[u32] {
    &FALLBACK_DEPTHS
}

/// Smallest accepted depth that covers `wanted` (and the 10 levels of the checksum); the largest if none does.
pub fn subscribed_depth(accepted: &[u32], wanted: usize) -> u32 {
    let wanted = u32::try_from(wanted).unwrap_or(u32::MAX).max(MIN_DEPTH);
    accepted
        .iter()
        .copied()
        .filter(|&d| d >= wanted)
        .min()
        .or_else(|| accepted.iter().copied().max())
        .unwrap_or(wanted)
}

impl Adapter for Kraken {
    fn exchange(&self) -> &'static str {
        "KRAKEN"
    }

    fn streams(&self) -> Streams {
        Streams::of(&Stream::ALL)
    }

    fn endpoint(&self, _: Stream, _: &Instrument) -> &'static str {
        "public"
    }

    fn integrity(&self, _: &Instrument) -> Box<dyn Integrity + Send> {
        Box::new(ChecksumRule::new(kraken_checksum))
    }

    /// Subscribe the smallest accepted depth that covers the configured book depth and truncate the local book
    /// to exactly that depth (see the module docs).
    fn tune(&self, mut config: PipelineConfig, facts: &BookFacts) -> PipelineConfig {
        let wanted = config.orderbook.map_or(0, |(depth, _)| depth);
        let depth = subscribed_depth(accepted_depths(facts), wanted);
        config.book.max_depth = Some(depth as usize);
        config
    }

    fn connect(&self, c: &Connection) -> Result<Box<dyn Venue>, String> {
        if let Some(key) = c.options.keys().next() {
            return Err(format!("KRAKEN: unknown option {key:?}"));
        }
        let accepted = accepted_depths(&c.book_facts);
        for m in c.members.iter().filter(|m| m.streams.has(Stream::Books)) {
            let depth = m.pipeline.book.max_depth.unwrap_or(0) as u32;
            if !accepted.contains(&depth) {
                return Err(format!(
                    "KRAKEN: {} has book depth {depth}, accepted depths are {accepted:?}",
                    m.symbol
                ));
            }
        }
        Ok(Box::new(Session {
            natives: Natives::new(&c.members),
            bids: Vec::with_capacity(1024),
            asks: Vec::with_capacity(1024),
            warned_status: false,
        }))
    }
}

struct Session {
    natives: Natives,
    /// Scratch for the levels of one book message.
    bids: Vec<Level>,
    asks: Vec<Level>,
    warned_status: bool,
}

fn depth_of(member: &Member) -> u32 {
    member.pipeline.book.max_depth.unwrap_or(MIN_DEPTH as usize) as u32
}

fn message(
    method: &str,
    channel: &str,
    symbols: &[&str],
    extra: &[(&str, serde_json::Value)],
) -> String {
    let mut params = serde_json::Map::new();
    params.insert("channel".into(), channel.into());
    params.insert("symbol".into(), symbols.into());
    for (key, value) in extra {
        params.insert((*key).into(), value.clone());
    }
    serde_json::json!({"method": method, "params": params}).to_string()
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        let members = self.natives.members();
        let of = |stream: Stream| -> Vec<&str> {
            members
                .iter()
                .filter(|m| m.streams.has(stream))
                .map(|m| m.native.as_str())
                .collect()
        };
        let trades = of(Stream::Trades);
        if !trades.is_empty() {
            ctx.send(message(
                "subscribe",
                "trade",
                &trades,
                &[("snapshot", false.into())],
            ));
        }
        let bbo = of(Stream::Bbo);
        if !bbo.is_empty() {
            ctx.send(message(
                "subscribe",
                "ticker",
                &bbo,
                &[("event_trigger", "bbo".into())],
            ));
        }
        let mut depths: Vec<u32> = members
            .iter()
            .filter(|m| m.streams.has(Stream::Books))
            .map(depth_of)
            .collect();
        depths.sort_unstable();
        depths.dedup();
        for depth in depths {
            let symbols: Vec<&str> = members
                .iter()
                .filter(|m| m.streams.has(Stream::Books) && depth_of(m) == depth)
                .map(|m| m.native.as_str())
                .collect();
            ctx.send(message(
                "subscribe",
                "book",
                &symbols,
                &[("depth", depth.into())],
            ));
        }
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let env: Envelope<'_> = match serde_json::from_str(text) {
            Ok(env) => env,
            Err(e) => return ctx.malformed(&format!("kraken frame: {e}")),
        };
        match (env.channel, env.method) {
            (Some("book"), _) => self.book(&env, receipt, ctx),
            (Some("trade"), _) => self.trades(&env, receipt, ctx),
            (Some("ticker"), _) => self.ticker(&env, receipt, ctx),
            (Some("heartbeat"), _) => ctx.alive(),
            (Some("status"), _) => self.status(text, ctx),
            (Some(other), _) => ctx.malformed(&format!("kraken: unexpected channel {other}")),
            (None, Some("subscribe")) => self.subscribe_answer(&env, ctx),
            (None, Some("unsubscribe")) => {
                if env.success == Some(false) {
                    ctx.malformed(&format!(
                        "kraken unsubscribe failed: {}",
                        env.error.as_deref().unwrap_or("")
                    ));
                }
            }
            (None, Some("pong")) => ctx.alive(),
            _ => ctx.malformed("kraken: frame without channel or method"),
        }
    }

    fn resubscribe(&mut self, instrument: InstrumentId, ctx: &mut dyn Ctx) {
        let Some(member) = self.natives.of(instrument) else {
            return;
        };
        let extra = [("depth", depth_of(member).into())];
        let symbols = [member.native.as_str()];
        ctx.send(message("unsubscribe", "book", &symbols, &extra));
        ctx.send(message("subscribe", "book", &symbols, &extra));
    }
}

impl Session {
    fn subscribe_answer(&mut self, env: &Envelope<'_>, ctx: &mut dyn Ctx) {
        let result = env
            .result
            .and_then(|r| serde_json::from_str::<AckResult<'_>>(r.get()).ok());
        let native = result.as_ref().and_then(|r| r.symbol).or(env.symbol);
        let id = native.and_then(|n| self.natives.id(n));
        if env.success == Some(false) {
            let reason = env.error.as_deref().unwrap_or("subscribe refused");
            return ctx.refused(id, reason);
        }
        let stream = match result.as_ref().and_then(|r| r.channel) {
            Some("trade") => Stream::Trades,
            Some("ticker") => Stream::Bbo,
            Some("book") => Stream::Books,
            _ => return ctx.malformed("kraken: subscribe answer without a known channel"),
        };
        match id {
            Some(id) => ctx.subscribed(id, stream),
            None => ctx.malformed("kraken: subscribe answer for an unknown symbol"),
        }
    }

    fn status(&mut self, text: &str, ctx: &mut dyn Ctx) {
        ctx.alive();
        if !text.contains(r#""system":"online""#) && !self.warned_status {
            self.warned_status = true;
            log::warn!("kraken status is not online: {text}");
        } else if text.contains(r#""system":"online""#) {
            self.warned_status = false;
        }
    }

    fn trades(&mut self, env: &Envelope<'_>, receipt: Nanos, ctx: &mut dyn Ctx) {
        let Some(data) = env.data else {
            return ctx.malformed("kraken trade without data");
        };
        let mut elem = TradeElem {
            natives: &self.natives,
            ctx,
            receipt,
        };
        if let Err(e) = each(data.get(), &mut elem) {
            ctx.malformed(&format!("kraken trade: {e}"));
        }
    }

    fn ticker(&mut self, env: &Envelope<'_>, receipt: Nanos, ctx: &mut dyn Ctx) {
        let Some(data) = env.data else {
            return ctx.malformed("kraken ticker without data");
        };
        let mut elem = TickerElem {
            natives: &self.natives,
            ctx,
            receipt,
        };
        if let Err(e) = each(data.get(), &mut elem) {
            ctx.malformed(&format!("kraken ticker: {e}"));
        }
    }

    fn book(&mut self, env: &Envelope<'_>, receipt: Nanos, ctx: &mut dyn Ctx) {
        let snapshot = match env.kind {
            Some("snapshot") => true,
            Some("update") => false,
            _ => return ctx.malformed("kraken book: type is neither snapshot nor update"),
        };
        let Some(data) = env.data else {
            return ctx.malformed("kraken book without data");
        };
        let mut elem = BookElem {
            natives: &self.natives,
            ctx,
            receipt,
            snapshot,
            bids: &mut self.bids,
            asks: &mut self.asks,
        };
        if let Err(e) = each(data.get(), &mut elem) {
            ctx.malformed(&format!("kraken book: {e}"));
        }
    }
}

struct TradeElem<'s> {
    natives: &'s Natives,
    ctx: &'s mut dyn Ctx,
    receipt: Nanos,
}

impl<'de> Elem<'de> for TradeElem<'_> {
    fn elem<D: Deserializer<'de>>(&mut self, d: D) -> Result<(), D::Error> {
        let t = RawTrade::deserialize(d)?;
        let Some(id) = self.natives.id(t.symbol) else {
            {
                self.ctx
                    .malformed(&format!("kraken trade for unknown symbol {}", t.symbol));
                return Ok(());
            }
        };
        let side = match t.side {
            "buy" => Side::Buy,
            "sell" => Side::Sell,
            other => {
                self.ctx.malformed(&format!("kraken trade side {other:?}"));
                return Ok(());
            }
        };
        let (Some(price), Some(size)) = (number(t.price), number(t.qty)) else {
            {
                self.ctx
                    .malformed("kraken trade: price or qty is not a number");
                return Ok(());
            }
        };
        let trade_id = t.trade_id.map(|n| format_compact!("{n}"));
        self.ctx.trade(&TradeEvent {
            instrument: id,
            stamp: stamp(t.timestamp, self.receipt),
            price,
            size,
            side,
            trade_id: trade_id.as_deref(),
        });
        Ok(())
    }
}

struct TickerElem<'s> {
    natives: &'s Natives,
    ctx: &'s mut dyn Ctx,
    receipt: Nanos,
}

impl<'de> Elem<'de> for TickerElem<'_> {
    fn elem<D: Deserializer<'de>>(&mut self, d: D) -> Result<(), D::Error> {
        let t = RawTicker::deserialize(d)?;
        let Some(id) = self.natives.id(t.symbol) else {
            {
                self.ctx
                    .malformed(&format!("kraken ticker for unknown symbol {}", t.symbol));
                return Ok(());
            }
        };
        let (Some(bid), Some(bid_size), Some(ask), Some(ask_size)) = (
            number(t.bid),
            number(t.bid_qty),
            number(t.ask),
            number(t.ask_qty),
        ) else {
            {
                self.ctx
                    .malformed("kraken ticker: a quote field is not a number");
                return Ok(());
            }
        };
        self.ctx.quote(&QuoteEvent {
            instrument: id,
            stamp: stamp(t.timestamp, self.receipt),
            bid,
            bid_size,
            ask,
            ask_size,
        });
        Ok(())
    }
}

fn stamp(timestamp: Option<&str>, receipt: Nanos) -> Stamp {
    Stamp {
        exchange: timestamp.and_then(parse_ns),
        receipt,
    }
}

struct BookElem<'s> {
    natives: &'s Natives,
    ctx: &'s mut dyn Ctx,
    receipt: Nanos,
    snapshot: bool,
    bids: &'s mut Vec<Level>,
    asks: &'s mut Vec<Level>,
}

impl<'de> Elem<'de> for BookElem<'_> {
    fn elem<D: Deserializer<'de>>(&mut self, d: D) -> Result<(), D::Error> {
        self.bids.clear();
        self.asks.clear();
        d.deserialize_map(BookMap(self))
    }
}

struct BookMap<'e, 's>(&'e mut BookElem<'s>);

impl<'de> Visitor<'de> for BookMap<'_, '_> {
    type Value = ();

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("a book object")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<(), A::Error> {
        let e = self.0;
        let (mut symbol, mut checksum, mut timestamp, mut bad) = (None, None, None, false);
        while let Some(key) = map.next_key::<&str>()? {
            match key {
                "symbol" => symbol = Some(map.next_value::<&str>()?),
                "bids" => map.next_value_seed(Levels {
                    out: e.bids,
                    bad: &mut bad,
                })?,
                "asks" => map.next_value_seed(Levels {
                    out: e.asks,
                    bad: &mut bad,
                })?,
                "checksum" => checksum = Some(map.next_value::<u32>()?),
                "timestamp" => timestamp = Some(map.next_value::<&str>()?),
                _ => {
                    map.next_value::<IgnoredAny>()?;
                }
            }
        }
        let Some(symbol) = symbol else {
            {
                e.ctx.malformed("kraken book without symbol");
                return Ok(());
            }
        };
        let Some(id) = e.natives.id(symbol) else {
            {
                e.ctx
                    .malformed(&format!("kraken book for unknown symbol {symbol}"));
                return Ok(());
            }
        };
        if bad {
            {
                e.ctx.unparsable(id);
                return Ok(());
            }
        }
        let stamp = stamp(timestamp, e.receipt);
        let marks = Marks {
            checksum,
            ..Marks::default()
        };
        if e.snapshot {
            e.ctx.snapshot(&BookSnapshot {
                instrument: id,
                stamp,
                bids: e.bids,
                asks: e.asks,
                marks,
            });
        } else {
            e.ctx.delta(&BookDelta {
                instrument: id,
                stamp,
                bids: e.bids,
                asks: e.asks,
                marks,
            });
        }
        Ok(())
    }
}

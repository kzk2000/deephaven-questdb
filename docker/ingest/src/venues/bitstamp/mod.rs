//! Bitstamp spot, WebSocket v2 (`wss://ws.bitstamp.net`): channels `live_trades_<pair>` and `order_book_<pair>`.
//!
//! **Sources.** Bitstamp's own documentation (<https://www.bitstamp.net/websocket/v2/>) is behind a bot wall
//! (Incapsula: curl and the fetch tool get an empty page) and was NOT readable on 2026-12-19. Everything below is
//! from the recording (`fixtures/bitstamp`), a live probe of the same day, and third-party client docs, and
//! is marked where it is only that. Treat it as unverified against the official text.
//!
//! * subscribe `{"event":"bts:subscribe","data":{"channel":"live_trades_btcusd"}}`, answer
//!   `{"event":"bts:subscription_succeeded","channel":..,"data":{}}`; the same with `bts:unsubscribe` /
//!   `bts:unsubscription_succeeded` (recording, probe).
//! * a subscription to a pair that does not exist is ACKNOWLEDGED and then stays silent (probe,
//!   `live_trades_nopeusd`): a symbol can not be refused, it shows as "subscribed, no data yet" in the health data.
//!   An invalid channel prefix or bad JSON gives `{"event":"bts:error","channel":"","data":{"code":null,
//!   "message":"Invalid channel provided."}}` (probe) without the channel: reported for the whole subscription.
//! * `order_book_<pair>`: `{"data":{"timestamp":"<s>","microtimestamp":"<us>","bids":[["price","amount"],..],
//!   "asks":[..]},"channel":..,"event":"data"}`: the top 100 levels per side as a **full snapshot** on every change
//!   (recording: ~10 frames/s). Prices and amounts are strings (kept as sent). No sequence, no checksum:
//!   `NoCheck`. `diff_order_book_` is not used. Amounts are base coin.
//! * `live_trades_<pair>`: `{"data":{"id":707705729,"timestamp":"..","amount":..,"amount_str":"0.00010737",
//!   "price":..,"price_str":"47023.35","type":0,"microtimestamp":"1797709006599000","buy_order_id":..,
//!   "sell_order_id":..},"channel":..,"event":"trade"}`.
//!
//! **Taker side.** `type` 0 = buy, 1 = sell (third-party client docs: "Trade type (0 - buy; 1 - sell)"). Checked
//! against the data of 2026-12-19: in all 25 recorded trades `type == 0` exactly when `buy_order_id >
//! sell_order_id`, i.e. when the newer order, the taker, is the buy order, and the Python rows stored for the same
//! 25 ids say `buy` for type 0 and `sell` for type 1. So `type` is the taker's side, and 0 is buy.
//!
//! **Reconnect.** The server asks clients to reconnect with `{"event":"bts:request_reconnect",...}` (from the
//! documentation as remembered and client libraries; not seen in 180 s of recording): the adapter answers with
//! `ctx.reconnect`. **Keepalive:** none sent by the client; a quiet pair is covered by the silence timeout.
//! `bts:heartbeat`, if the server sends it, counts as alive.

mod wire;

use super::{Adapter, Connection, Ctx, Natives, Stream, Streams, Venue};
use crate::decimal::Decimal;
use crate::events::{BookSnapshot, Level, Marks, Stamp, TradeEvent};
use crate::instrument::{Instrument, InstrumentId};
use crate::rows::{Nanos, Side};
use compact_str::format_compact;
use serde::Deserialize;
use wire::{Envelope, ErrorData, RawTrade, book, micros};

const TRADES: &str = "live_trades_";
const BOOK: &str = "order_book_";

pub struct Bitstamp;

pub static BITSTAMP: Bitstamp = Bitstamp;

impl Adapter for Bitstamp {
    fn exchange(&self) -> &'static str {
        "BITSTAMP"
    }

    /// No ticker channel is used: no bbo.
    fn streams(&self) -> Streams {
        Streams::of(&[Stream::Trades, Stream::Books])
    }

    fn endpoint(&self, _: Stream, _: &Instrument) -> &'static str {
        "public"
    }

    fn connect(&self, c: &Connection) -> Result<Box<dyn Venue>, String> {
        if let Some(key) = c.options.keys().next() {
            return Err(format!("BITSTAMP: unknown option {key:?}"));
        }
        if let Some(m) = c.members.iter().find(|m| m.streams.has(Stream::Bbo)) {
            return Err(format!(
                "BITSTAMP: {} asks for bbo, which Bitstamp does not offer",
                m.symbol
            ));
        }
        Ok(Box::new(Session {
            natives: Natives::new(&c.members),
            bids: Vec::with_capacity(128),
            asks: Vec::with_capacity(128),
        }))
    }
}

struct Session {
    natives: Natives,
    bids: Vec<Level>,
    asks: Vec<Level>,
}

fn message(event: &str, channel: &str) -> String {
    serde_json::json!({"event": event, "data": {"channel": channel}}).to_string()
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        for m in self.natives.members() {
            if m.streams.has(Stream::Trades) {
                ctx.send(message("bts:subscribe", &format!("{TRADES}{}", m.native)));
            }
            if m.streams.has(Stream::Books) {
                ctx.send(message("bts:subscribe", &format!("{BOOK}{}", m.native)));
            }
        }
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let env: Envelope<'_> = match serde_json::from_str(text) {
            Ok(env) => env,
            Err(e) => {
                ctx.malformed(&format!("bitstamp frame: {e}"));
                return;
            }
        };
        let channel = env.channel.unwrap_or("");
        match env.event {
            Some("data") => self.book(&env, channel, receipt, ctx),
            Some("trade") => self.trade(&env, channel, receipt, ctx),
            Some("bts:subscription_succeeded") => match self.member_of(channel) {
                Some((id, stream)) => ctx.subscribed(id, stream),
                None => ctx.malformed("bitstamp: subscription answer for an unknown channel"),
            },
            Some("bts:unsubscription_succeeded") => {}
            Some("bts:request_reconnect") => ctx.reconnect("bts:request_reconnect"),
            Some("bts:heartbeat") => ctx.alive(),
            Some("bts:error") => {
                let message = env
                    .data
                    .and_then(|d| serde_json::from_str::<ErrorData<'_>>(d.get()).ok())
                    .and_then(|d| d.message)
                    .map_or_else(|| "bts:error".to_string(), |m| m.into_owned());
                // the venue names no channel in an error, so the whole subscription is reported
                let id = self.member_of(channel).map(|(id, _)| id);
                ctx.refused(id, &message);
            }
            Some(other) => ctx.malformed(&format!("bitstamp: unexpected event {other}")),
            None => ctx.malformed("bitstamp: frame without event"),
        }
    }

    fn resubscribe(&mut self, instrument: InstrumentId, ctx: &mut dyn Ctx) {
        let Some(member) = self.natives.of(instrument) else {
            return;
        };
        let channel = format!("{BOOK}{}", member.native);
        ctx.send(message("bts:unsubscribe", &channel));
        ctx.send(message("bts:subscribe", &channel));
    }
}

impl Session {
    /// The instrument and stream of a channel name.
    fn member_of(&self, channel: &str) -> Option<(InstrumentId, Stream)> {
        if let Some(native) = channel.strip_prefix(TRADES) {
            self.natives.id(native).map(|id| (id, Stream::Trades))
        } else if let Some(native) = channel.strip_prefix(BOOK) {
            self.natives.id(native).map(|id| (id, Stream::Books))
        } else {
            None
        }
    }

    fn trade(&mut self, env: &Envelope<'_>, channel: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let Some(id) = channel
            .strip_prefix(TRADES)
            .and_then(|n| self.natives.id(n))
        else {
            ctx.malformed(&format!("bitstamp trade on unknown channel {channel}"));
            return;
        };
        let Some(data) = env.data else {
            ctx.malformed("bitstamp trade without data");
            return;
        };
        let t = match RawTrade::deserialize(&mut serde_json::Deserializer::from_str(data.get())) {
            Ok(t) => t,
            Err(e) => {
                ctx.malformed(&format!("bitstamp trade: {e}"));
                return;
            }
        };
        let side = match t.kind {
            0 => Side::Buy,
            1 => Side::Sell,
            other => {
                ctx.malformed(&format!("bitstamp trade type {other}"));
                return;
            }
        };
        let (Ok(price), Ok(size)) = (Decimal::parse(t.price_str), Decimal::parse(t.amount_str))
        else {
            ctx.malformed("bitstamp trade: price_str or amount_str is not a number");
            return;
        };
        let trade_id = format_compact!("{}", t.id);
        ctx.trade(&TradeEvent {
            instrument: id,
            stamp: stamp(t.microtimestamp, receipt),
            price: price.to_f64(),
            size: size.to_f64(),
            side,
            trade_id: Some(trade_id.as_str()),
        });
    }

    fn book(&mut self, env: &Envelope<'_>, channel: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let Some(id) = channel.strip_prefix(BOOK).and_then(|n| self.natives.id(n)) else {
            ctx.malformed(&format!("bitstamp book on unknown channel {channel}"));
            return;
        };
        let Some(data) = env.data else {
            ctx.malformed("bitstamp book without data");
            return;
        };
        self.bids.clear();
        self.asks.clear();
        match book(data.get(), &mut self.bids, &mut self.asks) {
            Ok((_, true)) => ctx.unparsable(id),
            Ok((micro, false)) => {
                ctx.snapshot(&BookSnapshot {
                    instrument: id,
                    stamp: stamp(micro, receipt),
                    bids: &self.bids,
                    asks: &self.asks,
                    marks: Marks::default(),
                });
                ctx.alive(); // the book is snapshots only: without this a pair without trades looks silent
            }
            Err(e) => ctx.malformed(&format!("bitstamp book: {e}")),
        }
    }
}

fn stamp(microtimestamp: Option<&str>, receipt: Nanos) -> Stamp {
    Stamp {
        exchange: microtimestamp.and_then(micros),
        receipt,
    }
}

//! OKX perpetual swaps, v5 public WebSocket (`wss://ws.okx.com/ws/v5/public`): channels `trades` and `books`.
//!
//! **Sources.** The official page <https://www.okx.com/docs-v5/en/> was only partly readable on 2026-12-19: the
//! fetch tool returned the overview, subscribe / error / ping sections and the account chapters, but not the
//! chapters on the order book channel, the trades channel and public instruments. What is stated about those
//! comes from search excerpts of the same official page and its mirrors, from OKX's help article
//! <https://www.okx.com/en-us/help/how-can-i-do-derivatives-trading-with-the-jupyter-notebook> (notional =
//! `ctVal * ctMult`, unit `ctValCcy`), from the recording (`fixtures/okx`, 180 s, BTC-USDT-SWAP and BTC-USD-SWAP),
//! from live probes of the same day and from the live instrument list. Each fact says which.
//!
//! * Keepalive (official page, "Connect"): send the text `ping` when nothing arrived for N < 30 s, the answer is
//!   the text `pong`; the server drops a connection that got no subscription or no data for 30 s. `ping_interval`
//!   comes from the exchange file; `pong` counts as alive.
//! * Subscribe: `{"op":"subscribe","args":[{"channel":"trades","instId":"BTC-USDT-SWAP"},...]}` in one message
//!   for the whole connection; one acknowledgment per argument `{"event":"subscribe","arg":{..},"connId":..}`.
//!   A refusal is per argument and arrives as `{"event":"error","msg":"Subscribe failed, wrong URL or
//!   channel:trades,instId:NOPE-USDT-SWAP doesn't exist. ...","code":"60018"}` **without** `arg` (probe, and the
//!   other arguments of the same message are still subscribed): the symbol is taken from the text of `msg`.
//!   A request the server does not understand gives code 60012 (probe) and disables nothing.
//! * `books` (search excerpts of the official page, confirmed by the recording): the first message is a
//!   `snapshot` of 400 levels per side (`prevSeqId` -1), then `update` messages (~100 ms) whose levels carry the
//!   new absolute size, size `0` deletes. A level is `[price, size, "0", orders]`. Every message has `seqId` and
//!   `prevSeqId`; `prevSeqId` equals the `seqId` of the message before ([`PrevEqualsLast`], recording: 3,462
//!   updates, no gap). After about a minute without a change the venue sends an update without levels with
//!   `seqId == prevSeqId` (heartbeat; none in 180 s of two liquid contracts, handled and tested). After
//!   maintenance the sequence restarts lower: `seqId < prevSeqId` with `prevSeqId` still equal to the last
//!   `seqId` is normal and accepted by the rule. `checksum` is deprecated and always 0 (recording, 3,466 of
//!   3,466): ignored.
//! * `books` carries the whole book as far as OKX keeps it (400 levels). The replay test compares the book
//!   kept from the updates of 90 s with the fresh snapshot after the resubscribe: if levels pushed out of the 400
//!   were never deleted by the venue, that test fails and the book would have to be truncated.
//! * `bbo-tbt` is not used: the exchange file has no `bbo` channel for OKX (the recording has it, the stored data
//!   never had OKX quotes).
//!
//! **Taker side.** `trades.side` is the taker's side: in the recording 1,722 of 1,732 buys print at or above the
//! best ask and 1,791 of 1,796 sells at or below the best bid (best quotes from `bbo-tbt` of the same
//! recording); stored as sent.
//!
//! **Trades.** One message holds one element in `data` (recording: 3,529 of 3,529) with `tradeId` = "the last
//! trade ID in the aggregation" and `count` = number of trades aggregated (search excerpt of the official
//! page; the recording has 1,272 messages with `count` > 1, up to 104), `px` and `sz` of the aggregate, `source`
//! 0 or 1 and `seqId`. **One row per message is stored**: the id is `tradeId`, the size is `sz` as sent (the
//! total of the aggregate), the price `px`; `count` is not stored. This is what the Python feed stored (checked
//! against the live table, see the report), and the replay guard and DEDUP key (`trade_id`) fit it: the ids of
//! the individual trades inside an aggregate are not known. `sz` is in contracts; the conversion to base coin
//! is the instrument's `contract_size` ([`Adapter::contract_sizes`]).
//!
//! **Contract sizes.** `GET /api/v5/public/instruments?instType=SWAP` (`code`, `data[]` with `instId`, `ctVal`,
//! `ctMult`, `ctValCcy`, `ctType`). Help article: "The notional value of a derivative contract can be calculated
//! as ctVal * ctMult (unit: ctValCcy)": so one contract is `ctVal * ctMult` of `ctValCcy`, base coin for linear
//! contracts (BTC-USDT-SWAP: 0.01 BTC) and USD for inverse ones (BTC-USD-SWAP: 100 USD, ctValCcy USD). The
//! adapter returns that product; an empty `ctMult` counts as 1. In the live list of 2026-12-19 all 571 swaps
//! have `ctMult` 1, so the factor changes nothing today (unit test with a synthetic 10).
//!
//! **Maintenance.** An `event: "notice"` frame (OKX announces a service upgrade this way; from the official docs
//! as remembered, NOT seen in the recording or probes) makes the adapter ask for a reconnect.
//!
//! One book is resubscribed with `unsubscribe` + `subscribe` of `{"channel":"books","instId":..}`; the venue
//! answers with a new snapshot (recording at 90 s, 4 snapshots). Deltas that arrive in between are dropped by
//! the book while it waits for the snapshot.
//!
//! **Request budget.** OKX allows 480 subscribe / unsubscribe / login requests per connection per hour (exchange
//! file, `subscribes_per_hour`; nothing enforces it yet). One connection sends 1 request at the start (all
//! arguments of all symbols in one message; a reconnect is a new connection with a fresh budget) and 2 for
//! each resubscribe of a book. The transport waits 1, 2, 4, ... up to 60 s before the n-th resubscribe of a
//! book and forgets the count only after 30 s of live data, so one book that keeps failing costs at most
//! 2 requests per 60 s once the cap is reached: about 130 requests an hour (the 6 waits up to the cap take 63 s,
//! then 59 more resubscribes) and with a failure every 32 s (30 s live, 1 s wait) up to 225. The shipped
//! `feeds.yaml` has 5 OKX symbols on one connection: **about 650 to 1,100 requests an hour if all books fail
//! continuously, so the limit can be exceeded** (a gap in the sequence of every book at once, e.g. a venue
//! fault). One failing book alone (130 to 225) stays below. See the report for the proposed fix.

mod wire;

use super::{Adapter, Connection, Ctx, Natives, Stream, Streams, Venue};
use crate::book::rules::{Integrity, PrevEqualsLast};
use crate::events::{BookDelta, BookSnapshot, Level, Marks, Stamp, TradeEvent};
use crate::instrument::{Instrument, InstrumentId};
use crate::rows::{Nanos, Side};
use serde::Deserialize;
use serde::de::{Deserializer, IgnoredAny, MapAccess, Visitor};
use std::fmt;
use wire::{Elem, Envelope, InstrumentList, Levels, RawTrade, each, millis_ns, number};

pub struct Okx;

pub static OKX: Okx = Okx;

impl Adapter for Okx {
    fn exchange(&self) -> &'static str {
        "OKX"
    }

    fn streams(&self) -> Streams {
        Streams::of(&[Stream::Trades, Stream::Books])
    }

    fn endpoint(&self, _: Stream, _: &Instrument) -> &'static str {
        "public"
    }

    fn integrity(&self, _: &Instrument) -> Box<dyn Integrity + Send> {
        Box::new(PrevEqualsLast::default())
    }

    /// `ctVal * ctMult` of every swap in the body of the instruments URL (see the module docs).
    fn contract_sizes(&self, body: &str) -> Result<Vec<(String, f64)>, String> {
        let list: InstrumentList<'_> =
            serde_json::from_str(body).map_err(|e| format!("OKX instrument list: {e}"))?;
        if list.code != "0" {
            return Err(format!(
                "OKX instrument list: code {} {}",
                list.code, list.msg
            ));
        }
        let mut out = Vec::with_capacity(list.data.len());
        for i in &list.data {
            let Some(val) = number(i.ct_val) else {
                continue; // not a contract (no ctVal)
            };
            let mult = if i.ct_mult.is_empty() {
                1.0
            } else {
                match number(i.ct_mult) {
                    Some(m) => m,
                    None => continue,
                }
            };
            let size = val * mult;
            if size.is_finite() && size > 0.0 {
                out.push((i.inst_id.to_owned(), size));
            }
        }
        if out.is_empty() {
            return Err("OKX instrument list: no contract with ctVal".into());
        }
        Ok(out)
    }

    fn connect(&self, c: &Connection) -> Result<Box<dyn Venue>, String> {
        if let Some(key) = c.options.keys().next() {
            return Err(format!("OKX: unknown option {key:?}"));
        }
        if let Some(m) = c.members.iter().find(|m| m.streams.has(Stream::Bbo)) {
            return Err(format!(
                "OKX: {} asks for bbo, which this adapter does not offer",
                m.symbol
            ));
        }
        Ok(Box::new(Session {
            natives: Natives::new(&c.members),
            bids: Vec::with_capacity(512),
            asks: Vec::with_capacity(512),
        }))
    }
}

struct Session {
    natives: Natives,
    /// Scratch for the levels of one book message.
    bids: Vec<Level>,
    asks: Vec<Level>,
}

fn arg(channel: &str, native: &str) -> serde_json::Value {
    serde_json::json!({"channel": channel, "instId": native})
}

fn request(op: &str, args: Vec<serde_json::Value>) -> String {
    serde_json::json!({"op": op, "args": args}).to_string()
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        let mut args = Vec::new();
        for m in self.natives.members() {
            if m.streams.has(Stream::Trades) {
                args.push(arg("trades", &m.native));
            }
            if m.streams.has(Stream::Books) {
                args.push(arg("books", &m.native));
            }
        }
        if !args.is_empty() {
            ctx.send(request("subscribe", args));
        }
    }

    fn ping(&mut self, ctx: &mut dyn Ctx) {
        ctx.send("ping".to_owned());
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        if text == "pong" {
            return ctx.alive();
        }
        let env: Envelope<'_> = match serde_json::from_str(text) {
            Ok(env) => env,
            Err(e) => return ctx.malformed(&format!("okx frame: {e}")),
        };
        if let Some(event) = env.event {
            return self.event(event, &env, ctx);
        }
        let channel = env.arg.as_ref().and_then(|a| a.channel);
        let Some(native) = env.arg.as_ref().and_then(|a| a.inst_id) else {
            return ctx.malformed("okx: data frame without arg");
        };
        let Some(data) = env.data else {
            return ctx.malformed("okx: data frame without data");
        };
        let Some(id) = self.natives.id(native) else {
            return ctx.malformed(&format!("okx frame for unknown symbol {native}"));
        };
        match channel {
            Some("trades") => {
                let mut elem = TradeElem { id, ctx, receipt };
                if let Err(e) = each(data.get(), &mut elem) {
                    ctx.malformed(&format!("okx trades: {e}"));
                }
            }
            Some("books") => {
                let snapshot = match env.action {
                    Some("snapshot") => true,
                    Some("update") => false,
                    _ => return ctx.malformed("okx books: action is neither snapshot nor update"),
                };
                let mut elem = BookElem {
                    id,
                    ctx,
                    receipt,
                    snapshot,
                    bids: &mut self.bids,
                    asks: &mut self.asks,
                };
                if let Err(e) = each(data.get(), &mut elem) {
                    ctx.malformed(&format!("okx books: {e}"));
                }
            }
            other => ctx.malformed(&format!("okx: unexpected channel {other:?}")),
        }
    }

    fn resubscribe(&mut self, instrument: InstrumentId, ctx: &mut dyn Ctx) {
        let Some(member) = self.natives.of(instrument) else {
            return;
        };
        let args = vec![arg("books", &member.native)];
        ctx.send(request("unsubscribe", args.clone()));
        ctx.send(request("subscribe", args));
    }
}

impl Session {
    fn event(&mut self, event: &str, env: &Envelope<'_>, ctx: &mut dyn Ctx) {
        match event {
            "subscribe" => {
                let channel = env.arg.as_ref().and_then(|a| a.channel);
                let id = env
                    .arg
                    .as_ref()
                    .and_then(|a| a.inst_id)
                    .and_then(|n| self.natives.id(n));
                let stream = match channel {
                    Some("trades") => Stream::Trades,
                    Some("books") => Stream::Books,
                    _ => return ctx.malformed("okx: subscribe answer for an unknown channel"),
                };
                match id {
                    Some(id) => ctx.subscribed(id, stream),
                    None => ctx.malformed("okx: subscribe answer for an unknown symbol"),
                }
            }
            "unsubscribe" => {}
            "error" => {
                let msg = env.msg.as_deref().unwrap_or("");
                let reason = format!("okx error {}: {msg}", env.code.unwrap_or("?"));
                match refused_symbol(msg).and_then(|n| self.natives.id(n)) {
                    Some(id) => ctx.refused(Some(id), &reason),
                    // not about one of our symbols (an illegal request, a limit): counted and logged
                    None => ctx.malformed(&reason),
                }
            }
            "notice" => {
                let msg = env.msg.as_deref().unwrap_or("");
                ctx.reconnect(&format!("okx notice {}: {msg}", env.code.unwrap_or("?")));
            }
            other => ctx.malformed(&format!("okx: unexpected event {other}")),
        }
    }
}

/// `...channel:trades,instId:NOPE-USDT-SWAP doesn't exist...` -> `NOPE-USDT-SWAP`.
fn refused_symbol(msg: &str) -> Option<&str> {
    let rest = &msg[msg.find("instId:")? + "instId:".len()..];
    let end = rest
        .find(|c: char| c.is_whitespace() || c == ',')
        .unwrap_or(rest.len());
    let name = &rest[..end];
    (!name.is_empty()).then_some(name)
}

struct TradeElem<'s> {
    id: InstrumentId,
    ctx: &'s mut dyn Ctx,
    receipt: Nanos,
}

impl<'de> Elem<'de> for TradeElem<'_> {
    fn elem<D: Deserializer<'de>>(&mut self, d: D) -> Result<(), D::Error> {
        let t = RawTrade::deserialize(d)?;
        let side = match t.side {
            "buy" => Side::Buy,
            "sell" => Side::Sell,
            other => {
                self.ctx.malformed(&format!("okx trade side {other:?}"));
                return Ok(());
            }
        };
        let (Some(price), Some(size)) = (number(t.px), number(t.sz)) else {
            self.ctx.malformed("okx trade: px or sz is not a number");
            return Ok(());
        };
        self.ctx.trade(&TradeEvent {
            instrument: self.id,
            stamp: Stamp {
                exchange: millis_ns(t.ts),
                receipt: self.receipt,
            },
            price,
            size,
            side,
            trade_id: t.trade_id,
        });
        Ok(())
    }
}

struct BookElem<'s> {
    id: InstrumentId,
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
        let (mut ts, mut seq, mut prev, mut bad) = (None, None, None, false);
        while let Some(key) = map.next_key::<&str>()? {
            match key {
                "asks" => map.next_value_seed(Levels {
                    out: e.asks,
                    bad: &mut bad,
                })?,
                "bids" => map.next_value_seed(Levels {
                    out: e.bids,
                    bad: &mut bad,
                })?,
                "ts" => ts = Some(map.next_value::<&str>()?),
                "seqId" => seq = Some(map.next_value::<u64>()?),
                "prevSeqId" => prev = Some(map.next_value::<i64>()?),
                _ => {
                    map.next_value::<IgnoredAny>()?;
                }
            }
        }
        if bad {
            e.ctx.unparsable(e.id);
            return Ok(());
        }
        let stamp = Stamp {
            exchange: millis_ns(ts),
            receipt: e.receipt,
        };
        // -1 in a snapshot is "none"
        let marks = Marks {
            seq,
            prev_seq: prev.and_then(|p| u64::try_from(p).ok()),
            checksum: None,
        };
        if e.snapshot {
            e.ctx.snapshot(&BookSnapshot {
                instrument: e.id,
                stamp,
                bids: e.bids,
                asks: e.asks,
                marks,
            });
        } else {
            let heartbeat = e.bids.is_empty() && e.asks.is_empty();
            e.ctx.delta(&BookDelta {
                instrument: e.id,
                stamp,
                bids: e.bids,
                asks: e.asks,
                marks,
            });
            if heartbeat {
                e.ctx.alive();
            }
        }
        Ok(())
    }
}

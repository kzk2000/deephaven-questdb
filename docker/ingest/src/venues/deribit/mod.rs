//! Deribit perpetuals, JSON-RPC 2.0 over WebSocket (`wss://www.deribit.com/ws/api/v2`): channels
//! `trades.<instrument>.100ms` and `book.<instrument>.100ms`, public (no login).
//!
//! Docs, read on 2026-12-19:
//! * book: <https://docs.deribit.com/subscriptions/orderbook/bookinstrument_nameinterval.md>: `raw` needs
//!   authorization, `100ms` aggregates; "the first message is a full snapshot covering all price levels, with no
//!   depth limit", later messages hold changes; fields `change_id`, `prev_change_id` ("not included in the
//!   first message"), `type` (`snapshot` / `change`), `timestamp` (ms), `bids` / `asks` as
//!   `[action, price, amount]` with the action `new`, `change` or `delete` (the snapshot only `new`);
//!   "if `prev_change_id` equals the `change_id` of the previous message, no messages were missed"
//!   ([`PrevEqualsLast`]); for perpetuals and futures `amount` is in USD.
//!   The page says nothing about resets of the sequence after maintenance: the only documented recovery is the
//!   one for a mismatch, so a mismatch resubscribes the book (a new snapshot restarts the chain, also when the
//!   venue restarted its numbering). The grouped channels `book.<i>.<group>.<depth>.<interval>` have no
//!   `prev_change_id` and are not used.
//! * trades: <https://docs.deribit.com/subscriptions/trades/tradesinstrument_nameinterval.md>: `raw` needs
//!   authorization, `100ms` and `agg2` aggregate; one notification holds an array of trades with `trade_id`
//!   (unique per currency), `trade_seq`, `timestamp` (ms), `price`, `amount` ("for perpetual and inverse futures
//!   the amount is in USD units; for options and linear futures it is the underlying base currency coin"),
//!   `direction` ("trade direction of the taker"), `contracts`, `liquidation`. USDC perpetuals are linear: the
//!   first book of `BTC_USDC-PERPETUAL` (probe 2026-12-19) has amounts such as 0.6743 (BTC), the inverse
//!   `BTC-PERPETUAL` amounts such as 34640.0 (USD).
//! * heartbeat: <https://docs.deribit.com/api-reference/session-management/public-set_heartbeat.md>:
//!   `public/set_heartbeat` with an integer `interval` of 10 to 300 s (anything else: error -32602, probe:
//!   `value must be >= 10`); the server sends `{"method":"heartbeat","params":{"type":"heartbeat"}}` when it
//!   sent nothing for `interval` seconds and `type: "test_request"` when it got nothing for `interval` + 0.5 s,
//!   which the client must answer with `public/test`; any JSON text from the client restarts the timer, WebSocket
//!   ping frames and plain `ping` text do not; 2 x `interval` + 0.5 s of silence ends the connection with close
//!   code 4000. `interval` is `connection.heartbeat_interval_s` of the exchange file (`Limits::heartbeat_interval`);
//!   without it no heartbeat is requested. Only the venue's own `heartbeat` notifications count as alive (they prove
//!   the server side is up); the answer to our `public/set_heartbeat` or `public/test` does not.
//!
//! **Subscribe.** One `public/subscribe` request per instrument with its channels. The answer lists the channels
//! that were subscribed; a channel that is not in it was not subscribed and nothing else says so (probe:
//! `trades.NOPE-PERPETUAL.100ms` is silently absent from the list; an answer of only unknown channels is `[]`).
//! That disables the symbol alone (`ctx.refused`). A JSON-RPC `error` answer refuses the instrument too.
//! Bad JSON gives `{"error":{"code":11050,"message":"bad_request"}}` without an id (probe): counted.
//!
//! **Taker side.** `direction` is the taker's side (docs, quoted above), stored as is. `trade_id` is the venue's
//! text id. `trade_seq`, `index_price`, `mark_price`, `liquidation` are not stored.
//!
//! One book is resubscribed with `public/unsubscribe` and `public/subscribe` of its channel; Deribit answers with
//! a new snapshot (recording at 90 s, 4 snapshots). Deltas that arrive in between are dropped by the book while
//! it waits for the snapshot.
//!
//! **Sizes.** Inverse perpetuals (`unit: USD`) report USD, USDC perpetuals base coin; this is the exchange
//! file's rule per symbol (`SizeSpec`), nothing here converts.

mod wire;

use super::{Adapter, Connection, Ctx, Natives, Stream, Streams, Venue};
use crate::book::rules::{Integrity, PrevEqualsLast};
use crate::events::{BookDelta, BookSnapshot, Level, Marks, Stamp, TradeEvent};
use crate::instrument::{Instrument, InstrumentId};
use crate::rows::{Nanos, Side};
use serde::Deserialize;
use serde::de::{Deserializer, IgnoredAny, MapAccess, Visitor};
use std::fmt;
use wire::{Elem, Envelope, Levels, RawTrade, channels, each, millis_ns, number};

pub struct Deribit;

pub static DERIBIT: Deribit = Deribit;

/// The interval of the channels this adapter subscribes (docs: `100ms` aggregates over 100 ms).
const INTERVAL: &str = "100ms";

impl Adapter for Deribit {
    fn exchange(&self) -> &'static str {
        "DERIBIT"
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

    fn connect(&self, c: &Connection) -> Result<Box<dyn Venue>, String> {
        if let Some(key) = c.options.keys().next() {
            return Err(format!("DERIBIT: unknown option {key:?}"));
        }
        if let Some(m) = c.members.iter().find(|m| m.streams.has(Stream::Bbo)) {
            return Err(format!(
                "DERIBIT: {} asks for bbo, which this adapter does not offer",
                m.symbol
            ));
        }
        let heartbeat = match c.limits.heartbeat_interval {
            None => None,
            Some(d) => {
                let secs = d.as_secs();
                if d.subsec_nanos() != 0 || !(10..=300).contains(&secs) {
                    return Err(format!(
                        "DERIBIT: heartbeat_interval_s must be a whole number of seconds from 10 to 300 (docs: \
                         public/set_heartbeat), got {d:?}"
                    ));
                }
                Some(secs)
            }
        };
        Ok(Box::new(Session {
            natives: Natives::new(&c.members),
            heartbeat,
            next_id: 0,
            pending: Vec::new(),
            bids: Vec::with_capacity(1024),
            asks: Vec::with_capacity(1024),
        }))
    }
}

/// What an answer with this request id is about.
enum Pending {
    /// (instrument, stream, channel) of one `public/subscribe`.
    Subscribe(Vec<(InstrumentId, Stream, String)>),
    /// `public/set_heartbeat`, `public/test`, `public/unsubscribe`.
    Other(&'static str),
}

struct Session {
    natives: Natives,
    heartbeat: Option<u64>,
    next_id: u64,
    pending: Vec<(u64, Pending)>,
    /// Scratch for the levels of one book message.
    bids: Vec<Level>,
    asks: Vec<Level>,
}

fn channel(stream: Stream, native: &str) -> String {
    match stream {
        Stream::Trades => format!("trades.{native}.{INTERVAL}"),
        _ => format!("book.{native}.{INTERVAL}"),
    }
}

impl Session {
    fn request(&mut self, method: &str, params: serde_json::Value, what: Pending) -> String {
        self.next_id += 1;
        let id = self.next_id;
        self.pending.push((id, what));
        serde_json::json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params})
            .to_string()
    }

    fn take(&mut self, id: u64) -> Option<Pending> {
        let at = self.pending.iter().position(|(i, _)| *i == id)?;
        Some(self.pending.swap_remove(at).1)
    }

    fn subscribe(&mut self, instrument: InstrumentId, streams: &[Stream], ctx: &mut dyn Ctx) {
        let Some(member) = self.natives.of(instrument) else {
            return;
        };
        let wanted: Vec<(InstrumentId, Stream, String)> = streams
            .iter()
            .filter(|s| member.streams.has(**s))
            .map(|s| (instrument, *s, channel(*s, &member.native)))
            .collect();
        if wanted.is_empty() {
            return;
        }
        let names: Vec<&str> = wanted.iter().map(|w| w.2.as_str()).collect();
        let params = serde_json::json!({ "channels": names });
        let text = self.request("public/subscribe", params, Pending::Subscribe(wanted));
        ctx.send(text);
    }
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        self.pending.clear();
        if let Some(secs) = self.heartbeat {
            let text = self.request(
                "public/set_heartbeat",
                serde_json::json!({ "interval": secs }),
                Pending::Other("set_heartbeat"),
            );
            ctx.send(text);
        }
        let ids: Vec<InstrumentId> = self.natives.members().iter().map(|m| m.id).collect();
        for id in ids {
            self.subscribe(id, &[Stream::Trades, Stream::Books], ctx);
        }
    }

    fn closed(&mut self) {
        self.pending.clear();
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let env: Envelope<'_> = match serde_json::from_str(text) {
            Ok(env) => env,
            Err(e) => return ctx.malformed(&format!("deribit frame: {e}")),
        };
        match (env.method, env.id) {
            (Some("subscription"), _) => self.notification(&env, receipt, ctx),
            (Some("heartbeat"), _) => {
                ctx.alive();
                if env.params.as_ref().and_then(|p| p.kind) == Some("test_request") {
                    let text =
                        self.request("public/test", serde_json::json!({}), Pending::Other("test"));
                    ctx.send(text);
                }
            }
            (Some(other), _) => ctx.malformed(&format!("deribit: unexpected method {other}")),
            (None, Some(id)) => self.response(id, &env, ctx),
            (None, None) => {
                let why = env
                    .error
                    .as_ref()
                    .map(|e| {
                        format!(
                            "{} {}",
                            e.code.unwrap_or(0),
                            e.message.as_deref().unwrap_or("")
                        )
                    })
                    .unwrap_or_default();
                ctx.malformed(&format!("deribit: frame without method or id {why}"));
            }
        }
    }

    fn resubscribe(&mut self, instrument: InstrumentId, ctx: &mut dyn Ctx) {
        let Some(member) = self.natives.of(instrument) else {
            return;
        };
        let name = channel(Stream::Books, &member.native);
        let text = self.request(
            "public/unsubscribe",
            serde_json::json!({ "channels": [name] }),
            Pending::Other("unsubscribe"),
        );
        ctx.send(text);
        self.subscribe(instrument, &[Stream::Books], ctx);
    }
}

impl Session {
    fn response(&mut self, id: u64, env: &Envelope<'_>, ctx: &mut dyn Ctx) {
        let error = env.error.as_ref().map(|e| {
            format!(
                "deribit error {}: {}",
                e.code.unwrap_or(0),
                e.message.as_deref().unwrap_or("")
            )
        });
        match self.take(id) {
            Some(Pending::Subscribe(wanted)) => {
                let listed = match (&error, env.result) {
                    (None, Some(r)) => channels(r).ok(),
                    _ => None,
                };
                for (instrument, stream, name) in wanted {
                    match &listed {
                        Some(list) if list.contains(&name.as_str()) => {
                            ctx.subscribed(instrument, stream);
                        }
                        Some(_) => ctx.refused(
                            Some(instrument),
                            &format!("deribit: {name} is not in the subscribe answer"),
                        ),
                        None => ctx.refused(
                            Some(instrument),
                            error
                                .as_deref()
                                .unwrap_or("deribit: unreadable subscribe answer"),
                        ),
                    }
                }
            }
            // the answer to our own request proves nothing about the feed: not alive
            Some(Pending::Other(what)) => {
                if let Some(e) = error {
                    ctx.malformed(&format!("{what}: {e}"));
                }
            }
            None => ctx.malformed(&format!("deribit: answer to an unknown request {id}")),
        }
    }

    fn notification(&mut self, env: &Envelope<'_>, receipt: Nanos, ctx: &mut dyn Ctx) {
        let (Some(name), Some(data)) = (
            env.params.as_ref().and_then(|p| p.channel),
            env.params.as_ref().and_then(|p| p.data),
        ) else {
            return ctx.malformed("deribit: subscription without channel or data");
        };
        if name.starts_with("trades.") {
            let mut elem = TradeElem {
                natives: &self.natives,
                ctx,
                receipt,
            };
            if let Err(e) = each(data.get(), &mut elem) {
                ctx.malformed(&format!("deribit trades: {e}"));
            }
        } else if name.starts_with("book.") {
            let mut elem = BookElem {
                natives: &self.natives,
                ctx,
                receipt,
                bids: &mut self.bids,
                asks: &mut self.asks,
            };
            let mut de = serde_json::Deserializer::from_str(data.get());
            if let Err(e) = elem.elem(&mut de).and_then(|()| de.end()) {
                ctx.malformed(&format!("deribit book: {e}"));
            }
        } else {
            ctx.malformed(&format!("deribit: unexpected channel {name}"));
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
        let Some(id) = self.natives.id(t.instrument_name) else {
            self.ctx.malformed(&format!(
                "deribit trade for unknown instrument {}",
                t.instrument_name
            ));
            return Ok(());
        };
        let side = match t.direction {
            "buy" => Side::Buy,
            "sell" => Side::Sell,
            other => {
                self.ctx
                    .malformed(&format!("deribit trade direction {other:?}"));
                return Ok(());
            }
        };
        let (Some(price), Some(size)) = (number(t.price), number(t.amount)) else {
            self.ctx
                .malformed("deribit trade: price or amount is not a number");
            return Ok(());
        };
        self.ctx.trade(&TradeEvent {
            instrument: id,
            stamp: Stamp {
                exchange: millis_ns(t.timestamp),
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
    natives: &'s Natives,
    ctx: &'s mut dyn Ctx,
    receipt: Nanos,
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
        let (mut name, mut kind, mut ts, mut seq, mut prev, mut bad) =
            (None, None, None, None, None, false);
        while let Some(key) = map.next_key::<&str>()? {
            match key {
                "instrument_name" => name = Some(map.next_value::<&str>()?),
                "type" => kind = Some(map.next_value::<&str>()?),
                "timestamp" => ts = Some(map.next_value::<i64>()?),
                "change_id" => seq = Some(map.next_value::<u64>()?),
                "prev_change_id" => prev = Some(map.next_value::<u64>()?),
                "bids" => map.next_value_seed(Levels {
                    out: e.bids,
                    bad: &mut bad,
                })?,
                "asks" => map.next_value_seed(Levels {
                    out: e.asks,
                    bad: &mut bad,
                })?,
                _ => {
                    map.next_value::<IgnoredAny>()?;
                }
            }
        }
        let Some(name) = name else {
            e.ctx.malformed("deribit book without instrument_name");
            return Ok(());
        };
        let Some(id) = e.natives.id(name) else {
            e.ctx
                .malformed(&format!("deribit book for unknown instrument {name}"));
            return Ok(());
        };
        let snapshot = match kind {
            Some("snapshot") => true,
            Some("change") => false,
            _ => {
                e.ctx
                    .malformed("deribit book: type is neither snapshot nor change");
                return Ok(());
            }
        };
        if bad {
            e.ctx.unparsable(id);
            return Ok(());
        }
        let stamp = Stamp {
            exchange: millis_ns(ts),
            receipt: e.receipt,
        };
        let marks = Marks {
            seq,
            prev_seq: prev,
            checksum: None,
        };
        if snapshot {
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

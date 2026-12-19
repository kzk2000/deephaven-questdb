//! Bybit v5 public WebSocket (`wss://stream.bybit.com/v5/public/{linear,inverse}`): topics
//! `orderbook.<depth>.<symbol>` and `publicTrade.<symbol>`. WebSocket only (REST is blocked from this host).
//!
//! **Sources.** The official documentation (<https://bybit-exchange.github.io/docs/v5/ws/connect>, the order book and
//! public trade pages) could NOT be fetched on 2026-12-19 (the fetch tool was denied by the permission system). Everything
//! below is from the recording of the same day (`fixtures/bybit`, 180 s, BTCUSDT on linear and BTCUSD on
//! inverse), the facts the exchange file already cites with that link, and the stored rows. Treat it as unverified
//! against the official text.
//!
//! * **One connection per category**: linear (USDT and USDC perpetuals) and inverse are separate endpoints
//!   ([`Adapter::endpoint`], by the contract type of the instrument). USDC perpetuals are named `BTCPERP`, not
//!   `BTCUSDC` (exchange file, checked on the live feed): that is the `native` of the symbol rule, nothing here.
//! * **Subscribe** `{"req_id":"s1","op":"subscribe","args":["orderbook.1000.BTCUSDT","publicTrade.BTCUSDT"]}`;
//!   the answer `{"success":true,"ret_msg":"","conn_id":"..","req_id":"s1","op":"subscribe"}` names the request, not
//!   the topics, so the adapter remembers the topics of each `req_id`. One request carries at most [`CHUNK`] topics
//!   (our choice, not a documented limit). A failed answer (`"success":false`) is not in the recording, its shape
//!   is assumed; a failed request that carried several topics is sent again one topic per request, so only the
//!   wrong symbol is refused.
//! * **Keepalive**: `{"req_id":"100001","op":"ping"}` every `ping_interval_s` (20 s, exchange file), answered by
//!   `{"success":true,"ret_msg":"pong","conn_id":"..","req_id":"100001","op":"ping"}` (recording: 8 of 8). A pong is
//!   not data and does not reset the watchdog.
//! * **`publicTrade`**: `{"topic":"publicTrade.BTCUSDT","type":"snapshot","ts":..,"data":[{"T":1797709001615,
//!   "s":"BTCUSDT","S":"Buy","v":"0.007","p":"47036.70","L":"ZeroPlusTick","i":"3a33fdf7-185b-563e-9176-470c3ef6b5d9",
//!   "BT":false,"RPI":false,"seq":..}]}`. **One frame carries several trades** (1 to 66 in the recording); every one
//!   becomes an event, in order. `type` is always `snapshot` for trades (1,078 of 1,078 frames): it says nothing. `i` is a
//!   UUID and is what the live service stores as `trade_id` (compared with the stored rows, see the live
//!   comparison); `T` is the trade time and is stored as `exchange_timestamp`. `S` is the side of the taker (the
//!   recorded buys and sells match the stored `side` of the same ids). `BT` (block trade) and `RPI` are false in
//!   every recorded trade and are not interpreted: all trades are ingested.
//! * **Sizes.** Linear `v` is in base coin. Inverse `v` is in USD (contracts of 1 USD, exchange file `unit: USD`):
//!   the adapter passes the native size and the derivation divides by the price.
//! * **`orderbook.1000`**: the first message after a subscription is a `snapshot` of 1,000 levels per side, then
//!   `delta` messages (6 to 928 levels per side) in which size `"0"` deletes a level and any other size is the new
//!   absolute size. Data: `{"s":..,"b":[..],"a":[..],"u":..,"seq":..}`, envelope `ts` (system time) and `cts`
//!   (matching engine time). `u` grew by exactly 1 on every one of the 1,817 recorded deltas, so the rule is
//!   [`IncreasingSeq::consecutive`]: a jump is a gap and the book is resubscribed. That is observed, not promised;
//!   a false alarm costs one resubscribe. **`u == 1` is a snapshot after a restart of the venue's service**: it replaces
//!   the book (a message with `u == 1` is treated as a snapshot even if it says `delta`). The recorded snapshots
//!   (the first, and the one after our resubscribe at 90 s) have `u` of 4,118,314 and 4,118,754, not 1.
//! * **Depth.** The topic depth is a fact of the exchange file (`books.depths`): the largest when the instrument
//!   derives liquidity (the whole book), else the smallest that covers the stored depth. The local book is not
//!   truncated: the venue sends the deletes.
//! * **bbo.** The exchange file lists no `bbo` channel (the `tickers` topic is in the recording but is not
//!   ingested): a member asking for it is an error.
//! * **Exchange time of the book** is the envelope `ts` (system time of the message). The matching engine time `cts` is 2 to 3 ms
//!   earlier; the rows the Python service stored carry `ts` (live comparison: with `cts` not one of 7,001 orderbook rows
//!   matched by exchange time, all of them were 3 ms off), so `ts` is kept to leave stored and new rows comparable.

mod wire;

use super::{Adapter, Connection, Ctx, Natives, Stream, Streams, Venue};
use crate::book::rules::{IncreasingSeq, Integrity};
use crate::decimal::Decimal;
use crate::events::{BookDelta, BookSnapshot, Level, Marks, Stamp, TradeEvent};
use crate::instrument::{ContractType, Instrument, InstrumentId};
use crate::rows::{Nanos, Side};
use wire::{Frame, book, millis, trades};

pub struct Bybit;

pub static BYBIT: Bybit = Bybit;

/// Topics in one subscribe request (our choice).
pub const CHUNK: usize = 20;
const PING: &str = r#"{"req_id":"100001","op":"ping"}"#;
const TRADES: &str = "publicTrade.";
const BOOK: &str = "orderbook.";

/// Topic depth of one instrument: the largest accepted depth when the whole book is needed (liquidity), else the
/// smallest that covers `wanted`; the largest if none does.
pub fn book_depth(accepted: &[u32], wanted: usize, whole_book: bool) -> u32 {
    let wanted = u32::try_from(wanted).unwrap_or(u32::MAX);
    if whole_book {
        return accepted.iter().copied().max().unwrap_or(wanted);
    }
    accepted
        .iter()
        .copied()
        .filter(|&d| d >= wanted)
        .min()
        .or_else(|| accepted.iter().copied().max())
        .unwrap_or(wanted)
}

impl Adapter for Bybit {
    fn exchange(&self) -> &'static str {
        "BYBIT"
    }

    fn streams(&self) -> Streams {
        Streams::of(&[Stream::Trades, Stream::Books])
    }

    /// One connection per category.
    fn endpoint(&self, _: Stream, instrument: &Instrument) -> &'static str {
        match instrument.contract_type {
            ContractType::Inverse => "inverse",
            _ => "linear",
        }
    }

    /// Strictly consecutive `u`.
    fn integrity(&self, _: &Instrument) -> Box<dyn Integrity + Send> {
        Box::new(IncreasingSeq::consecutive())
    }

    fn connect(&self, c: &Connection) -> Result<Box<dyn Venue>, String> {
        if let Some(key) = c.options.keys().next() {
            return Err(format!("BYBIT: unknown option {key:?}"));
        }
        if let Some(m) = c.members.iter().find(|m| m.streams.has(Stream::Bbo)) {
            return Err(format!(
                "BYBIT: {} asks for bbo, which is not ingested from Bybit",
                m.symbol
            ));
        }
        let accepted = &c.book_facts.depths; // books.depths of the exchange file
        let mut depths = Vec::with_capacity(c.members.len());
        for m in &c.members {
            if m.streams.has(Stream::Books) && accepted.is_empty() {
                return Err(format!(
                    "BYBIT: {} wants a book but the exchange file has no books.depths",
                    m.symbol
                ));
            }
            let wanted = m.pipeline.orderbook.map_or(0, |(depth, _)| depth);
            depths.push(book_depth(accepted, wanted, m.pipeline.liquidity.is_some()));
        }
        Ok(Box::new(Session {
            natives: Natives::new(&c.members),
            depths,
            bids: Vec::with_capacity(1024),
            asks: Vec::with_capacity(1024),
            pending: Vec::new(),
            next_id: 1,
        }))
    }
}

/// A subscribe request waiting for its answer.
struct Pending {
    req_id: String,
    items: Vec<(InstrumentId, Stream)>,
}

pub struct Session {
    natives: Natives,
    /// Book topic depth per member, in member order.
    depths: Vec<u32>,
    bids: Vec<Level>,
    asks: Vec<Level>,
    pending: Vec<Pending>,
    next_id: u64,
}

impl Session {
    fn topic(&self, member: usize, stream: Stream) -> String {
        let native = &self.natives.members()[member].native;
        match stream {
            Stream::Trades => format!("{TRADES}{native}"),
            _ => format!("{BOOK}{}.{native}", self.depths[member]),
        }
    }

    fn request(&mut self, op: &str, items: &[(usize, Stream)], ctx: &mut dyn Ctx) {
        let args: Vec<String> = items.iter().map(|&(i, s)| self.topic(i, s)).collect();
        let req_id = format!("{}{}", &op[..1], self.next_id);
        self.next_id += 1;
        if op == "subscribe" {
            let items = items
                .iter()
                .map(|&(i, s)| (self.natives.members()[i].id, s))
                .collect();
            self.pending.push(Pending {
                req_id: req_id.clone(),
                items,
            });
        }
        ctx.send(serde_json::json!({"req_id": req_id, "op": op, "args": args}).to_string());
    }

    fn member_index(&self, id: InstrumentId) -> Option<usize> {
        self.natives.members().iter().position(|m| m.id == id)
    }

    fn answer(&mut self, f: &Frame<'_>, ctx: &mut dyn Ctx) {
        let ok = f.success == Some(true);
        let why = f
            .ret_msg
            .as_deref()
            .filter(|m| !m.is_empty())
            .unwrap_or("refused");
        match f.op {
            Some("ping" | "pong") => {} // not data, not a sign of a working feed either
            Some("subscribe") => {
                let Some(at) = self
                    .pending
                    .iter()
                    .position(|p| Some(p.req_id.as_str()) == f.req_id.as_deref())
                else {
                    return ctx.malformed("bybit: answer to a subscribe nobody asked for");
                };
                let pending = self.pending.swap_remove(at);
                if ok {
                    for (id, stream) in pending.items {
                        ctx.subscribed(id, stream);
                    }
                } else if pending.items.len() > 1 {
                    // one wrong symbol must not take the others down: ask again, one topic per request
                    log::warn!(
                        "bybit: request {} refused ({why}), asking one topic at a time",
                        pending.req_id
                    );
                    for (id, stream) in pending.items {
                        if let Some(i) = self.member_index(id) {
                            self.request("subscribe", &[(i, stream)], ctx);
                        }
                    }
                } else {
                    ctx.refused(pending.items.first().map(|&(id, _)| id), why);
                }
            }
            Some("unsubscribe") => {
                if !ok {
                    ctx.malformed(&format!("bybit: unsubscribe failed: {why}"));
                }
            }
            _ => ctx.malformed("bybit: answer to an unknown operation"),
        }
    }

    fn trades(&mut self, topic: &str, data: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let Some(id) = topic.strip_prefix(TRADES).and_then(|n| self.natives.id(n)) else {
            return ctx.malformed(&format!("bybit trade on unknown topic {topic}"));
        };
        let mut bad = None;
        let result = trades(data, |t| {
            let side = match t.side {
                "Buy" => Side::Buy,
                "Sell" => Side::Sell,
                other => {
                    bad = Some(format!("bybit trade side {other:?}"));
                    return;
                }
            };
            let (Ok(price), Ok(size)) = (Decimal::parse(t.price), Decimal::parse(t.size)) else {
                bad = Some("bybit trade: p or v is not a number".to_string());
                return;
            };
            ctx.trade(&TradeEvent {
                instrument: id,
                stamp: Stamp {
                    exchange: t.time.and_then(millis),
                    receipt,
                },
                price: price.to_f64(),
                size: size.to_f64(),
                side,
                trade_id: Some(t.id),
            });
        });
        if let Err(e) = result {
            ctx.malformed(&format!("bybit trades: {e}"));
        }
        if let Some(why) = bad {
            ctx.malformed(&why);
        }
    }

    fn book(&mut self, f: &Frame<'_>, topic: &str, data: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        self.bids.clear();
        self.asks.clear();
        let head = match book(data, &mut self.bids, &mut self.asks) {
            Ok(head) => head,
            Err(e) => return ctx.malformed(&format!("bybit book: {e}")),
        };
        let native = head.symbol.or_else(|| topic.rsplit('.').next());
        let Some(id) = native.and_then(|n| self.natives.id(n)) else {
            return ctx.malformed(&format!("bybit book on unknown topic {topic}"));
        };
        if head.bad {
            return ctx.unparsable(id);
        }
        let stamp = Stamp {
            exchange: f.ts.or(f.cts).and_then(millis),
            receipt,
        };
        let marks = Marks {
            seq: head.update_id,
            prev_seq: None,
            checksum: None,
        };
        // `u == 1`: the venue restarted its service and sent the whole book
        let snapshot = match f.kind {
            Some("snapshot") => true,
            Some("delta") => head.update_id == Some(1),
            _ => return ctx.malformed("bybit book without a type"),
        };
        if snapshot {
            ctx.snapshot(&BookSnapshot {
                instrument: id,
                stamp,
                bids: &self.bids,
                asks: &self.asks,
                marks,
            });
        } else {
            ctx.delta(&BookDelta {
                instrument: id,
                stamp,
                bids: &self.bids,
                asks: &self.asks,
                marks,
            });
        }
    }
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        self.pending.clear();
        self.next_id = 1;
        let items: Vec<(usize, Stream)> = (0..self.natives.members().len())
            .flat_map(|i| {
                let streams = self.natives.members()[i].streams;
                [Stream::Trades, Stream::Books]
                    .into_iter()
                    .filter(move |s| streams.has(*s))
                    .map(move |s| (i, s))
            })
            .collect();
        for chunk in items.chunks(CHUNK) {
            self.request("subscribe", chunk, ctx);
        }
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let frame: Frame<'_> = match serde_json::from_str(text) {
            Ok(frame) => frame,
            Err(e) => return ctx.malformed(&format!("bybit frame: {e}")),
        };
        match (frame.topic, frame.data) {
            (Some(topic), Some(data)) if topic.starts_with(TRADES) => {
                self.trades(topic, data.get(), receipt, ctx);
            }
            (Some(topic), Some(data)) if topic.starts_with(BOOK) => {
                self.book(&frame, topic, data.get(), receipt, ctx);
            }
            (Some(topic), _) => ctx.malformed(&format!("bybit: unexpected topic {topic}")),
            (None, _) if frame.op.is_some() => self.answer(&frame, ctx),
            _ => ctx.malformed("bybit: frame is neither a topic message nor an answer"),
        }
    }

    fn ping(&mut self, ctx: &mut dyn Ctx) {
        ctx.send(PING.to_string());
    }

    fn resubscribe(&mut self, instrument: InstrumentId, ctx: &mut dyn Ctx) {
        let Some(i) = self.member_index(instrument) else {
            return;
        };
        self.request("unsubscribe", &[(i, Stream::Books)], ctx);
        self.request("subscribe", &[(i, Stream::Books)], ctx);
    }

    fn closed(&mut self) {
        self.pending.clear();
    }
}

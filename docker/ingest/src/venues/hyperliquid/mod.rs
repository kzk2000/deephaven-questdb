//! Hyperliquid perpetuals, public WebSocket (`wss://api.hyperliquid.xyz/ws`): channels `trades`, `bbo` and
//! `l2Book`.
//!
//! **Sources.** <https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions>
//! (read 2026-12-19), the recording `fixtures/hyperliquid` of the same day (BTC, 180 s) and live probes of the same
//! day. What the documentation does NOT say, and where the facts come from, is marked.
//!
//! * Subscribe `{"method":"subscribe","subscription":{"type":"trades","coin":"BTC"}}` (also `bbo`, `l2Book`);
//!   `l2Book` takes optional `nSigFigs` and `mantissa` (docs). Answer: `{"channel":"subscriptionResponse","data":
//!   {"method":"subscribe","subscription":{..}}}`; for `l2Book` the answer echoes `"nSigFigs":null,"mantissa":null,
//!   "fast":false` (recording). The unsubscribe answer has `"method":"unsubscribe"`. Sizes are in base coin (the
//!   symbol rule says `unit: BASE`): `sz` of a trade is coins.
//! * **A subscribe answers with recent trades** (recording: the first `trades` frame, 30 trades, `time` 17 s before
//!   the subscribe): they are stored like any other, and not twice, because the row id is stable: `trade_id` is `tid`
//!   (the docs: "tid is 50-bit hash of (buyer_oid, seller_oid)"; they advise `(block_time, coin, tid)` for a globally
//!   unique id: no `tid` repeats within the 426 trades of the recording, and the Python rows stored the same
//!   `tid`s, see `tests/venue_hyperliquid.rs`). The writer's replay guard drops a trade whose id it knows. `hash` is
//!   the block's, shared by trades of one block: not an id.
//! * **Taker side.** The docs type `side` as a string without saying what `A` / `B` mean. From the recording: of 394
//!   trades with a quote just before them, every `B` but one traded at or above the best ask and every `A` but three
//!   at or below the best bid (the exceptions fall in the same millisecond as a quote change), and the Python rows
//!   stored for the same ids say `buy` for `B`. So `B` = the taker bought, `A` = the taker sold.
//! * `bbo`: `{"coin","time","bbo":[bid|null,ask|null]}` of `{px,sz,n}`, "only if the bbo changes on a block" (docs);
//!   about 4 per second per coin (recording). One side `null` gives no quote (only the book of a one-sided market).
//!   Whether it is conflated to 100 ms is the pipeline's job (`bbo.conflate_ms` of feeds.yaml), not the adapter's.
//! * `l2Book`: `{"coin","time","levels":[bids,asks]}`, **snapshots only**, "pushed on each block that is at least 0.5
//!   since last push" (docs), 20 levels per side; no sequence, no checksum (recording): `NoCheck`. A snapshot is not a
//!   sign of life for the transport, so every one is followed by `ctx.alive()`.
//! * **Which `nSigFigs` subscription does an `l2Book` message belong to?** The message does not say (docs and
//!   recording: no field echoes it), and the three messages of one push (same `time`) arrive in no fixed order (the
//!   recording has both orders). The rules, tested on the recording:
//!   1. only the price-aggregated books carry a `spread` field (22 of 22 aggregated, 0 of 12 raw books): without it
//!      the message is the raw book (`ctx.snapshot`);
//!   2. with it, the prices decide: an `nSigFigs = N` book has at most N significant digits in every price, so it
//!      is the smallest configured N that is at least the most digits of any price (`books.aggregated_sig_figs`
//!      of the exchange file, e.g. `[4, 3]`; 3 is tried before 4). A 4 book whose 40 prices all happen to be round
//!      to 3 digits would be taken for a 3: it can only lose a little depth beyond the raw book; a book that fits
//!      no configured N is counted as malformed and not used. A side without levels does not classify and is skipped.
//!      The classified book goes to `ctx.aggregated` (native sizes).
//! * **A liquidity row is computed when the raw book is applied**, from whatever aggregated books the pipeline holds
//!   then. The three books of a push arrive within about 0.3 ms of each other, the raw one first in all 12 pushes of
//!   the recording, so a row would use the aggregated books of the PREVIOUS push (about 18 s old) for everything
//!   beyond the raw book's 20 levels: measured against the stored rows (`tests/venue_hyperliquid.rs`,
//!   `dump_liquidity_for_the_stored_row_comparison`) 10 of 10 rows differed, with the raw book applied after the two
//!   aggregated ones only 2 of 10 (50 bp and 100 bp depth). So with liquidity configured the adapter **holds the raw
//!   snapshot until the aggregated books of the same `time` have arrived** (they may arrive before it, too), and
//!   releases it on the last of them (live run: up to 144 ms later than the raw book). A push whose aggregated books do
//!   not come is released by the first `tick` (about every second) at least `HOLD_NS` after its receipt, so a book
//!   is delayed by at most about `HOLD_NS` plus one tick period (up to about 1.2 s); `resubscribe` and `closed` drop a held book
//!   (the pipeline was reset). Without liquidity the raw book goes out at once.
//! * **Ping** `{"method":"ping"}` every `ping_interval_s`, answer `{"channel":"pong"}` (recording; docs are silent).
//!   A pong is not data and does not call `alive`. There is no heartbeat.
//! * **Errors** `{"channel":"error","data":"<text>"}` (probe): `Error parsing JSON into valid websocket request: ..`
//!   for a bad request, `Already subscribed: {..}` for a repeated one (counted as malformed: it is our own
//!   mistake, not a refusal). **An unknown coin or an `nSigFigs` the venue does not take is not answered at all: the
//!   server closes the connection** (probe 2026-12-19: `NOPECOIN` on trades, bbo and l2Book, and `nSigFigs` 7). So a
//!   mistyped ticker in feeds.yaml makes every connection that carries it reconnect in a loop with no message
//!   saying which symbol. Hence `nSigFigs` is checked (2..=5) before any connect, and the symbols are the
//!   operator's to get right (`ingest check-config --online` sees the close).
//! * No maintenance or reconnect notice is documented; none was seen.

mod wire;

use super::{Adapter, Connection, Ctx, Natives, Stream, Streams, Venue};
use crate::decimal::Decimal;
use crate::derive::liquidity::Pair;
use crate::events::{BookSnapshot, Level, Marks, QuoteEvent, Stamp, TradeEvent};
use crate::instrument::{Instrument, InstrumentId};
use crate::rows::{Nanos, Side};
use compact_str::format_compact;
use serde::Deserialize;
use serde::de::{Deserializer, SeqAccess, Visitor};
use std::borrow::Cow;
use std::collections::HashMap;
use std::fmt;
use wire::{Answer, BookHead, Envelope, RawBbo, RawTrade};

/// A held raw book is released at the first tick at least this long after its receipt (ticks come about every
/// second: the delay is at most this plus one tick), whether or not the aggregated books came.
const HOLD_NS: Nanos = 200_000_000;

pub struct Hyperliquid;

pub static HYPERLIQUID: Hyperliquid = Hyperliquid;

impl Adapter for Hyperliquid {
    fn exchange(&self) -> &'static str {
        "HYPERLIQUID"
    }

    fn streams(&self) -> Streams {
        Streams::of(&Stream::ALL)
    }

    fn endpoint(&self, _: Stream, _: &Instrument) -> &'static str {
        "public"
    }

    fn connect(&self, c: &Connection) -> Result<Box<dyn Venue>, String> {
        if let Some(key) = c.options.keys().next() {
            return Err(format!("HYPERLIQUID: unknown option {key:?}"));
        }
        // subscribed in the configured order, classified from the smallest up
        let mut sigs: Vec<u8> = Vec::new();
        for &n in &c.book_facts.aggregated_sig_figs {
            if !sigs.contains(&n) {
                sigs.push(n);
            }
        }
        // the server closes the connection on a value it does not take (probe: 7)
        if let Some(bad) = sigs.iter().find(|n| !(2..=5).contains(*n)) {
            return Err(format!(
                "HYPERLIQUID: books.aggregated_sig_figs {bad} is not accepted by l2Book (nSigFigs 2 to 5)"
            ));
        }
        let slots = c
            .members
            .iter()
            .filter(|m| m.streams.has(Stream::Books) && m.pipeline.liquidity.is_some())
            .filter(|_| !sigs.is_empty())
            .map(|m| (m.id, Slot::new(sigs.len())))
            .collect();
        Ok(Box::new(Session {
            slots,
            natives: Natives::new(&c.members),
            ascending: {
                let mut a = sigs.clone();
                a.sort_unstable();
                a
            },
            sigs,
            bids: Vec::with_capacity(32),
            asks: Vec::with_capacity(32),
            bid_pairs: Vec::with_capacity(32),
            ask_pairs: Vec::with_capacity(32),
        }))
    }
}

/// What one instrument with aggregated books keeps between frames.
struct Slot {
    /// `time` of the last aggregated book per configured figure (same order as `Session::sigs`).
    seen: Vec<Option<i64>>,
    /// A raw book waiting for the aggregated books of its push: `(time, receipt)`, levels in `bids` / `asks`.
    held: Option<(i64, Nanos)>,
    bids: Vec<Level>,
    asks: Vec<Level>,
}

impl Slot {
    fn new(figures: usize) -> Self {
        Self {
            seen: vec![None; figures],
            held: None,
            bids: Vec::with_capacity(32),
            asks: Vec::with_capacity(32),
        }
    }

    fn complete(&self, time: i64) -> bool {
        self.seen.iter().all(|t| *t == Some(time))
    }

    /// Hands the held book to the context.
    fn release(&mut self, id: InstrumentId, ctx: &mut dyn Ctx) {
        if let Some((time, receipt)) = self.held.take() {
            ctx.snapshot(&BookSnapshot {
                instrument: id,
                stamp: Stamp {
                    exchange: millis(time),
                    receipt,
                },
                bids: &self.bids,
                asks: &self.asks,
                marks: Marks::default(),
            });
        }
    }
}

struct Session {
    /// Instruments whose raw book waits for the aggregated ones.
    slots: HashMap<InstrumentId, Slot>,
    natives: Natives,
    /// `books.aggregated_sig_figs` as configured (the order they are subscribed in).
    sigs: Vec<u8>,
    ascending: Vec<u8>,
    // scratch, reused for every frame
    bids: Vec<Level>,
    asks: Vec<Level>,
    bid_pairs: Vec<Pair>,
    ask_pairs: Vec<Pair>,
}

fn subscribe(method: &str, kind: &str, coin: &str, sig_figs: Option<u8>) -> String {
    match sig_figs {
        None => {
            format!(r#"{{"method":"{method}","subscription":{{"type":"{kind}","coin":"{coin}"}}}}"#)
        }
        Some(n) => format!(
            r#"{{"method":"{method}","subscription":{{"type":"{kind}","coin":"{coin}","nSigFigs":{n}}}}}"#
        ),
    }
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        for m in self.natives.members() {
            if m.streams.has(Stream::Trades) {
                ctx.send(subscribe("subscribe", "trades", &m.native, None));
            }
            if m.streams.has(Stream::Bbo) {
                ctx.send(subscribe("subscribe", "bbo", &m.native, None));
            }
            if m.streams.has(Stream::Books) {
                ctx.send(subscribe("subscribe", "l2Book", &m.native, None));
                // the aggregated books only extend the liquidity reach: not without liquidity
                if m.pipeline.liquidity.is_some() {
                    for &n in &self.sigs {
                        ctx.send(subscribe("subscribe", "l2Book", &m.native, Some(n)));
                    }
                }
            }
        }
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let env: Envelope<'_> = match serde_json::from_str(text) {
            Ok(env) => env,
            Err(e) => {
                ctx.malformed(&format!("hyperliquid frame: {e}"));
                return;
            }
        };
        let data = env.data.map(|d| d.get());
        match (env.channel, data) {
            (Some("trades"), Some(d)) => self.trades(d, receipt, ctx),
            (Some("bbo"), Some(d)) => self.bbo(d, receipt, ctx),
            (Some("l2Book"), Some(d)) => self.book(d, receipt, ctx),
            (Some("subscriptionResponse"), Some(d)) => self.answer(d, ctx),
            (Some("pong"), _) => {}
            (Some("error"), d) => {
                let msg: Cow<'_, str> = d
                    .and_then(|d| serde_json::from_str(d).ok())
                    .unwrap_or(Cow::Borrowed("error"));
                if msg.starts_with("Already subscribed") {
                    ctx.malformed(&format!("hyperliquid: {msg}"));
                } else {
                    ctx.refused(None, &msg);
                }
            }
            (Some(other), _) => ctx.malformed(&format!("hyperliquid: unexpected channel {other}")),
            (None, _) => ctx.malformed("hyperliquid: frame without channel"),
        }
    }

    fn ping(&mut self, ctx: &mut dyn Ctx) {
        ctx.send(r#"{"method":"ping"}"#.to_string());
    }

    fn tick(&mut self, now: Nanos, ctx: &mut dyn Ctx) {
        for (&id, slot) in &mut self.slots {
            if slot
                .held
                .is_some_and(|(_, receipt)| now - receipt >= HOLD_NS)
            {
                slot.release(id, ctx);
            }
        }
    }

    fn closed(&mut self) {
        for slot in self.slots.values_mut() {
            slot.held = None;
            slot.seen.fill(None);
        }
    }

    /// The raw book only: a new snapshot is the next push. The aggregated books stay subscribed.
    fn resubscribe(&mut self, instrument: InstrumentId, ctx: &mut dyn Ctx) {
        if let Some(slot) = self.slots.get_mut(&instrument) {
            slot.held = None; // the pipeline was reset: a held book must not bring the old state back
        }
        let Some(m) = self.natives.of(instrument) else {
            return;
        };
        ctx.send(subscribe("unsubscribe", "l2Book", &m.native, None));
        ctx.send(subscribe("subscribe", "l2Book", &m.native, None));
    }
}

fn millis(time: i64) -> Option<Nanos> {
    time.checked_mul(1_000_000)
}

/// Most significant digits of a price (trailing zeros of the mantissa do not count).
fn significant_digits(price: Decimal) -> u8 {
    let mut m = price.mantissa().unsigned_abs();
    if m == 0 {
        return 0;
    }
    while m.is_multiple_of(10) {
        m /= 10;
    }
    let mut digits = 0;
    while m > 0 {
        m /= 10;
        digits += 1;
    }
    digits
}

/// Calls `ctx.trade` for every element of the `trades` array.
struct Trades<'s> {
    natives: &'s Natives,
    receipt: Nanos,
    ctx: &'s mut dyn Ctx,
}

impl<'de> Visitor<'de> for Trades<'_> {
    type Value = ();
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("an array of trades")
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        while let Some(t) = seq.next_element::<RawTrade<'de>>()? {
            let Some(id) = self.natives.id(t.coin) else {
                self.ctx
                    .malformed(&format!("hyperliquid trade for unknown coin {}", t.coin));
                continue;
            };
            let side = match t.side {
                "B" => Side::Buy,
                "A" => Side::Sell,
                other => {
                    self.ctx
                        .malformed(&format!("hyperliquid trade side {other:?}"));
                    continue;
                }
            };
            let (Ok(price), Ok(size), Some(exchange)) =
                (Decimal::parse(t.px), Decimal::parse(t.sz), millis(t.time))
            else {
                self.ctx
                    .malformed("hyperliquid trade: px, sz or time is not a number");
                continue;
            };
            let trade_id = format_compact!("{}", t.tid);
            self.ctx.trade(&TradeEvent {
                instrument: id,
                stamp: Stamp {
                    exchange: Some(exchange),
                    receipt: self.receipt,
                },
                price: price.to_f64(),
                size: size.to_f64(),
                side,
                trade_id: Some(trade_id.as_str()),
            });
        }
        Ok(())
    }
}

impl Session {
    fn trades(&mut self, data: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let mut de = serde_json::Deserializer::from_str(data);
        let visitor = Trades {
            natives: &self.natives,
            receipt,
            ctx: &mut *ctx,
        };
        // the visitor already reported the elements it could not use; `ctx` is borrowed by it
        if let Err(e) = (&mut de).deserialize_seq(visitor).and_then(|()| de.end()) {
            ctx.malformed(&format!("hyperliquid trades: {e}"));
        }
    }

    fn bbo(&mut self, data: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let b = match RawBbo::deserialize(&mut serde_json::Deserializer::from_str(data)) {
            Ok(b) => b,
            Err(e) => return ctx.malformed(&format!("hyperliquid bbo: {e}")),
        };
        let Some(id) = self.natives.id(b.coin) else {
            return ctx.malformed(&format!("hyperliquid bbo for unknown coin {}", b.coin));
        };
        let [Some(bid), Some(ask)] = &b.bbo else {
            return; // one side empty: nothing to quote
        };
        let (Ok(bp), Ok(bs), Ok(ap), Ok(asz)) = (
            Decimal::parse(bid.px),
            Decimal::parse(bid.sz),
            Decimal::parse(ask.px),
            Decimal::parse(ask.sz),
        ) else {
            return ctx.malformed("hyperliquid bbo: px or sz is not a number");
        };
        ctx.quote(&QuoteEvent {
            instrument: id,
            stamp: Stamp {
                exchange: millis(b.time),
                receipt,
            },
            bid: bp.to_f64(),
            bid_size: bs.to_f64(),
            ask: ap.to_f64(),
            ask_size: asz.to_f64(),
        });
    }

    fn book(&mut self, data: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        self.bids.clear();
        self.asks.clear();
        let head = match wire::book(data, &mut self.bids, &mut self.asks) {
            Ok(head) => head,
            Err(e) => return ctx.malformed(&format!("hyperliquid book: {e}")),
        };
        let BookHead {
            coin,
            time,
            has_spread,
            bad,
        } = head;
        let Some(id) = coin.and_then(|c| self.natives.id(c)) else {
            return ctx.malformed("hyperliquid book for an unknown coin");
        };
        if bad {
            return ctx.unparsable(id);
        }
        if has_spread {
            self.aggregated(id, time, receipt, ctx);
        } else if let (Some(slot), Some(time)) = (self.slots.get_mut(&id), time) {
            // an earlier held book of this instrument goes out first
            slot.release(id, ctx);
            std::mem::swap(&mut slot.bids, &mut self.bids);
            std::mem::swap(&mut slot.asks, &mut self.asks);
            slot.held = Some((time, receipt));
            if slot.complete(time) {
                slot.release(id, ctx);
            }
        } else {
            ctx.snapshot(&BookSnapshot {
                instrument: id,
                stamp: Stamp {
                    exchange: time.and_then(millis),
                    receipt,
                },
                bids: &self.bids,
                asks: &self.asks,
                marks: Marks::default(),
            });
        }
        // snapshots only: without this a pair without trades looks silent to the watchdog
        ctx.alive();
    }

    /// A price-aggregated book: find its `nSigFigs` from the prices (see the module docs).
    fn aggregated(
        &mut self,
        id: InstrumentId,
        time: Option<i64>,
        receipt: Nanos,
        ctx: &mut dyn Ctx,
    ) {
        let digits = self
            .bids
            .iter()
            .chain(&self.asks)
            .map(|l| significant_digits(l.price))
            .max();
        let Some(digits) = digits else {
            return; // empty: nothing to classify
        };
        if self.bids.is_empty() || self.asks.is_empty() {
            return;
        }
        let Some(&sig) = self.ascending.iter().find(|&&n| digits <= n) else {
            return ctx.malformed(&format!(
                "hyperliquid aggregated book with {digits} significant digits fits none of {:?}",
                self.ascending
            ));
        };
        let pairs = |from: &[Level], to: &mut Vec<Pair>| {
            to.clear();
            to.extend(from.iter().map(|l| (l.price.to_f64(), l.size.to_f64())));
        };
        pairs(&self.bids, &mut self.bid_pairs);
        pairs(&self.asks, &mut self.ask_pairs);
        ctx.aggregated(id, sig, &self.bid_pairs, &self.ask_pairs, receipt);
        if let (Some(slot), Some(time), Some(i)) = (
            self.slots.get_mut(&id),
            time,
            self.sigs.iter().position(|&n| n == sig),
        ) {
            slot.seen[i] = Some(time);
            if slot.held.is_some_and(|(t, _)| t == time) && slot.complete(time) {
                slot.release(id, ctx);
            }
        }
    }

    fn answer(&mut self, data: &str, ctx: &mut dyn Ctx) {
        let a = match Answer::deserialize(&mut serde_json::Deserializer::from_str(data)) {
            Ok(a) => a,
            Err(e) => return ctx.malformed(&format!("hyperliquid answer: {e}")),
        };
        if a.method != Some("subscribe") {
            return; // unsubscribe
        }
        let Some(s) = a.subscription else {
            return ctx.malformed("hyperliquid answer without subscription");
        };
        let Some(id) = s.coin.and_then(|c| self.natives.id(c)) else {
            return ctx.malformed("hyperliquid answer for an unknown coin");
        };
        match (s.kind, s.n_sig_figs) {
            (Some("trades"), _) => ctx.subscribed(id, Stream::Trades),
            (Some("bbo"), _) => ctx.subscribed(id, Stream::Bbo),
            (Some("l2Book"), None) => ctx.subscribed(id, Stream::Books),
            (Some("l2Book"), Some(_)) => {} // an aggregated book: no stream of its own
            _ => ctx.malformed("hyperliquid answer of an unknown subscription type"),
        }
    }
}

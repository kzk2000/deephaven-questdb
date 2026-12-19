//! Binance USD-M futures, public combined streams (`wss://fstream.binance.com/{market,public}/stream`):
//! `<symbol>@aggTrade` and the partial book `<symbol>@depth<N>@100ms`. WebSocket only (REST is blocked from this host).
//!
//! **Sources.** The official documentation (<https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams>)
//! could NOT be fetched on 2026-12-19 (the fetch tool was denied by the permission system, and the site is a script
//! app that returns only a landing page). Everything below is from the recording of the same day
//! (`fixtures/binance`, 180 s, BTCUSDT), from the facts the exchange file already cites with that link, and from the
//! live stored rows; each statement says which. Treat it as unverified against the official text.
//!
//! * **Two routes** (exchange file, the recording README, live check of the coordinator, 2026-12-19): `aggTrade` is
//!   served by `/market/stream`, the depth streams by `/public/stream`. The wrong route ACCEPTS the subscription
//!   (`{"result":null,"id":1}`) and then stays silent, with no error. So an acknowledgement proves nothing: the adapter
//!   reports `subscribed` for it and the transport shows "subscribed, no data yet" until the first event.
//!   [`Adapter::endpoint`] sends trades to `market` and books to `public`.
//! * **Subscribe** `{"method":"SUBSCRIBE","params":["btcusdt@aggTrade",..],"id":n}`, answer `{"result":null,"id":n}`
//!   (recording). The answer names no stream, so the adapter remembers which streams each request id carried.
//!   A refusal is `{"error":{"code":..,"msg":".."},"id":n}`: that shape is NOT in the recording, it is assumed (tests
//!   use it). A refused request that carried several streams is sent again one stream per request, so only the
//!   symbol that is wrong is refused. Streams per request ([`CHUNK`]) is our choice, not a documented limit.
//! * **`aggTrade`**: `{"stream":"btcusdt@aggTrade","data":{"e":"aggTrade","E":..,"a":3640054190,"s":"BTCUSDT",
//!   "p":"47057.00","q":"0.004","nq":"0.004","f":..,"l":..,"T":1797709181936,"m":true,"st":1}}`. `a` is the
//!   aggregate trade id and is what the live service stores as `trade_id` (checked against 2,933 stored rows,
//!   see the live comparison); `T` is the trade time and is stored as `exchange_timestamp`. `q` is in base coin
//!   (linear USDT contracts). `nq` equalled `q` in all 2,933 recorded trades; it is not used. `st` is not used.
//! * **Taker side.** `m` = "the buyer is the maker" (as the task states and the recording agrees with the stored
//!   rows): then the taker is the SELLER. `m == true` is a `sell`, `m == false` a `buy`. Checked on the recording
//!   against the stored rows of the same ids (1,655 `m:true`, all stored as `sell`).
//! * **`depth20@100ms`** (recording): `{"e":"depthUpdate","E":..,"T":..,"s":"BTCUSDT","U":..,"u":..,"pu":..,
//!   "b":[["47057.00","1.328"],..],"a":[..]}`. Every message is a **full snapshot** of the top 20 levels per side
//!   (20 and 20 in all 1,732 recorded frames, best first, no zero sizes, never crossed), about 10 a second. So there are
//!   no deltas and no integrity rule: [`NoCheck`](crate::book::rules::NoCheck). `U`, `u` and `pu` are present in all
//!   of them. They are the position of the message in the venue's diff stream: `pu` equalled the `u` of the previous
//!   message in 1,731 of 1,731 cases (also across the unsubscribe and subscribe at 90 s) and `U <= previous u + 1`.
//!   They can not rebuild or check a book (each message already is the whole book). The adapter uses them for two
//!   things: a message whose `u` is not above the last one is stale and ignored (the book never goes back in
//!   time), counted as malformed so it is visible; a `pu` that differs from the last `u` means messages were
//!   skipped by the venue or lost, which costs nothing (the next snapshot is complete) and is only counted
//!   ([`Session::gaps`], logged at debug level). The ids also go into [`Marks`] (`seq` = `u`, `prev_seq` = `pu`).
//! * **A snapshot is not a sign of life** for the transport, so `ctx.alive()` follows every book snapshot: a pair
//!   without trades would otherwise reconnect at every silence timeout.
//! * **Book depth.** 20 levels is what the venue publishes; the stream depth is the smallest depth in
//!   `books.depths` of the exchange file that covers the configured depth. Update speed 100 ms is part of the
//!   stream name ([`SPEED`]).
//! * **bbo.** The exchange file lists no `bbo` channel (`bookTicker` is in the recording but is not ingested):
//!   a member asking for it is an error.
//! * **Keepalive / lifetime** (task statement and exchange file): the server sends WebSocket ping frames (every 3
//!   minutes) and expects pongs, which the transport's socket layer answers; no application ping. A connection ends
//!   after 24 hours: the socket closes, and the transport reconnects and calls `opened` again (state is reset there).

mod wire;

use super::{Adapter, Connection, Ctx, Natives, Stream, Streams, Venue};
use crate::config::BookFacts;
use crate::decimal::Decimal;
use crate::derive::pipeline::PipelineConfig;
use crate::events::{BookSnapshot, Level, Marks, Stamp, TradeEvent};
use crate::instrument::{Instrument, InstrumentId};
use crate::rows::{Nanos, Side};
use compact_str::format_compact;
use serde::Deserialize;
use wire::{AggTrade, Frame, depth, millis};

pub struct BinanceFutures;

pub static BINANCE_FUTURES: BinanceFutures = BinanceFutures;

/// Streams in one SUBSCRIBE request (our choice).
pub const CHUNK: usize = 100;
/// The partial book update speed in the stream name.
pub const SPEED: &str = "100ms";

/// Smallest accepted depth that covers `wanted`; the largest if none does.
pub fn subscribed_depth(accepted: &[u32], wanted: usize) -> u32 {
    let wanted = u32::try_from(wanted).unwrap_or(u32::MAX);
    accepted
        .iter()
        .copied()
        .filter(|&d| d >= wanted)
        .min()
        .or_else(|| accepted.iter().copied().max())
        .unwrap_or(wanted)
}

impl Adapter for BinanceFutures {
    fn exchange(&self) -> &'static str {
        "BINANCE_FUTURES"
    }

    fn streams(&self) -> Streams {
        Streams::of(&[Stream::Trades, Stream::Books])
    }

    /// `aggTrade` only on the market route, the depth streams only on the public route: the wrong one is silent.
    fn endpoint(&self, stream: Stream, _: &Instrument) -> &'static str {
        match stream {
            Stream::Trades => "market",
            _ => "public",
        }
    }

    /// The book keeps what the stream publishes.
    fn tune(&self, mut config: PipelineConfig, facts: &BookFacts) -> PipelineConfig {
        let wanted = config.orderbook.map_or(0, |(depth, _)| depth);
        config.book.max_depth = Some(subscribed_depth(&facts.depths, wanted) as usize);
        config
    }

    fn connect(&self, c: &Connection) -> Result<Box<dyn Venue>, String> {
        if let Some(key) = c.options.keys().next() {
            return Err(format!("BINANCE_FUTURES: unknown option {key:?}"));
        }
        if let Some(m) = c.members.iter().find(|m| m.streams.has(Stream::Bbo)) {
            return Err(format!(
                "BINANCE_FUTURES: {} asks for bbo, which is not ingested from Binance",
                m.symbol
            ));
        }
        let accepted = &c.book_facts.depths; // books.depths of the exchange file
        let mut depths = Vec::new();
        for m in &c.members {
            let depth = m.pipeline.book.max_depth.unwrap_or(0) as u32;
            if m.streams.has(Stream::Books) && !accepted.contains(&depth) {
                return Err(format!(
                    "BINANCE_FUTURES: {} has book depth {depth}, accepted depths are {accepted:?}",
                    m.symbol
                ));
            }
            depths.push(depth);
        }
        let slots = c
            .members
            .iter()
            .map(|m| m.id.index() + 1)
            .max()
            .unwrap_or(0);
        Ok(Box::new(Session {
            natives: Natives::new(&c.members),
            depths,
            bids: Vec::with_capacity(32),
            asks: Vec::with_capacity(32),
            last_u: vec![None; slots],
            pending: Vec::new(),
            next_id: 1,
            gaps: 0,
        }))
    }
}

/// A request waiting for its answer.
struct Pending {
    id: u64,
    items: Vec<(InstrumentId, Stream)>,
}

pub struct Session {
    natives: Natives,
    /// Subscribed depth per member, in member order.
    depths: Vec<u32>,
    bids: Vec<Level>,
    asks: Vec<Level>,
    /// `u` of the last depth message per instrument.
    last_u: Vec<Option<u64>>,
    pending: Vec<Pending>,
    next_id: u64,
    /// Depth messages whose `pu` did not follow the last `u` since the socket opened.
    pub gaps: u64,
}

impl Session {
    fn stream_name(&self, member: usize, stream: Stream) -> String {
        let m = &self.natives.members()[member];
        let symbol = m.native.to_ascii_lowercase();
        match stream {
            Stream::Trades => format!("{symbol}@aggTrade"),
            _ => format!("{symbol}@depth{}@{SPEED}", self.depths[member]),
        }
    }

    /// Sends one request (`SUBSCRIBE` / `UNSUBSCRIBE`) for these (member index, stream) pairs.
    fn request(&mut self, method: &str, items: &[(usize, Stream)], ctx: &mut dyn Ctx) {
        let params: Vec<String> = items.iter().map(|&(i, s)| self.stream_name(i, s)).collect();
        let id = self.next_id;
        self.next_id += 1;
        if method == "SUBSCRIBE" {
            let items = items
                .iter()
                .map(|&(i, s)| (self.natives.members()[i].id, s))
                .collect();
            self.pending.push(Pending { id, items });
        }
        ctx.send(serde_json::json!({"method": method, "params": params, "id": id}).to_string());
    }

    fn answer(&mut self, id: u64, error: Option<String>, ctx: &mut dyn Ctx) {
        let Some(at) = self.pending.iter().position(|p| p.id == id) else {
            return; // the answer to an unsubscribe
        };
        let pending = self.pending.swap_remove(at);
        match error {
            None => {
                for (instrument, stream) in pending.items {
                    ctx.subscribed(instrument, stream);
                }
            }
            Some(why) if pending.items.len() > 1 => {
                // one wrong symbol must not take the others down: ask again, one stream per request
                log::warn!("binance: request {id} refused ({why}), asking one stream at a time");
                let singles: Vec<(usize, Stream)> = pending
                    .items
                    .iter()
                    .filter_map(|&(instrument, stream)| {
                        let i = self
                            .natives
                            .members()
                            .iter()
                            .position(|m| m.id == instrument)?;
                        Some((i, stream))
                    })
                    .collect();
                for one in singles {
                    self.request("SUBSCRIBE", &[one], ctx);
                }
            }
            Some(why) => {
                let instrument = pending.items.first().map(|&(i, _)| i);
                ctx.refused(instrument, &why);
            }
        }
    }

    fn trade(&mut self, data: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let t = match AggTrade::deserialize(&mut serde_json::Deserializer::from_str(data)) {
            Ok(t) => t,
            Err(e) => return ctx.malformed(&format!("binance aggTrade: {e}")),
        };
        let Some(id) = self.natives.id(t.s) else {
            return ctx.malformed(&format!("binance aggTrade for unknown symbol {}", t.s));
        };
        let (Ok(price), Ok(size)) = (Decimal::parse(t.p), Decimal::parse(t.q)) else {
            return ctx.malformed("binance aggTrade: p or q is not a number");
        };
        let trade_id = format_compact!("{}", t.a);
        ctx.trade(&TradeEvent {
            instrument: id,
            stamp: Stamp {
                exchange: t.time.and_then(millis),
                receipt,
            },
            price: price.to_f64(),
            size: size.to_f64(),
            // `m`: the buyer is the maker, so the taker sold
            side: if t.m { Side::Sell } else { Side::Buy },
            trade_id: Some(trade_id.as_str()),
        });
    }

    fn book(&mut self, data: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        self.bids.clear();
        self.asks.clear();
        let head = match depth(data, &mut self.bids, &mut self.asks) {
            Ok(head) => head,
            Err(e) => return ctx.malformed(&format!("binance depth: {e}")),
        };
        let Some(id) = head.symbol.and_then(|s| self.natives.id(s)) else {
            return ctx.malformed("binance depth for an unknown or missing symbol");
        };
        if head.bad {
            return ctx.unparsable(id);
        }
        if let (Some(u), Some(slot)) = (head.last_id, self.last_u.get_mut(id.index())) {
            match *slot {
                Some(last) if u <= last => {
                    return ctx.malformed("binance depth update not newer than the last one");
                }
                Some(last) if head.prev_id != Some(last) => {
                    self.gaps += 1;
                    log::debug!(
                        "binance: depth pu {:?} after u {last} ({} so far)",
                        head.prev_id,
                        self.gaps
                    );
                }
                _ => {}
            }
            *slot = Some(u);
        }
        ctx.snapshot(&BookSnapshot {
            instrument: id,
            stamp: Stamp {
                exchange: head.transaction_time.or(head.event_time).and_then(millis),
                receipt,
            },
            bids: &self.bids,
            asks: &self.asks,
            marks: Marks {
                seq: head.last_id,
                prev_seq: head.prev_id,
                checksum: None,
            },
        });
        // snapshots only: without this a pair without trades looks silent
        ctx.alive();
    }
}

impl Venue for Session {
    fn opened(&mut self, ctx: &mut dyn Ctx) {
        self.pending.clear();
        self.next_id = 1;
        self.gaps = 0;
        self.last_u.iter_mut().for_each(|u| *u = None);
        for stream in [Stream::Trades, Stream::Books] {
            let items: Vec<(usize, Stream)> = self
                .natives
                .members()
                .iter()
                .enumerate()
                .filter(|(_, m)| m.streams.has(stream))
                .map(|(i, _)| (i, stream))
                .collect();
            for chunk in items.chunks(CHUNK) {
                self.request("SUBSCRIBE", chunk, ctx);
            }
        }
    }

    fn text(&mut self, text: &str, receipt: Nanos, ctx: &mut dyn Ctx) {
        let frame: Frame<'_> = match serde_json::from_str(text) {
            Ok(frame) => frame,
            Err(e) => return ctx.malformed(&format!("binance frame: {e}")),
        };
        match (frame.stream, frame.data, frame.id) {
            (Some(stream), Some(data), _) => {
                if stream.ends_with("@aggTrade") {
                    self.trade(data.get(), receipt, ctx);
                } else if stream.contains("@depth") {
                    self.book(data.get(), receipt, ctx);
                } else {
                    ctx.malformed(&format!("binance: unexpected stream {stream}"));
                }
            }
            (_, _, Some(id)) => {
                let error = frame.error.map(|e| {
                    let msg = e.msg.as_deref().unwrap_or("error");
                    match e.code {
                        Some(code) => format!("{msg} (code {code})"),
                        None => msg.to_string(),
                    }
                });
                self.answer(id, error, ctx);
            }
            _ => ctx.malformed("binance: frame is neither a stream message nor an answer"),
        }
    }

    fn resubscribe(&mut self, instrument: InstrumentId, ctx: &mut dyn Ctx) {
        let Some(i) = self
            .natives
            .members()
            .iter()
            .position(|m| m.id == instrument)
        else {
            return;
        };
        if let Some(slot) = self.last_u.get_mut(instrument.index()) {
            *slot = None;
        }
        self.request("UNSUBSCRIBE", &[(i, Stream::Books)], ctx);
        self.request("SUBSCRIBE", &[(i, Stream::Books)], ctx);
    }

    fn closed(&mut self) {
        self.pending.clear();
        self.last_u.iter_mut().for_each(|u| *u = None);
    }
}

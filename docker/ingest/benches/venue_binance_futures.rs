//! ns per frame of the Binance USD-M adapter: parse a recorded frame into events (the context does nothing).
//! The depth frame is parsed after `closed()` (which forgets the last update id, so the frame is not "stale" in
//! the second iteration; that call costs a few ns and is included).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use criterion::{Criterion, criterion_group, criterion_main};
use ingest::config::BookFacts;
use ingest::derive::liquidity::Pair;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, QuoteEvent, Stamp, TradeEvent};
use ingest::instrument::InstrumentId;
use ingest::venues::binance_futures::BINANCE_FUTURES;
use ingest::venues::testkit::spot_connection;
use ingest::venues::{Adapter, Ctx, Stream, Streams};
use std::hint::black_box;

#[derive(Default)]
struct Null(u64);

impl Ctx for Null {
    fn send(&mut self, _: String) {}
    fn trade(&mut self, e: &TradeEvent<'_>) {
        self.0 += e.size as u64;
    }
    fn quote(&mut self, e: &QuoteEvent) {
        self.0 += e.bid as u64;
    }
    fn snapshot(&mut self, e: &BookSnapshot<'_>) {
        self.0 += e.bids.len() as u64;
    }
    fn delta(&mut self, e: &BookDelta<'_>) {
        self.0 += e.bids.len() as u64;
    }
    fn aggregated(&mut self, _: InstrumentId, _: u8, _: &[Pair], _: &[Pair], _: Stamp) {}
    fn unparsable(&mut self, _: InstrumentId) {}
    fn malformed(&mut self, _: &str) {}
    fn subscribed(&mut self, _: InstrumentId, _: Stream) {}
    fn refused(&mut self, _: Option<InstrumentId>, _: &str) {}
    fn alive(&mut self) {}
    fn resubscribe(&mut self, _: InstrumentId) {}
    fn reconnect(&mut self, _: &str) {}
}

fn first(event: &str) -> String {
    let text = include_str!("../tests/fixtures/binance_futures/venue.jsonl");
    for line in text.lines() {
        let v: serde_json::Value = serde_json::from_str(line).unwrap_or_default();
        let Some(t) = v.get("text").and_then(|t| t.as_str()) else {
            continue;
        };
        let frame: serde_json::Value = serde_json::from_str(t).unwrap_or_default();
        if frame["data"]["e"] == event {
            return t.to_string();
        }
    }
    panic!("no {event} frame in the excerpt");
}

fn bench(c: &mut Criterion) {
    let mut conn = spot_connection(
        "BINANCE_FUTURES",
        &[("BTC-USDT-PERP", "BTCUSDT"), ("ETH-USDT-PERP", "ETHUSDT")],
        Streams::of(&[Stream::Trades, Stream::Books]),
    );
    conn.book_facts = BookFacts {
        depths: vec![5, 10, 20],
        ..BookFacts::default()
    };
    for m in &mut conn.members {
        let cfg = PipelineConfig {
            orderbook: Some((20, 0)),
            ..PipelineConfig::default()
        };
        m.pipeline = BINANCE_FUTURES.tune(cfg, &conn.book_facts);
    }
    let mut venue = BINANCE_FUTURES.connect(&conn).unwrap();
    let mut ctx = Null::default();
    for (name, kind) in [("trade", "aggTrade"), ("book_snapshot", "depthUpdate")] {
        let frame = first(kind);
        c.bench_function(&format!("binance_futures_{name}"), |b| {
            b.iter(|| {
                venue.closed();
                venue.text(black_box(&frame), 1, &mut ctx)
            })
        });
    }
    black_box(ctx.0);
}

criterion_group!(benches, bench);
criterion_main!(benches);

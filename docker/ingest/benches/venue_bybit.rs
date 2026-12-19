//! ns per frame of the Bybit adapter: a trade frame (one trade), an orderbook delta, and an orderbook snapshot of 1,000
//! levels per side, parsed from recorded frames into events (the context does nothing).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use criterion::{Criterion, criterion_group, criterion_main};
use ingest::config::BookFacts;
use ingest::derive::liquidity::Pair;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, QuoteEvent, Stamp, TradeEvent};
use ingest::instrument::InstrumentId;
use ingest::venues::bybit::BYBIT;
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

/// The first frame of the excerpt on connection 1 with this topic prefix and type, with at most `levels` levels
/// on both sides together (0 = any).
fn first(prefix: &str, kind: &str, max_len: usize) -> String {
    let text = include_str!("../tests/fixtures/bybit/venue.jsonl");
    for line in text.lines() {
        let v: serde_json::Value = serde_json::from_str(line).unwrap_or_default();
        let Some(t) = v.get("text").and_then(|t| t.as_str()) else {
            continue;
        };
        let frame: serde_json::Value = serde_json::from_str(t).unwrap_or_default();
        let topic = frame["topic"].as_str().unwrap_or("");
        if v["conn"] == 1
            && topic.starts_with(prefix)
            && frame["type"] == kind
            && t.len() <= max_len
        {
            return t.to_string();
        }
    }
    panic!("no {prefix} {kind} frame in the excerpt");
}

fn bench(c: &mut Criterion) {
    let mut conn = spot_connection(
        "BYBIT",
        &[("BTC-USDT-PERP", "BTCUSDT"), ("ETH-USDT-PERP", "ETHUSDT")],
        Streams::of(&[Stream::Trades, Stream::Books]),
    );
    conn.book_facts = BookFacts {
        depths: vec![1, 50, 200, 1000],
        ..BookFacts::default()
    };
    for m in &mut conn.members {
        m.pipeline = PipelineConfig {
            orderbook: Some((20, 0)),
            liquidity: Some(1_000_000_000),
            ..PipelineConfig::default()
        };
    }
    let mut venue = BYBIT.connect(&conn).unwrap();
    let mut ctx = Null::default();
    for (name, prefix, kind, max_len) in [
        ("trade", "publicTrade.", "snapshot", usize::MAX),
        ("book_delta", "orderbook.", "delta", 2_000),
        ("book_snapshot", "orderbook.", "snapshot", usize::MAX),
    ] {
        let frame = first(prefix, kind, max_len);
        c.bench_function(&format!("bybit_{name}"), |b| {
            b.iter(|| venue.text(black_box(&frame), 1, &mut ctx))
        });
    }
    black_box(ctx.0);
}

criterion_group!(benches, bench);
criterion_main!(benches);

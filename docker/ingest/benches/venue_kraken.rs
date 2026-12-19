//! ns per frame of the Kraken adapter: parse a recorded frame into events (the context does nothing).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use criterion::{Criterion, criterion_group, criterion_main};
use ingest::config::BookFacts;
use ingest::derive::liquidity::Pair;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, QuoteEvent, Stamp, TradeEvent};
use ingest::instrument::InstrumentId;
use ingest::venues::kraken::KRAKEN;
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

fn first(kind: &str) -> String {
    let text = include_str!("../tests/fixtures/kraken/venue.jsonl");
    for line in text.lines() {
        let v: serde_json::Value = serde_json::from_str(line).unwrap_or_default();
        let Some(t) = v.get("text").and_then(|t| t.as_str()) else {
            continue;
        };
        let frame: serde_json::Value = serde_json::from_str(t).unwrap_or_default();
        let key = format!(
            "{}/{}",
            frame["channel"].as_str().unwrap_or(""),
            frame["type"].as_str().unwrap_or("")
        );
        let levels = frame["data"][0]["bids"].as_array().map_or(0, Vec::len)
            + frame["data"][0]["asks"].as_array().map_or(0, Vec::len);
        if key == kind && (kind != "book/update" || (2..=4).contains(&levels)) {
            return t.to_string();
        }
    }
    panic!("no {kind} frame in the excerpt");
}

fn bench(c: &mut Criterion) {
    let mut conn = spot_connection(
        "KRAKEN",
        &[("BTC-USD", "BTC/USD"), ("ETH-USD", "ETH/USD")],
        Streams::of(&Stream::ALL),
    );
    conn.book_facts = BookFacts {
        depths: vec![10, 25, 100, 500, 1000],
        ..BookFacts::default()
    };
    for m in &mut conn.members {
        let cfg = PipelineConfig {
            orderbook: Some((10, 0)),
            ..PipelineConfig::default()
        };
        m.pipeline = KRAKEN.tune(cfg, &conn.book_facts);
    }
    let mut venue = KRAKEN.connect(&conn).unwrap();
    let mut ctx = Null::default();
    for (name, kind) in [
        ("trade", "trade/update"),
        ("quote", "ticker/update"),
        ("book_delta", "book/update"),
        ("book_snapshot", "book/snapshot"),
    ] {
        let frame = first(kind);
        c.bench_function(&format!("kraken_{name}"), |b| {
            b.iter(|| venue.text(black_box(&frame), 1, &mut ctx))
        });
    }
    black_box(ctx.0);
}

criterion_group!(benches, bench);
criterion_main!(benches);

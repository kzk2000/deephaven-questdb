//! ns per frame of the Bitstamp adapter (a trade, and an order_book snapshot of 100 levels per side): parse a recorded frame into events (the context does nothing).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use criterion::{Criterion, criterion_group, criterion_main};
use ingest::config::BookFacts;
use ingest::derive::liquidity::Pair;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, QuoteEvent, Stamp, TradeEvent};
use ingest::instrument::InstrumentId;
use ingest::venues::bitstamp::BITSTAMP;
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
    let text = include_str!("../tests/fixtures/bitstamp/venue.jsonl");
    for line in text.lines() {
        let v: serde_json::Value = serde_json::from_str(line).unwrap_or_default();
        let Some(t) = v.get("text").and_then(|t| t.as_str()) else {
            continue;
        };
        let frame: serde_json::Value = serde_json::from_str(t).unwrap_or_default();
        if frame["event"] == event {
            return t.to_string();
        }
    }
    panic!("no {event} frame in the excerpt");
}

fn bench(c: &mut Criterion) {
    let mut conn = spot_connection(
        "BITSTAMP",
        &[("BTC-USD", "btcusd"), ("ETH-USD", "ethusd")],
        Streams::of(&[Stream::Trades, Stream::Books]),
    );
    for m in &mut conn.members {
        let cfg = PipelineConfig {
            orderbook: Some((10, 0)),
            ..PipelineConfig::default()
        };
        m.pipeline = BITSTAMP.tune(cfg, &BookFacts::default());
    }
    let mut venue = BITSTAMP.connect(&conn).unwrap();
    let mut ctx = Null::default();
    for (name, kind) in [("trade", "trade"), ("book_snapshot", "data")] {
        let frame = first(kind);
        c.bench_function(&format!("bitstamp_{name}"), |b| {
            b.iter(|| venue.text(black_box(&frame), 1, &mut ctx))
        });
    }
    black_box(ctx.0);
}

criterion_group!(benches, bench);
criterion_main!(benches);

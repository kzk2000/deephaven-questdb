//! ns per frame of the Hyperliquid adapter (a trades frame, a quote, a raw l2Book and an aggregated one of 20 levels per side): parse a recorded frame into events (the context does nothing).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use criterion::{Criterion, criterion_group, criterion_main};
use ingest::config::BookFacts;
use ingest::derive::liquidity::Pair;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, QuoteEvent, Stamp, TradeEvent};
use ingest::instrument::InstrumentId;
use ingest::venues::hyperliquid::HYPERLIQUID;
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

/// The first frame of this channel in the excerpt; `spread` picks an aggregated book.
fn first(channel: &str, aggregated: bool) -> String {
    let text = include_str!("../tests/fixtures/hyperliquid/venue.jsonl");
    for line in text.lines() {
        let v: serde_json::Value = serde_json::from_str(line).unwrap_or_default();
        let Some(t) = v.get("text").and_then(|t| t.as_str()) else {
            continue;
        };
        let frame: serde_json::Value = serde_json::from_str(t).unwrap_or_default();
        if frame["channel"] == channel && frame["data"].get("spread").is_some() == aggregated {
            return t.to_string();
        }
    }
    panic!("no {channel} frame in the excerpt");
}

fn bench(c: &mut Criterion) {
    let mut conn = spot_connection(
        "HYPERLIQUID",
        &[("BTC-USDC-PERP", "BTC"), ("ETH-USDC-PERP", "ETH")],
        Streams::of(&Stream::ALL),
    );
    conn.book_facts = BookFacts {
        aggregated_sig_figs: vec![4, 3],
        ..BookFacts::default()
    };
    for m in &mut conn.members {
        let cfg = PipelineConfig {
            orderbook: Some((20, 0)),
            liquidity: Some(1_000_000_000),
            ..PipelineConfig::default()
        };
        m.pipeline = HYPERLIQUID.tune(cfg, &conn.book_facts);
    }
    let mut venue = HYPERLIQUID.connect(&conn).unwrap();
    let mut ctx = Null::default();
    for (name, channel, aggregated) in [
        ("trades_frame", "trades", false),
        ("quote", "bbo", false),
        ("book_snapshot_20", "l2Book", false),
        ("aggregated_book_20", "l2Book", true),
    ] {
        let frame = first(channel, aggregated);
        c.bench_function(&format!("hyperliquid_{name}"), |b| {
            b.iter(|| venue.text(black_box(&frame), 1, &mut ctx))
        });
    }
    black_box(ctx.0);
}

criterion_group!(benches, bench);
criterion_main!(benches);

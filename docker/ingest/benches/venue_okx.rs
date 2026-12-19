//! ns per frame of the OKX adapter: a trade, a `books` update (a few levels) and a `books` snapshot of 400
//! levels per side. Parse a recorded frame into events (the context does nothing).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use criterion::{Criterion, criterion_group, criterion_main};
use ingest::derive::liquidity::Pair;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, QuoteEvent, Stamp, TradeEvent};
use ingest::instrument::{ContractType, Instrument, InstrumentId, Instruments, SizeUnit};
use ingest::venues::okx::OKX;
use ingest::venues::{Adapter, Connection, Ctx, Limits, Member, Stream, Streams};
use std::hint::black_box;
use std::sync::Arc;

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

/// The first frame of this kind (channel and `action`, "" for trades) of BTC-USDT-SWAP in the excerpt.
fn first(channel: &str, action: &str) -> String {
    let text = include_str!("../tests/fixtures/okx/venue.jsonl");
    for line in text.lines() {
        let v: serde_json::Value = serde_json::from_str(line).unwrap_or_default();
        let Some(t) = v.get("text").and_then(|t| t.as_str()) else {
            continue;
        };
        let frame: serde_json::Value = serde_json::from_str(t).unwrap_or_default();
        if frame["arg"]["channel"] == channel
            && frame["arg"]["instId"] == "BTC-USDT-SWAP"
            && frame["action"].as_str().unwrap_or("") == action
        {
            return t.to_string();
        }
    }
    panic!("no {channel} {action} frame in the excerpt");
}

fn bench(c: &mut Criterion) {
    let mut instruments = Instruments::default();
    let id = instruments.add(Instrument {
        exchange: "OKX".into(),
        symbol: "BTC-USDT-PERP".into(),
        contract_type: ContractType::Linear,
        size_unit: SizeUnit::Contracts,
        contract_size: 0.01,
    });
    let conn = Connection {
        exchange: "OKX".into(),
        endpoint: "public".into(),
        url: "ws://test.invalid".into(),
        members: vec![Member {
            id,
            symbol: "BTC-USDT-PERP".into(),
            native: "BTC-USDT-SWAP".into(),
            streams: Streams::of(&[Stream::Trades, Stream::Books]),
            pipeline: PipelineConfig::default(),
        }],
        limits: Limits::default(),
        book_facts: Default::default(),
        options: Default::default(),
        instruments: Arc::new(instruments),
    };
    let mut venue = OKX.connect(&conn).unwrap();
    let mut ctx = Null::default();
    for (name, channel, action) in [
        ("trade", "trades", ""),
        ("book_update", "books", "update"),
        ("book_snapshot_400", "books", "snapshot"),
    ] {
        let frame = first(channel, action);
        c.bench_function(&format!("okx_{name}"), |b| {
            b.iter(|| venue.text(black_box(&frame), 1, &mut ctx))
        });
    }
    black_box(ctx.0);
}

criterion_group!(benches, bench);
criterion_main!(benches);

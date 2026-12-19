//! Book structure, delta, top-20 and liquidity benchmarks.
//!
//! The sorted `Vec` (our `Book`) is compared with a `BTreeMap` doing the same work, for 20, 400, 1,000
//! and 20,000 levels per side, with updates concentrated near the best price (90% within 30 ticks of
//! it, 10% anywhere in the book): a mix of size changes, deletes and inserts that keeps the depth steady.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use criterion::{BatchSize, BenchmarkId, Criterion, criterion_group, criterion_main};
use ingest::book::rules::NoCheck;
use ingest::book::{Book, BookView, Config};
use ingest::decimal::Decimal;
use ingest::derive::convert::SizeSpec;
use ingest::derive::liquidity::{self, LiquidityRows};
use ingest::events::{BookDelta, BookSnapshot, Level, Marks, Stamp};
use ingest::instrument::{ContractType, Instrument, InstrumentId, Instruments, SizeUnit};
use std::collections::BTreeMap;
use std::hint::black_box;

const SIZES: [usize; 4] = [20, 400, 1_000, 20_000];
const MID: i64 = 6_500_000; // price in ticks of 0.1

struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
}

fn level(ticks: i64, size: i64) -> Level {
    Level::new(
        Decimal::new(i128::from(ticks), 1).unwrap(),
        Decimal::new(i128::from(size), 4).unwrap(),
    )
}

fn id() -> InstrumentId {
    Instruments::default().add(Instrument {
        exchange: "T".into(),
        symbol: "S".into(),
        contract_type: ContractType::Spot,
        size_unit: SizeUnit::Base,
        contract_size: 1.0,
    })
}

fn full_book(n: usize) -> (Vec<Level>, Vec<Level>) {
    let bids = (0..n as i64)
        .map(|i| level(MID - 1 - i, 1000 + i))
        .collect();
    let asks = (0..n as i64)
        .map(|i| level(MID + 1 + i, 1000 + i))
        .collect();
    (bids, asks)
}

/// 4096 deltas of one bid and one ask level each.
fn deltas(n: usize) -> Vec<(Level, Level)> {
    let mut rng = Rng(0x2545_F491_4F6C_DD1D);
    (0..4096)
        .map(|_| {
            let mut pick = |bid: bool| {
                let reach = if rng.next().is_multiple_of(10) {
                    n as u64
                } else {
                    30.min(n as u64)
                };
                let offset = 1 + (rng.next() % reach) as i64;
                let ticks = if bid { MID - offset } else { MID + offset };
                let size = if rng.next().is_multiple_of(3) {
                    0
                } else {
                    1 + (rng.next() % 9000) as i64
                };
                level(ticks, size)
            };
            (pick(true), pick(false))
        })
        .collect()
}

fn btree_apply(map: &mut BTreeMap<Decimal, Decimal>, level: Level) {
    if level.size.is_zero() {
        map.remove(&level.price);
    } else {
        map.insert(level.price, level.size);
    }
}

fn bench_delta(c: &mut Criterion) {
    let mut group = c.benchmark_group("apply delta (2 levels)");
    for n in SIZES {
        let (bids, asks) = full_book(n);
        let ops = deltas(n);
        let id = id();

        let mut book = Book::new(NoCheck, Config::default());
        book.apply_snapshot(&BookSnapshot {
            instrument: id,
            stamp: Stamp::default(),
            bids: &bids,
            asks: &asks,
            marks: Marks::default(),
        });
        let mut at = 0;
        group.bench_with_input(BenchmarkId::new("sorted vec", n), &n, |b, _| {
            b.iter(|| {
                let (bid, ask) = ops[at % ops.len()];
                at += 1;
                let (bid, ask) = ([bid], [ask]);
                black_box(book.apply_delta(&BookDelta {
                    instrument: id,
                    stamp: Stamp::default(),
                    bids: &bid,
                    asks: &ask,
                    marks: Marks::default(),
                }));
            })
        });

        let mut bid_map: BTreeMap<_, _> = bids.iter().map(|l| (l.price, l.size)).collect();
        let mut ask_map: BTreeMap<_, _> = asks.iter().map(|l| (l.price, l.size)).collect();
        let mut at = 0;
        group.bench_with_input(BenchmarkId::new("btreemap", n), &n, |b, _| {
            b.iter(|| {
                let (bid, ask) = ops[at % ops.len()];
                at += 1;
                btree_apply(&mut bid_map, bid);
                btree_apply(&mut ask_map, ask);
                black_box((bid_map.len(), ask_map.len()));
            })
        });
    }
    group.finish();
}

fn bench_top(c: &mut Criterion) {
    let mut group = c.benchmark_group("top 20 per side as f64");
    for n in SIZES {
        let (bids, asks) = full_book(n);
        let mut book = Book::new(NoCheck, Config::default());
        book.apply_snapshot(&BookSnapshot {
            instrument: id(),
            stamp: Stamp::default(),
            bids: &bids,
            asks: &asks,
            marks: Marks::default(),
        });
        let mut out: Vec<f64> = Vec::with_capacity(80);
        group.bench_with_input(BenchmarkId::new("sorted vec", n), &n, |b, _| {
            b.iter(|| {
                let view = book.view().unwrap();
                out.clear();
                out.extend(view.bids_best_first().take(20).map(|l| l.price.to_f64()));
                out.extend(view.bids_best_first().take(20).map(|l| l.size.to_f64()));
                out.extend(view.asks_best_first().take(20).map(|l| l.price.to_f64()));
                out.extend(view.asks_best_first().take(20).map(|l| l.size.to_f64()));
                black_box(&out);
            })
        });
        let bid_map: BTreeMap<_, _> = bids.iter().map(|l| (l.price, l.size)).collect();
        let ask_map: BTreeMap<_, _> = asks.iter().map(|l| (l.price, l.size)).collect();
        group.bench_with_input(BenchmarkId::new("btreemap", n), &n, |b, _| {
            b.iter(|| {
                out.clear();
                out.extend(bid_map.iter().rev().take(20).map(|(p, _)| p.to_f64()));
                out.extend(bid_map.iter().rev().take(20).map(|(_, s)| s.to_f64()));
                out.extend(ask_map.iter().take(20).map(|(p, _)| p.to_f64()));
                out.extend(ask_map.iter().take(20).map(|(_, s)| s.to_f64()));
                black_box(&out);
            })
        });
    }
    group.finish();
}

fn bench_snapshot(c: &mut Criterion) {
    let mut group = c.benchmark_group("apply snapshot (best first input)");
    for n in SIZES {
        let (mut bids, asks) = full_book(n);
        bids.reverse(); // venues send best first: the bid side is descending
        let mut asks = asks;
        asks.sort_by_key(|l| l.price);
        let id = id();
        let mut book = Book::new(NoCheck, Config::default());
        group.bench_with_input(BenchmarkId::new("sorted vec", n), &n, |b, _| {
            b.iter_batched(
                || (),
                |()| {
                    black_box(book.apply_snapshot(&BookSnapshot {
                        instrument: id,
                        stamp: Stamp::default(),
                        bids: &bids,
                        asks: &asks,
                        marks: Marks::default(),
                    }))
                },
                BatchSize::SmallInput,
            )
        });
        group.bench_with_input(BenchmarkId::new("btreemap", n), &n, |b, _| {
            b.iter(|| {
                let bid_map: BTreeMap<_, _> = bids.iter().map(|l| (l.price, l.size)).collect();
                let ask_map: BTreeMap<_, _> = asks.iter().map(|l| (l.price, l.size)).collect();
                black_box((bid_map.len(), ask_map.len()));
            })
        });
    }
    group.finish();
}

fn bench_liquidity(c: &mut Criterion) {
    let mut group = c.benchmark_group("liquidity (one row, whole book)");
    for n in SIZES {
        let (bids, asks) = full_book(n);
        let mut book = Book::new(NoCheck, Config::default());
        book.apply_snapshot(&BookSnapshot {
            instrument: id(),
            stamp: Stamp::default(),
            bids: &bids,
            asks: &asks,
            marks: Marks::default(),
        });
        let mut rows = LiquidityRows::new(id(), SizeSpec::BASE, 0);
        let view: BookView<'_> = book.view().unwrap();
        group.bench_with_input(BenchmarkId::new("from book view", n), &n, |b, _| {
            b.iter(|| black_box(rows.on_book(&view, Stamp::default(), None)))
        });
        let bid_pairs: Vec<_> = view
            .bids_best_first()
            .map(|l| (l.price.to_f64(), l.size.to_f64()))
            .collect();
        let ask_pairs: Vec<_> = view
            .asks_best_first()
            .map(|l| (l.price.to_f64(), l.size.to_f64()))
            .collect();
        group.bench_with_input(BenchmarkId::new("compute only", n), &n, |b, _| {
            b.iter(|| black_box(liquidity::compute(&bid_pairs, &ask_pairs, None)))
        });
    }
    group.finish();
}

criterion_group!(
    group,
    bench_delta,
    bench_top,
    bench_snapshot,
    bench_liquidity
);
criterion_main!(group);

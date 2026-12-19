//! The book against a plain `BTreeMap` model, on random snapshots and deltas.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
mod common;

use common::*;
use ingest::book::rules::NoCheck;
use ingest::book::{Book, Config, Outcome};
use ingest::decimal::Decimal;
use ingest::events::{Level, Marks};
use std::collections::BTreeMap;

struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn below(&mut self, n: u64) -> u64 {
        self.next() % n
    }
}

#[derive(Default)]
struct Model {
    bids: BTreeMap<Decimal, Decimal>,
    asks: BTreeMap<Decimal, Decimal>,
}

impl Model {
    fn side(map: &mut BTreeMap<Decimal, Decimal>, levels: &[Level]) {
        for l in levels {
            if l.size.is_zero() {
                map.remove(&l.price);
            } else {
                map.insert(l.price, l.size);
            }
        }
    }
}

/// A level near the centre `mid` (ticks of 0.1, sometimes written with a different scale).
fn random_level(rng: &mut Rng, mid: i64, bid: bool, spread: i64) -> Level {
    let reach = if rng.below(10) == 0 { 400 } else { 12 };
    let offset = spread + rng.below(reach) as i64;
    let ticks = if bid { mid - offset } else { mid + offset };
    let price = if rng.below(4) == 0 {
        Decimal::new(i128::from(ticks * 10), 2).unwrap()
    } else {
        Decimal::new(i128::from(ticks), 1).unwrap()
    };
    let size = if rng.below(3) == 0 {
        Decimal::ZERO
    } else {
        Decimal::new(1 + rng.below(5000) as i128, 3).unwrap()
    };
    Level::new(price, size)
}

fn same(book: &Book<NoCheck>, model: &Model) {
    let view = book.view().unwrap();
    let got: Vec<_> = view.bids_best_first().map(|l| (l.price, l.size)).collect();
    let want: Vec<_> = model.bids.iter().rev().map(|(p, s)| (*p, *s)).collect();
    assert_eq!(got, want, "bids");
    let got: Vec<_> = view.asks_best_first().map(|l| (l.price, l.size)).collect();
    let want: Vec<_> = model.asks.iter().map(|(p, s)| (*p, *s)).collect();
    assert_eq!(got, want, "asks");
}

#[test]
fn random_updates_match_a_btreemap() {
    for seed in 1..=20u64 {
        let mut rng = Rng(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1);
        let mut book = Book::new(NoCheck, Config::default());
        let mut model = Model::default();
        let mid = 1_000_000;
        let bids: Vec<_> = (0..50)
            .map(|_| random_level(&mut rng, mid, true, 1))
            .collect();
        let asks: Vec<_> = (0..50)
            .map(|_| random_level(&mut rng, mid, false, 1))
            .collect();
        // the snapshot keeps the last of equal prices: build the model the same way
        let live = |levels: &[Level]| -> Vec<Level> {
            levels
                .iter()
                .filter(|l| !l.size.is_zero())
                .copied()
                .collect()
        };
        Model::side(&mut model.bids, &live(&bids));
        Model::side(&mut model.asks, &live(&asks));
        book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 0));
        same(&book, &model);
        for step in 1..3000 {
            let n_bids = rng.below(4) as usize;
            let n_asks = rng.below(4) as usize;
            let bids: Vec<_> = (0..n_bids)
                .map(|_| random_level(&mut rng, mid, true, 1))
                .collect();
            let asks: Vec<_> = (0..n_asks)
                .map(|_| random_level(&mut rng, mid, false, 1))
                .collect();
            Model::side(&mut model.bids, &bids);
            Model::side(&mut model.asks, &asks);
            let outcome = book.apply_delta(&delta(&bids, &asks, Marks::default(), step));
            assert!(
                matches!(outcome, Outcome::Applied { .. }),
                "seed {seed} step {step}"
            );
            same(&book, &model);
        }
    }
}

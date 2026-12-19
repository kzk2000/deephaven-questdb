//! The steady state allocates nothing per delta. A counting allocator is the only unsafe code and it
//! lives in this test target.
#![allow(unsafe_code)]
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

mod common;

use common::*;
use ingest::book::rules::NoCheck;
use ingest::book::{Book, Config};
use ingest::decimal::Decimal;
use ingest::events::{BookDelta, Level, Marks};
use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicU64, Ordering};

struct Counting;

static ALLOCATIONS: AtomicU64 = AtomicU64::new(0);

// SAFETY: forwards to the system allocator unchanged and only counts calls.
unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        ALLOCATIONS.fetch_add(1, Ordering::Relaxed);
        unsafe { System.alloc(layout) }
    }
    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        unsafe { System.dealloc(ptr, layout) }
    }
    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        ALLOCATIONS.fetch_add(1, Ordering::Relaxed);
        unsafe { System.realloc(ptr, layout, new_size) }
    }
}

#[global_allocator]
static GLOBAL: Counting = Counting;

fn level(ticks: i64, size: i64) -> Level {
    Level::new(
        Decimal::new(i128::from(ticks), 1).unwrap(),
        Decimal::new(i128::from(size), 3).unwrap(),
    )
}

#[test]
fn applying_deltas_allocates_nothing_in_the_steady_state() {
    let id = instrument();
    let mut book = Book::new(NoCheck, Config::default());
    let mid = 1_000_000;
    let bids: Vec<_> = (0..400).map(|i| level(mid - 1 - i, 100 + i)).collect();
    let asks: Vec<_> = (0..400).map(|i| level(mid + 1 + i, 100 + i)).collect();
    book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 0));

    let mut state = 12345u64;
    let mut next = move || {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        state
    };
    // each round inserts, changes and deletes levels near the best price
    let mut round = |book: &mut Book<NoCheck>, n: i64| {
        let a = 1 + (next() % 30) as i64;
        let b = 1 + (next() % 30) as i64;
        let new_size = if next() % 3 == 0 {
            0
        } else {
            1 + (next() % 900) as i64
        };
        let bids = [level(mid - a, new_size), level(mid - b, 50)];
        let asks = [level(mid + a, new_size), level(mid + b, 0)];
        book.apply_delta(&BookDelta {
            instrument: id,
            stamp: stamp(n),
            bids: &bids,
            asks: &asks,
            marks: Marks::default(),
        });
    };
    // warm up so the vectors reach their working capacity
    for n in 0..20_000 {
        round(&mut book, n);
    }
    let before = ALLOCATIONS.load(Ordering::Relaxed);
    for n in 0..100_000 {
        round(&mut book, n);
    }
    let after = ALLOCATIONS.load(Ordering::Relaxed);
    assert_eq!(after - before, 0, "allocations during 100,000 deltas");
}

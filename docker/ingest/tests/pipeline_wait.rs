//! The liquidity row that waits for the aggregated books of its snapshot (`PipelineConfig::aggregated_expected`):
//! the orderbook row never waits, the newest snapshot wins, nothing is published twice or from a dead book.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
mod common;

use common::*;
use ingest::book::rules::NoCheck;
use ingest::derive::convert::SizeSpec;
use ingest::derive::pipeline::{Pipeline, PipelineConfig};
use ingest::events::{BookSnapshot, Marks, Stamp};
use ingest::rows::{Row, RowData};

const MS: i64 = 1_000_000;
const SEC: i64 = 1_000 * MS;

fn pipe(expected: u8) -> Pipeline<NoCheck> {
    let config = PipelineConfig {
        orderbook: Some((20, 0)),
        liquidity: Some(SEC),
        aggregated_expected: expected,
        aggregated_wait: 200 * MS,
        ..PipelineConfig::default()
    };
    Pipeline::new(instrument(), SizeSpec::BASE, NoCheck, &config)
}

fn stamped(exchange: i64, receipt: i64) -> Stamp {
    Stamp {
        exchange: Some(exchange),
        receipt,
    }
}

fn raw(pipe: &mut Pipeline<NoCheck>, exchange: i64, receipt: i64, out: &mut Vec<Row>) {
    let bids = levels(&[("100", "1"), ("99", "2")]);
    let asks = levels(&[("101", "1"), ("102", "2")]);
    let event = BookSnapshot {
        instrument: instrument(),
        stamp: stamped(exchange, receipt),
        bids: &bids,
        asks: &asks,
        marks: Marks::default(),
    };
    assert!(pipe.snapshot(&event, out).is_none());
}

fn agg(pipe: &mut Pipeline<NoCheck>, sig: u8, exchange: i64, receipt: i64, out: &mut Vec<Row>) {
    pipe.aggregated(
        sig,
        &[(90.0, 5.0)],
        &[(110.0, 5.0)],
        stamped(exchange, receipt),
        out,
    );
}

fn kinds(rows: &[Row]) -> Vec<&'static str> {
    rows.iter()
        .map(|r| match r.data {
            RowData::Book(_) => "book",
            RowData::Liquidity(_) => "liquidity",
            _ => "other",
        })
        .collect()
}

#[test]
fn the_orderbook_row_goes_out_at_once_and_the_liquidity_row_waits_for_both_books() {
    let mut p = pipe(2);
    let mut out = Vec::new();
    raw(&mut p, 1_000, 10 * MS, &mut out);
    assert_eq!(kinds(&out), ["book"], "no liquidity yet");
    assert_eq!(p.next_due(10 * MS), Some(210 * MS), "the deadline is exact");
    agg(&mut p, 4, 1_000, 11 * MS, &mut out);
    assert_eq!(kinds(&out), ["book"]);
    agg(&mut p, 3, 1_000, 12 * MS, &mut out);
    assert_eq!(kinds(&out), ["book", "liquidity"]);
    // the row carries the raw book's stamps; its receipt is the newest input
    assert_eq!(out[1].exchange_time, Some(1_000));
    assert_eq!(out[1].receipt, 12 * MS);
    // nothing more is due, and a poll after the deadline adds nothing
    assert_eq!(p.next_due(12 * MS), None);
    assert!(p.poll(300 * MS, &mut out).is_none());
    assert_eq!(out.len(), 2);
}

#[test]
fn the_aggregated_books_may_come_first_in_either_order() {
    for order in [[4, 3], [3, 4]] {
        let mut p = pipe(2);
        let mut out = Vec::new();
        agg(&mut p, order[0], 1_000, 8 * MS, &mut out);
        agg(&mut p, order[1], 1_000, 9 * MS, &mut out);
        assert!(out.is_empty());
        raw(&mut p, 1_000, 10 * MS, &mut out);
        assert_eq!(kinds(&out), ["book", "liquidity"], "{order:?}");
        assert_eq!(p.next_due(10 * MS), None);
    }
}

#[test]
fn a_book_of_another_push_does_not_count() {
    let mut p = pipe(2);
    let mut out = Vec::new();
    agg(&mut p, 4, 500, MS, &mut out); // the previous push
    agg(&mut p, 3, 500, MS, &mut out);
    raw(&mut p, 1_000, 10 * MS, &mut out);
    assert_eq!(kinds(&out), ["book"]);
    agg(&mut p, 4, 1_000, 11 * MS, &mut out);
    assert_eq!(kinds(&out), ["book"], "one of two");
}

#[test]
fn the_wait_is_over_at_the_deadline_and_the_row_uses_what_there_is() {
    let mut p = pipe(2);
    let mut out = Vec::new();
    raw(&mut p, 1_000, 10 * MS, &mut out);
    agg(&mut p, 4, 1_000, 11 * MS, &mut out);
    assert!(p.poll(209 * MS, &mut out).is_none());
    assert_eq!(kinds(&out), ["book"], "not yet");
    assert!(p.poll(210 * MS, &mut out).is_none());
    assert_eq!(kinds(&out), ["book", "liquidity"]);
    // a late aggregated book of that push finds nothing waiting
    agg(&mut p, 3, 1_000, 250 * MS, &mut out);
    assert_eq!(out.len(), 2);
}

#[test]
fn the_newest_snapshot_wins_a_reset_and_an_invalid_book_drop_the_waiting_row() {
    // a newer snapshot: the waiting one gets no row, the new one waits for its own books
    let mut p = pipe(2);
    let mut out = Vec::new();
    raw(&mut p, 1_000, 10 * MS, &mut out);
    raw(&mut p, 2_000, 20 * MS, &mut out);
    assert_eq!(kinds(&out), ["book", "book"]);
    agg(&mut p, 4, 1_000, 21 * MS, &mut out); // of the dead push
    agg(&mut p, 3, 1_000, 21 * MS, &mut out);
    assert_eq!(out.len(), 2);
    agg(&mut p, 4, 2_000, 22 * MS, &mut out);
    agg(&mut p, 3, 2_000, 22 * MS, &mut out);
    assert_eq!(kinds(&out), ["book", "book", "liquidity"]);
    assert_eq!(out[2].exchange_time, Some(2_000));
    // a reset
    let mut p = pipe(2);
    let mut out = Vec::new();
    raw(&mut p, 1_000, 10 * MS, &mut out);
    p.reset();
    assert_eq!(p.next_due(10 * MS), None);
    agg(&mut p, 4, 1_000, 11 * MS, &mut out);
    agg(&mut p, 3, 1_000, 11 * MS, &mut out);
    assert!(p.poll(300 * MS, &mut out).is_none());
    assert_eq!(kinds(&out), ["book"]);
    // an invalid book (a level that did not parse)
    let mut p = pipe(2);
    let mut out = Vec::new();
    raw(&mut p, 1_000, 10 * MS, &mut out);
    p.unparsable();
    assert!(p.poll(300 * MS, &mut out).is_none());
    assert_eq!(kinds(&out), ["book"]);
}

#[test]
fn without_the_setting_nothing_waits() {
    let mut p = pipe(0);
    let mut out = Vec::new();
    raw(&mut p, 1_000, 10 * MS, &mut out);
    assert_eq!(kinds(&out), ["book", "liquidity"]);
    assert_eq!(p.next_due(10 * MS), None);
    // and a snapshot without venue time does not wait either
    let mut p = pipe(2);
    let mut out = Vec::new();
    let bids = levels(&[("100", "1")]);
    let asks = levels(&[("101", "1")]);
    let event = snapshot(&bids, &asks, Marks::default(), 10 * MS);
    assert!(p.snapshot(&event, &mut out).is_none());
    assert_eq!(kinds(&out), ["book", "liquidity"]);
}

#[test]
fn the_throttle_still_sees_the_snapshots_receipt() {
    let mut p = pipe(2);
    let mut out = Vec::new();
    raw(&mut p, 1_000, 10 * MS, &mut out);
    agg(&mut p, 4, 1_000, 11 * MS, &mut out);
    agg(&mut p, 3, 1_000, 12 * MS, &mut out);
    // 500 ms later: inside the 1 s interval of the first row, so no second row
    raw(&mut p, 2_000, 510 * MS, &mut out);
    agg(&mut p, 4, 2_000, 511 * MS, &mut out);
    agg(&mut p, 3, 2_000, 512 * MS, &mut out);
    assert_eq!(kinds(&out), ["book", "liquidity", "book"]);
}

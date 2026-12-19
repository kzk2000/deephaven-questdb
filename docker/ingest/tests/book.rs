//! Book behaviour: snapshot, deltas, states, integrity rules, truncation, crossed books.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
mod common;

use common::*;
use ingest::book::rules::{ChecksumRule, IncreasingSeq, NoCheck, PrevEqualsLast};
use ingest::book::{Book, Config, Outcome, Reason, State};
use ingest::events::Marks;
use ingest::venues::kraken::kraken_checksum;

fn plain() -> Book<NoCheck> {
    Book::new(NoCheck, Config::default())
}

fn live_book() -> Book<NoCheck> {
    let mut book = plain();
    let bids = levels(&[("99", "1"), ("98", "2"), ("97", "3")]);
    let asks = levels(&[("101", "1"), ("102", "2"), ("103", "3")]);
    assert_eq!(
        book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 1)),
        Outcome::Applied { changed: true }
    );
    book
}

#[test]
fn snapshot_sorts_levels_best_first_and_skips_zero_sizes() {
    let mut book = plain();
    let bids = levels(&[("97", "3"), ("99", "1"), ("98", "0"), ("98", "2")]);
    let asks = levels(&[("103", "3"), ("101", "1"), ("102", "2"), ("102", "5")]);
    book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 1));
    let view = book.view().unwrap();
    assert_eq!(bid_prices(&view), ["99", "98", "97"]);
    assert_eq!(ask_prices(&view), ["101", "102", "103"]);
    // the last of equal prices wins
    assert_eq!(view.asks_best_first().nth(1).unwrap().size, d("5"));
    assert_eq!(view.best_bid().unwrap().price, d("99"));
    assert_eq!(view.best_ask().unwrap().price, d("101"));
}

#[test]
fn delta_inserts_changes_deletes_and_ignores_absent_deletes() {
    let mut book = live_book();
    let bids = levels(&[("99.5", "4"), ("98", "9"), ("97", "0"), ("50", "0")]);
    let asks = levels(&[("101", "0"), ("100.5", "1"), ("200", "7")]);
    assert_eq!(
        book.apply_delta(&delta(&bids, &asks, Marks::default(), 2)),
        Outcome::Applied { changed: true }
    );
    let view = book.view().unwrap();
    assert_eq!(bid_prices(&view), ["99.5", "99", "98"]);
    assert_eq!(view.bids_best_first().nth(2).unwrap().size, d("9"));
    assert_eq!(ask_prices(&view), ["100.5", "102", "103", "200"]);
    assert_eq!(book.last_change(), Some(2));
}

#[test]
fn delta_that_changes_nothing_is_reported_and_keeps_last_change() {
    let mut book = live_book();
    let bids = levels(&[("99", "1.0"), ("10", "0")]);
    let outcome = book.apply_delta(&delta(&bids, &[], Marks::default(), 5));
    assert_eq!(outcome, Outcome::Applied { changed: false });
    assert_eq!(book.last_change(), Some(1));
}

#[test]
fn deltas_before_the_snapshot_are_dropped_by_default() {
    let mut book = plain();
    let bids = levels(&[("99", "1")]);
    assert_eq!(
        book.apply_delta(&delta(&bids, &[], Marks::default(), 1)),
        Outcome::Ignored
    );
    assert_eq!(book.dropped(), 1);
    assert!(book.view().is_none());
    assert_eq!(book.state(), State::WaitingSnapshot);
}

#[test]
fn bounded_buffer_replays_after_the_snapshot_and_skips_covered_updates() {
    let mut book = Book::new(
        PrevEqualsLast::default(),
        Config {
            buffer_before_snapshot: 3,
            ..Config::default()
        },
    );
    let old = levels(&[("90", "1")]);
    let next = levels(&[("98", "5")]);
    // ids 9 and 10 are covered by the snapshot (seq 10), 11 follows it
    assert_eq!(
        book.apply_delta(&delta(&old, &[], seq(9, Some(8)), 1)),
        Outcome::Ignored
    );
    assert_eq!(
        book.apply_delta(&delta(&old, &[], seq(10, Some(9)), 2)),
        Outcome::Ignored
    );
    assert_eq!(
        book.apply_delta(&delta(&next, &[], seq(11, Some(10)), 3)),
        Outcome::Ignored
    );
    let bids = levels(&[("99", "1")]);
    let asks = levels(&[("101", "1")]);
    let outcome = book.apply_snapshot(&snapshot(&bids, &asks, seq(10, None), 4));
    assert_eq!(outcome, Outcome::Applied { changed: true });
    assert_eq!(bid_prices(&book.view().unwrap()), ["99", "98"]);
    assert_eq!(book.stale(), 2);
}

#[test]
fn buffer_overflow_invalidates() {
    let mut book = Book::new(
        NoCheck,
        Config {
            buffer_before_snapshot: 1,
            ..Config::default()
        },
    );
    let bids = levels(&[("99", "1")]);
    book.apply_delta(&delta(&bids, &[], Marks::default(), 1));
    assert_eq!(
        book.apply_delta(&delta(&bids, &[], Marks::default(), 2)),
        Outcome::Resubscribe(Reason::BufferOverflow)
    );
}

#[test]
fn previous_equals_last_accepts_heartbeats_and_resets_and_flags_gaps() {
    let mut book = Book::new(PrevEqualsLast::default(), Config::default());
    let bids = levels(&[("99", "1")]);
    let asks = levels(&[("101", "1")]);
    book.apply_snapshot(&snapshot(&bids, &asks, seq(10, None), 1));
    let more = levels(&[("98", "1")]);
    assert!(matches!(
        book.apply_delta(&delta(&more, &[], seq(15, Some(10)), 2)),
        Outcome::Applied { .. }
    ));
    // OKX heartbeat: empty, prev == seq == last
    assert_eq!(
        book.apply_delta(&delta(&[], &[], seq(15, Some(15)), 3)),
        Outcome::Applied { changed: false }
    );
    // OKX maintenance reset: seqId smaller than prevSeqId, prev still equals last
    assert!(matches!(
        book.apply_delta(&delta(&more, &[], seq(3, Some(15)), 4)),
        Outcome::Applied { .. }
    ));
    assert!(matches!(
        book.apply_delta(&delta(&more, &[], seq(5, Some(3)), 5)),
        Outcome::Applied { .. }
    ));
    // a gap
    assert_eq!(
        book.apply_delta(&delta(&more, &[], seq(9, Some(7)), 6)),
        Outcome::Resubscribe(Reason::Gap)
    );
    assert_eq!(book.state(), State::Invalid(Reason::Gap));
    assert_eq!(book.count(Reason::Gap), 1);
    assert!(book.view().is_none());
    // later deltas are dropped until a snapshot
    assert_eq!(
        book.apply_delta(&delta(&more, &[], seq(10, Some(9)), 7)),
        Outcome::Ignored
    );
    book.apply_snapshot(&snapshot(&bids, &asks, seq(20, None), 8));
    assert_eq!(book.state(), State::Live);
}

#[test]
fn delta_without_ids_is_a_gap_for_a_sequenced_venue() {
    let mut book = Book::new(PrevEqualsLast::default(), Config::default());
    book.apply_snapshot(&snapshot(
        &levels(&[("99", "1")]),
        &levels(&[("101", "1")]),
        seq(1, None),
        1,
    ));
    assert_eq!(
        book.apply_delta(&delta(&[], &[], Marks::default(), 2)),
        Outcome::Resubscribe(Reason::Gap)
    );
}

#[test]
fn increasing_seq_ignores_old_updates() {
    let mut book = Book::new(IncreasingSeq::default(), Config::default());
    book.apply_snapshot(&snapshot(
        &levels(&[("99", "1")]),
        &levels(&[("101", "1")]),
        seq(100, None),
        1,
    ));
    let bids = levels(&[("98", "1")]);
    assert_eq!(
        book.apply_delta(&delta(&bids, &[], seq(100, None), 2)),
        Outcome::Ignored
    );
    assert_eq!(
        book.apply_delta(&delta(&bids, &[], seq(90, None), 3)),
        Outcome::Ignored
    );
    assert_eq!(book.stale(), 2);
    assert!(matches!(
        book.apply_delta(&delta(&bids, &[], seq(105, None), 4)),
        Outcome::Applied { .. }
    ));
}

const SEC: i64 = 1_000_000_000;

#[test]
fn a_crossed_book_keeps_updating_but_shows_no_view_and_is_counted() {
    let mut book = plain();
    let bids = levels(&[("102", "1"), ("100", "1")]);
    let asks = levels(&[("101", "1"), ("103", "1")]);
    assert!(matches!(
        book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), SEC)),
        Outcome::Applied { .. }
    ));
    assert_eq!(book.state(), State::Crossed);
    assert!(book.view().is_none());
    assert_eq!(book.crossed_episodes(), 1);
    // updates are applied meanwhile: the ask moves up, the book uncrosses, the first state is flagged
    let up = levels(&[("101", "0"), ("104", "1")]);
    assert!(matches!(
        book.apply_delta(&delta(&[], &up, Marks::default(), 2 * SEC)),
        Outcome::Applied { .. }
    ));
    assert_eq!(book.state(), State::Live);
    assert!(book.view().is_some());
    assert!(book.take_recovered());
    assert!(!book.take_recovered());
}

#[test]
fn a_book_crossed_for_too_long_asks_for_one_resubscribe_then_waits() {
    let mut book = plain();
    let bids = levels(&[("102", "1")]);
    let asks = levels(&[("101", "1")]);
    let at = |n: i64| n * SEC;
    book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), at(100)));
    assert_eq!(book.due(at(100)), Some(at(110)));
    assert_eq!(book.poll(at(109)), Outcome::Ignored);
    // 10 s: the request
    assert_eq!(book.poll(at(110)), Outcome::Resubscribe(Reason::Crossed));
    assert_eq!(book.count(Reason::Crossed), 1);
    // the fresh snapshot is still crossed: no new request for 60 s
    assert!(matches!(
        book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), at(111))),
        Outcome::Applied { .. }
    ));
    assert_eq!(book.state(), State::Crossed);
    assert_eq!(book.due(at(111)), Some(at(170)));
    assert_eq!(book.poll(at(169)), Outcome::Ignored);
    assert_eq!(book.poll(at(170)), Outcome::Resubscribe(Reason::Crossed));
    assert_eq!(book.count(Reason::Crossed), 2);
    // uncrossed: the episode is over and the next one starts its own 10 s
    let fixed = levels(&[("101", "0"), ("105", "1")]);
    book.apply_snapshot(&snapshot(
        &bids,
        &levels(&[("105", "1")]),
        Marks::default(),
        at(171),
    ));
    let _ = fixed;
    assert_eq!(book.state(), State::Live);
    assert!(book.take_recovered());
    book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), at(200)));
    assert_eq!(book.crossed_episodes(), 2);
    assert_eq!(book.poll(at(205)), Outcome::Ignored);
    assert_eq!(book.poll(at(210)), Outcome::Resubscribe(Reason::Crossed));
}

#[test]
fn crossed_timing_survives_a_clock_set_back() {
    let mut book = plain();
    let bids = levels(&[("102", "1")]);
    let asks = levels(&[("101", "1")]);
    book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 1_000 * SEC));
    // the clock is set back 15 minutes: no immediate request, the measurement restarts
    assert_eq!(book.poll(100 * SEC), Outcome::Ignored);
    assert_eq!(book.poll(105 * SEC), Outcome::Ignored);
    assert_eq!(book.poll(110 * SEC), Outcome::Resubscribe(Reason::Crossed));
}

#[test]
fn an_unparsable_level_invalidates_with_its_own_reason() {
    let mut book = live_book();
    assert_eq!(
        book.reject_unparsable(),
        Outcome::Resubscribe(Reason::Unparsable)
    );
    assert_eq!(book.count(Reason::Unparsable), 1);
    assert!(book.view().is_none());
    assert_eq!(book.state(), State::Invalid(Reason::Unparsable));
}

#[test]
fn crossing_is_judged_after_the_whole_message() {
    // the bid moves above the old ask and the ask moves up in the same message
    let mut book = live_book();
    let bids = levels(&[("104", "1")]);
    let asks = levels(&[("101", "0"), ("102", "0"), ("103", "0"), ("105", "1")]);
    assert!(matches!(
        book.apply_delta(&delta(&bids, &asks, Marks::default(), 2)),
        Outcome::Applied { .. }
    ));
    assert_eq!(book.crossed_episodes(), 0);
    assert_eq!(book.state(), State::Live);
}

#[test]
fn max_depth_truncates_after_every_message() {
    let mut book = Book::new(
        NoCheck,
        Config {
            max_depth: Some(2),
            ..Config::default()
        },
    );
    let bids = levels(&[("99", "1"), ("98", "1"), ("97", "1")]);
    let asks = levels(&[("101", "1"), ("102", "1"), ("103", "1")]);
    book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 1));
    assert_eq!(bid_prices(&book.view().unwrap()), ["99", "98"]);
    book.apply_delta(&delta(
        &levels(&[("99.5", "1")]),
        &levels(&[("100.5", "1")]),
        Marks::default(),
        2,
    ));
    let view = book.view().unwrap();
    assert_eq!(bid_prices(&view), ["99.5", "99"]);
    assert_eq!(ask_prices(&view), ["100.5", "101"]);
}

#[test]
fn reset_waits_for_a_snapshot_and_a_repeated_snapshot_is_not_a_change() {
    let mut book = live_book();
    let bids = levels(&[("99", "1"), ("98", "2"), ("97", "3")]);
    let asks = levels(&[("101", "1"), ("102", "2"), ("103", "3")]);
    book.reset();
    assert!(book.view().is_none());
    assert_eq!(book.state(), State::WaitingSnapshot);
    assert_eq!(
        book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 50)),
        Outcome::Applied { changed: false }
    );
    assert_eq!(book.last_change(), Some(1));
    let moved = levels(&[("99", "1.5"), ("98", "2"), ("97", "3")]);
    book.reset();
    book.apply_snapshot(&snapshot(&moved, &asks, Marks::default(), 60));
    assert_eq!(book.last_change(), Some(60));
}

/// Kraken v2 documentation example: https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2.md
#[test]
fn kraken_checksum_matches_the_documented_example() {
    let bids = levels(&[
        ("45283.5", "0.10000000"),
        ("45283.4", "1.54582015"),
        ("45282.1", "0.10000000"),
        ("45281.0", "0.10000000"),
        ("45280.3", "1.54592586"),
        ("45279.0", "0.07990000"),
        ("45277.6", "0.03310103"),
        ("45277.5", "0.30000000"),
        ("45277.3", "1.54602737"),
        ("45276.6", "0.15445238"),
    ]);
    let asks = levels(&[
        ("45285.2", "0.00100000"),
        ("45286.4", "1.54571953"),
        ("45286.6", "1.54571109"),
        ("45289.6", "1.54560911"),
        ("45290.2", "0.15890660"),
        ("45291.8", "1.54553491"),
        ("45294.7", "0.04454749"),
        ("45296.1", "0.35380000"),
        ("45297.5", "0.09945542"),
        ("45299.5", "0.18772827"),
    ]);
    let good = Marks {
        checksum: Some(3_310_070_434),
        ..Marks::default()
    };
    let mut book = Book::new(
        ChecksumRule::new(kraken_checksum),
        Config {
            max_depth: Some(10),
            ..Config::default()
        },
    );
    assert!(matches!(
        book.apply_snapshot(&snapshot(&bids, &asks, good, 1)),
        Outcome::Applied { .. }
    ));

    // an update that moves a level must carry a different checksum: the old one now mismatches
    let moved = levels(&[("45283.5", "0.2")]);
    assert_eq!(
        book.apply_delta(&delta(&moved, &[], good, 2)),
        Outcome::Resubscribe(Reason::Checksum)
    );
    assert_eq!(book.count(Reason::Checksum), 1);
}

#[test]
fn kraken_checksum_depends_on_the_trailing_zeros_of_the_text() {
    let bids = levels(&[("45283.5", "0.1")]);
    let asks = levels(&[("45285.2", "0.001")]);
    let mut book = Book::new(ChecksumRule::new(kraken_checksum), Config::default());
    // digits "452852" + "1" ... differ from the documented text, so the documented checksum fails
    let marks = Marks {
        checksum: Some(3_310_070_434),
        ..Marks::default()
    };
    assert_eq!(
        book.apply_snapshot(&snapshot(&bids, &asks, marks, 1)),
        Outcome::Resubscribe(Reason::Checksum)
    );
}

#[test]
fn consecutive_seq_flags_a_jump() {
    let mut book = Book::new(IncreasingSeq::consecutive(), Config::default());
    book.apply_snapshot(&snapshot(
        &levels(&[("99", "1")]),
        &levels(&[("101", "1")]),
        seq(100, None),
        1,
    ));
    let bids = levels(&[("98", "1")]);
    assert!(matches!(
        book.apply_delta(&delta(&bids, &[], seq(101, None), 2)),
        Outcome::Applied { .. }
    ));
    assert_eq!(
        book.apply_delta(&delta(&bids, &[], seq(103, None), 3)),
        Outcome::Resubscribe(Reason::Gap)
    );
}

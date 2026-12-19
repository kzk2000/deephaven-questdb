//! bbo, orderbook rows, conflation, the frozen feed rule and the pipeline.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
mod common;

use common::*;
use ingest::book::rules::{NoCheck, PrevEqualsLast};
use ingest::book::{Book, Config, Reason};
use ingest::derive::bbo::BboRows;
use ingest::derive::convert::{SizeSpec, TradeIds};
use ingest::derive::orderbook::OrderbookRows;
use ingest::derive::pipeline::{Pipeline, PipelineConfig};
use ingest::events::{Marks, QuoteEvent, TradeEvent};
use ingest::instrument::{ContractType, Instrument, SizeUnit};
use ingest::rows::{Quote, Row, RowData, Side};

const MS: i64 = 1_000_000;

fn quote(bid: f64, bid_size: f64, ask: f64, ask_size: f64, receipt: i64) -> QuoteEvent {
    QuoteEvent {
        instrument: instrument(),
        stamp: stamp(receipt),
        bid,
        bid_size,
        ask,
        ask_size,
    }
}

fn quote_of(row: &Row) -> Quote {
    match row.data {
        RowData::Quote(q) => q,
        _ => panic!("not a quote"),
    }
}

#[test]
fn bbo_skips_unchanged_and_empty_quotes() {
    let mut bbo = BboRows::new(instrument(), SizeSpec::BASE, 0);
    assert!(bbo.on_quote(&quote(100.0, 1.0, 101.0, 2.0, 1)).is_some());
    assert!(bbo.on_quote(&quote(100.0, 1.0, 101.0, 2.0, 2)).is_none());
    assert!(bbo.on_quote(&quote(0.0, 0.0, 0.0, 0.0, 3)).is_none());
    assert!(bbo.on_quote(&quote(100.0, 1.5, 101.0, 2.0, 4)).is_some());
    assert_eq!(bbo.skipped(), 2);
    assert_eq!(bbo.last_change(), Some(4));
}

#[test]
fn bbo_conflates_and_writes_the_newest_state_when_due() {
    let mut bbo = BboRows::new(instrument(), SizeSpec::BASE, 100 * MS);
    assert!(bbo.on_quote(&quote(100.0, 1.0, 101.0, 1.0, 0)).is_some());
    assert!(
        bbo.on_quote(&quote(100.5, 1.0, 101.0, 1.0, 10 * MS))
            .is_none()
    );
    assert!(
        bbo.on_quote(&quote(100.7, 1.0, 101.0, 1.0, 20 * MS))
            .is_none()
    );
    assert_eq!(bbo.due(20 * MS), Some(100 * MS));
    assert_eq!(bbo.replaced(), 1);
    assert!(bbo.poll(99 * MS).is_none());
    let row = bbo.poll(100 * MS).unwrap();
    assert_eq!(quote_of(&row).bid, 100.7);
    assert_eq!(row.receipt, 20 * MS, "the receipt of the newest update");
    assert_eq!(bbo.due(100 * MS), None);
}

#[test]
fn bbo_frozen_repeat_after_a_reconnect_writes_nothing_and_is_no_change() {
    let mut bbo = BboRows::new(instrument(), SizeSpec::BASE, 0);
    assert!(bbo.on_quote(&quote(100.0, 1.0, 101.0, 1.0, 1)).is_some());
    // reconnect, the venue repeats the same quote
    assert!(bbo.on_quote(&quote(100.0, 1.0, 101.0, 1.0, 1000)).is_none());
    assert_eq!(bbo.last_change(), Some(1));
}

#[test]
fn bbo_converts_sizes_to_base_coin() {
    let spec = SizeSpec::new(true, 1.0); // inverse, USD sizes
    let mut bbo = BboRows::new(instrument(), spec, 0);
    let row = bbo
        .on_quote(&quote(100.0, 1000.0, 200.0, 1000.0, 1))
        .unwrap();
    assert_eq!(
        (quote_of(&row).bid_size, quote_of(&row).ask_size),
        (10.0, 5.0)
    );
}

fn book_with(top: &[(&str, &str)], asks: &[(&str, &str)]) -> ingest::book::Book<NoCheck> {
    let mut book = ingest::book::Book::new(NoCheck, Config::default());
    book.apply_snapshot(&snapshot(&levels(top), &levels(asks), Marks::default(), 1));
    book
}

fn flat(row: &Row) -> (Vec<f64>, Vec<f64>) {
    match &row.data {
        RowData::Book(top) => (top.bids.as_flat().to_vec(), top.asks.as_flat().to_vec()),
        _ => panic!("not a book"),
    }
}

#[test]
fn orderbook_rows_are_top_levels_best_first_prices_then_sizes() {
    let book = book_with(
        &[("99", "1"), ("98", "2"), ("97", "3")],
        &[("101", "4"), ("102", "5")],
    );
    let mut rows = OrderbookRows::new(instrument(), SizeSpec::BASE, 2, 0);
    let row = rows.on_book(&book.view().unwrap(), stamp(7)).unwrap();
    assert_eq!(
        flat(&row),
        (vec![99.0, 98.0, 1.0, 2.0], vec![101.0, 102.0, 4.0, 5.0])
    );
}

#[test]
fn orderbook_conflation_never_loses_the_last_state() {
    let mut book = book_with(&[("99", "1")], &[("101", "1")]);
    let mut rows = OrderbookRows::new(instrument(), SizeSpec::BASE, 20, 50 * MS);
    assert!(rows.on_book(&book.view().unwrap(), stamp(0)).is_some());
    for (i, size) in ["2", "3", "4"].iter().enumerate() {
        let bids = levels(&[("99", size)]);
        let at = (10 + i as i64) * MS;
        book.apply_delta(&delta(&bids, &[], Marks::default(), at));
        assert!(rows.on_book(&book.view().unwrap(), stamp(at)).is_none());
    }
    assert_eq!(rows.due(12 * MS), Some(50 * MS));
    assert_eq!(rows.replaced(), 2);
    let row = rows.poll(50 * MS, book.view().as_ref()).unwrap();
    assert_eq!(flat(&row).0, vec![99.0, 4.0]);
    assert_eq!(row.receipt, 12 * MS);
    assert_eq!(rows.due(60 * MS), None);
}

#[test]
fn a_held_state_of_a_book_that_is_no_longer_live_is_not_published() {
    let mut book = book_with(&[("99", "1")], &[("101", "1")]);
    let mut rows = OrderbookRows::new(instrument(), SizeSpec::BASE, 20, 50 * MS);
    rows.on_book(&book.view().unwrap(), stamp(0));
    rows.on_book(&book.view().unwrap(), stamp(10 * MS));
    book.reset();
    assert!(rows.poll(60 * MS, book.view().as_ref()).is_none());
    assert_eq!(rows.due(60 * MS), None);
}

#[test]
fn frozen_snapshot_after_a_reset_is_published_only_if_it_differs() {
    let mut book = book_with(&[("99", "1")], &[("101", "1")]);
    let mut rows = OrderbookRows::new(instrument(), SizeSpec::BASE, 20, 0);
    assert!(
        rows.on_book(&book.view().unwrap(), stamp(1)).is_some(),
        "first after start"
    );

    // reconnect, same content: nothing is published, again and again
    for round in 0..3 {
        book.reset();
        rows.on_reset();
        book.apply_snapshot(&snapshot(
            &levels(&[("99", "1")]),
            &levels(&[("101", "1")]),
            Marks::default(),
            100 + round,
        ));
        assert!(
            rows.on_book(&book.view().unwrap(), stamp(100 + round))
                .is_none()
        );
    }
    assert_eq!(rows.suppressed(), 3);
    // a delta after the snapshot is a real change and is published
    book.apply_delta(&delta(&levels(&[("99", "2")]), &[], Marks::default(), 200));
    assert!(rows.on_book(&book.view().unwrap(), stamp(200)).is_some());

    // reconnect with different content: published
    book.reset();
    rows.on_reset();
    book.apply_snapshot(&snapshot(
        &levels(&[("98", "1")]),
        &levels(&[("101", "1")]),
        Marks::default(),
        300,
    ));
    assert!(rows.on_book(&book.view().unwrap(), stamp(300)).is_some());
}

#[test]
fn trade_rows_convert_sizes_and_give_unique_ids_to_trades_without_one() {
    let spec = SizeSpec::new(true, 100.0); // OKX inverse: 1 contract = 100 USD
    let mut ids = TradeIds::default();
    let mk = |trade_id| TradeEvent {
        instrument: instrument(),
        stamp: stamp(42),
        price: 50_000.0,
        size: 3.0,
        side: Side::Buy,
        trade_id,
    };
    let t = ids.trade(&spec, &mk(Some("abc")));
    assert_eq!(t.trade_id, "abc");
    assert_eq!(
        (t.size, t.size_native, t.notional_usd),
        (300.0 / 50_000.0, 3.0, 300.0)
    );
    let linear = ids.trade(&SizeSpec::new(false, 0.01), &mk(None));
    assert_eq!((linear.size, linear.notional_usd), (0.03, 0.03 * 50_000.0));
    assert_eq!(linear.trade_id, "rx-42-1");
    assert_eq!(ids.trade(&spec, &mk(Some(""))).trade_id, "rx-42-2");
}

#[test]
fn size_spec_follows_the_instrument() {
    let inst = Instrument {
        exchange: "OKX".into(),
        symbol: "BTC-USD-PERP".into(),
        contract_type: ContractType::Inverse,
        size_unit: SizeUnit::Contracts,
        contract_size: 100.0,
    };
    let spec = SizeSpec::of(&inst);
    assert!(spec.is_inverse());
    assert_eq!(spec.to_base(50_000.0, 1.0), 100.0 / 50_000.0);
    assert_eq!(spec.to_base(0.0, 1.0), 0.0);
}

fn pipeline_config() -> PipelineConfig {
    PipelineConfig {
        orderbook: Some((20, 50 * MS)),
        bbo: Some(0),
        liquidity: Some(1_000 * MS),
        ..PipelineConfig::default()
    }
}

#[test]
fn pipeline_publishes_books_and_liquidity_and_resubscribes_on_a_gap() {
    let mut pipe = Pipeline::new(
        instrument(),
        SizeSpec::BASE,
        PrevEqualsLast::default(),
        &pipeline_config(),
    );
    let mut out = Vec::new();
    let bids = levels(&[("99", "10"), ("98", "10")]);
    let asks = levels(&[("101", "10"), ("102", "10")]);
    assert_eq!(
        pipe.snapshot(&snapshot(&bids, &asks, seq(1, None), 0), &mut out),
        None
    );
    assert_eq!(out.len(), 2, "book and liquidity: {out:?}");
    out.clear();

    // inside the interval: held, due reported, then written by poll
    let more = levels(&[("99", "11")]);
    assert_eq!(
        pipe.delta(&delta(&more, &[], seq(2, Some(1)), 10 * MS), &mut out),
        None
    );
    assert!(out.is_empty());
    assert_eq!(pipe.next_due(10 * MS), Some(50 * MS));
    pipe.poll(50 * MS, &mut out);
    assert_eq!(out.len(), 1);
    assert_eq!(pipe.next_due(50 * MS), None);
    out.clear();

    // a heartbeat changes nothing and publishes nothing
    assert_eq!(
        pipe.delta(&delta(&[], &[], seq(3, Some(2)), 200 * MS), &mut out),
        None
    );
    assert!(out.is_empty());

    // a gap: reason returned, nothing published, book unusable
    assert_eq!(
        pipe.delta(&delta(&more, &[], seq(9, Some(7)), 300 * MS), &mut out),
        Some(Reason::Gap)
    );
    assert!(out.is_empty());
    assert!(pipe.book().view().is_none());
    assert_eq!(pipe.book().count(Reason::Gap), 1);
}

#[test]
fn pipeline_reset_applies_the_frozen_rule_to_orderbooks_but_not_to_snapshot_only_changes() {
    let mut pipe = Pipeline::new(instrument(), SizeSpec::BASE, NoCheck, &pipeline_config());
    let mut out = Vec::new();
    let bids = levels(&[("99", "10")]);
    let asks = levels(&[("101", "10")]);
    pipe.snapshot(&snapshot(&bids, &asks, Marks::default(), 0), &mut out);
    out.clear();
    pipe.reset();
    pipe.snapshot(
        &snapshot(&bids, &asks, Marks::default(), 5_000 * MS),
        &mut out,
    );
    assert!(
        out.iter().all(|r| !matches!(r.data, RowData::Book(_))),
        "frozen snapshot: no orderbook row"
    );
    assert_eq!(pipe.book().last_change(), Some(0), "and no change");
    // the next real change is published again, also past the orderbook's own check
    pipe.delta(
        &delta(&levels(&[("99", "11")]), &[], Marks::default(), 6_000 * MS),
        &mut out,
    );
    assert!(out.iter().any(|r| matches!(r.data, RowData::Book(_))));
}

#[test]
fn pipeline_sizes_in_the_book_are_converted_in_every_row() {
    let config = PipelineConfig {
        orderbook: Some((20, 0)),
        ..PipelineConfig::default()
    };
    let mut pipe = Pipeline::new(instrument(), SizeSpec::new(true, 1.0), NoCheck, &config);
    let mut out = Vec::new();
    pipe.snapshot(
        &snapshot(
            &levels(&[("100", "1000")]),
            &levels(&[("200", "1000")]),
            Marks::default(),
            1,
        ),
        &mut out,
    );
    assert_eq!(flat(&out[0]), (vec![100.0, 10.0], vec![200.0, 5.0]));
}

/// Memory per instrument: the fixed part is small, the book is 32 bytes a level (two sides: 64 bytes
/// per level pair), liquidity scratch adds 16 bytes per level and side while it is enabled.
#[test]
fn fixed_state_per_instrument_is_small() {
    use ingest::book::Book;
    let book = std::mem::size_of::<Book<NoCheck>>();
    let pipeline = std::mem::size_of::<Pipeline<NoCheck>>();
    eprintln!(
        "Book<NoCheck> {book} B, Pipeline<NoCheck> {pipeline} B, Level {} B",
        std::mem::size_of::<ingest::events::Level>()
    );
    assert!(pipeline < 1024);
    assert_eq!(std::mem::size_of::<ingest::events::Level>(), 32);
}

#[test]
fn liquidity_interval_survives_a_clock_set_back() {
    let bids = levels(&[("100.0", "5")]);
    let asks = levels(&[("101.0", "5")]);
    let mut book = Book::new(NoCheck, Config::default());
    book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 1));
    let view = book.view().unwrap();
    let mut rows =
        ingest::derive::liquidity::LiquidityRows::new(instrument(), SizeSpec::BASE, 1_000 * MS);
    assert!(rows.on_book(&view, stamp(1_000_000 * MS), None).is_some());
    assert!(
        rows.on_book(&view, stamp(1_000_000 * MS + 100 * MS), None)
            .is_none()
    );
    // set back by a minute: not throttled until a full interval after the new time
    assert!(rows.on_book(&view, stamp(940_000 * MS), None).is_some());
    assert!(
        rows.on_book(&view, stamp(940_000 * MS + 500 * MS), None)
            .is_none()
    );
}

#[test]
fn pipeline_publishes_nothing_while_crossed_and_the_first_uncrossed_state_at_once() {
    use ingest::derive::pipeline::Pipeline;
    let config = PipelineConfig {
        orderbook: Some((20, 50 * MS)),
        liquidity: Some(1_000 * MS),
        ..PipelineConfig::default()
    };
    let mut pipe = Pipeline::new(instrument(), SizeSpec::BASE, NoCheck, &config);
    let mut out = Vec::new();
    let sec = 1_000 * MS;
    // a normal first state, then (inside the 50 ms interval and the 1 s liquidity throttle) a crossed one
    pipe.snapshot(
        &snapshot(
            &levels(&[("99", "10")]),
            &levels(&[("101", "10")]),
            Marks::default(),
            100 * sec,
        ),
        &mut out,
    );
    assert_eq!(out.len(), 2);
    out.clear();
    assert_eq!(
        pipe.delta(
            &delta(
                &levels(&[("102", "5")]),
                &[],
                Marks::default(),
                100 * sec + MS
            ),
            &mut out
        ),
        None
    );
    assert!(out.is_empty(), "crossed: no row");
    assert_eq!(pipe.next_due(100 * sec + MS), Some(110 * sec + MS));
    // uncrossed 2 ms after the last write: published at once, not held, and liquidity is not throttled
    pipe.delta(
        &delta(
            &levels(&[("102", "0")]),
            &[],
            Marks::default(),
            100 * sec + 2 * MS,
        ),
        &mut out,
    );
    assert_eq!(out.len(), 2, "{out:?}");
    // a long crossed episode asks for a resubscribe through poll, once
    out.clear();
    pipe.delta(
        &delta(&levels(&[("102", "5")]), &[], Marks::default(), 200 * sec),
        &mut out,
    );
    assert_eq!(pipe.poll(209 * sec, &mut out), None);
    assert_eq!(pipe.poll(210 * sec, &mut out), Some(Reason::Crossed));
    assert!(out.is_empty());
}

// The size-conversion cases of the former Python test_perps (kept in tests/reference/test_perps.py).
fn near(a: f64, b: f64) -> bool {
    (a - b).abs() <= 1e-9 * b.abs().max(1.0)
}

#[test]
fn size_conversion_matches_the_reference_cases() {
    // base coin passes through
    assert_eq!(SizeSpec::BASE.to_base(83_000.0, 0.25), 0.25);
    // Deribit inverse: amount is USD notional, 10,000 USD at 83,095.5
    let inverse_usd = SizeSpec::new(true, 1.0);
    assert!(near(
        inverse_usd.to_base(83_095.5, 10_000.0),
        10_000.0 / 83_095.5
    ));
    // OKX linear: ctVal 0.01 BTC, 120 contracts -> 1.2 BTC
    let okx_linear = SizeSpec::new(false, 0.01);
    assert!(near(okx_linear.to_base(83_107.6, 120.0), 1.2));
    // OKX inverse: 100 USD per contract
    let okx_inverse = SizeSpec::new(true, 100.0);
    assert!(near(
        okx_inverse.to_base(83_037.6, 108.4),
        108.4 * 100.0 / 83_037.6
    ));
    assert!(!okx_linear.is_inverse() && okx_inverse.is_inverse());
}

#[test]
fn notional_is_usd_for_inverse_and_base_times_price_for_linear() {
    let inverse_usd = SizeSpec::new(true, 1.0);
    assert_eq!(inverse_usd.notional_usd(83_000.0, 10_000.0), 10_000.0);
    assert!(near(
        SizeSpec::new(true, 100.0).notional_usd(83_037.6, 108.4),
        10_840.0
    ));
    assert!(near(
        SizeSpec::new(false, 0.01).notional_usd(83_107.6, 120.0),
        1.2 * 83_107.6
    ));
    // the two views of an inverse trade agree: notional == base * price
    let spec = SizeSpec::new(true, 100.0);
    let (price, contracts) = (82_917.3, 37.0);
    assert!(near(
        spec.to_base(price, contracts) * price,
        spec.notional_usd(price, contracts)
    ));
    // a zero price does not divide by zero
    assert_eq!(inverse_usd.to_base(0.0, 100.0), 0.0);
}

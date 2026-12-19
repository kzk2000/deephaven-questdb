//! Liquidity against values computed by the Python code (`tests/golden/make_liquidity_golden.py`).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
mod common;

use common::*;
use ingest::book::rules::NoCheck;
use ingest::book::{Book, Config};
use ingest::derive::convert::SizeSpec;
use ingest::derive::liquidity::{AggBooks, COLUMNS, LiquidityRows, Pair};
use ingest::events::{Level, Marks};
use ingest::rows::RowData;
use serde_json::Value;

fn levels(value: &Value) -> Vec<Level> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|pair| lv(pair[0].as_str().unwrap(), pair[1].as_str().unwrap()))
        .collect()
}

fn pairs(value: &Value) -> Vec<Pair> {
    levels(value)
        .iter()
        .map(|l| (l.price.to_f64(), l.size.to_f64()))
        .collect()
}

fn close(got: f64, want: f64) -> bool {
    (got - want).abs() <= 1e-9 * want.abs().max(1.0)
}

#[test]
fn matches_the_python_code() {
    let golden: Value = serde_json::from_str(include_str!("golden/liquidity.json")).unwrap();
    let columns: Vec<&str> = golden["columns"]
        .as_array()
        .unwrap()
        .iter()
        .map(|c| c.as_str().unwrap())
        .collect();
    assert_eq!(columns, COLUMNS, "column order of the table");

    let mut compared = 0;
    for case in golden["cases"].as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let spec = SizeSpec::new(
            case["inverse"].as_bool().unwrap(),
            case["multiplier"].as_f64().unwrap(),
        );
        let mut book = Book::new(
            NoCheck,
            Config {
                allow_crossed: true,
                ..Config::default()
            },
        );
        let (bids, asks) = (levels(&case["bids"]), levels(&case["asks"]));
        book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 1));
        let view = book.view().unwrap();

        let mut deep = AggBooks::new(30_000_000_000);
        let aggregated = case["aggregated"].as_object().unwrap();
        for (sig_figs, agg) in aggregated {
            deep.update(
                sig_figs.parse().unwrap(),
                &pairs(&agg["bids"]),
                &pairs(&agg["asks"]),
                1,
                1,
            );
        }
        let mut rows = LiquidityRows::new(instrument(), spec, 1_000_000_000);
        let row = rows.on_book(&view, stamp(1), (!aggregated.is_empty()).then_some(&deep));
        let expected = &case["expected"];
        if expected.is_null() {
            assert!(row.is_none(), "{name}: expected no row");
            continue;
        }
        let Some(RowData::Liquidity(got)) = row.map(|r| r.data) else {
            panic!("{name}: no row")
        };
        assert_eq!(
            got.bid_levels,
            expected["bid_levels"].as_i64().unwrap(),
            "{name} bid_levels"
        );
        assert_eq!(
            got.ask_levels,
            expected["ask_levels"].as_i64().unwrap(),
            "{name} ask_levels"
        );
        for (column, value) in &got.metrics {
            match (value, &expected[*column]) {
                (None, Value::Null) => {}
                (Some(got), Value::Number(want)) => {
                    assert!(
                        close(*got, want.as_f64().unwrap()),
                        "{name} {column}: {got} vs {want}"
                    );
                }
                (got, want) => panic!("{name} {column}: {got:?} vs {want}"),
            }
        }
        compared += 1;
    }
    assert!(compared >= 20, "compared {compared} books");
}

#[test]
fn at_most_one_row_per_interval() {
    let bids = levels(&serde_json::json!([["100.0", "5"]]));
    let asks = levels(&serde_json::json!([["101.0", "5"]]));
    let mut book = Book::new(NoCheck, Config::default());
    book.apply_snapshot(&snapshot(&bids, &asks, Marks::default(), 1));
    let view = book.view().unwrap();
    let mut rows = LiquidityRows::new(instrument(), SizeSpec::BASE, 1_000_000_000);
    assert!(rows.on_book(&view, stamp(10), None).is_some());
    assert!(rows.on_book(&view, stamp(999_999_999), None).is_none());
    assert!(rows.on_book(&view, stamp(1_000_000_010), None).is_some());
}

//! Real frames recorded from the venues, replayed through the book with a minimal test-only parser.
//! The committed excerpts (`tests/fixtures/<venue>/book.jsonl`, see `make_excerpts.py`) always run; set
//! `INGEST_FIXTURES=<dir with <venue>/frames.jsonl>` to replay the full recordings too.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
mod common;

use common::*;
use ingest::book::rules::{
    ChecksumRule, IncreasingSeq, Integrity, NoCheck, PrevEqualsLast, kraken_checksum,
};
use ingest::book::{Book, BookView, Config, Outcome, State};
use ingest::decimal::Decimal;
use ingest::events::{Level, Marks};
use serde_json::Value;
use std::collections::HashMap;

/// Lines of the recording: the committed excerpt, and the full file if `INGEST_FIXTURES` names one.
fn recordings(venue: &str) -> Vec<(String, Vec<Value>)> {
    let mut all = Vec::new();
    let excerpt = format!(
        "{}/tests/fixtures/{venue}/book.jsonl",
        env!("CARGO_MANIFEST_DIR")
    );
    all.push(("excerpt".to_string(), read(&excerpt)));
    if let Ok(dir) = std::env::var("INGEST_FIXTURES") {
        let full = format!("{dir}/{venue}/frames.jsonl");
        if std::path::Path::new(&full).exists() {
            all.push(("full".to_string(), read(&full)));
        }
    }
    all
}

fn read(path: &str) -> Vec<Value> {
    std::fs::read_to_string(path)
        .unwrap()
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .collect()
}

/// The frame's JSON text, or `None` for a marker line or a non-JSON frame (pong).
fn frame(line: &Value) -> Option<Value> {
    serde_json::from_str(line.get("text")?.as_str()?).ok()
}

fn num(value: &Value) -> Decimal {
    // numbers keep their text (serde_json arbitrary_precision); strings are venue strings
    match value {
        Value::String(s) => d(s),
        other => d(&other.to_string()),
    }
}

fn pairs(
    value: &Value,
    price: impl Fn(&Value) -> &Value,
    size: impl Fn(&Value) -> &Value,
) -> Vec<Level> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|l| Level::new(num(price(l)), num(size(l))))
        .collect()
}

fn run<I: Integrity>(
    lines: &[Value],
    mut new_book: impl FnMut() -> Book<I>,
    mut parse: impl FnMut(&Value) -> Option<(String, bool, Vec<Level>, Vec<Level>, Marks)>,
) -> (u64, u64, HashMap<String, Book<I>>) {
    let mut books: HashMap<String, Book<I>> = HashMap::new();
    let (mut snapshots, mut applied) = (0, 0);
    for (n, line) in lines.iter().enumerate() {
        if line.get("reconnect").is_some() {
            books.values_mut().for_each(Book::reset);
            continue;
        }
        let Some(msg) = frame(line) else { continue };
        let Some((key, is_snapshot, bids, asks, marks)) = parse(&msg) else {
            continue;
        };
        let book = books.entry(key.clone()).or_insert_with(&mut new_book);
        let n = n as i64;
        let outcome = if is_snapshot {
            snapshots += 1;
            book.apply_snapshot(&snapshot(&bids, &asks, marks, n))
        } else {
            book.apply_delta(&delta(&bids, &asks, marks, n))
        };
        match outcome {
            Outcome::Applied { .. } => applied += 1,
            Outcome::Ignored => {}
            Outcome::Resubscribe(reason) => panic!("{key} line {n}: book invalid: {reason:?}"),
        }
    }
    (snapshots, applied, books)
}

#[test]
fn kraken_checksums_match_on_real_updates() {
    type Rule = ChecksumRule<fn(&BookView<'_>, &mut Vec<u8>) -> u32>;
    for (name, lines) in recordings("kraken") {
        let (snapshots, applied, books) = run(
            &lines,
            || -> Book<Rule> {
                let compute: fn(&BookView<'_>, &mut Vec<u8>) -> u32 = kraken_checksum;
                Book::new(
                    ChecksumRule::new(compute),
                    Config {
                        max_depth: Some(10),
                        ..Config::default()
                    },
                )
            },
            |msg| {
                if msg["channel"] != "book" {
                    return None;
                }
                let data = &msg["data"][0];
                let side = |v: &Value| pairs(v, |l| &l["price"], |l| &l["qty"]);
                let marks = Marks {
                    checksum: Some(data["checksum"].as_u64().unwrap() as u32),
                    ..Marks::default()
                };
                Some((
                    data["symbol"].as_str().unwrap().to_string(),
                    msg["type"] == "snapshot",
                    side(&data["bids"]),
                    side(&data["asks"]),
                    marks,
                ))
            },
        );
        // every message was checked: a mismatch would have panicked above
        assert!(snapshots >= 2, "{name}: {snapshots} snapshots");
        assert!(applied > 100, "{name}: only {applied} messages applied");
        for (symbol, book) in &books {
            assert_eq!(book.state(), State::Live, "{name} {symbol}");
            assert!(book.view().unwrap().bid_count() <= 10);
        }
        eprintln!("kraken {name}: {snapshots} snapshots, {applied} checksummed messages");
    }
}

#[test]
fn okx_sequence_chain_holds_on_real_updates() {
    for (name, lines) in recordings("okx") {
        let (snapshots, applied, books) = run(
            &lines,
            || Book::new(PrevEqualsLast::default(), Config::default()),
            |msg| {
                if msg["arg"]["channel"] != "books" || msg.get("data").is_none() {
                    return None;
                }
                let data = &msg["data"][0];
                let side = |v: &Value| pairs(v, |l| &l[0], |l| &l[1]);
                let prev = data["prevSeqId"].as_i64().unwrap();
                let marks = Marks {
                    seq: Some(data["seqId"].as_u64().unwrap()),
                    prev_seq: u64::try_from(prev).ok(),
                    checksum: None,
                };
                Some((
                    msg["arg"]["instId"].as_str().unwrap().to_string(),
                    msg["action"] == "snapshot",
                    side(&data["bids"]),
                    side(&data["asks"]),
                    marks,
                ))
            },
        );
        assert!(
            snapshots >= 2 && applied > snapshots,
            "{name}: {snapshots} / {applied}"
        );
        for (inst, book) in &books {
            let view = book.view().unwrap();
            assert!(
                view.best_bid().unwrap().price < view.best_ask().unwrap().price,
                "{name} {inst}"
            );
            assert!(
                view.bid_count() > 100,
                "{name} {inst}: 400-level book expected"
            );
        }
        eprintln!("okx {name}: {snapshots} snapshots, {applied} applied");
    }
}

#[test]
fn bybit_update_ids_are_consecutive_on_real_deltas() {
    for (name, lines) in recordings("bybit") {
        let (snapshots, applied, books) = run(
            &lines,
            || Book::new(IncreasingSeq::consecutive(), Config::default()),
            |msg| {
                if !msg["topic"].as_str()?.starts_with("orderbook.1000") {
                    return None;
                }
                let data = &msg["data"];
                let side = |v: &Value| pairs(v, |l| &l[0], |l| &l[1]);
                let marks = Marks {
                    seq: Some(data["u"].as_u64().unwrap()),
                    ..Marks::default()
                };
                Some((
                    msg["topic"].as_str().unwrap().to_string(),
                    msg["type"] == "snapshot",
                    side(&data["b"]),
                    side(&data["a"]),
                    marks,
                ))
            },
        );
        assert!(
            snapshots >= 1 && applied > 10,
            "{name}: {snapshots} / {applied}"
        );
        let mut live = 0;
        for book in books.values() {
            assert_eq!(book.stale(), 0, "{name}");
            // a book that was reset and got no snapshot in the excerpt stays waiting
            if let Some(view) = book.view() {
                assert!(view.best_bid().unwrap().price < view.best_ask().unwrap().price);
                live += 1;
            }
        }
        assert!(live >= 1, "{name}");
        eprintln!("bybit {name}: {snapshots} snapshots, {applied} applied");
    }
}

#[test]
fn deribit_prev_change_id_chain_holds_on_real_changes() {
    for (name, lines) in recordings("deribit") {
        let (snapshots, applied, books) = run(
            &lines,
            || Book::new(PrevEqualsLast::default(), Config::default()),
            |msg| {
                let params = msg.get("params")?;
                if !params["channel"].as_str()?.starts_with("book.") {
                    return None;
                }
                let data = &params["data"];
                // levels are [action, price, amount]; a delete carries amount 0
                let side = |v: &Value| pairs(v, |l| &l[1], |l| &l[2]);
                let marks = Marks {
                    seq: Some(data["change_id"].as_u64().unwrap()),
                    prev_seq: data["prev_change_id"].as_u64(),
                    checksum: None,
                };
                Some((
                    data["instrument_name"].as_str().unwrap().to_string(),
                    data["type"] == "snapshot",
                    side(&data["bids"]),
                    side(&data["asks"]),
                    marks,
                ))
            },
        );
        assert!(
            snapshots >= 2 && applied > snapshots + 10,
            "{name}: {snapshots} / {applied}"
        );
        for book in books.values() {
            let view = book.view().unwrap();
            assert!(view.best_bid().unwrap().price < view.best_ask().unwrap().price);
        }
        eprintln!("deribit {name}: {snapshots} snapshots, {applied} applied");
    }
}

/// The recorded Coinbase book is crossed from its first snapshot (the best bid is above the best ask)
/// and stays so; only the full recording is large enough to check, so this runs with `INGEST_FIXTURES`.
#[test]
fn coinbase_recording_needs_allow_crossed() {
    let Ok(dir) = std::env::var("INGEST_FIXTURES") else {
        return;
    };
    let path = format!("{dir}/coinbase/frames.jsonl");
    if !std::path::Path::new(&path).exists() {
        return;
    }
    let lines = read(&path);
    let parse = |msg: &Value| {
        let kind = msg["type"].as_str()?;
        if kind != "snapshot" && kind != "l2update" {
            return None;
        }
        let (mut bids, mut asks) = (Vec::new(), Vec::new());
        if kind == "snapshot" {
            bids = pairs(&msg["bids"], |l| &l[0], |l| &l[1]);
            asks = pairs(&msg["asks"], |l| &l[0], |l| &l[1]);
        } else {
            for change in msg["changes"].as_array().unwrap() {
                let level = Level::new(num(&change[1]), num(&change[2]));
                if change[0] == "buy" {
                    bids.push(level)
                } else {
                    asks.push(level)
                }
            }
        }
        Some((
            msg["product_id"].as_str().unwrap().to_string(),
            kind == "snapshot",
            bids,
            asks,
            Marks::default(),
        ))
    };
    let (snapshots, applied, books) = run(
        &lines,
        || {
            Book::new(
                NoCheck,
                Config {
                    allow_crossed: true,
                    ..Config::default()
                },
            )
        },
        parse,
    );
    assert!(snapshots >= 2 && applied > 1000);
    let crossed = books.values().filter(|b| {
        let v = b.view().unwrap();
        v.best_bid().unwrap().price >= v.best_ask().unwrap().price
    });
    assert!(
        crossed.count() > 0,
        "the recording is expected to be crossed"
    );
    // and the default config rejects it at the first snapshot
    let mut strict = Book::new(NoCheck, Config::default());
    let first = lines
        .iter()
        .filter_map(frame)
        .find(|m| m["type"] == "snapshot")
        .unwrap();
    let (_, _, bids, asks, marks) = parse(&first).unwrap();
    assert!(matches!(
        strict.apply_snapshot(&snapshot(&bids, &asks, marks, 1)),
        Outcome::Resubscribe(_)
    ));
}

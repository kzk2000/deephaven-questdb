//! Real frames recorded from the venues, replayed through the book with a minimal test-only parser.
//! The committed excerpts (`tests/fixtures/<venue>/book.jsonl`, see `make_excerpts.py`) always run; set
//! `INGEST_FIXTURES=<dir with <venue>/frames.jsonl>` to replay the full recordings too.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
mod common;

use common::*;
use ingest::book::rules::{ChecksumRule, IncreasingSeq, Integrity, NoCheck, PrevEqualsLast};
use ingest::book::{Book, BookView, Config, Outcome, State};
use ingest::decimal::Decimal;
use ingest::events::{Level, Marks};
use ingest::venues::kraken::kraken_checksum;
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
    serde_json::from_str(&quote_decimals(line.get("text")?.as_str()?)).ok()
}

/// The text of the frame with every number that has a fraction or an exponent put in quotes. `serde_json::Value`
/// (as the shipped binary builds it, without `arbitrary_precision`) turns such a number into an `f64` and loses the
/// text the checksums need (`0.00022420`); as a string it stays as the venue sent it. Whole numbers stay numbers.
fn quote_decimals(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len() + 16);
    let (mut i, mut in_string) = (0, false);
    while i < bytes.len() {
        let c = bytes[i];
        if in_string {
            out.push(c);
            if c == b'\\' {
                i += 1;
                if let Some(&next) = bytes.get(i) {
                    out.push(next);
                }
            } else if c == b'"' {
                in_string = false;
            }
            i += 1;
        } else if c == b'"' {
            in_string = true;
            out.push(c);
            i += 1;
        } else if c == b'-' || c.is_ascii_digit() {
            let start = i;
            while i < bytes.len()
                && matches!(bytes[i], b'0'..=b'9' | b'-' | b'+' | b'.' | b'e' | b'E')
            {
                i += 1;
            }
            let token = &bytes[start..i];
            let decimal = token.iter().any(|b| matches!(b, b'.' | b'e' | b'E'));
            if decimal {
                out.push(b'"');
            }
            out.extend_from_slice(token);
            if decimal {
                out.push(b'"');
            }
        } else {
            out.push(c);
            i += 1;
        }
    }
    String::from_utf8(out).unwrap_or_default()
}

fn num(value: &Value) -> Decimal {
    // decimals are strings (see `quote_decimals`), whole numbers are numbers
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
        let n = line
            .get("recv_ns")
            .and_then(Value::as_i64)
            .unwrap_or(n as i64);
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

type Parsed = (String, bool, Vec<Level>, Vec<Level>, Marks);

fn coinbase_parse(msg: &Value) -> Option<Parsed> {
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
}

fn full_recording(venue: &str) -> Option<Vec<Value>> {
    let dir = std::env::var("INGEST_FIXTURES").ok()?;
    let path = format!("{dir}/{venue}/frames.jsonl");
    std::path::Path::new(&path).exists().then(|| read(&path))
}

/// Coinbase during cancel-only maintenance (matching paused): the book is crossed from the first snapshot
/// to the last update. It must give no view, be counted once, and ask for a resubscribe rarely and not in a loop.
#[test]
fn coinbase_maintenance_recording_stays_unpublished_without_a_resubscribe_loop() {
    let Some(lines) = full_recording("coinbase-maintenance") else {
        return;
    };
    let mut books: HashMap<String, Book<NoCheck>> = HashMap::new();
    let (mut requests, mut views, mut first, mut last) = (0, 0, i64::MAX, 0);
    for line in &lines {
        let Some(msg) = frame(line) else { continue };
        let Some((key, is_snapshot, bids, asks, marks)) = coinbase_parse(&msg) else {
            continue;
        };
        let at = line["recv_ns"].as_i64().unwrap();
        (first, last) = (first.min(at), last.max(at));
        let book = books
            .entry(key)
            .or_insert_with(|| Book::new(NoCheck, Config::default()));
        let outcome = if is_snapshot {
            book.apply_snapshot(&snapshot(&bids, &asks, marks, at))
        } else {
            book.apply_delta(&delta(&bids, &asks, marks, at))
        };
        if matches!(outcome, Outcome::Resubscribe(_)) {
            requests += 1;
        }
        // the harness is the transport: it answers a request by waiting for the next snapshot
        views += usize::from(book.view().is_some());
    }
    let seconds = (last - first) / 1_000_000_000;
    assert_eq!(views, 0, "a crossed book must never be published");
    assert!(
        books
            .values()
            .all(|b| b.crossed_episodes() == 1 && b.state() != State::Live)
    );
    assert!(requests >= 1, "no request in {seconds} s of crossed book");
    assert!(
        requests as i64 <= 2 * (seconds / 60 + 1),
        "{requests} requests in {seconds} s"
    );
    eprintln!("coinbase-maintenance: {requests} resubscribe requests in {seconds} s, 0 views");
}

/// Share of the snapshot's levels that the rebuilt book has with the same size, per side, at each
/// resubscribe (a snapshot of a book that already had one). `strip_deletes` drops the size-0 levels
/// of every delta before the book sees them: the mutation that this proof must notice.
fn resubscribe_shares<I: Integrity>(
    lines: &[Value],
    mut new_book: impl FnMut() -> Book<I>,
    mut parse: impl FnMut(&Value) -> Option<Parsed>,
    strip_deletes: bool,
) -> Vec<(String, f64)> {
    let mut books: HashMap<String, Book<I>> = HashMap::new();
    let mut shares = Vec::new();
    for line in lines {
        let Some(msg) = frame(line) else { continue };
        let Some((key, is_snapshot, mut bids, mut asks, marks)) = parse(&msg) else {
            continue;
        };
        let at = line["recv_ns"].as_i64().unwrap();
        let book = books.entry(key.clone()).or_insert_with(&mut new_book);
        if is_snapshot {
            if book.state() != State::WaitingSnapshot && book.last_change().is_some() {
                let ours = book.inspect();
                let share = |theirs: &[Level], ours: Vec<&Level>| {
                    let live: Vec<_> = theirs.iter().filter(|l| !l.size.is_zero()).collect();
                    let same = live
                        .iter()
                        .filter(|t| ours.iter().any(|o| o.price == t.price && o.size == t.size))
                        .count();
                    same as f64 / live.len().max(ours.len()) as f64
                };
                let bid = share(&bids, ours.bids_best_first().collect());
                let ask = share(&asks, ours.asks_best_first().collect());
                shares.push((format!("{key} bids"), bid));
                shares.push((format!("{key} asks"), ask));
            }
            book.apply_snapshot(&snapshot(&bids, &asks, marks, at));
        } else {
            if strip_deletes {
                bids.retain(|l| !l.size.is_zero());
                asks.retain(|l| !l.size.is_zero());
            }
            book.apply_delta(&delta(&bids, &asks, marks, at));
        }
    }
    shares
}

fn assert_share_proof(
    name: &str,
    shares: Vec<(String, f64)>,
    strip: Vec<(String, f64)>,
    floor: f64,
) {
    assert!(shares.len() >= 4, "{name}: {} comparisons", shares.len());
    let worst = shares.iter().map(|s| s.1).fold(1.0, f64::min);
    let worst_broken = strip.iter().map(|s| s.1).fold(1.0, f64::min);
    eprintln!(
        "{name}: rebuilt book vs resubscribe snapshot, worst share {worst:.4} (without deletes {worst_broken:.4})"
    );
    for (what, share) in &shares {
        assert!(*share >= floor, "{name} {what}: {share:.4} < {floor}");
    }
    assert!(
        worst_broken < floor,
        "{name}: losing deletes is not noticed ({worst_broken:.4})"
    );
}

#[test]
fn coinbase_rebuilt_book_matches_the_snapshot_after_a_resubscribe() {
    let Some(lines) = full_recording("coinbase") else {
        return;
    };
    let new = || Book::new(NoCheck, Config::default());
    let shares = resubscribe_shares(&lines, new, coinbase_parse, false);
    let broken = resubscribe_shares(&lines, new, coinbase_parse, true);
    assert_share_proof("coinbase", shares, broken, 0.995);
}

#[test]
fn deribit_rebuilt_book_matches_the_snapshot_after_a_resubscribe() {
    let Some(lines) = full_recording("deribit") else {
        return;
    };
    let parse = |msg: &Value| -> Option<Parsed> {
        let params = msg.get("params")?;
        if !params["channel"].as_str()?.starts_with("book.") {
            return None;
        }
        let data = &params["data"];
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
    };
    // the venue's own rule is off here: the proof is that the levels agree, not the ids
    let new = || Book::new(NoCheck, Config::default());
    let shares = resubscribe_shares(&lines, new, parse, false);
    let broken = resubscribe_shares(&lines, new, parse, true);
    assert_share_proof("deribit", shares, broken, 0.99);
}

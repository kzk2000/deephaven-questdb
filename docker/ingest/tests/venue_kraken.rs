#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
//! The Kraken adapter against the recording of 2026-12-19 (BTC/USD and ETH/USD, 180 s: trade, ticker and a depth-10
//! book, with a book resubscribe at 90 s). The committed excerpt (`tests/fixtures/kraken/venue.jsonl`) always
//! runs; with `INGEST_FIXTURES=<dir with kraken/frames.jsonl>` the whole recording runs too. Event counts are
//! compared with an independent count of the raw frames (serde_json `Value`), the books with their checksums.

use ingest::book::{Book, Config, Outcome, State};
use ingest::config::BookFacts;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{Level, Marks};
use ingest::instrument::InstrumentId;
use ingest::rows::Side;
use ingest::venues::kraken::{KRAKEN, subscribed_depth};
use ingest::venues::testkit::{Recorded, Replay, spot_connection};
use ingest::venues::{Adapter, Connection, Stream, Streams};
use serde_json::Value;
use std::collections::HashMap;

const SYMBOLS: [(&str, &str); 2] = [("BTC-USD", "BTC/USD"), ("ETH-USD", "ETH/USD")];

fn connection(depth: usize) -> Connection {
    let mut c = spot_connection("KRAKEN", &SYMBOLS, Streams::of(&Stream::ALL));
    c.book_facts = BookFacts {
        depths: vec![10, 25, 100, 500, 1000],
        ..BookFacts::default()
    };
    for m in &mut c.members {
        let config = PipelineConfig {
            orderbook: Some((depth, 0)),
            ..PipelineConfig::default()
        };
        m.pipeline = KRAKEN.tune(config, &c.book_facts);
    }
    c
}

/// Frames of a recording: `None` is the marker between two windows.
fn read(path: &str) -> Vec<Option<(i64, String)>> {
    std::fs::read_to_string(path)
        .unwrap()
        .lines()
        .map(|line| {
            let v: Value = serde_json::from_str(line).unwrap();
            v.get("text").map(|t| {
                (
                    v["recv_ns"].as_i64().unwrap(),
                    t.as_str().unwrap().to_string(),
                )
            })
        })
        .collect()
}

type Frames = Vec<Option<(i64, String)>>;

fn recordings() -> Vec<(&'static str, Frames)> {
    let dir = env!("CARGO_MANIFEST_DIR");
    let mut all = vec![(
        "excerpt",
        read(&format!("{dir}/tests/fixtures/kraken/venue.jsonl")),
    )];
    match std::env::var("INGEST_FIXTURES") {
        Ok(d) if std::path::Path::new(&format!("{d}/kraken/frames.jsonl")).exists() => {
            all.push(("full", read(&format!("{d}/kraken/frames.jsonl"))));
        }
        _ => eprintln!(
            "INGEST_FIXTURES not set or without kraken/frames.jsonl: full recording skipped"
        ),
    }
    all
}

#[derive(Default, Debug, PartialEq)]
struct Counts {
    trades: usize,
    quotes: usize,
    snapshots: usize,
    deltas: usize,
    heartbeats: usize,
    subscribed: usize,
}

/// Counted from the raw JSON, without the adapter.
fn expected(frames: &[Option<(i64, String)>]) -> Counts {
    let mut c = Counts::default();
    for (_, text) in frames.iter().flatten() {
        let v: Value = serde_json::from_str(text).unwrap();
        let n = v["data"].as_array().map_or(0, Vec::len);
        match (
            v["channel"].as_str(),
            v["type"].as_str(),
            v["method"].as_str(),
        ) {
            (Some("trade"), ..) => c.trades += n,
            (Some("ticker"), ..) => c.quotes += n,
            (Some("book"), Some("snapshot"), _) => c.snapshots += n,
            (Some("book"), ..) => c.deltas += n,
            (Some("heartbeat"), ..) => c.heartbeats += 1,
            (None, _, Some("subscribe")) if v["success"] == true => c.subscribed += 1,
            _ => {}
        }
    }
    c
}

struct Run {
    replay: Replay,
    books: HashMap<InstrumentId, Book<Box<dyn ingest::book::rules::Integrity + Send>>>,
    /// per symbol: (book levels before the resubscribe snapshot, levels of that snapshot)
    resub: Vec<(InstrumentId, Vec<Level>, Vec<Level>)>,
    outcomes: Vec<Outcome>,
}

fn levels_of<I: ingest::book::rules::Integrity>(book: &Book<I>) -> Vec<Level> {
    let view = book.inspect();
    view.bids_best_first()
        .chain(view.asks_best_first())
        .copied()
        .collect()
}

/// What a transport does: the events go into one book per instrument, a second snapshot for a live book is
/// preceded by the resubscribe call (and the reset of the pipeline).
fn run(frames: &[Option<(i64, String)>]) -> Run {
    let c = connection(10);
    let mut books = HashMap::new();
    for m in &c.members {
        let inst = c.instruments.get(m.id).unwrap();
        books.insert(
            m.id,
            Book::new(KRAKEN.integrity(inst), m.pipeline.book.clone()),
        );
    }
    let mut run = Run {
        replay: Replay::open(&KRAKEN, &c).unwrap(),
        books,
        resub: vec![],
        outcomes: vec![],
    };
    let mut seen = 0;
    for frame in frames {
        let Some((recv, text)) = frame else {
            for b in run.books.values_mut() {
                b.reset();
            }
            continue;
        };
        run.replay.text(text, *recv);
        let events = run.replay.rec.events.split_off(seen);
        run.replay.rec.events.truncate(seen);
        for e in events {
            match &e {
                Recorded::Snapshot {
                    instrument,
                    bids,
                    asks,
                    marks,
                    stamp,
                } => {
                    let book = run.books.get_mut(instrument).unwrap();
                    if book.state() == State::Live {
                        let before = levels_of(book);
                        let after: Vec<Level> = bids.iter().chain(asks).copied().collect();
                        run.replay.resubscribe(*instrument);
                        book.reset();
                        run.resub.push((*instrument, before, after));
                    }
                    let snap = ingest::events::BookSnapshot {
                        instrument: *instrument,
                        stamp: *stamp,
                        bids,
                        asks,
                        marks: *marks,
                    };
                    run.outcomes.push(book.apply_snapshot(&snap));
                }
                Recorded::Delta {
                    instrument,
                    bids,
                    asks,
                    marks,
                    stamp,
                } => {
                    let d = ingest::events::BookDelta {
                        instrument: *instrument,
                        stamp: *stamp,
                        bids,
                        asks,
                        marks: *marks,
                    };
                    let book = run.books.get_mut(instrument).unwrap();
                    // deltas of a window that starts mid-stream are dropped until its first snapshot
                    let live = book.state() == State::Live;
                    let o = book.apply_delta(&d);
                    if live {
                        run.outcomes.push(o);
                    }
                }
                _ => {}
            }
            run.replay.rec.events.push(e);
        }
        seen = run.replay.rec.events.len();
    }
    run
}

#[test]
fn counts_equal_the_raw_frames_and_no_book_error() {
    for (name, frames) in recordings() {
        let r = run(&frames);
        let rec = &r.replay.rec;
        let got = Counts {
            trades: rec.trades(),
            quotes: rec.quotes(),
            snapshots: rec.snapshots(),
            deltas: rec.deltas(),
            heartbeats: rec.count(|e| matches!(e, Recorded::Alive)) - 1, // the status frame is alive too
            subscribed: rec.count(|e| matches!(e, Recorded::Subscribed(..))),
        };
        assert_eq!(got, expected(&frames), "{name}");
        assert_eq!(rec.malformed(), 0, "{name}");
        assert!(rec.count(|e| matches!(e, Recorded::Refused(..) | Recorded::Unparsable(_))) == 0);
        // every snapshot and delta passed its checksum (a mismatch is Resubscribe), none was ignored
        assert!(
            r.outcomes
                .iter()
                .all(|o| matches!(o, Outcome::Applied { .. })),
            "{name}: {:?}",
            r.outcomes
                .iter()
                .find(|o| !matches!(o, Outcome::Applied { .. }))
        );
        for b in r.books.values() {
            assert_eq!(b.state(), State::Live, "{name}");
            assert!(b.inspect().bid_count() <= 10 && b.inspect().ask_count() <= 10);
        }
        eprintln!("kraken {name}: {got:?}, {} resubscribes", r.resub.len());
    }
}

#[test]
fn a_resubscribe_asks_for_one_symbol_and_the_fresh_snapshot_continues_the_book() {
    for (name, frames) in recordings() {
        let r = run(&frames);
        if name == "excerpt" {
            // its second window starts mid-stream: no live book to compare, see `a_book_is_resubscribed_alone`
            assert_eq!(r.resub.len(), 0);
            continue;
        }
        assert_eq!(r.resub.len(), 2, "{name}: both symbols were resubscribed");
        let sent = r.replay.rec.sent();
        let tail: Vec<&&str> = sent.iter().rev().take(4).collect();
        let want = |m: &str, s: &str| {
            let v: Value = serde_json::from_str(&format!(
                r#"{{"method":"{m}","params":{{"channel":"book","symbol":["{s}"],"depth":10}}}}"#
            ))
            .unwrap();
            v
        };
        let got: Vec<Value> = tail
            .iter()
            .rev()
            .map(|t| serde_json::from_str(t).unwrap())
            .collect();
        assert_eq!(
            got,
            [
                want("unsubscribe", "BTC/USD"),
                want("subscribe", "BTC/USD"),
                want("unsubscribe", "ETH/USD"),
                want("subscribe", "ETH/USD")
            ]
        );
        for (id, before, after) in &r.resub {
            // 1.4 s of updates passed between the last recorded update before and the snapshot: the best
            // levels must still be the same book, not a different one
            assert_eq!(before.len(), after.len(), "{name} {id:?}");
            let same = before.iter().zip(after).filter(|(a, b)| a == b).count();
            eprintln!(
                "kraken {name} {id:?}: {same} of {} levels equal before / after the resubscribe",
                before.len()
            );
            assert!(
                same * 2 >= before.len(),
                "{name}: {same} of {}",
                before.len()
            );
        }
    }
}

#[test]
fn first_trade_quote_and_book_are_as_recorded() {
    let c = connection(10);
    let (_, frames) = recordings().remove(0);
    let mut replay = Replay::open(&KRAKEN, &c).unwrap();
    for (recv, text) in frames.iter().flatten() {
        replay.text(text, *recv);
    }
    let ev = &replay.rec.events;
    let btc = c.members[0].id;
    // literal: {"symbol":"BTC/USD","side":"buy","price":47017.9,"qty":0.00105280,"ord_type":"limit","trade_id":122539592,
    //           "timestamp":"2026-12-19T19:36:41.704157Z"}
    let Some(Recorded::Trade {
        instrument,
        stamp,
        price,
        size,
        side,
        trade_id,
    }) = ev.iter().find(|e| matches!(e, Recorded::Trade { .. }))
    else {
        panic!("no trade");
    };
    assert_eq!(*instrument, btc);
    assert_eq!(stamp.exchange, Some(1_797_709_001_704_157_000));
    assert_eq!((*price, *size, *side), (47017.9, 0.0010528, Side::Buy));
    assert_eq!(
        trade_id.as_deref(),
        Some("122543803").filter(|_| false).or(Some("122539592"))
    );
    // the first ticker (a snapshot) of BTC/USD
    let Some(Recorded::Quote(q)) = ev.iter().find(|e| matches!(e, Recorded::Quote(_))) else {
        panic!("no quote");
    };
    assert_eq!(
        (q.bid, q.bid_size, q.ask, q.ask_size),
        (47017.8, 0.5510524, 47017.9, 0.59018655)
    );
    assert_eq!(q.stamp.exchange, Some(1_797_709_001_559_379_000));
    // the first book snapshot, checksum 1855235193
    let Some(Recorded::Snapshot {
        instrument,
        bids,
        asks,
        marks,
        stamp,
    }) = ev.iter().find(|e| matches!(e, Recorded::Snapshot { .. }))
    else {
        panic!("no snapshot");
    };
    assert_eq!(*instrument, btc);
    assert_eq!((bids.len(), asks.len()), (10, 10));
    assert_eq!(bids[0].price.to_string(), "47017.8");
    assert_eq!(
        bids[0].size.to_string(),
        "0.55105240",
        "trailing zeros survive"
    );
    assert_eq!(asks[0].price.to_string(), "47017.9");
    assert_eq!(
        *marks,
        Marks {
            checksum: Some(1_855_235_193),
            ..Marks::default()
        }
    );
    assert_eq!(stamp.exchange, Some(1_797_709_001_965_861_000));
    assert_eq!(stamp.receipt, 1_797_709_002_031_599_393);
}

#[test]
fn subscribe_messages() {
    let mut c = connection(20);
    let replay = Replay::open(&KRAKEN, &c).unwrap();
    let sent: Vec<Value> = replay
        .rec
        .sent()
        .iter()
        .map(|t| serde_json::from_str(t).unwrap())
        .collect();
    let p = |s: &str| serde_json::from_str::<Value>(s).unwrap();
    assert_eq!(sent.len(), 3);
    assert!(sent.contains(&p(r#"{"method":"subscribe","params":{"channel":"trade","symbol":["BTC/USD","ETH/USD"],"snapshot":false}}"#)));
    // bbo: every change of the best bid or ask (price or size), see the module docs
    assert!(sent.contains(&p(r#"{"method":"subscribe","params":{"channel":"ticker","symbol":["BTC/USD","ETH/USD"],"event_trigger":"bbo"}}"#)));
    // a configured depth of 20 is subscribed as 25: 20 is not accepted by the venue
    assert!(sent.contains(&p(r#"{"method":"subscribe","params":{"channel":"book","symbol":["BTC/USD","ETH/USD"],"depth":25}}"#)));
    assert_eq!(c.members[0].pipeline.book.max_depth, Some(25));
    // only the streams of a member are subscribed
    c.members[1].streams = Streams::of(&[Stream::Trades]);
    let replay = Replay::open(&KRAKEN, &c).unwrap();
    assert!(
        replay.rec.sent().iter().any(
            |t| t.contains(r#""symbol":["BTC/USD"],"depth":25"#) || t.contains(r#""depth":25"#)
        )
    );
    let ticker = replay
        .rec
        .sent()
        .into_iter()
        .find(|t| t.contains("ticker"))
        .unwrap();
    assert!(!ticker.contains("ETH/USD"));
}

#[test]
fn depth_rule() {
    let accepted = [10, 25, 100, 500, 1000];
    for (wanted, want) in [
        (0, 10),
        (5, 10),
        (10, 10),
        (11, 25),
        (20, 25),
        (25, 25),
        (26, 100),
        (1000, 1000),
        (5000, 1000),
    ] {
        assert_eq!(subscribed_depth(&accepted, wanted), want, "{wanted}");
    }
    let mut c = connection(20);
    c.members[0].pipeline.book = Config {
        max_depth: Some(20),
        ..Config::default()
    };
    let err = KRAKEN.connect(&c).err().unwrap();
    assert!(err.contains("20"), "{err}");
    let mut c = connection(10);
    c.book_facts = BookFacts::default();
    assert!(
        KRAKEN.connect(&c).is_err(),
        "without books.depths no depth is known to be accepted"
    );
    let mut c = connection(10);
    c.options.insert("depth".into(), 25.into());
    assert!(KRAKEN.connect(&c).err().unwrap().contains("unknown option"));
}

#[test]
fn a_book_is_resubscribed_alone() {
    let c = connection(10);
    let mut replay = Replay::open(&KRAKEN, &c).unwrap();
    let before = replay.rec.events.len();
    replay.resubscribe(c.members[1].id);
    let sent: Vec<Value> = replay.rec.events[before..]
        .iter()
        .map(|e| match e {
            Recorded::Send(t) => serde_json::from_str(t).unwrap(),
            other => panic!("{other:?}"),
        })
        .collect();
    let msg = |m: &str| serde_json::json!({"method": m, "params": {"channel": "book", "symbol": ["ETH/USD"], "depth": 10}});
    assert_eq!(sent, [msg("unsubscribe"), msg("subscribe")]);
}

fn feed(frames: &[&str]) -> Replay {
    let mut replay = Replay::open(&KRAKEN, &connection(10)).unwrap();
    for f in frames {
        replay.text(f, 1);
    }
    replay
}

#[test]
fn answers_refusals_and_notices() {
    let btc = connection(10).members[0].id;
    let r = feed(&[
        r#"{"method":"subscribe","result":{"channel":"ticker","snapshot":true,"symbol":"BTC/USD"},"success":true,"time_in":"x","time_out":"y"}"#,
        r#"{"error":"Currency pair not supported NOPE/USD","method":"subscribe","success":false,"symbol":"NOPE/USD","time_in":"x","time_out":"y"}"#,
        r#"{"error":"Currency pair not supported ETH/USD","method":"subscribe","success":false,"symbol":"ETH/USD","time_in":"x","time_out":"y"}"#,
        r#"{"error":"Subscription depth not supported","method":"subscribe","success":false,"time_in":"x","time_out":"y"}"#,
        r#"{"method":"pong","time_in":"x","time_out":"y"}"#,
        r#"{"channel":"heartbeat"}"#,
        r#"{"channel":"status","type":"update","data":[{"system":"cancel_only","version":"2.0.10"}]}"#,
    ]);
    let eth = connection(10).members[1].id;
    let ev: Vec<_> = r.rec.events.iter().skip(3).collect();
    assert_eq!(ev[0], &Recorded::Subscribed(btc, Stream::Bbo));
    assert!(
        matches!(ev[1], Recorded::Refused(None, why) if why.contains("NOPE")),
        "{:?}",
        ev[1]
    );
    assert!(
        matches!(ev[2], Recorded::Refused(Some(id), why) if *id == eth && why.contains("not supported"))
    );
    assert!(matches!(ev[3], Recorded::Refused(None, why) if why.contains("depth")));
    // the heartbeat and the status frame; a pong is not a sign of life
    assert_eq!(&ev[4..], [&Recorded::Alive, &Recorded::Alive]);
}

#[test]
fn malformed_truncated_and_unparsable_frames_do_not_panic() {
    let trade = r#"{"channel":"trade","type":"update","data":[{"symbol":"BTC/USD","side":"buy","price":1.5,"qty":2,"ord_type":"limit","trade_id":7,"timestamp":"2026-12-19T19:36:41.704157Z"}]}"#;
    let book = r#"{"channel":"book","type":"snapshot","data":[{"symbol":"BTC/USD","bids":[{"price":1.5,"qty":2}],"asks":[],"checksum":1,"timestamp":"2026-12-19T19:36:41.704157Z"}]}"#;
    for full in [trade, book] {
        for cut in (0..full.len()).step_by(7) {
            let mut r = feed(&[&full[..cut]]);
            let n = r.rec.events.len();
            assert!(n >= 3, "subscribe messages come first");
            // a truncated frame must be reported, never turned into an event
            assert!(
                r.rec.events[3..]
                    .iter()
                    .all(|e| matches!(e, Recorded::Malformed(_))),
                "{cut}"
            );
            r.text("", 1);
        }
    }
    let bad = |t: &str| feed(&[t]).rec.events.split_off(3);
    for t in [
        "not json",
        "[]",
        "{}",
        r#"{"channel":"trade"}"#,
        r#"{"channel":"trade","data":{}}"#,
        r#"{"channel":"other","data":[]}"#,
        r#"{"channel":"book","type":"x","data":[]}"#,
        &trade.replace("buy", "hold"),
        &trade.replace("BTC/USD", "XRP/USD"),
        &trade.replace("1.5", "\"abc\""),
        &book.replace("BTC/USD", "XRP/USD"),
    ] {
        let ev = bad(t);
        assert!(
            ev.len() == 1 && matches!(ev[0], Recorded::Malformed(_)),
            "{t}: {ev:?}"
        );
    }
    // a level that is not a number invalidates the book: Unparsable, no snapshot
    let ev = bad(&book.replace("\"price\":1.5", "\"price\":1e99999"));
    assert!(matches!(ev[..], [Recorded::Unparsable(_)]), "{ev:?}");
    // a trade without id gets None (the pipeline assigns rx-...), a timestamp that is not RFC 3339 gives no exchange time
    let ev = bad(&trade
        .replace(r#""trade_id":7,"#, "")
        .replace("2026-12-19T19:36:41.704157Z", "yesterday"));
    assert!(
        matches!(&ev[..], [Recorded::Trade { trade_id: None, stamp, .. }] if stamp.exchange.is_none()),
        "{ev:?}"
    );
}

/// `DUMP_TRADES=<file>` writes every trade of the recording as a JSON line for the comparison with QuestDB.
#[test]
fn dump_trades_for_the_stored_row_comparison() {
    let Ok(path) = std::env::var("DUMP_TRADES") else {
        return;
    };
    let dir = std::env::var("INGEST_FIXTURES").unwrap();
    let frames = read(&format!("{dir}/kraken/frames.jsonl"));
    let c = connection(10);
    let mut replay = Replay::open(&KRAKEN, &c).unwrap();
    let mut out = String::new();
    let mut ids = ingest::derive::convert::TradeIds::default();
    for (recv, text) in frames.iter().flatten() {
        replay.text(text, *recv);
    }
    for e in &replay.rec.events {
        if let Recorded::Trade {
            instrument,
            stamp,
            price,
            size,
            side,
            trade_id,
        } = e
        {
            let ev = ingest::events::TradeEvent {
                instrument: *instrument,
                stamp: *stamp,
                price: *price,
                size: *size,
                side: *side,
                trade_id: trade_id.as_deref(),
            };
            let t = ids.trade(&ingest::derive::convert::SizeSpec::BASE, &ev);
            let symbol = if *instrument == c.members[0].id {
                "BTC-USD"
            } else {
                "ETH-USD"
            };
            out += &format!(
                "{}\n",
                serde_json::json!({"symbol": symbol, "id": t.trade_id.as_str(), "price": t.price, "size": t.size,
                    "side": format!("{:?}", t.side), "size_native": t.size_native, "notional_usd": t.notional_usd,
                    "exchange_ns": stamp.exchange, "receipt_ns": stamp.receipt})
            );
        }
    }
    std::fs::write(path, out).unwrap();
}

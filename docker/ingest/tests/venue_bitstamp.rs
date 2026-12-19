#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
//! The Bitstamp adapter against the recording of 2026-12-19 (BTC/USD, 180 s: live_trades, order_book snapshots of
//! 100 levels, a resubscribe of the book at 90 s). The committed excerpt (`tests/fixtures/bitstamp/venue.jsonl`)
//! always runs; `INGEST_FIXTURES=<dir with bitstamp/frames.jsonl>` adds the whole recording. Event counts are
//! compared with an independent count of the raw frames (serde_json `Value`).

use ingest::book::{Book, Config, Outcome, State};
use ingest::events::{BookSnapshot, Level, Marks};
use ingest::rows::Side;
use ingest::venues::bitstamp::BITSTAMP;
use ingest::venues::testkit::{Recorded, Replay, spot_connection};
use ingest::venues::{Adapter, Connection, Stream, Streams};
use serde_json::Value;

fn connection() -> Connection {
    spot_connection(
        "BITSTAMP",
        &[("BTC-USD", "btcusd"), ("ETH-USD", "ethusd")],
        Streams::of(&[Stream::Trades, Stream::Books]),
    )
}

type Frames = Vec<(i64, String)>;

fn read(path: &str) -> Frames {
    std::fs::read_to_string(path)
        .unwrap()
        .lines()
        .map(|line| {
            let v: Value = serde_json::from_str(line).unwrap();
            (
                v["recv_ns"].as_i64().unwrap(),
                v["text"].as_str().unwrap().to_string(),
            )
        })
        // the recorder also subscribed to diff_order_book_, which the adapter does not use
        .filter(|(_, t)| !t.contains("diff_order_book"))
        .collect()
}

fn recordings() -> Vec<(&'static str, Frames)> {
    let dir = env!("CARGO_MANIFEST_DIR");
    let mut all = vec![(
        "excerpt",
        read(&format!("{dir}/tests/fixtures/bitstamp/venue.jsonl")),
    )];
    match std::env::var("INGEST_FIXTURES") {
        Ok(d) if std::path::Path::new(&format!("{d}/bitstamp/frames.jsonl")).exists() => {
            all.push(("full", read(&format!("{d}/bitstamp/frames.jsonl"))));
        }
        _ => eprintln!(
            "INGEST_FIXTURES not set or without bitstamp/frames.jsonl: full recording skipped"
        ),
    }
    all
}

/// (trades, books, subscription answers) counted from the raw JSON, without the adapter.
fn expected(frames: &Frames) -> (usize, usize, usize) {
    let (mut t, mut b, mut s) = (0, 0, 0);
    for (_, text) in frames {
        let v: Value = serde_json::from_str(text).unwrap();
        match v["event"].as_str() {
            Some("trade") => t += 1,
            Some("data") => b += 1,
            Some("bts:subscription_succeeded") => s += 1,
            _ => {}
        }
    }
    (t, b, s)
}

#[test]
fn counts_equal_the_raw_frames_and_the_book_follows_the_snapshots() {
    for (name, frames) in recordings() {
        let c = connection();
        let id = c.members[0].id;
        let mut replay = Replay::open(&BITSTAMP, &c).unwrap();
        let mut book = Book::new(
            BITSTAMP.integrity(c.instruments.get(id).unwrap()),
            Config::default(),
        );
        let mut seen = 0;
        let mut resubscribed = 0;
        for (recv, text) in &frames {
            if text.contains("bts:unsubscription_succeeded") {
                // what the transport does after asking for the resubscribe: the pipeline is reset
                replay.resubscribe(id);
                book.reset();
                resubscribed += 1;
            }
            replay.text(text, *recv);
            for e in &replay.rec.events[seen..] {
                if let Recorded::Snapshot {
                    instrument,
                    bids,
                    asks,
                    marks,
                    stamp,
                } = e
                {
                    assert_eq!(*instrument, id);
                    let snap = BookSnapshot {
                        instrument: id,
                        stamp: *stamp,
                        bids,
                        asks,
                        marks: *marks,
                    };
                    assert!(
                        matches!(book.apply_snapshot(&snap), Outcome::Applied { .. }),
                        "{name}"
                    );
                    // the book is exactly the 100 levels of the snapshot, best first, also right after a resubscribe
                    let view = book.view().unwrap();
                    let got: Vec<Level> = view.bids_best_first().copied().collect();
                    let mut want = bids.clone();
                    want.sort_by_key(|l| std::cmp::Reverse(l.price));
                    assert_eq!(got, want, "{name}");
                    assert_eq!((view.bid_count(), view.ask_count()), (100, 100));
                }
            }
            seen = replay.rec.events.len();
        }
        let rec = &replay.rec;
        let (trades, books, subs) = expected(&frames);
        assert_eq!((rec.trades(), rec.snapshots()), (trades, books), "{name}");
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Subscribed(..))),
            subs,
            "{name}"
        );
        assert_eq!(rec.malformed(), 0, "{name}");
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Unparsable(_) | Recorded::Refused(..))),
            0
        );
        assert_eq!(resubscribed, 1);
        assert_eq!(book.state(), State::Live);
        eprintln!("bitstamp {name}: {trades} trades, {books} book snapshots, {subs} acks");
    }
}

#[test]
fn first_trade_and_book_are_as_recorded() {
    let c = connection();
    let mut replay = Replay::open(&BITSTAMP, &c).unwrap();
    let (_, frames) = recordings().remove(0);
    for (recv, text) in &frames {
        replay.text(text, *recv);
    }
    let ev = &replay.rec.events;
    // {"id":707705729,"amount_str":"0.00010737","price_str":"47023.35","type":0,"microtimestamp":"1797709006599000"}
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
    assert_eq!(*instrument, c.members[0].id);
    assert_eq!(stamp.exchange, Some(1_797_709_006_599_000_000));
    assert_eq!((*price, *size, *side), (47023.35, 0.00010737, Side::Buy));
    assert_eq!(trade_id.as_deref(), Some("707705729"));
    // the next trade has type 1: a sell
    let sides: Vec<Side> = ev
        .iter()
        .filter_map(|e| match e {
            Recorded::Trade { side, .. } => Some(*side),
            _ => None,
        })
        .collect();
    assert_eq!(&sides[..3], [Side::Buy, Side::Sell, Side::Buy]);
    let Some(Recorded::Snapshot {
        bids,
        asks,
        marks,
        stamp,
        ..
    }) = ev.iter().find(|e| matches!(e, Recorded::Snapshot { .. }))
    else {
        panic!("no snapshot");
    };
    assert_eq!((bids.len(), asks.len()), (100, 100));
    assert_eq!(bids[0].price.to_string(), "47023.34");
    assert_eq!(bids[0].size.to_string(), "0.31052597");
    assert_eq!(*marks, Marks::default());
    assert_eq!(stamp.exchange, Some(1_797_709_001_672_591_000));
}

#[test]
fn subscribe_resubscribe_and_options() {
    let mut c = connection();
    let mut replay = Replay::open(&BITSTAMP, &c).unwrap();
    let json = |t: &str| serde_json::from_str::<Value>(t).unwrap();
    let sent: Vec<Value> = replay.rec.sent().into_iter().map(json).collect();
    let sub = |m: &str, ch: &str| serde_json::json!({"event": m, "data": {"channel": ch}});
    assert_eq!(
        sent,
        [
            sub("bts:subscribe", "live_trades_btcusd"),
            sub("bts:subscribe", "order_book_btcusd"),
            sub("bts:subscribe", "live_trades_ethusd"),
            sub("bts:subscribe", "order_book_ethusd"),
        ]
    );
    let before = replay.rec.events.len();
    replay.resubscribe(c.members[1].id);
    let sent: Vec<Value> = replay.rec.sent().into_iter().skip(4).map(json).collect();
    assert_eq!(before + 2, replay.rec.events.len());
    assert_eq!(
        sent,
        [
            sub("bts:unsubscribe", "order_book_ethusd"),
            sub("bts:subscribe", "order_book_ethusd")
        ]
    );
    // only the streams of a member
    c.members[1].streams = Streams::of(&[Stream::Trades]);
    assert_eq!(Replay::open(&BITSTAMP, &c).unwrap().rec.sent().len(), 3);
    // no bbo, no options
    c.members[0].streams = Streams::of(&[Stream::Bbo]);
    assert!(BITSTAMP.connect(&c).err().unwrap().contains("bbo"));
    let mut c = connection();
    c.options.insert("x".into(), 1.into());
    assert!(
        BITSTAMP
            .connect(&c)
            .err()
            .unwrap()
            .contains("unknown option")
    );
    assert_eq!(
        BITSTAMP.streams(),
        Streams::of(&[Stream::Trades, Stream::Books])
    );
}

fn feed(frames: &[&str]) -> Vec<Recorded> {
    let mut replay = Replay::open(&BITSTAMP, &connection()).unwrap();
    for f in frames {
        replay.text(f, 1);
    }
    replay.rec.events.split_off(4)
}

#[test]
fn answers_errors_and_reconnect_requests() {
    let id = connection().members[0].id;
    let ev = feed(&[
        r#"{"event":"bts:subscription_succeeded","channel":"live_trades_btcusd","data":{}}"#,
        r#"{"event":"bts:subscription_succeeded","channel":"order_book_ethusd","data":{}}"#,
        r#"{"event":"bts:unsubscription_succeeded","channel":"order_book_btcusd","data":{}}"#,
        r#"{"event":"bts:error","channel":"","data":{"code":null,"message":"Invalid channel provided."}}"#,
        r#"{"event":"bts:request_reconnect","channel":"","data":""}"#,
        r#"{"event":"bts:subscription_succeeded","channel":"live_trades_nopeusd","data":{}}"#,
    ]);
    assert_eq!(ev[0], Recorded::Subscribed(id, Stream::Trades));
    assert!(matches!(ev[1], Recorded::Subscribed(_, Stream::Books)));
    assert_eq!(
        ev[2],
        Recorded::Refused(None, "Invalid channel provided.".into())
    );
    assert_eq!(ev[3], Recorded::Reconnect("bts:request_reconnect".into()));
    assert!(
        matches!(ev[4], Recorded::Malformed(_)),
        "an acknowledged pair we do not carry is odd"
    );
    assert_eq!(ev.len(), 5);
}

/// The transport does not count a snapshot as live data, and Bitstamp's book is nothing else: without the
/// `alive` a pair without trades would reconnect at every silence timeout.
#[test]
fn every_book_snapshot_counts_as_alive() {
    for (_, frames) in recordings() {
        let texts: Vec<&str> = frames.iter().map(|(_, t)| t.as_str()).collect();
        let events = feed(&texts);
        let snapshots = events
            .iter()
            .filter(|e| matches!(e, Recorded::Snapshot { .. }))
            .count();
        let alive = events
            .iter()
            .filter(|e| matches!(e, Recorded::Alive))
            .count();
        assert!(snapshots > 0);
        assert_eq!(alive, snapshots);
    }
}

#[test]
fn malformed_truncated_and_unparsable_frames_do_not_panic() {
    let trade = r#"{"data":{"id":7,"amount_str":"0.5","price_str":"100.25","type":0,"microtimestamp":"1797709006599000","buy_order_id":2,"sell_order_id":1},"channel":"live_trades_btcusd","event":"trade"}"#;
    let book = r#"{"data":{"timestamp":"1","microtimestamp":"1797709001672591","bids":[["99.5","1.00000000"]],"asks":[["100.5","2"]]},"channel":"order_book_btcusd","event":"data"}"#;
    for full in [trade, book] {
        for cut in (0..full.len()).step_by(5) {
            let ev = feed(&[&full[..cut]]);
            assert!(
                ev.iter().all(|e| matches!(e, Recorded::Malformed(_))),
                "{cut}: {ev:?}"
            );
        }
    }
    for t in [
        "not json",
        "[]",
        "{}",
        r#"{"event":"data"}"#,
        r#"{"event":"trade","channel":"live_trades_btcusd"}"#,
        r#"{"event":"mystery"}"#,
        r#"{"event":"data","channel":"diff_order_book_btcusd","data":{}}"#,
        &trade.replace("btcusd", "xrpusd"),
        &trade.replace("\"type\":0", "\"type\":2"),
        &trade.replace("0.5", "abc"),
        &book.replace("btcusd", "xrpusd"),
        &book.replace(r#"["99.5","1.00000000"]"#, r#"["99.5"]"#),
    ] {
        let ev = feed(&[t]);
        assert!(
            ev.len() == 1 && matches!(ev[0], Recorded::Malformed(_)),
            "{t}: {ev:?}"
        );
    }
    // a level that is not a number invalidates the book
    let ev = feed(&[&book.replace("99.5", "1e99999")]);
    assert!(matches!(ev[..], [Recorded::Unparsable(_)]), "{ev:?}");
    // an empty side is a valid snapshot
    let ev = feed(&[&book.replace(r#"[["100.5","2"]]"#, "[]")]);
    assert!(
        matches!(&ev[..], [Recorded::Snapshot { asks, .. }, Recorded::Alive] if asks.is_empty()),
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
    let c = connection();
    let mut replay = Replay::open(&BITSTAMP, &c).unwrap();
    for (recv, text) in &read(&format!("{dir}/bitstamp/frames.jsonl")) {
        replay.text(text, *recv);
    }
    let mut ids = ingest::derive::convert::TradeIds::default();
    let mut out = String::new();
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
            out += &format!(
                "{}\n",
                serde_json::json!({"symbol": "BTC-USD", "id": t.trade_id.as_str(), "price": t.price, "size": t.size,
                    "side": format!("{:?}", t.side), "size_native": t.size_native, "notional_usd": t.notional_usd,
                    "exchange_ns": stamp.exchange, "receipt_ns": stamp.receipt})
            );
        }
    }
    std::fs::write(path, out).unwrap();
}

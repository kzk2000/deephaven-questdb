#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
//! The Bybit adapter against the recording of 2026-12-19 (BTCUSDT on linear, BTCUSD on inverse, 180 s: `orderbook.1000`
//! snapshot and deltas, `publicTrade` with several trades in a frame, JSON pings, a resubscribe of the linear book at
//! 90 s). The committed excerpt (`tests/fixtures/bybit/venue.jsonl`, contiguous runs of deltas after each snapshot)
//! always runs; `INGEST_FIXTURES=<dir with bybit/frames.jsonl>` adds the whole recording. Event counts are compared
//! with an independent count of the raw frames. `tickers` frames of the recording are not ingested and filtered out.
//! The recorder's request ids (`sub1`, `unsub1`, `sub2`) are rewritten to the ones the adapter sent (`s1`, `u2`, `s3`).

use ingest::book::{Book, Config, Outcome, State};
use ingest::config::BookFacts;
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, Level};
use ingest::instrument::{ContractType, Instrument, SizeUnit};
use ingest::rows::Side;
use ingest::venues::bybit::{BYBIT, CHUNK};
use ingest::venues::testkit::{Recorded, Replay, spot_connection};
use ingest::venues::{Adapter, Connection, Stream, Streams};
use serde_json::Value;

fn connection(symbols: &[(&str, &str)], liquidity: bool) -> Connection {
    let mut c = spot_connection(
        "BYBIT",
        symbols,
        Streams::of(&[Stream::Trades, Stream::Books]),
    );
    c.book_facts = BookFacts {
        depths: vec![1, 50, 200, 1000],
        ..BookFacts::default()
    };
    for m in &mut c.members {
        m.pipeline = PipelineConfig {
            orderbook: Some((20, 0)),
            liquidity: liquidity.then_some(1_000_000_000),
            ..PipelineConfig::default()
        };
    }
    c
}

fn linear() -> Connection {
    connection(
        &[("BTC-USDT-PERP", "BTCUSDT"), ("ETH-USDT-PERP", "ETHUSDT")],
        true,
    )
}

fn inverse() -> Connection {
    connection(&[("BTC-USD-PERP", "BTCUSD")], true)
}

type Frames = Vec<(i64, i64, String)>; // recv_ns, conn, text

fn read(path: &str) -> Frames {
    std::fs::read_to_string(path)
        .unwrap()
        .lines()
        .map(|line| {
            let v: Value = serde_json::from_str(line).unwrap();
            (
                v["recv_ns"].as_i64().unwrap(),
                v["conn"].as_i64().unwrap(),
                v["text"]
                    .as_str()
                    .unwrap()
                    .replace(r#""req_id":"unsub1""#, r#""req_id":"u2""#)
                    .replace(r#""req_id":"sub1""#, r#""req_id":"s1""#)
                    .replace(r#""req_id":"sub2""#, r#""req_id":"s3""#),
            )
        })
        .filter(|(_, _, t)| !t.contains(r#""topic":"tickers"#))
        .collect()
}

fn recordings() -> Vec<(&'static str, Frames)> {
    let dir = env!("CARGO_MANIFEST_DIR");
    let mut all = vec![(
        "excerpt",
        read(&format!("{dir}/tests/fixtures/bybit/venue.jsonl")),
    )];
    match std::env::var("INGEST_FIXTURES") {
        Ok(d) if std::path::Path::new(&format!("{d}/bybit/frames.jsonl")).exists() => {
            all.push(("full", read(&format!("{d}/bybit/frames.jsonl"))));
        }
        _ => eprintln!(
            "INGEST_FIXTURES not set or without bybit/frames.jsonl: full recording skipped"
        ),
    }
    all
}

fn conn_frames(frames: &Frames, conn: i64) -> Vec<(i64, &str)> {
    frames
        .iter()
        .filter(|(_, c, _)| *c == conn)
        .map(|(r, _, t)| (*r, t.as_str()))
        .collect()
}

#[derive(Default, Debug, PartialEq)]
struct Raw {
    trades: usize,
    snapshots: usize,
    deltas: usize,
    subscribe_answers: usize,
    pongs: usize,
}

/// Counted from the raw JSON, without the adapter.
fn expected(frames: &[(i64, &str)]) -> Raw {
    let mut raw = Raw::default();
    for (_, text) in frames {
        let v: Value = serde_json::from_str(text).unwrap();
        let topic = v["topic"].as_str().unwrap_or("");
        if topic.starts_with("publicTrade.") {
            raw.trades += v["data"].as_array().unwrap().len();
        } else if topic.starts_with("orderbook.") {
            match v["type"].as_str() {
                Some("snapshot") => raw.snapshots += 1,
                _ => raw.deltas += 1,
            }
        } else if v["op"] == "subscribe" {
            raw.subscribe_answers += 1;
        } else if v["ret_msg"] == "pong" {
            raw.pongs += 1;
        }
    }
    raw
}

fn levels_sorted_best_first(side: &[Level], bids: bool) -> Vec<Level> {
    let mut v = side.to_vec();
    if bids {
        v.sort_by_key(|l| std::cmp::Reverse(l.price));
    } else {
        v.sort_by_key(|l| l.price);
    }
    v
}

#[test]
fn counts_equal_the_raw_frames_and_the_books_are_continuous() {
    for (name, frames) in recordings() {
        for (conn, c, symbol) in [(1, linear(), "BTCUSDT"), (2, inverse(), "BTCUSD")] {
            let raw_frames = conn_frames(&frames, conn);
            if raw_frames.is_empty() {
                continue;
            }
            let id = c.members[0].id;
            let mut replay = Replay::open(&BYBIT, &c).unwrap();
            let mut book = Book::new(
                BYBIT.integrity(c.instruments.get(id).unwrap()),
                Config::default(),
            );
            let (mut seen, mut resubscribed) = (0, 0);
            for (recv, text) in &raw_frames {
                // our unsubscribe: what the transport does after asking for the resubscribe
                if text.contains(r#""op":"unsubscribe""#) {
                    replay.resubscribe(id);
                    book.reset();
                    resubscribed += 1;
                }
                replay.text(text, *recv);
                for e in &replay.rec.events[seen..] {
                    match e {
                        Recorded::Snapshot {
                            bids,
                            asks,
                            marks,
                            stamp,
                            ..
                        } => {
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
                            let view = book.view().unwrap();
                            let got: Vec<Level> = view.bids_best_first().copied().collect();
                            assert_eq!(
                                got,
                                levels_sorted_best_first(bids, true),
                                "{name} {symbol}"
                            );
                            assert_eq!(view.ask_count(), asks.len());
                        }
                        Recorded::Delta {
                            bids,
                            asks,
                            marks,
                            stamp,
                            ..
                        } => {
                            let d = BookDelta {
                                instrument: id,
                                stamp: *stamp,
                                bids,
                                asks,
                                marks: *marks,
                            };
                            assert!(
                                matches!(book.apply_delta(&d), Outcome::Applied { .. }),
                                "{name} {symbol}: a delta was not applied (gap?) at u {:?}",
                                marks.seq
                            );
                        }
                        _ => {}
                    }
                }
                seen = replay.rec.events.len();
            }
            let raw = expected(&raw_frames);
            let rec = &replay.rec;
            assert_eq!(
                Raw {
                    trades: rec.trades(),
                    snapshots: rec.snapshots(),
                    deltas: rec.deltas(),
                    subscribe_answers: raw.subscribe_answers,
                    pongs: raw.pongs
                },
                raw,
                "{name} {symbol}"
            );
            assert_eq!(
                rec.malformed(),
                0,
                "{name} {symbol}: {:?}",
                rec.events
                    .iter()
                    .filter(|e| matches!(e, Recorded::Malformed(_)))
                    .collect::<Vec<_>>()
            );
            assert_eq!(
                rec.count(|e| matches!(
                    e,
                    Recorded::Unparsable(_)
                        | Recorded::Refused(..)
                        | Recorded::Resubscribe(_)
                        | Recorded::Reconnect(_)
                )),
                0
            );
            assert_eq!(book.state(), State::Live);
            assert_eq!(book.count(ingest::book::Reason::Gap), 0, "{name} {symbol}");
            // pongs are no data and no sign of life for the watchdog
            assert_eq!(rec.count(|e| matches!(e, Recorded::Alive)), 0);
            eprintln!(
                "bybit {name} {symbol}: {} trades, {} snapshots, {} deltas, {} answers, {} pongs, resubscribed {resubscribed}",
                raw.trades, raw.snapshots, raw.deltas, raw.subscribe_answers, raw.pongs
            );
        }
    }
}

/// Needs the whole recording: the book kept by deltas up to the `u` of the snapshot that answered our
/// resubscribe is that snapshot, level for level.
#[test]
fn the_delta_book_equals_the_fresh_snapshot_after_the_resubscribe() {
    let Some((_, frames)) = recordings().into_iter().find(|(n, _)| *n == "full") else {
        return;
    };
    let c = linear();
    let id = c.members[0].id;
    let mut replay = Replay::open(&BYBIT, &c).unwrap();
    for (recv, text) in conn_frames(&frames, 1) {
        if text.contains(r#""op":"unsubscribe""#) {
            replay.resubscribe(id);
        }
        replay.text(text, recv);
    }
    let events = &replay.rec.events;
    let snaps: Vec<usize> = events
        .iter()
        .enumerate()
        .filter(|(_, e)| matches!(e, Recorded::Snapshot { .. }))
        .map(|(i, _)| i)
        .collect();
    assert_eq!(snaps.len(), 2);
    let Recorded::Snapshot {
        bids: fresh_bids,
        asks: fresh_asks,
        marks,
        ..
    } = &events[snaps[1]]
    else {
        unreachable!()
    };
    let target = marks.seq.unwrap();
    let mut book = Book::new(
        BYBIT.integrity(c.instruments.get(id).unwrap()),
        Config::default(),
    );
    let mut reached = false;
    for e in &events[..snaps[1]] {
        match e {
            Recorded::Snapshot {
                bids,
                asks,
                marks,
                stamp,
                ..
            } => {
                book.apply_snapshot(&BookSnapshot {
                    instrument: id,
                    stamp: *stamp,
                    bids,
                    asks,
                    marks: *marks,
                });
            }
            Recorded::Delta {
                bids,
                asks,
                marks,
                stamp,
                ..
            } if marks.seq.unwrap() <= target => {
                book.apply_delta(&BookDelta {
                    instrument: id,
                    stamp: *stamp,
                    bids,
                    asks,
                    marks: *marks,
                });
                reached |= marks.seq == Some(target);
            }
            _ => {}
        }
    }
    assert!(reached, "the old stream reached u {target}");
    let view = book.view().unwrap();
    let bids: Vec<Level> = view.bids_best_first().copied().collect();
    let asks: Vec<Level> = view.asks_best_first().copied().collect();
    assert_eq!((bids.len(), asks.len()), (1000, 1000));
    assert_eq!(bids, levels_sorted_best_first(fresh_bids, true));
    assert_eq!(asks, levels_sorted_best_first(fresh_asks, false));
}

#[test]
fn first_trades_and_books_are_as_recorded() {
    let (_, frames) = recordings().remove(0);
    let c = linear();
    let mut lin = Replay::open(&BYBIT, &c).unwrap();
    for (recv, text) in conn_frames(&frames, 1) {
        lin.text(text, recv);
    }
    let trades: Vec<&Recorded> = lin
        .rec
        .events
        .iter()
        .filter(|e| matches!(e, Recorded::Trade { .. }))
        .collect();
    // {"T":1797709001615,"s":"BTCUSDT","S":"Buy","v":"0.007","p":"47036.70","i":"3a33fdf7-185b-563e-9176-470c3ef6b5d9"}
    let Recorded::Trade {
        instrument,
        stamp,
        price,
        size,
        side,
        trade_id,
    } = trades[0]
    else {
        unreachable!()
    };
    assert_eq!(*instrument, c.members[0].id);
    assert_eq!(stamp.exchange, Some(1_797_709_001_615_000_000));
    assert_eq!((*price, *size, *side), (47036.70, 0.007, Side::Buy));
    assert_eq!(
        trade_id.as_deref(),
        Some("3a33fdf7-185b-563e-9176-470c3ef6b5d9")
    );
    let Some(Recorded::Snapshot {
        bids,
        asks,
        marks,
        stamp,
        ..
    }) = lin
        .rec
        .events
        .iter()
        .find(|e| matches!(e, Recorded::Snapshot { .. }))
    else {
        panic!("no snapshot");
    };
    assert_eq!((bids.len(), asks.len()), (1000, 1000));
    assert_eq!(
        (bids[0].price.to_string(), bids[0].size.to_string()),
        ("47036.60".into(), "0.273".into())
    );
    assert_eq!((marks.seq, marks.prev_seq), (Some(4_118_314), None));
    // "ts":1797708999722 is the exchange time (what the stored rows carry); "cts":1797708999719 is 3 ms earlier
    assert_eq!(stamp.exchange, Some(1_797_708_999_722_000_000));

    // inverse: sizes are USD contracts, passed on as they are; the first recorded trade is a buy of 6
    let c2 = inverse();
    let mut inv = Replay::open(&BYBIT, &c2).unwrap();
    for (recv, text) in conn_frames(&frames, 2) {
        inv.text(text, recv);
    }
    let Some(Recorded::Trade {
        price,
        size,
        side,
        trade_id,
        ..
    }) = inv
        .rec
        .events
        .iter()
        .find(|e| matches!(e, Recorded::Trade { .. }))
    else {
        panic!("no inverse trade");
    };
    assert_eq!((*price, *size, *side), (47009.6, 6.0, Side::Buy));
    assert_eq!(
        trade_id.as_deref(),
        Some("c24f87aa-cc0c-55ef-8041-aa1f861bbf1a")
    );
    let sides: Vec<Side> = lin
        .rec
        .events
        .iter()
        .chain(inv.rec.events.iter())
        .filter_map(|e| match e {
            Recorded::Trade { side, .. } => Some(*side),
            _ => None,
        })
        .collect();
    assert!(sides.contains(&Side::Buy) && sides.contains(&Side::Sell));
}

#[test]
fn a_frame_with_several_trades_gives_one_event_each_in_order() {
    let c = linear();
    let mut r = Replay::open(&BYBIT, &c).unwrap();
    let frame = |ts: &str| {
        format!(r#"{{"topic":"publicTrade.BTCUSDT","type":"snapshot","ts":1,"data":[{ts}]}}"#)
    };
    let t = |i: &str, s: &str, p: &str| {
        format!(
            r#"{{"T":1797709001615,"s":"BTCUSDT","S":"{s}","v":"0.5","p":"{p}","i":"{i}","BT":false,"RPI":false}}"#
        )
    };
    let before = r.rec.events.len();
    r.text(
        &frame(
            &[
                t("a", "Buy", "10"),
                t("b", "Sell", "11"),
                t("c", "Buy", "12"),
            ]
            .join(","),
        ),
        5,
    );
    let got: Vec<(&str, f64, Side)> = r.rec.events[before..]
        .iter()
        .map(|e| match e {
            Recorded::Trade {
                trade_id,
                price,
                side,
                ..
            } => (trade_id.as_deref().unwrap(), *price, *side),
            other => panic!("{other:?}"),
        })
        .collect::<Vec<_>>()
        .into_iter()
        .map(|(a, b, c)| {
            (
                if a == "a" {
                    "a"
                } else if a == "b" {
                    "b"
                } else {
                    "c"
                },
                b,
                c,
            )
        })
        .collect();
    assert_eq!(
        got,
        [
            ("a", 10.0, Side::Buy),
            ("b", 11.0, Side::Sell),
            ("c", 12.0, Side::Buy)
        ]
    );
}

#[test]
fn u_equal_to_one_is_a_snapshot_even_when_it_says_delta() {
    let c = linear();
    let id = c.members[0].id;
    let mut r = Replay::open(&BYBIT, &c).unwrap();
    let book = |ty: &str, u: u64, b: &str| {
        format!(
            r#"{{"topic":"orderbook.1000.BTCUSDT","type":"{ty}","ts":2,"cts":1,"data":{{"s":"BTCUSDT","b":[{b}],"a":[["101","1"]],"u":{u},"seq":9}}}}"#
        )
    };
    r.text(&book("snapshot", 500, r#"["100","2"],["99","1"]"#), 1);
    r.text(&book("delta", 501, r#"["99","0"]"#), 2);
    r.text(&book("snapshot", 1, r#"["90","3"]"#), 3); // the service restarted
    r.text(&book("delta", 2, r#"["90","4"]"#), 4);
    r.text(&book("delta", 1, r#"["80","1"]"#), 5); // cannot be anything but the whole book
    assert_eq!((r.rec.snapshots(), r.rec.deltas()), (3, 2));
    assert_eq!(r.rec.malformed(), 0);
    // through the book: 500, 501, (1), 2 apply; a replace by u 1 never counts as a gap
    let mut b = Book::new(
        BYBIT.integrity(c.instruments.get(id).unwrap()),
        Config::default(),
    );
    for e in &r.rec.events {
        match e {
            Recorded::Snapshot {
                bids,
                asks,
                marks,
                stamp,
                ..
            } => {
                assert!(matches!(
                    b.apply_snapshot(&BookSnapshot {
                        instrument: id,
                        stamp: *stamp,
                        bids,
                        asks,
                        marks: *marks
                    }),
                    Outcome::Applied { .. }
                ));
            }
            Recorded::Delta {
                bids,
                asks,
                marks,
                stamp,
                ..
            } => {
                assert!(matches!(
                    b.apply_delta(&BookDelta {
                        instrument: id,
                        stamp: *stamp,
                        bids,
                        asks,
                        marks: *marks
                    }),
                    Outcome::Applied { .. }
                ));
            }
            _ => {}
        }
    }
    assert_eq!(b.view().unwrap().bid_count(), 1);
}

#[test]
fn a_jump_in_u_is_a_gap_and_a_repeat_is_stale() {
    let c = linear();
    let id = c.members[0].id;
    let mut b = Book::new(
        BYBIT.integrity(c.instruments.get(id).unwrap()),
        Config::default(),
    );
    let lv = |p: &str| {
        vec![Level::new(
            ingest::decimal::Decimal::parse(p).unwrap(),
            ingest::decimal::Decimal::parse("1").unwrap(),
        )]
    };
    let (bids, asks) = (lv("100"), lv("101"));
    let marks = |u| ingest::events::Marks {
        seq: Some(u),
        prev_seq: None,
        checksum: None,
    };
    let snap = BookSnapshot {
        instrument: id,
        stamp: Default::default(),
        bids: &bids,
        asks: &asks,
        marks: marks(10),
    };
    assert!(matches!(b.apply_snapshot(&snap), Outcome::Applied { .. }));
    let delta = |u| BookDelta {
        instrument: id,
        stamp: Default::default(),
        bids: &bids,
        asks: &[],
        marks: marks(u),
    };
    assert!(matches!(b.apply_delta(&delta(11)), Outcome::Applied { .. }));
    assert_eq!(
        b.apply_delta(&delta(11)),
        Outcome::Ignored,
        "a repeat is stale"
    );
    assert!(matches!(
        b.apply_delta(&delta(13)),
        Outcome::Resubscribe(ingest::book::Reason::Gap)
    ));
}

#[test]
fn subscribe_ping_resubscribe_routes_and_options() {
    let json = |t: &str| serde_json::from_str::<Value>(t).unwrap();
    let c = linear();
    let mut r = Replay::open(&BYBIT, &c).unwrap();
    let sent: Vec<Value> = r.rec.sent().into_iter().map(json).collect();
    assert_eq!(
        sent,
        [serde_json::json!({"req_id":"s1","op":"subscribe","args":[
            "publicTrade.BTCUSDT","orderbook.1000.BTCUSDT","publicTrade.ETHUSDT","orderbook.1000.ETHUSDT"]})]
    );
    r.venue.ping(&mut r.rec);
    assert_eq!(
        json(r.rec.sent()[1]),
        serde_json::json!({"req_id":"100001","op":"ping"})
    );
    r.resubscribe(c.members[1].id);
    let sent: Vec<Value> = r.rec.sent().into_iter().skip(2).map(json).collect();
    assert_eq!(
        sent,
        [
            serde_json::json!({"req_id":"u2","op":"unsubscribe","args":["orderbook.1000.ETHUSDT"]}),
            serde_json::json!({"req_id":"s3","op":"subscribe","args":["orderbook.1000.ETHUSDT"]}),
        ]
    );
    // categories: linear and USDC perpetuals share a connection, inverse has its own
    let inst = |contract_type| Instrument {
        exchange: "BYBIT".into(),
        symbol: "X".into(),
        contract_type,
        size_unit: SizeUnit::Base,
        contract_size: 1.0,
    };
    assert_eq!(
        BYBIT.endpoint(Stream::Books, &inst(ContractType::Linear)),
        "linear"
    );
    assert_eq!(
        BYBIT.endpoint(Stream::Trades, &inst(ContractType::Inverse)),
        "inverse"
    );
    assert_eq!(
        BYBIT.streams(),
        Streams::of(&[Stream::Trades, Stream::Books])
    );
    // the whole book needs the largest depth, a stored book of 20 levels the smallest that covers it
    let mut small = connection(&[("BTC-USDT-PERP", "BTCUSDT")], false);
    small.members[0].streams = Streams::of(&[Stream::Books]);
    let r = Replay::open(&BYBIT, &small).unwrap();
    assert!(
        r.rec.sent()[0].contains("orderbook.50.BTCUSDT"),
        "{:?}",
        r.rec.sent()
    );
    // USDC perpetuals: the native name is BTCPERP
    let usdc = connection(&[("BTC-USDC-PERP", "BTCPERP")], true);
    assert!(Replay::open(&BYBIT, &usdc).unwrap().rec.sent()[0].contains("publicTrade.BTCPERP"));
    // no bbo, no options, no depths in the exchange file
    let mut c = linear();
    c.members[0].streams = Streams::of(&[Stream::Bbo]);
    assert!(BYBIT.connect(&c).err().unwrap().contains("bbo"));
    let mut c = linear();
    c.options.insert("x".into(), 1.into());
    assert!(BYBIT.connect(&c).err().unwrap().contains("unknown option"));
    let mut c = linear();
    c.book_facts.depths.clear();
    assert!(BYBIT.connect(&c).err().unwrap().contains("books.depths"));
}

#[test]
fn many_symbols_are_split_into_requests() {
    let names: Vec<(String, String)> = (0..CHUNK)
        .map(|i| (format!("C{i}-USDT-PERP"), format!("C{i}USDT")))
        .collect();
    let symbols: Vec<(&str, &str)> = names
        .iter()
        .map(|(a, b)| (a.as_str(), b.as_str()))
        .collect();
    let r = Replay::open(&BYBIT, &connection(&symbols, true)).unwrap();
    let sizes: Vec<usize> = r
        .rec
        .sent()
        .iter()
        .map(|t| {
            serde_json::from_str::<Value>(t).unwrap()["args"]
                .as_array()
                .unwrap()
                .len()
        })
        .collect();
    assert_eq!(sizes.iter().sum::<usize>(), 2 * CHUNK);
    assert!(sizes.iter().all(|n| *n <= CHUNK));
}

#[test]
fn answers_refusals_and_unknown_requests() {
    let c = linear();
    let (btc, eth) = (c.members[0].id, c.members[1].id);
    let ok = |id: &str| {
        format!(r#"{{"success":true,"ret_msg":"","conn_id":"x","req_id":"{id}","op":"subscribe"}}"#)
    };
    let mut r = Replay::open(&BYBIT, &c).unwrap();
    let n = r.rec.events.len();
    r.text(&ok("s1"), 1);
    assert_eq!(
        r.rec.events[n..],
        [
            Recorded::Subscribed(btc, Stream::Trades),
            Recorded::Subscribed(btc, Stream::Books),
            Recorded::Subscribed(eth, Stream::Trades),
            Recorded::Subscribed(eth, Stream::Books),
        ]
    );
    // an answer nobody asked for is counted
    r.text(&ok("s9"), 2);
    assert!(matches!(r.rec.events.last(), Some(Recorded::Malformed(_))));
    // a refused request with several topics is asked again one topic per request
    let mut r = Replay::open(&BYBIT, &c).unwrap();
    r.text(r#"{"success":false,"ret_msg":"error:handler not found","conn_id":"x","req_id":"s1","op":"subscribe"}"#, 1);
    let sent = r.rec.sent();
    assert_eq!(sent.len(), 5);
    assert!(
        sent[1].contains(r#""args":["publicTrade.BTCUSDT"]"#)
            && sent[1].contains(r#""req_id":"s2""#)
    );
    // the single request of the wrong symbol is refused, the next is acknowledged
    r.text(r#"{"success":false,"ret_msg":"Invalid symbol","conn_id":"x","req_id":"s2","op":"subscribe"}"#, 2);
    r.text(&ok("s3"), 3);
    let tail = &r.rec.events[r.rec.events.len() - 2..];
    assert_eq!(
        tail[0],
        Recorded::Refused(Some(btc), "Invalid symbol".into())
    );
    assert_eq!(tail[1], Recorded::Subscribed(btc, Stream::Books));
    // pongs and unsubscribe answers are quiet
    let n = r.rec.events.len();
    r.text(
        r#"{"success":true,"ret_msg":"pong","conn_id":"x","req_id":"100001","op":"ping"}"#,
        4,
    );
    r.text(
        r#"{"success":true,"ret_msg":"","conn_id":"x","req_id":"u2","op":"unsubscribe"}"#,
        5,
    );
    assert_eq!(r.rec.events.len(), n);
}

fn feed(c: &Connection, frames: &[&str]) -> Vec<Recorded> {
    let mut replay = Replay::open(&BYBIT, c).unwrap();
    let before = replay.rec.events.len();
    for f in frames {
        replay.text(f, 1);
    }
    replay.rec.events.split_off(before)
}

const TRADE: &str = r#"{"topic":"publicTrade.BTCUSDT","type":"snapshot","ts":1,"data":[{"T":1797709001615,"s":"BTCUSDT","S":"Buy","v":"0.007","p":"47036.70","i":"x-1","BT":false,"RPI":false,"seq":5}]}"#;
const BOOK: &str = r#"{"topic":"orderbook.1000.BTCUSDT","type":"snapshot","ts":2,"cts":1,"data":{"s":"BTCUSDT","b":[["99.5","1.0"]],"a":[["100.5","2"]],"u":7,"seq":9}}"#;

#[test]
fn malformed_truncated_and_unparsable_frames_do_not_panic() {
    let c = linear();
    for full in [TRADE, BOOK] {
        for cut in (0..full.len()).step_by(5) {
            let ev = feed(&c, &[&full[..cut]]);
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
        r#"{"topic":"publicTrade.BTCUSDT"}"#,
        r#"{"topic":"tickers.BTCUSDT","type":"delta","data":{}}"#,
        r#"{"success":true,"op":"auth"}"#,
        &TRADE.replace("publicTrade.BTCUSDT", "publicTrade.XRPUSDT"),
        &TRADE.replace("\"Buy\"", "\"Hold\""),
        &TRADE.replace("0.007", "abc"),
        &TRADE
            .replace(r#""data":["#, r#""data":{"#)
            .replace("}]}", "}}}"),
        &BOOK
            .replace("orderbook.1000.BTCUSDT", "orderbook.1000.XRPUSDT")
            .replace("\"s\":\"BTCUSDT\",", ""),
        &BOOK.replace("\"s\":\"BTCUSDT\"", "\"s\":\"XRPUSDT\""),
        &BOOK.replace(r#"["99.5","1.0"]"#, r#"["99.5"]"#),
        &BOOK.replace("\"snapshot\"", "\"mystery\""),
    ] {
        let ev = feed(&c, &[t]);
        assert!(
            ev.len() == 1 && matches!(ev[0], Recorded::Malformed(_)),
            "{t}: {ev:?}"
        );
    }
    // a level that is not a number invalidates the book
    let ev = feed(&c, &[&BOOK.replace("99.5", "1e99999")]);
    assert!(matches!(ev[..], [Recorded::Unparsable(_)]), "{ev:?}");
    // an empty side is a valid snapshot; a bad trade among good ones does not hide them
    let ev = feed(&c, &[&BOOK.replace(r#"[["100.5","2"]]"#, "[]")]);
    assert!(
        matches!(&ev[..], [Recorded::Snapshot { asks, .. }] if asks.is_empty()),
        "{ev:?}"
    );
    let two = TRADE.replace("}]}", r#"},{"T":1,"s":"BTCUSDT","S":"Sell","v":"x","p":"1","i":"y"},{"T":1,"s":"BTCUSDT","S":"Sell","v":"1","p":"1","i":"z"}]}"#);
    let ev = feed(&c, &[&two]);
    assert_eq!(
        ev.iter()
            .filter(|e| matches!(e, Recorded::Trade { .. }))
            .count(),
        2
    );
    assert_eq!(
        ev.iter()
            .filter(|e| matches!(e, Recorded::Malformed(_)))
            .count(),
        1
    );
}

/// `DUMP_TRADES=<file>` writes every trade of the recording as a JSON line for the comparison with QuestDB.
#[test]
fn dump_trades_for_the_stored_row_comparison() {
    let Ok(path) = std::env::var("DUMP_TRADES") else {
        return;
    };
    let dir = std::env::var("INGEST_FIXTURES").unwrap();
    let frames = read(&format!("{dir}/bybit/frames.jsonl"));
    let mut out = String::new();
    for (conn, c, symbol, inverse) in [
        (1, linear(), "BTC-USDT-PERP", false),
        (2, inverse(), "BTC-USD-PERP", true),
    ] {
        let mut replay = Replay::open(&BYBIT, &c).unwrap();
        for (recv, text) in conn_frames(&frames, conn) {
            replay.text(text, recv);
        }
        let spec = ingest::derive::convert::SizeSpec::new(inverse, 1.0);
        let mut ids = ingest::derive::convert::TradeIds::default();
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
                let t = ids.trade(&spec, &ev);
                out += &format!(
                    "{}\n",
                    serde_json::json!({"symbol": symbol, "id": t.trade_id.as_str(), "price": t.price, "size": t.size,
                        "side": format!("{:?}", t.side), "size_native": t.size_native, "notional_usd": t.notional_usd,
                        "exchange_ns": stamp.exchange, "receipt_ns": stamp.receipt})
                );
            }
        }
    }
    std::fs::write(path, out).unwrap();
}

/// The shipped exchange file and feeds.yaml: one connection per category, books on both.
#[test]
fn the_shipped_configuration_plans_one_connection_per_category() {
    use ingest::app::build;
    use ingest::config::{LoadOptions, load};
    use ingest::venues::Registry;
    let root = std::env::var("INGEST_REPO_ROOT")
        .unwrap_or_else(|_| concat!(env!("CARGO_MANIFEST_DIR"), "/../..").into());
    let mut plan = load(
        &std::path::Path::new(&root).join("config"),
        None,
        &LoadOptions::default(),
    )
    .expect("shipped config");
    plan.exchanges.retain(|e| e.name == "BYBIT");
    let built = build(&plan, &Registry::builtin(), &mut |_, _| {
        Err("offline".into())
    })
    .expect("build");
    let mut routes: Vec<(String, String, Vec<String>)> = built
        .connections
        .iter()
        .map(|c| {
            let c = &c.connection;
            let mut natives: Vec<String> = c.members.iter().map(|m| m.native.clone()).collect();
            natives.sort();
            (c.endpoint.clone(), c.url.clone(), natives)
        })
        .collect();
    routes.sort();
    assert_eq!(routes.len(), 2);
    assert_eq!(routes[0].0, "inverse");
    assert_eq!(routes[0].1, "wss://stream.bybit.com/v5/public/inverse");
    assert_eq!(routes[0].2, ["BTCUSD", "ETHUSD"]);
    assert_eq!(routes[1].0, "linear");
    assert!(
        routes[1].2.contains(&"BTCPERP".to_string())
            && routes[1].2.contains(&"BTCUSDT".to_string())
    );
    assert!(built.disabled.is_empty());
}

#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
//! The OKX adapter against the recording of 2026-12-19 (BTC-USDT-SWAP and BTC-USD-SWAP, 180 s: trades, `books`
//! with a resubscribe of both books at 90 s). The committed excerpt (`tests/fixtures/okx/venue.jsonl`) always
//! runs; `INGEST_FIXTURES=<dir with okx/frames.jsonl>` adds the whole recording. Event counts are compared with
//! an independent count of the raw frames (serde_json `Value`).

use ingest::book::{Book, Config, Outcome, State};
use ingest::derive::convert::{SizeSpec, TradeIds};
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, Level, Marks};
use ingest::instrument::{ContractType, Instrument, Instruments, SizeUnit};
use ingest::rows::Side;
use ingest::venues::okx::OKX;
use ingest::venues::testkit::{Recorded, Replay};
use ingest::venues::{Adapter, Connection, Limits, Member, Stream, Streams};
use serde_json::Value;
use std::sync::Arc;

const DIR: &str = env!("CARGO_MANIFEST_DIR");

fn instruments_body() -> String {
    std::fs::read_to_string(format!("{DIR}/tests/fixtures/okx/instruments.json")).unwrap()
}

/// BTC-USDT-PERP (linear) and BTC-USD-PERP (inverse), sizes from the committed instrument list.
fn connection() -> Connection {
    let sizes: std::collections::HashMap<_, _> = OKX
        .contract_sizes(&instruments_body())
        .unwrap()
        .into_iter()
        .collect();
    let mut instruments = Instruments::default();
    let mut members = Vec::new();
    for (symbol, native, contract_type) in [
        ("BTC-USDT-PERP", "BTC-USDT-SWAP", ContractType::Linear),
        ("BTC-USD-PERP", "BTC-USD-SWAP", ContractType::Inverse),
    ] {
        let id = instruments.add(Instrument {
            exchange: "OKX".into(),
            symbol: symbol.into(),
            contract_type,
            size_unit: SizeUnit::Contracts,
            contract_size: sizes[native],
        });
        members.push(Member {
            id,
            symbol: symbol.into(),
            native: native.into(),
            streams: Streams::of(&[Stream::Trades, Stream::Books]),
            pipeline: PipelineConfig::default(),
        });
    }
    Connection {
        exchange: "OKX".into(),
        endpoint: "public".into(),
        url: "ws://test.invalid".into(),
        members,
        limits: Limits::default(),
        book_facts: Default::default(),
        options: Default::default(),
        instruments: Arc::new(instruments),
    }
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
        // the recorder also subscribed to bbo-tbt, which the config does not ask for
        .filter(|(_, t)| !t.contains("bbo-tbt"))
        .collect()
}

fn recordings() -> Vec<(&'static str, Frames)> {
    let mut all = vec![(
        "excerpt",
        read(&format!("{DIR}/tests/fixtures/okx/venue.jsonl")),
    )];
    match std::env::var("INGEST_FIXTURES") {
        Ok(d) if std::path::Path::new(&format!("{d}/okx/frames.jsonl")).exists() => {
            all.push(("full", read(&format!("{d}/okx/frames.jsonl"))));
        }
        _ => {
            eprintln!("INGEST_FIXTURES not set or without okx/frames.jsonl: full recording skipped")
        }
    }
    all
}

#[derive(Default, Debug, PartialEq)]
struct Counts {
    trades: usize,
    snapshots: usize,
    updates: usize,
    acks: usize,
    pongs: usize,
}

/// Counted from the raw JSON, without the adapter.
fn expected(frames: &Frames) -> Counts {
    let mut c = Counts::default();
    for (_, text) in frames {
        if text == "pong" {
            c.pongs += 1;
            continue;
        }
        let v: Value = serde_json::from_str(text).unwrap();
        if v["event"] == "subscribe" {
            c.acks += 1;
            continue;
        }
        let n = v["data"].as_array().map_or(0, Vec::len);
        match (v["arg"]["channel"].as_str(), v["action"].as_str()) {
            (Some("trades"), _) => c.trades += n,
            (Some("books"), Some("snapshot")) => c.snapshots += n,
            (Some("books"), Some("update")) => c.updates += n,
            _ => {}
        }
    }
    c
}

#[test]
fn counts_equal_the_raw_frames_and_the_book_follows_without_a_gap() {
    for (name, frames) in recordings() {
        let c = connection();
        let ids = [c.members[0].id, c.members[1].id];
        let mut replay = Replay::open(&OKX, &c).unwrap();
        let mut books: Vec<Book<_>> = ids
            .iter()
            .map(|&id| {
                Book::new(
                    OKX.integrity(c.instruments.get(id).unwrap()),
                    Config::default(),
                )
            })
            .collect();
        let at = |id| ids.iter().position(|&i| i == id).unwrap();
        let (mut seen, mut resubscribed, mut compared, mut applied_deltas) = (0, 0, 0, 0);
        let mut max_distance = 0usize;
        // the books as they were kept until the resubscribe, for a measure of drift
        let mut kept: Vec<Option<(Vec<Level>, Vec<Level>)>> = vec![None, None];
        for (recv, text) in &frames {
            if text.contains(r#""event":"unsubscribe""#) {
                // what the transport does after asking for the resubscribe: the pipeline is reset
                let v: Value = serde_json::from_str(text).unwrap();
                let native = v["arg"]["instId"].as_str().unwrap();
                let id = c.members.iter().find(|m| m.native == native).unwrap().id;
                let view = books[at(id)].inspect();
                kept[at(id)] = Some((
                    view.bids_best_first().copied().collect(),
                    view.asks_best_first().copied().collect(),
                ));
                replay.resubscribe(id);
                books[at(id)].reset();
                resubscribed += 1;
            }
            replay.text(text, *recv);
            for e in &replay.rec.events[seen..] {
                match e {
                    Recorded::Snapshot {
                        instrument,
                        stamp,
                        bids,
                        asks,
                        marks,
                    } => {
                        let book = &mut books[at(*instrument)];
                        let snap = BookSnapshot {
                            instrument: *instrument,
                            stamp: *stamp,
                            bids,
                            asks,
                            marks: *marks,
                        };
                        assert!(
                            matches!(book.apply_snapshot(&snap), Outcome::Applied { .. }),
                            "{name}"
                        );
                        // the book is exactly the snapshot, best first, also right after a resubscribe
                        let view = book.view().unwrap();
                        let mut want = bids.clone();
                        want.sort_by_key(|l| std::cmp::Reverse(l.price));
                        let got: Vec<Level> = view.bids_best_first().copied().collect();
                        assert_eq!(got, want, "{name}");
                        assert_eq!((view.bid_count(), view.ask_count()), (400, 400));
                        if let Some((old_bids, old_asks)) = kept[at(*instrument)].take() {
                            // after 90 s the kept book had the same 400 levels per side, a few of them moved
                            // in the time between the last update and the snapshot
                            assert_eq!((old_bids.len(), old_asks.len()), (400, 400), "{name}");
                            let moved = |old: &[Level], new: &[Level]| {
                                old.iter().filter(|l| !new.contains(l)).count()
                            };
                            let new_asks: Vec<Level> = view.asks_best_first().copied().collect();
                            max_distance = max_distance
                                .max(moved(&old_bids, &got))
                                .max(moved(&old_asks, &new_asks));
                            compared += 1;
                        }
                    }
                    Recorded::Delta {
                        instrument,
                        stamp,
                        bids,
                        asks,
                        marks,
                    } => {
                        let delta = BookDelta {
                            instrument: *instrument,
                            stamp: *stamp,
                            bids,
                            asks,
                            marks: *marks,
                        };
                        match books[at(*instrument)].apply_delta(&delta) {
                            Outcome::Applied { .. } => applied_deltas += 1,
                            // between the unsubscribe and the new snapshot
                            Outcome::Ignored => {}
                            Outcome::Resubscribe(r) => panic!("{name}: gap or invalid: {r:?}"),
                        }
                    }
                    _ => {}
                }
            }
            seen = replay.rec.events.len();
        }
        let rec = &replay.rec;
        let want = expected(&frames);
        assert_eq!(
            (rec.trades(), rec.snapshots(), rec.deltas()),
            (want.trades, want.snapshots, want.updates),
            "{name}"
        );
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Subscribed(..))),
            want.acks,
            "{name}"
        );
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Alive)),
            want.pongs,
            "{name}"
        );
        assert_eq!(rec.malformed(), 0, "{name}");
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Unparsable(_) | Recorded::Refused(..))),
            0
        );
        assert_eq!(resubscribed, 2, "{name}");
        assert_eq!(compared, 2, "{name}");
        if name == "full" {
            // the excerpt skips the 90 s in between
            assert!(
                max_distance < 60,
                "{name}: kept book drifted {max_distance}"
            );
        }
        assert!(applied_deltas > 20, "{name}");
        for b in &books {
            assert_eq!(b.state(), State::Live, "{name}");
            assert_eq!(b.count(ingest::book::Reason::Gap), 0, "{name}");
        }
        eprintln!(
            "okx {name}: {} trades, {} snapshots, {} updates, {} acks, {} pongs; drift of a 90 s book vs a fresh snapshot: at most {max_distance} of 400 levels",
            want.trades, want.snapshots, want.updates, want.acks, want.pongs
        );
    }
}

#[test]
fn first_trade_snapshot_and_update_are_as_recorded() {
    let c = connection();
    let mut replay = Replay::open(&OKX, &c).unwrap();
    let (_, frames) = recordings().remove(0);
    for (recv, text) in &frames {
        replay.text(text, *recv);
    }
    let ev = &replay.rec.events;
    // {"instId":"BTC-USDT-SWAP","tradeId":"3323475881","px":"47049.6","sz":"0.01","side":"buy","ts":"1797709181995"}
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
    assert_eq!(stamp.exchange, Some(1_797_709_181_995_000_000));
    assert_eq!((*price, *size, *side), (47049.6, 0.01, Side::Buy));
    assert_eq!(trade_id.as_deref(), Some("3323475881"));
    // sizes are contracts; the stored size is base coin: 0.01 contracts of 0.01 BTC = 0.0001 BTC, and
    // `notional_usd` = size * price = 4.70496 (the live row of this trade: size 0.0001, notional 4.70496)
    let mut ids = TradeIds::default();
    let spec = SizeSpec::of(c.instruments.get(c.members[0].id).unwrap());
    let t = ids.trade(
        &spec,
        &ingest::events::TradeEvent {
            instrument: *instrument,
            stamp: *stamp,
            price: *price,
            size: *size,
            side: *side,
            trade_id: trade_id.as_deref(),
        },
    );
    assert_eq!(
        (t.size, t.size_native, t.notional_usd),
        (0.0001, 0.01, 4.70496)
    );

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
    assert_eq!(*instrument, c.members[0].id);
    assert_eq!((bids.len(), asks.len()), (400, 400));
    assert_eq!(asks[0].price.to_string(), "47049.6");
    assert_eq!(asks[0].size.to_string(), "964.28");
    assert_eq!(bids[0].price.to_string(), "47049.5");
    assert_eq!(bids[0].size.to_string(), "855.88");
    assert_eq!(
        *marks,
        Marks {
            seq: Some(367_573_498_305),
            prev_seq: None,
            checksum: None
        }
    );
    assert_eq!(stamp.exchange, Some(1_797_709_182_006_000_000));

    let Some(Recorded::Delta {
        bids, asks, marks, ..
    }) = ev.iter().find(|e| matches!(e, Recorded::Delta { .. }))
    else {
        panic!("no update");
    };
    assert_eq!((bids.len(), asks.len()), (3, 3));
    assert_eq!(asks[0].price.to_string(), "47054.4");
    assert_eq!(asks[0].size.to_string(), "0.22");
    assert_eq!(
        (marks.seq, marks.prev_seq),
        (Some(367_573_498_339), Some(367_573_498_305))
    );
}

/// "buy" is always the taker's side. OKX `trades.side` is the taker's: the recorded buy 3323475881 printed at the
/// best ask (47049.6, `asks[0]` of the first snapshot) and the sell 3323475882 at the best bid (47049.5,
/// `bids[0]`); the stored rows of the same ids say `buy` and `sell`. Over the whole recording (bbo-tbt as the
/// reference) 1,722 of 1,732 buys print at or above the ask and 1,791 of 1,796 sells at or below the bid.
#[test]
fn side_is_the_takers_literal_buy_and_sell() {
    let c = connection();
    let mut replay = Replay::open(&OKX, &c).unwrap();
    let (_, frames) = recordings().remove(0);
    for (recv, text) in &frames {
        replay.text(text, *recv);
    }
    let side_of = |wanted: &str| {
        replay.rec.events.iter().find_map(|e| match e {
            Recorded::Trade {
                trade_id: Some(id),
                side,
                price,
                ..
            } if id == wanted => Some((*side, *price)),
            _ => None,
        })
    };
    assert_eq!(side_of("3323475881"), Some((Side::Buy, 47049.6)));
    assert_eq!(side_of("3323475882"), Some((Side::Sell, 47049.5)));
}

#[test]
fn subscribe_resubscribe_ping_and_options() {
    let mut c = connection();
    let mut replay = Replay::open(&OKX, &c).unwrap();
    let json = |t: &str| serde_json::from_str::<Value>(t).unwrap();
    let arg = |ch: &str, i: &str| serde_json::json!({"channel": ch, "instId": i});
    let sent: Vec<Value> = replay.rec.sent().into_iter().map(json).collect();
    assert_eq!(
        sent,
        [serde_json::json!({"op": "subscribe", "args": [
            arg("trades", "BTC-USDT-SWAP"), arg("books", "BTC-USDT-SWAP"),
            arg("trades", "BTC-USD-SWAP"), arg("books", "BTC-USD-SWAP")]})]
    );
    replay.resubscribe(c.members[1].id);
    let sent: Vec<Value> = replay.rec.sent().into_iter().skip(1).map(json).collect();
    assert_eq!(
        sent,
        [
            serde_json::json!({"op": "unsubscribe", "args": [arg("books", "BTC-USD-SWAP")]}),
            serde_json::json!({"op": "subscribe", "args": [arg("books", "BTC-USD-SWAP")]}),
        ]
    );
    // the application ping is the text `ping`, the answer `pong` is ignored
    replay.venue.ping(&mut replay.rec);
    assert_eq!(replay.rec.sent().last(), Some(&"ping"));
    // a pong answers our own request: it is neither alive nor malformed
    let before = replay.rec.events.len();
    replay.text("pong", 1);
    assert_eq!(
        replay.rec.events.len(),
        before,
        "a pong must not call the context"
    );
    // only the streams of a member
    c.members[1].streams = Streams::of(&[Stream::Trades]);
    let sent = Replay::open(&OKX, &c).unwrap().rec.sent().len();
    assert_eq!(sent, 1);
    // no bbo, no options
    c.members[0].streams = Streams::of(&[Stream::Bbo]);
    assert!(OKX.connect(&c).err().unwrap().contains("bbo"));
    let mut c = connection();
    c.options.insert("x".into(), 1.into());
    assert!(OKX.connect(&c).err().unwrap().contains("unknown option"));
    assert_eq!(OKX.streams(), Streams::of(&[Stream::Trades, Stream::Books]));
}

fn feed(frames: &[&str]) -> Vec<Recorded> {
    let mut replay = Replay::open(&OKX, &connection()).unwrap();
    let before = replay.rec.events.len();
    for f in frames {
        replay.text(f, 1);
    }
    replay.rec.events.split_off(before)
}

#[test]
fn answers_refusals_and_maintenance_notices() {
    let id = connection().members[0].id;
    let ev = feed(&[
        r#"{"event":"subscribe","arg":{"channel":"trades","instId":"BTC-USDT-SWAP"},"connId":"b"}"#,
        r#"{"event":"subscribe","arg":{"channel":"books","instId":"BTC-USD-SWAP"},"connId":"b"}"#,
        r#"{"event":"unsubscribe","arg":{"channel":"books","instId":"BTC-USD-SWAP"},"connId":"b"}"#,
        r#"{"event":"error","msg":"Subscribe failed, wrong URL or channel:books,instId:BTC-USDT-SWAP doesn't exist. Please use the correct URL, channel and parameters referring to API document.","code":"60018","connId":"b"}"#,
        r#"{"event":"error","msg":"Subscribe failed, wrong URL or channel:trades,instId:NOPE-USDT-SWAP doesn't exist.","code":"60018","connId":"b"}"#,
        r#"{"event":"error","msg":"Illegal request: garbage","code":"60012","connId":"b"}"#,
        r#"{"event":"notice","code":"64008","msg":"The connection will soon be closed for a service upgrade. Please reconnect.","connId":"b"}"#,
    ]);
    assert_eq!(ev[0], Recorded::Subscribed(id, Stream::Trades));
    assert!(matches!(ev[1], Recorded::Subscribed(_, Stream::Books)));
    assert!(matches!(&ev[2], Recorded::Refused(Some(i), r) if *i == id && r.contains("60018")));
    // a symbol we do not carry, and an error that names none: counted as malformed, nothing is disabled
    assert!(matches!(ev[3], Recorded::Malformed(_)));
    assert!(matches!(ev[4], Recorded::Malformed(_)));
    assert!(matches!(&ev[5], Recorded::Reconnect(r) if r.contains("64008")));
    assert_eq!(ev.len(), 6);
}

/// Sequence rules through the real book: heartbeat, the reset after maintenance and a gap.
#[test]
fn heartbeat_maintenance_reset_and_gap_through_the_book() {
    let c = connection();
    let id = c.members[0].id;
    let mut replay = Replay::open(&OKX, &c).unwrap();
    let mut book = Book::new(
        OKX.integrity(c.instruments.get(id).unwrap()),
        Config::default(),
    );
    let frame = |action: &str, seq: u64, prev: i64, levels: &str| {
        format!(
            r#"{{"arg":{{"channel":"books","instId":"BTC-USDT-SWAP"}},"action":"{action}","data":[{{{levels}"ts":"1797709182006","checksum":0,"seqId":{seq},"prevSeqId":{prev}}}]}}"#
        )
    };
    let two = r#""asks":[["101","1","0","1"]],"bids":[["100","2","0","1"]],"#;
    let none = r#""asks":[],"bids":[],"#;
    let script = [
        frame("snapshot", 100, -1, two),
        frame("update", 101, 100, two),
        // heartbeat of a quiet book: no levels, seqId == prevSeqId == last
        frame("update", 101, 101, none),
        // after maintenance the sequence restarts lower, prevSeqId is still the last seqId
        frame("update", 5, 101, two),
        frame("update", 6, 5, two),
        // an update that skips one: gap
        frame("update", 9, 7, two),
    ];
    let mut outcomes = Vec::new();
    let mut seen = 0;
    for f in &script {
        replay.text(f, 1);
        for e in &replay.rec.events[seen..] {
            match e {
                Recorded::Snapshot {
                    instrument,
                    stamp,
                    bids,
                    asks,
                    marks,
                } => outcomes.push(book.apply_snapshot(&BookSnapshot {
                    instrument: *instrument,
                    stamp: *stamp,
                    bids,
                    asks,
                    marks: *marks,
                })),
                Recorded::Delta {
                    instrument,
                    stamp,
                    bids,
                    asks,
                    marks,
                } => outcomes.push(book.apply_delta(&BookDelta {
                    instrument: *instrument,
                    stamp: *stamp,
                    bids,
                    asks,
                    marks: *marks,
                })),
                _ => {}
            }
        }
        seen = replay.rec.events.len();
    }
    assert!(matches!(outcomes[0], Outcome::Applied { .. }));
    assert!(matches!(outcomes[1], Outcome::Applied { changed: false }));
    assert!(
        matches!(outcomes[2], Outcome::Applied { changed: false }),
        "heartbeat"
    );
    assert!(
        matches!(outcomes[3], Outcome::Applied { .. }),
        "reset after maintenance"
    );
    assert!(matches!(outcomes[4], Outcome::Applied { .. }));
    assert!(matches!(outcomes[5], Outcome::Resubscribe(_)), "gap");
    // the empty update is also a sign of life
    assert_eq!(replay.rec.count(|e| matches!(e, Recorded::Alive)), 1);
}

#[test]
fn malformed_truncated_and_unparsable_frames_do_not_panic() {
    let trade = r#"{"arg":{"channel":"trades","instId":"BTC-USDT-SWAP"},"data":[{"instId":"BTC-USDT-SWAP","tradeId":"7","px":"100.5","sz":"2","side":"buy","ts":"1797709181995","count":"1","source":"0","seqId":1}]}"#;
    let book = r#"{"arg":{"channel":"books","instId":"BTC-USDT-SWAP"},"action":"snapshot","data":[{"asks":[["101","1","0","1"]],"bids":[["100","2","0","1"]],"ts":"1797709182006","checksum":0,"seqId":5,"prevSeqId":-1}]}"#;
    for full in [trade, book] {
        for cut in (0..full.len()).step_by(3) {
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
        "ping",
        r#"{"arg":{"channel":"trades"},"data":[]}"#,
        r#"{"arg":{"channel":"trades","instId":"BTC-USDT-SWAP"}}"#,
        r#"{"event":"mystery"}"#,
        r#"{"arg":{"channel":"bbo-tbt","instId":"BTC-USDT-SWAP"},"data":[]}"#,
        &trade.replace("BTC-USDT-SWAP", "XRP-USDT-SWAP"),
        &trade.replace("\"buy\"", "\"hold\""),
        &trade.replace("100.5", "abc"),
        &book.replace("\"snapshot\"", "\"other\""),
        &book.replace(r#"["101","1","0","1"]"#, r#"["101"]"#),
        &book.replace("\"seqId\":5", "\"seqId\":\"x\""),
    ] {
        let ev = feed(&[t]);
        assert!(
            ev.len() == 1 && matches!(ev[0], Recorded::Malformed(_)),
            "{t}: {ev:?}"
        );
    }
    // a level that is not a number invalidates the book
    let ev = feed(&[&book.replace("\"101\"", "\"1e99999\"")]);
    assert!(matches!(ev[..], [Recorded::Unparsable(_)]), "{ev:?}");
    // an empty side is a valid snapshot
    let ev = feed(&[&book.replace(r#"[["101","1","0","1"]]"#, "[]")]);
    assert!(
        matches!(&ev[..], [Recorded::Snapshot { asks, .. }] if asks.is_empty()),
        "{ev:?}"
    );
}

#[test]
fn contract_sizes_use_ctval_times_ctmult() {
    let sizes: std::collections::HashMap<_, _> = OKX
        .contract_sizes(&instruments_body())
        .unwrap()
        .into_iter()
        .collect();
    assert_eq!(sizes.len(), 5);
    assert_eq!(sizes["BTC-USDT-SWAP"], 0.01); // linear: 0.01 BTC
    assert_eq!(sizes["BTC-USD-SWAP"], 100.0); // inverse: 100 USD
    assert_eq!(sizes["ETH-USD-SWAP"], 10.0);
    assert_eq!(sizes["ETH-USDT-SWAP"], 0.1);
    assert_eq!(sizes["SOL-USDT-SWAP"], 1.0);
    // ctMult enters as a factor; an empty one is 1; entries without a contract value are skipped
    let body = r#"{"code":"0","msg":"","data":[
        {"instId":"A-USDT-SWAP","ctVal":"0.01","ctMult":"10"},
        {"instId":"B-USDT-SWAP","ctVal":"0.5","ctMult":""},
        {"instId":"C-USDT-SWAP","ctVal":"","ctMult":"1"},
        {"instId":"D-USDT-SWAP","ctVal":"1"},
        {"instId":"E-USDT-SWAP","ctVal":"x","ctMult":"1"}]}"#;
    let got: std::collections::HashMap<_, _> =
        OKX.contract_sizes(body).unwrap().into_iter().collect();
    assert_eq!(got.len(), 3);
    assert_eq!(got["A-USDT-SWAP"], 0.01 * 10.0);
    assert_eq!(got["B-USDT-SWAP"], 0.5);
    assert_eq!(got["D-USDT-SWAP"], 1.0);
    // errors
    for bad in [
        "",
        "{}",
        r#"{"code":"50011","msg":"Rate limit reached","data":[]}"#,
        r#"{"code":"0","msg":"","data":[]}"#,
        r#"{"code":"0","msg":"","data":[{"ctVal":"1"}]}"#,
    ] {
        assert!(OKX.contract_sizes(bad).is_err(), "{bad}");
    }
    // sizes in base coin: inverse contracts are USD, divided by the price
    let c = connection();
    let usd = SizeSpec::of(c.instruments.get(c.members[1].id).unwrap());
    assert_eq!(usd.to_base(50_000.0, 10.0), 100.0 * 10.0 / 50_000.0);
    assert_eq!(usd.notional_usd(50_000.0, 10.0), 1000.0);
}

/// `DUMP_TRADES=<file>` writes every trade of the recording as a JSON line for the comparison with QuestDB.
#[test]
fn dump_trades_for_the_stored_row_comparison() {
    let Ok(path) = std::env::var("DUMP_TRADES") else {
        return;
    };
    let dir = std::env::var("INGEST_FIXTURES").unwrap();
    let c = connection();
    let mut replay = Replay::open(&OKX, &c).unwrap();
    for (recv, text) in &read(&format!("{dir}/okx/frames.jsonl")) {
        replay.text(text, *recv);
    }
    let mut ids = TradeIds::default();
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
            let spec = SizeSpec::of(c.instruments.get(*instrument).unwrap());
            let ev = ingest::events::TradeEvent {
                instrument: *instrument,
                stamp: *stamp,
                price: *price,
                size: *size,
                side: *side,
                trade_id: trade_id.as_deref(),
            };
            let t = ids.trade(&spec, &ev);
            let symbol = &c.instruments.get(*instrument).unwrap().symbol;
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

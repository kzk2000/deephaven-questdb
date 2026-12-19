#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
//! The Deribit adapter against the recording of 2026-12-19 (BTC-PERPETUAL and ETH-PERPETUAL, 180 s: trades,
//! `book.<i>.100ms` with a resubscribe of both books at 90 s, heartbeats). The committed excerpt
//! (`tests/fixtures/deribit/venue.jsonl`) always runs; `INGEST_FIXTURES=<dir with deribit/frames.jsonl>` adds
//! the whole recording. Event counts are compared with an independent count of the raw frames (serde_json
//! `Value`). The recorded answers to requests carry the recorder's ids, not the adapter's, so they are not fed:
//! the test answers the adapter's own requests (ids read from what it sent).

use ingest::book::{Book, Config, Outcome, State};
use ingest::derive::convert::{SizeSpec, TradeIds};
use ingest::derive::pipeline::PipelineConfig;
use ingest::events::{BookDelta, BookSnapshot, Level, Marks};
use ingest::instrument::{ContractType, Instrument, Instruments, SizeUnit};
use ingest::rows::Side;
use ingest::venues::deribit::DERIBIT;
use ingest::venues::testkit::{Recorded, Replay};
use ingest::venues::{Adapter, Connection, Limits, Member, Stream, Streams};
use serde_json::Value;
use std::sync::Arc;
use std::time::Duration;

const DIR: &str = env!("CARGO_MANIFEST_DIR");

/// BTC-USD-PERP and ETH-USD-PERP (inverse, USD) and BTC-USDC-PERP (linear, base coin).
fn connection() -> Connection {
    let mut instruments = Instruments::default();
    let mut members = Vec::new();
    for (symbol, native, contract_type, unit) in [
        (
            "BTC-USD-PERP",
            "BTC-PERPETUAL",
            ContractType::Inverse,
            SizeUnit::Usd,
        ),
        (
            "ETH-USD-PERP",
            "ETH-PERPETUAL",
            ContractType::Inverse,
            SizeUnit::Usd,
        ),
        (
            "BTC-USDC-PERP",
            "BTC_USDC-PERPETUAL",
            ContractType::Linear,
            SizeUnit::Base,
        ),
    ] {
        let id = instruments.add(Instrument {
            exchange: "DERIBIT".into(),
            symbol: symbol.into(),
            contract_type,
            size_unit: unit,
            contract_size: 1.0,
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
        exchange: "DERIBIT".into(),
        endpoint: "public".into(),
        url: "ws://test.invalid".into(),
        members,
        limits: Limits {
            heartbeat_interval: Some(Duration::from_secs(30)),
            ..Limits::default()
        },
        book_facts: Default::default(),
        options: Default::default(),
        instruments: Arc::new(instruments),
    }
}

type Frames = Vec<(i64, String)>;

/// Notifications and heartbeats only: no answers (their ids are the recorder's) and no `ticker`.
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
        .filter(|(_, t)| !t.contains("\"channel\":\"ticker."))
        .collect()
}

fn recordings() -> Vec<(&'static str, Frames)> {
    let mut all = vec![(
        "excerpt",
        read(&format!("{DIR}/tests/fixtures/deribit/venue.jsonl")),
    )];
    match std::env::var("INGEST_FIXTURES") {
        Ok(d) if std::path::Path::new(&format!("{d}/deribit/frames.jsonl")).exists() => {
            all.push(("full", read(&format!("{d}/deribit/frames.jsonl"))));
        }
        _ => eprintln!(
            "INGEST_FIXTURES not set or without deribit/frames.jsonl: full recording skipped"
        ),
    }
    all
}

/// The recorded answer of the unsubscribe of both books (the resubscribe at 90 s).
fn is_unsubscribe_answer(text: &str) -> bool {
    text.contains(r#""id":3,"result":["book."#)
}

fn is_answer(text: &str) -> bool {
    text.contains(r#""jsonrpc":"2.0","id":"#)
}

#[derive(Default, Debug, PartialEq)]
struct Counts {
    trades: usize,
    snapshots: usize,
    changes: usize,
    heartbeats: usize,
    test_requests: usize,
}

/// Counted from the raw JSON, without the adapter.
fn expected(frames: &Frames) -> Counts {
    let mut c = Counts::default();
    for (_, text) in frames {
        let v: Value = serde_json::from_str(text).unwrap();
        match v["method"].as_str() {
            Some("heartbeat") => {
                c.heartbeats += 1;
                if v["params"]["type"] == "test_request" {
                    c.test_requests += 1;
                }
            }
            Some("subscription") => {
                let channel = v["params"]["channel"].as_str().unwrap();
                let data = &v["params"]["data"];
                if channel.starts_with("trades.") {
                    c.trades += data.as_array().unwrap().len();
                } else if data["type"] == "snapshot" {
                    c.snapshots += 1;
                } else {
                    c.changes += 1;
                }
            }
            _ => {}
        }
    }
    c
}

/// What the adapter sent as JSON, with the request ids.
fn requests(replay: &Replay) -> Vec<Value> {
    replay
        .rec
        .sent()
        .into_iter()
        .map(|t| serde_json::from_str(t).unwrap())
        .collect()
}

#[test]
fn counts_equal_the_raw_frames_and_the_book_follows_without_a_gap() {
    for (name, frames) in recordings() {
        let c = connection();
        let (btc, eth) = (c.members[0].id, c.members[1].id);
        let mut replay = Replay::open(&DERIBIT, &c).unwrap();
        let mut books = [btc, eth].map(|id| {
            Book::new(
                DERIBIT.integrity(c.instruments.get(id).unwrap()),
                Config::default(),
            )
        });
        let at = |id| if id == btc { 0 } else { 1 };
        let (mut seen, mut resubscribed, mut compared, mut applied_deltas) = (0, 0, 0, 0);
        let mut max_distance = 0usize;
        let mut kept: [Option<(Vec<Level>, Vec<Level>)>; 2] = [None, None];
        for (recv, text) in &frames {
            if is_unsubscribe_answer(text) {
                // what the transport does after asking for the resubscribe: the pipeline is reset
                for id in [btc, eth] {
                    let view = books[at(id)].inspect();
                    kept[at(id)] = Some((
                        view.bids_best_first().copied().collect(),
                        view.asks_best_first().copied().collect(),
                    ));
                    replay.resubscribe(id);
                    books[at(id)].reset();
                    resubscribed += 1;
                }
                continue;
            }
            if is_answer(text) {
                continue;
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
                        let mut want_bids = bids.clone();
                        want_bids.sort_by_key(|l| std::cmp::Reverse(l.price));
                        let got_bids: Vec<Level> = view.bids_best_first().copied().collect();
                        assert_eq!(got_bids, want_bids, "{name}");
                        let mut want_asks = asks.clone();
                        want_asks.sort_by_key(|l| l.price);
                        let got_asks: Vec<Level> = view.asks_best_first().copied().collect();
                        assert_eq!(got_asks, want_asks, "{name}");
                        if let Some((old_bids, old_asks)) = kept[at(*instrument)].take() {
                            // the whole book kept for 90 s against the fresh snapshot: a few levels moved in the
                            // time between the last change and the snapshot
                            let moved = |old: &[Level], new: &[Level]| {
                                old.iter().filter(|l| !new.contains(l)).count()
                            };
                            max_distance = max_distance
                                .max(moved(&old_bids, &got_bids))
                                .max(moved(&old_asks, &got_asks));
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
            (want.trades, want.snapshots, want.changes),
            "{name}"
        );
        // the venue's own heartbeats are signs of life; our requests' answers are not fed here
        assert_eq!(
            rec.count(|e| matches!(e, Recorded::Alive)),
            want.heartbeats,
            "{name}"
        );
        // every test_request is answered with public/test
        let tests = requests(&replay)
            .iter()
            .filter(|r| r["method"] == "public/test")
            .count();
        assert_eq!(tests, want.test_requests, "{name}");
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
                max_distance < 150,
                "{name}: kept book drifted {max_distance}"
            );
        }
        assert!(applied_deltas > 20, "{name}");
        for b in &books {
            assert_eq!(b.state(), State::Live, "{name}");
            assert_eq!(b.count(ingest::book::Reason::Gap), 0, "{name}");
        }
        eprintln!(
            "deribit {name}: {} trades, {} snapshots, {} changes, {} heartbeats ({} test requests); drift of a 90 s book vs a fresh snapshot: at most {max_distance} levels",
            want.trades, want.snapshots, want.changes, want.heartbeats, want.test_requests
        );
    }
}

fn first_events(replay: &Replay) -> &Vec<Recorded> {
    &replay.rec.events
}

#[test]
fn first_trade_snapshot_and_change_are_as_recorded() {
    let c = connection();
    let (btc, eth) = (c.members[0].id, c.members[1].id);
    let mut replay = Replay::open(&DERIBIT, &c).unwrap();
    let (_, frames) = recordings().remove(0);
    for (recv, text) in frames.iter().filter(|(_, t)| !is_answer(t)) {
        replay.text(text, *recv);
    }
    let ev = first_events(&replay);
    // {"timestamp":1797709191356,"price":47077.5,"direction":"buy","instrument_name":"BTC-PERPETUAL","amount":10.0,"trade_id":"493278910"}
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
    assert_eq!(stamp.exchange, Some(1_797_709_191_356_000_000));
    assert_eq!((*price, *size, *side), (47077.5, 10.0, Side::Buy));
    assert_eq!(trade_id.as_deref(), Some("493278910"));
    // inverse: the amount is USD; the stored size is base coin = USD / price, notional = USD
    let spec = SizeSpec::of(c.instruments.get(btc).unwrap());
    let t = TradeIds::default().trade(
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
        (10.0 / 47077.5, 10.0, 10.0)
    );

    // the first snapshot of the recording is the ETH book:
    // change_id 146206981011, bids ["new",1550.55,567.0] ..., 235 bids and 279 asks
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
    assert_eq!(*instrument, eth);
    assert_eq!((bids.len(), asks.len()), (235, 279));
    assert_eq!(bids[0].price.to_string(), "1550.55");
    assert_eq!(bids[0].size.to_string(), "567.0");
    assert_eq!(asks[0].price.to_string(), "1550.6");
    assert_eq!(asks[0].size.to_string(), "242.0");
    assert_eq!(
        *marks,
        Marks {
            seq: Some(146_206_981_011),
            prev_seq: None,
            checksum: None
        }
    );
    assert_eq!(stamp.exchange, Some(1_797_709_191_172_000_000));

    // the first change of the BTC book: deletes are zero sizes, `new` and `change` carry the size
    let Some(Recorded::Delta {
        bids, asks, marks, ..
    }) = ev
        .iter()
        .find(|e| matches!(e, Recorded::Delta { instrument, .. } if *instrument == btc))
    else {
        panic!("no change");
    };
    assert_eq!((bids.len(), asks.len()), (42, 64));
    assert_eq!(bids[0].price.to_string(), "47079.0");
    assert_eq!(bids[0].size.to_string(), "34640.0");
    assert_eq!(asks[0].price.to_string(), "47073.5");
    assert!(asks[0].size.is_zero(), "delete");
    assert_eq!(
        (marks.seq, marks.prev_seq),
        (Some(188_071_839_063), Some(188_071_838_630))
    );
}

/// "buy" is always the taker's side. Deribit `direction` is "the trade direction of the taker" (docs, module
/// docs). The recorded buy 493278910 (47077.5) and sell 493278929 (47089.5) are stored as `buy` / `sell` by the
/// Python feed (see the report); relative to the order book, buys print mostly at the ask, sells at the bid.
#[test]
fn side_is_the_takers_literal_buy_and_sell() {
    let c = connection();
    let mut replay = Replay::open(&DERIBIT, &c).unwrap();
    for (recv, text) in recordings()
        .remove(0)
        .1
        .iter()
        .filter(|(_, t)| !is_answer(t))
    {
        replay.text(text, *recv);
    }
    let side_of = |wanted: &str| {
        replay.rec.events.iter().find_map(|e| match e {
            Recorded::Trade {
                trade_id: Some(id),
                side,
                price,
                size,
                ..
            } if id == wanted => Some((*side, *price, *size)),
            _ => None,
        })
    };
    assert_eq!(side_of("493278910"), Some((Side::Buy, 47077.5, 10.0)));
    assert_eq!(side_of("493278929"), Some((Side::Sell, 47089.5, 10000.0)));
    assert_eq!(side_of("ETH-325510269"), Some((Side::Buy, 1550.6, 53.0)));
    assert_eq!(side_of("ETH-325510271"), Some((Side::Sell, 1550.9, 196.0)));
}

#[test]
fn subscribe_answers_refusals_heartbeat_and_resubscribe() {
    let c = connection();
    let mut replay = Replay::open(&DERIBIT, &c).unwrap();
    let sent = requests(&replay);
    let sub = |id: u64, channels: &[&str]| serde_json::json!({"jsonrpc": "2.0", "id": id, "method": "public/subscribe", "params": {"channels": channels}});
    assert_eq!(
        sent,
        [
            serde_json::json!({"jsonrpc": "2.0", "id": 1, "method": "public/set_heartbeat", "params": {"interval": 30}}),
            sub(
                2,
                &["trades.BTC-PERPETUAL.100ms", "book.BTC-PERPETUAL.100ms"]
            ),
            sub(
                3,
                &["trades.ETH-PERPETUAL.100ms", "book.ETH-PERPETUAL.100ms"]
            ),
            sub(
                4,
                &[
                    "trades.BTC_USDC-PERPETUAL.100ms",
                    "book.BTC_USDC-PERPETUAL.100ms"
                ]
            ),
        ]
    );
    let (btc, eth, usdc) = (c.members[0].id, c.members[1].id, c.members[2].id);
    let before = replay.rec.events.len();
    // the answer of set_heartbeat, the answer of BTC with both channels (a recorded answer lists them in any order),
    // ETH with only its book (trades.ETH unknown to the venue: absent), BTC_USDC refused by an error
    replay.text(
        r#"{"jsonrpc":"2.0","id":1,"result":"ok","usIn":1,"usOut":2,"usDiff":1,"testnet":false}"#,
        1,
    );
    replay.text(r#"{"jsonrpc":"2.0","id":2,"result":["book.BTC-PERPETUAL.100ms","trades.BTC-PERPETUAL.100ms"],"usIn":1}"#, 1);
    replay.text(
        r#"{"jsonrpc":"2.0","id":3,"result":["book.ETH-PERPETUAL.100ms"],"usIn":1}"#,
        1,
    );
    replay.text(
        r#"{"jsonrpc":"2.0","id":4,"error":{"message":"Invalid params","code":-32602},"usIn":1}"#,
        1,
    );
    let ev = replay.rec.events.split_off(before);
    assert_eq!(ev[0], Recorded::Subscribed(btc, Stream::Trades));
    assert_eq!(ev[1], Recorded::Subscribed(btc, Stream::Books));
    assert_eq!(
        ev[2],
        Recorded::Refused(
            Some(eth),
            "deribit: trades.ETH-PERPETUAL.100ms is not in the subscribe answer".into()
        )
    );
    assert_eq!(ev[3], Recorded::Subscribed(eth, Stream::Books));
    assert!(matches!(&ev[4], Recorded::Refused(Some(i), r) if *i == usdc && r.contains("-32602")));
    assert!(matches!(&ev[5], Recorded::Refused(Some(i), _) if *i == usdc));
    assert_eq!(ev.len(), 6);

    // heartbeats of the venue are alive; a test_request is answered with public/test, and the answer to that is
    // NOT a sign of life (only what the venue sends on its own is)
    let before = replay.rec.events.len();
    replay.text(
        r#"{"params":{"type":"heartbeat"},"method":"heartbeat","jsonrpc":"2.0"}"#,
        1,
    );
    replay.text(
        r#"{"params":{"type":"test_request"},"method":"heartbeat","jsonrpc":"2.0"}"#,
        1,
    );
    let last = requests(&replay).pop().unwrap();
    assert_eq!(last["method"], "public/test");
    let id = last["id"].as_u64().unwrap();
    replay.text(
        &format!(r#"{{"jsonrpc":"2.0","id":{id},"result":{{"version":"1.2.26"}},"usIn":1}}"#),
        1,
    );
    let ev = replay.rec.events.split_off(before);
    assert_eq!(
        ev.iter().filter(|e| matches!(e, Recorded::Alive)).count(),
        2,
        "two venue heartbeats, no alive for the answer to our public/test: {ev:?}"
    );
    assert_eq!(
        ev.iter().filter(|e| matches!(e, Recorded::Send(_))).count(),
        1
    );
    assert_eq!(ev.len(), 3);

    // resubscribe of one book: unsubscribe and subscribe of its book channel only
    let n = requests(&replay).len();
    replay.resubscribe(eth);
    let new: Vec<Value> = requests(&replay).split_off(n);
    assert_eq!(new.len(), 2);
    assert_eq!(new[0]["method"], "public/unsubscribe");
    assert_eq!(
        new[0]["params"]["channels"],
        serde_json::json!(["book.ETH-PERPETUAL.100ms"])
    );
    assert_eq!(new[1]["method"], "public/subscribe");
    assert_eq!(
        new[1]["params"]["channels"],
        serde_json::json!(["book.ETH-PERPETUAL.100ms"])
    );
    // its answer subscribes the book again
    let id = new[1]["id"].as_u64().unwrap();
    let before = replay.rec.events.len();
    replay.text(
        &format!(r#"{{"jsonrpc":"2.0","id":{id},"result":["book.ETH-PERPETUAL.100ms"]}}"#),
        1,
    );
    assert_eq!(
        replay.rec.events[before..],
        [Recorded::Subscribed(eth, Stream::Books)]
    );

    // the recorded answer of the first subscribe (6 channels, any order) fits the BTC request
    let mut again = Replay::open(&DERIBIT, &c).unwrap();
    let before = again.rec.events.len();
    again.text(r#"{"jsonrpc":"2.0","id":2,"result":["trades.ETH-PERPETUAL.100ms","trades.BTC-PERPETUAL.100ms","ticker.ETH-PERPETUAL.100ms","ticker.BTC-PERPETUAL.100ms","book.ETH-PERPETUAL.100ms","book.BTC-PERPETUAL.100ms"],"usIn":1}"#, 1);
    assert_eq!(again.rec.events.len() - before, 2);

    // only the streams of a member; no heartbeat without an interval
    let mut c2 = connection();
    c2.members[1].streams = Streams::of(&[Stream::Trades]);
    c2.members[2].streams = Streams::NONE;
    c2.limits.heartbeat_interval = None;
    let sent = requests(&Replay::open(&DERIBIT, &c2).unwrap());
    assert_eq!(sent.len(), 2);
    assert_eq!(
        sent[1]["params"]["channels"],
        serde_json::json!(["trades.ETH-PERPETUAL.100ms"])
    );
}

#[test]
fn options_streams_and_the_heartbeat_range() {
    let mut c = connection();
    c.members[0].streams = Streams::of(&[Stream::Bbo]);
    assert!(DERIBIT.connect(&c).err().unwrap().contains("bbo"));
    let mut c = connection();
    c.options.insert("x".into(), 1.into());
    assert!(
        DERIBIT
            .connect(&c)
            .err()
            .unwrap()
            .contains("unknown option")
    );
    for secs in [
        Duration::from_secs(9),
        Duration::from_secs(301),
        Duration::from_millis(30_500),
    ] {
        let mut c = connection();
        c.limits.heartbeat_interval = Some(secs);
        let e = DERIBIT.connect(&c).err().unwrap();
        assert!(e.contains("10 to 300"), "{e}");
    }
    for secs in [10, 300] {
        let mut c = connection();
        c.limits.heartbeat_interval = Some(Duration::from_secs(secs));
        assert!(DERIBIT.connect(&c).is_ok());
    }
    assert_eq!(
        DERIBIT.streams(),
        Streams::of(&[Stream::Trades, Stream::Books])
    );
}

fn feed(frames: &[&str]) -> Vec<Recorded> {
    let mut replay = Replay::open(&DERIBIT, &connection()).unwrap();
    let before = replay.rec.events.len();
    for f in frames {
        replay.text(f, 1);
    }
    replay.rec.events.split_off(before)
}

/// Sequence rules through the real book: a mismatch of `prev_change_id` is a gap; a new snapshot restarts the chain
/// (also after the venue restarted its numbering).
#[test]
fn gap_and_a_restarted_sequence_through_the_book() {
    let c = connection();
    let id = c.members[0].id;
    let mut replay = Replay::open(&DERIBIT, &c).unwrap();
    let mut book = Book::new(
        DERIBIT.integrity(c.instruments.get(id).unwrap()),
        Config::default(),
    );
    let frame = |kind: &str, seq: u64, prev: Option<u64>, levels: &str| {
        let prev = prev.map_or(String::new(), |p| format!(r#","prev_change_id":{p}"#));
        format!(
            r#"{{"jsonrpc":"2.0","method":"subscription","params":{{"channel":"book.BTC-PERPETUAL.100ms","data":{{"timestamp":1797709191562,"type":"{kind}","change_id":{seq},"instrument_name":"BTC-PERPETUAL",{levels}{prev}}}}}}}"#
        )
    };
    let snap = r#""bids":[["new",100.0,2.0]],"asks":[["new",101.0,1.0]]"#;
    let chg = r#""bids":[["change",100.0,3.0]],"asks":[["delete",101.0,0.0],["new",102.0,1.0e2]]"#;
    let script = [
        frame("snapshot", 100, None, snap),
        frame("change", 105, Some(100), chg),
        // a change that skips one: gap
        frame("change", 120, Some(110), chg),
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
                } => {
                    outcomes.push(book.apply_snapshot(&BookSnapshot {
                        instrument: *instrument,
                        stamp: *stamp,
                        bids,
                        asks,
                        marks: *marks,
                    }));
                }
                Recorded::Delta {
                    instrument,
                    stamp,
                    bids,
                    asks,
                    marks,
                } => {
                    outcomes.push(book.apply_delta(&BookDelta {
                        instrument: *instrument,
                        stamp: *stamp,
                        bids,
                        asks,
                        marks: *marks,
                    }));
                }
                _ => {}
            }
        }
        seen = replay.rec.events.len();
    }
    assert!(matches!(outcomes[0], Outcome::Applied { .. }));
    assert!(matches!(outcomes[1], Outcome::Applied { changed: true }));
    assert!(matches!(outcomes[2], Outcome::Resubscribe(_)), "gap");
    // 1.0e2 is 100: the exponent form of the venue
    let ev = feed(&[&frame(
        "snapshot",
        5,
        None,
        r#""bids":[["new",1.0e2,1.6e4]],"asks":[]"#,
    )]);
    let Recorded::Snapshot { bids, .. } = &ev[0] else {
        panic!("{ev:?}")
    };
    assert_eq!(
        (bids[0].price.to_f64(), bids[0].size.to_f64()),
        (100.0, 16000.0)
    );
    // a restarted numbering: a snapshot with a lower change_id is accepted and the chain goes on from it
    let mut book = Book::new(
        DERIBIT.integrity(c.instruments.get(id).unwrap()),
        Config::default(),
    );
    let low = |kind, seq, prev| frame(kind, seq, prev, snap);
    let mut replay = Replay::open(&DERIBIT, &c).unwrap();
    let mut applied = Vec::new();
    let mut seen = 0;
    for f in [
        low("snapshot", 100, None),
        low("snapshot", 7, None),
        low("change", 8, Some(7)),
    ] {
        replay.text(&f, 1);
        for e in &replay.rec.events[seen..] {
            match e {
                Recorded::Snapshot {
                    instrument,
                    stamp,
                    bids,
                    asks,
                    marks,
                } => applied.push(book.apply_snapshot(&BookSnapshot {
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
                } => applied.push(book.apply_delta(&BookDelta {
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
    assert!(
        applied.iter().all(|o| matches!(o, Outcome::Applied { .. })),
        "{applied:?}"
    );
}

#[test]
fn malformed_truncated_and_unparsable_frames_do_not_panic() {
    let trade = r#"{"jsonrpc":"2.0","method":"subscription","params":{"channel":"trades.BTC-PERPETUAL.100ms","data":[{"timestamp":1797709191356,"price":47077.5,"direction":"buy","index_price":1.0,"instrument_name":"BTC-PERPETUAL","trade_seq":1,"amount":10.0,"trade_id":"7","contracts":1.0}]}}"#;
    let book = r#"{"jsonrpc":"2.0","method":"subscription","params":{"channel":"book.BTC-PERPETUAL.100ms","data":{"timestamp":1797709191256,"type":"snapshot","change_id":5,"instrument_name":"BTC-PERPETUAL","bids":[["new",100.0,2.0]],"asks":[["new",101.0,1.0]]}}}"#;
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
        r#"{"jsonrpc":"2.0","id":99,"result":"ok"}"#,
        r#"{"jsonrpc":"2.0","error":{"code":11050,"data":"invalid json","message":"bad_request"}}"#,
        r#"{"method":"mystery"}"#,
        r#"{"method":"subscription","params":{"channel":"ticker.BTC-PERPETUAL.100ms","data":{}}}"#,
        r#"{"method":"subscription","params":{"channel":"trades.BTC-PERPETUAL.100ms"}}"#,
        &trade.replace("BTC-PERPETUAL\",\"trade_seq", "XRP-PERPETUAL\",\"trade_seq"),
        &trade.replace("\"buy\"", "\"hold\""),
        &trade.replace("47077.5", "\"abc\""),
        &book.replace("\"snapshot\"", "\"other\""),
        &book.replace(r#"["new",100.0,2.0]"#, r#"["new",100.0]"#),
        &book.replace("\"change_id\":5", "\"change_id\":\"x\""),
        &book.replace("\"instrument_name\":\"BTC-PERPETUAL\",", ""),
    ] {
        let ev = feed(&[t]);
        assert!(
            ev.len() == 1 && matches!(ev[0], Recorded::Malformed(_)),
            "{t}: {ev:?}"
        );
    }
    // a level that is not a number, or with an unknown action, invalidates the book
    let ev = feed(&[&book.replace("100.0", "1e99999")]);
    assert!(matches!(ev[..], [Recorded::Unparsable(_)]), "{ev:?}");
    let ev = feed(&[&book.replace("\"new\",100.0", "\"move\",100.0")]);
    assert!(matches!(ev[..], [Recorded::Unparsable(_)]), "{ev:?}");
    // an empty side is a valid snapshot
    let ev = feed(&[&book.replace(r#"[["new",101.0,1.0]]"#, "[]")]);
    assert!(
        matches!(&ev[..], [Recorded::Snapshot { asks, .. }] if asks.is_empty()),
        "{ev:?}"
    );
}

/// USDC perpetuals are linear and report base coin (probe: BTC_USDC-PERPETUAL amounts of 0.6743); inverse ones USD.
#[test]
fn usdc_amounts_are_base_coin_and_inverse_amounts_are_usd() {
    let c = connection();
    let (btc, usdc) = (c.members[0].id, c.members[2].id);
    let frame = |name: &str, price: &str, amount: &str| {
        format!(
            r#"{{"jsonrpc":"2.0","method":"subscription","params":{{"channel":"trades.{name}.100ms","data":[{{"timestamp":1797715188528,"price":{price},"direction":"sell","instrument_name":"{name}","trade_seq":1,"amount":{amount},"trade_id":"1"}}]}}}}"#
        )
    };
    let ev = feed(&[
        &frame("BTC_USDC-PERPETUAL", "47189.5", "0.6743"),
        &frame("BTC-PERPETUAL", "47189.5", "4720.0"),
    ]);
    let mut out = Vec::new();
    for e in &ev {
        let Recorded::Trade {
            instrument,
            stamp,
            price,
            size,
            side,
            trade_id,
        } = e
        else {
            panic!("{e:?}")
        };
        let spec = SizeSpec::of(c.instruments.get(*instrument).unwrap());
        let t = TradeIds::default().trade(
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
        out.push((*instrument, t.size, t.notional_usd));
    }
    assert_eq!(out[0], (usdc, 0.6743, 0.6743 * 47189.5));
    assert_eq!(out[1], (btc, 4720.0 / 47189.5, 4720.0));
}

/// `DUMP_TRADES=<file>` writes every trade of the recording as a JSON line for the comparison with QuestDB.
#[test]
fn dump_trades_for_the_stored_row_comparison() {
    let Ok(path) = std::env::var("DUMP_TRADES") else {
        return;
    };
    let dir = std::env::var("INGEST_FIXTURES").unwrap();
    let c = connection();
    let mut replay = Replay::open(&DERIBIT, &c).unwrap();
    for (recv, text) in read(&format!("{dir}/deribit/frames.jsonl"))
        .iter()
        .filter(|(_, t)| !is_answer(t))
    {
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

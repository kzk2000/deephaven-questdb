//! The Coinbase adapter against a recording (`tests/fixtures/coinbase`, the first 120 frames of a live session with
//! the two snapshots cut to 30 levels a side). `COINBASE_FULL_RECORDING=<frames.jsonl>` replays a whole recording.
#![allow(clippy::expect_used, clippy::panic)]

use ingest::book::State;
use ingest::derive::convert::SizeSpec;
use ingest::derive::pipeline::{Pipeline, PipelineConfig};
use ingest::events::Stamp;
use ingest::rows::Side;
use ingest::venues::coinbase::Coinbase;
use ingest::venues::testkit::{Recorded, Replay, spot_connection};
use ingest::venues::{Stream, Streams};
use serde_json::Value;

fn frames(path: &str) -> Vec<(i64, String)> {
    std::fs::read_to_string(path)
        .expect("fixture")
        .lines()
        .map(|l| {
            let v: Value = serde_json::from_str(l).expect("line");
            (
                v["recv_ns"].as_i64().expect("recv_ns"),
                v["text"].as_str().expect("text").to_owned(),
            )
        })
        .collect()
}

fn session(streams: Streams) -> Replay {
    let c = spot_connection(
        "COINBASE",
        &[("BTC-USD", "BTC-USD"), ("ETH-USD", "ETH-USD")],
        streams,
    );
    Replay::open(&Coinbase, &c).expect("connect")
}

fn replay(path: &str) -> Replay {
    let mut s = session(Streams::of(&Stream::ALL));
    for (recv, text) in frames(path) {
        s.text(&text, recv);
    }
    s
}

const EXCERPT: &str = "tests/fixtures/coinbase/frames.jsonl";

#[test]
fn subscribes_each_product_alone_with_the_channels_of_its_streams() {
    let s = session(Streams::of(&[Stream::Trades, Stream::Books]));
    assert_eq!(
        s.rec.sent(),
        [
            r#"{"type":"subscribe","product_ids":["BTC-USD"],"channels":["heartbeat","matches","level2_batch"]}"#,
            r#"{"type":"subscribe","product_ids":["ETH-USD"],"channels":["heartbeat","matches","level2_batch"]}"#,
        ]
    );
}

#[test]
fn the_recording_becomes_events_without_a_malformed_frame() {
    let s = replay(EXCERPT);
    assert_eq!(s.rec.malformed(), 0);
    // 36 matches + 2 last_match, 38 tickers, 2 snapshots, 39 l2updates, 2 heartbeats, acks for 3 channels x 2 products
    assert_eq!(s.rec.trades(), 38);
    assert_eq!(s.rec.quotes(), 38);
    assert_eq!(s.rec.snapshots(), 2);
    assert_eq!(s.rec.deltas(), 39);
    assert_eq!(s.rec.count(|e| matches!(e, Recorded::Alive)), 2);
    assert_eq!(s.rec.count(|e| matches!(e, Recorded::Subscribed(..))), 6);
}

#[test]
fn a_match_is_stored_with_the_takers_side() {
    let s = replay(EXCERPT);
    // maker side "buy" at 47009.92 = the bid: the taker sold
    let found = s.rec.events.iter().find_map(|e| match e {
        Recorded::Trade {
            trade_id: Some(id),
            price,
            size,
            side,
            stamp,
            ..
        } if id == "1194572319" => Some((*price, *size, *side, *stamp)),
        _ => None,
    });
    let (price, size, side, stamp) = found.expect("trade 1194572319");
    assert_eq!((price, size, side), (47009.92, 3e-8, Side::Sell));
    assert_eq!(stamp.exchange, Some(1_797_709_361_908_029_000));
    assert!(stamp.receipt > stamp.exchange.unwrap_or(i64::MAX));
}

#[test]
fn the_taker_side_agrees_with_the_ticker_side_of_the_same_trade() {
    // ticker.side is the taker's: it must equal the stored side of the match with the same id
    let mut taker = std::collections::HashMap::new();
    for (_, text) in frames(EXCERPT) {
        let v: Value = serde_json::from_str(&text).expect("frame");
        if v["type"] == "ticker" {
            taker.insert(
                v["trade_id"].as_u64().expect("id").to_string(),
                v["side"].as_str().expect("side").to_owned(),
            );
        }
    }
    let s = replay(EXCERPT);
    let mut checked = 0;
    for e in &s.rec.events {
        if let Recorded::Trade {
            trade_id: Some(id),
            side,
            ..
        } = e
        {
            let want = if taker[id] == "buy" {
                Side::Buy
            } else {
                Side::Sell
            };
            assert_eq!(*side, want, "trade {id}");
            checked += 1;
        }
    }
    assert_eq!(checked, 38);
}

#[test]
fn a_ticker_gives_the_quote() {
    let s = replay(EXCERPT);
    let q = s.rec.events.iter().find_map(|e| match e {
        Recorded::Quote(q) if q.bid == 1547.84 => Some(*q),
        _ => None,
    });
    let q = q.expect("eth ticker");
    assert_eq!(
        (q.bid_size, q.ask, q.ask_size),
        (0.09691111, 1547.90, 2.41649712)
    );
}

#[test]
fn snapshot_and_updates_keep_a_consistent_book() {
    // the recording's books must stay valid and uncrossed through every update of the excerpt
    let c = spot_connection(
        "COINBASE",
        &[("BTC-USD", "BTC-USD"), ("ETH-USD", "ETH-USD")],
        Streams::of(&Stream::ALL),
    );
    let mut pipes: Vec<_> = c
        .members
        .iter()
        .map(|m| {
            let i = c.instruments.get(m.id).expect("instrument");
            Pipeline::new(
                m.id,
                SizeSpec::of(i),
                ingest::book::rules::NoCheck,
                &PipelineConfig::default(),
            )
        })
        .collect();
    let s = replay(EXCERPT);
    let mut rows = Vec::new();
    for e in &s.rec.events {
        match e {
            Recorded::Snapshot {
                instrument,
                stamp,
                bids,
                asks,
                marks,
            } => {
                let ev = ingest::events::BookSnapshot {
                    instrument: *instrument,
                    stamp: *stamp,
                    bids,
                    asks,
                    marks: *marks,
                };
                assert!(pipes[instrument.index()].snapshot(&ev, &mut rows).is_none());
            }
            Recorded::Delta {
                instrument,
                stamp,
                bids,
                asks,
                marks,
            } => {
                let ev = ingest::events::BookDelta {
                    instrument: *instrument,
                    stamp: *stamp,
                    bids,
                    asks,
                    marks: *marks,
                };
                assert!(pipes[instrument.index()].delta(&ev, &mut rows).is_none());
            }
            _ => {}
        }
    }
    let _ = Stamp::default();
    for p in &pipes {
        assert_eq!(p.book().state(), State::Live);
    }
}

#[test]
fn an_error_names_the_refused_product() {
    let mut s = session(Streams::of(&Stream::ALL));
    s.text(r#"{"type":"error","message":"Failed to subscribe","reason":"ETH-USD is not a valid product"}"#, 1);
    s.text(r#"{"type":"error","message":"Malformed JSON"}"#, 2);
    let refused: Vec<_> = s
        .rec
        .events
        .iter()
        .filter(|e| matches!(e, Recorded::Refused(..)))
        .collect();
    assert!(matches!(refused[0], Recorded::Refused(Some(_), m) if m.contains("not a valid")));
    assert!(matches!(refused[1], Recorded::Refused(None, _)));
}

#[test]
fn garbage_is_counted_and_unknown_types_ignored() {
    let mut s = session(Streams::of(&Stream::ALL));
    s.text("not json", 1);
    s.text(
        r#"{"type":"match","product_id":"BTC-USD","price":"x","size":"1","side":"buy"}"#,
        2,
    );
    s.text(
        r#"{"type":"match","product_id":"DOGE-USD","price":"1","size":"1","side":"buy"}"#,
        3,
    );
    s.text(r#"{"type":"something_new","product_id":"BTC-USD"}"#, 4);
    assert_eq!(s.rec.malformed(), 3);
    assert_eq!(s.rec.trades(), 0);
}

#[test]
fn resubscribe_asks_for_a_fresh_book_of_that_product_only() {
    let mut s = session(Streams::of(&Stream::ALL));
    let id = spot_connection("COINBASE", &[("BTC-USD", "BTC-USD")], Streams::NONE).members[0].id;
    let before = s.rec.sent().len();
    s.resubscribe(id);
    let sent = s.rec.sent();
    assert_eq!(sent.len(), before + 2);
    assert!(
        sent[before].contains(
            r#""type":"unsubscribe","product_ids":["BTC-USD"],"channels":["level2_batch"]"#
        )
    );
    assert!(
        sent[before + 1].contains(
            r#""type":"subscribe","product_ids":["BTC-USD"],"channels":["level2_batch"]"#
        )
    );
}

#[test]
fn an_error_names_the_product_exactly() {
    let mut s = session(Streams::of(&Stream::ALL));
    let btc = spot_connection("COINBASE", &[("BTC-USD", "BTC-USD")], Streams::NONE).members[0].id;
    // a reason about a product we do not run, one that contains ours as a part, is nobody's refusal
    s.text(
        r#"{"type":"error","message":"Failed to subscribe","reason":"BTC-USDT is not a valid product"}"#,
        1,
    );
    s.text(
        r#"{"type":"error","message":"Failed to subscribe","reason":"WBTC-USD is not a valid product"}"#,
        2,
    );
    s.text(
        r#"{"type":"error","message":"Failed to subscribe","reason":"BTC-USD is not a valid product"}"#,
        3,
    );
    let refused: Vec<_> = s
        .rec
        .events
        .iter()
        .filter_map(|e| match e {
            Recorded::Refused(id, _) => Some(*id),
            _ => None,
        })
        .collect();
    assert_eq!(refused, [None, None, Some(btc)]);
}

#[test]
fn a_level_with_an_unknown_side_invalidates_the_book() {
    let mut s = session(Streams::of(&Stream::ALL));
    let btc = spot_connection("COINBASE", &[("BTC-USD", "BTC-USD")], Streams::NONE).members[0].id;
    s.text(
        r#"{"type":"l2update","product_id":"BTC-USD","time":"2026-01-01T00:00:00.000000Z","changes":[["hold","100.0","1"]]}"#,
        1,
    );
    assert_eq!(s.rec.deltas(), 0);
    assert_eq!(s.rec.malformed(), 0);
    assert!(
        s.rec
            .events
            .iter()
            .any(|e| matches!(e, Recorded::Unparsable(id) if *id == btc))
    );
}

#[test]
#[ignore = "needs COINBASE_FULL_RECORDING"]
fn a_whole_recording_parses_without_a_malformed_frame() {
    let Ok(path) = std::env::var("COINBASE_FULL_RECORDING") else {
        return;
    };
    let s = replay(&path);
    assert_eq!(s.rec.malformed(), 0);
    println!(
        "trades {} quotes {} snapshots {} deltas {}",
        s.rec.trades(),
        s.rec.quotes(),
        s.rec.snapshots(),
        s.rec.deltas()
    );
}

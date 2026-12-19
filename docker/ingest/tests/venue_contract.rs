#![allow(clippy::expect_used)]

//! A dummy venue that proves the adapter contract (`ingest::venues`). Its protocol is JSON lines:
//! `{"t":"trade","p":"BTC","px":..,"sz":..,"side":"buy","id":".."}`, `{"t":"book","p":..,"bids":[["px","sz"]],
//! "asks":[..],"snap":true,"seq":N,"prev":N}`, `{"t":"quote",..}`, `{"t":"hb"}`, `{"t":"sub","p":..}` (ack),
//! `{"t":"err","p":..,"msg":..}`. A real adapter looks the same, only with the venue's frames.

mod support;

use ingest::rows::Side;
use ingest::venues::testkit::{Recorded, Replay, spot_connection};
use ingest::venues::{Adapter, Registry, Stream, Streams};
use serde_json::Value;
use support::dummy::DUMMY;

fn session() -> Replay {
    let c = spot_connection(
        "DUMMY",
        &[("BTC-USD", "BTC"), ("ETH-USD", "ETH")],
        Streams::of(&Stream::ALL),
    );
    Replay::open(&DUMMY, &c).expect("connect")
}

#[test]
fn registry_finds_the_adapter_by_stored_name() {
    let registry = Registry::new().with(&DUMMY);
    assert!(registry.get("DUMMY").is_some());
    assert!(registry.get("NOPE").is_none());
    assert_eq!(registry.exchanges().collect::<Vec<_>>(), ["DUMMY"]);
}

#[test]
fn opening_subscribes_every_member() {
    let s = session();
    assert_eq!(
        s.rec.sent(),
        [r#"{"op":"sub","p":"BTC"}"#, r#"{"op":"sub","p":"ETH"}"#]
    );
}

#[test]
fn unknown_option_is_refused_before_any_connect() {
    let mut c = spot_connection(
        "DUMMY",
        &[("BTC-USD", "BTC")],
        Streams::of(&[Stream::Trades]),
    );
    c.options.insert("typo".into(), Value::Bool(true));
    assert!(DUMMY.connect(&c).err().is_some_and(|e| e.contains("typo")));
}

#[test]
fn frames_become_events_with_the_receipt_time() {
    let mut s = session();
    let before = s.rec.events.len();
    s.text(
        r#"{"t":"trade","p":"ETH","px":10.5,"sz":2,"side":"buy","id":"7"}"#,
        42,
    );
    s.text(r#"{"t":"hb"}"#, 43);
    s.text(r#"{"t":"sub","p":"BTC"}"#, 44);
    s.text(r#"{"t":"err","p":"BTC","msg":"bad"}"#, 45);
    let e = &s.rec.events[before..];
    assert!(
        matches!(&e[0], Recorded::Trade { stamp, price, size, side: Side::Buy, trade_id: Some(t), .. }
        if stamp.receipt == 42 && *price == 10.5 && *size == 2.0 && t == "7")
    );
    assert_eq!(e[1], Recorded::Alive);
    assert!(matches!(e[2], Recorded::Subscribed(_, Stream::Books)));
    assert!(matches!(&e[3], Recorded::Refused(Some(_), m) if m == "bad"));
}

#[test]
fn bad_frames_are_counted_not_fatal() {
    let mut s = session();
    s.text("{{{", 1);
    s.text(r#"{"t":"trade","p":"XRP","px":1,"sz":1}"#, 2);
    s.text(r#"{"t":"zzz","p":"BTC"}"#, 3);
    s.text(r#"{"t":"trade","p":"BTC"}"#, 4);
    assert_eq!(s.rec.malformed(), 4);
    assert_eq!(s.rec.trades(), 0);
}

#[test]
fn an_unparsable_level_invalidates_instead_of_skipping() {
    let mut s = session();
    s.text(
        r#"{"t":"book","p":"BTC","snap":true,"seq":1,"bids":[["1e999999","1"]],"asks":[]}"#,
        1,
    );
    assert!(
        s.rec
            .events
            .iter()
            .any(|e| matches!(e, Recorded::Unparsable(_)))
    );
    assert_eq!(s.rec.snapshots(), 0);
}

#[test]
fn snapshot_then_delta_carry_marks_and_levels() {
    let mut s = session();
    s.text(
        r#"{"t":"book","p":"BTC","snap":true,"seq":1,"bids":[["99","2"]],"asks":[["101","3"]]}"#,
        10,
    );
    s.text(
        r#"{"t":"book","p":"BTC","seq":2,"prev":1,"bids":[["99","0"]],"asks":[]}"#,
        11,
    );
    assert_eq!((s.rec.snapshots(), s.rec.deltas()), (1, 1));
    let Some(Recorded::Delta { marks, bids, .. }) = s.rec.events.last() else {
        unreachable!("the last event is a delta")
    };
    assert_eq!((marks.seq, marks.prev_seq), (Some(2), Some(1)));
    assert_eq!(bids[0].size.to_f64(), 0.0);
}

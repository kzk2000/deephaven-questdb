//! Shared helpers of the integration tests.
#![allow(dead_code)]
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

use ingest::decimal::Decimal;
use ingest::events::{BookDelta, BookSnapshot, Level, Marks, Stamp};
use ingest::instrument::{ContractType, Instrument, InstrumentId, Instruments, SizeUnit};

pub fn d(text: &str) -> Decimal {
    Decimal::parse(text).unwrap()
}

pub fn lv(price: &str, size: &str) -> Level {
    Level::new(d(price), d(size))
}

pub fn levels(items: &[(&str, &str)]) -> Vec<Level> {
    items.iter().map(|(p, s)| lv(p, s)).collect()
}

pub fn instrument() -> InstrumentId {
    let mut all = Instruments::default();
    all.add(Instrument {
        exchange: "TEST".into(),
        symbol: "BTC-USD".into(),
        contract_type: ContractType::Spot,
        size_unit: SizeUnit::Base,
        contract_size: 1.0,
    })
}

pub fn stamp(receipt: i64) -> Stamp {
    Stamp {
        exchange: None,
        receipt,
    }
}

pub fn snapshot<'a>(
    bids: &'a [Level],
    asks: &'a [Level],
    marks: Marks,
    receipt: i64,
) -> BookSnapshot<'a> {
    BookSnapshot {
        instrument: instrument(),
        stamp: stamp(receipt),
        bids,
        asks,
        marks,
    }
}

pub fn delta<'a>(
    bids: &'a [Level],
    asks: &'a [Level],
    marks: Marks,
    receipt: i64,
) -> BookDelta<'a> {
    BookDelta {
        instrument: instrument(),
        stamp: stamp(receipt),
        bids,
        asks,
        marks,
    }
}

pub fn seq(seq: u64, prev: Option<u64>) -> Marks {
    Marks {
        seq: Some(seq),
        prev_seq: prev,
        checksum: None,
    }
}

/// Prices of one side as text, best first.
pub fn bid_prices(view: &ingest::book::BookView<'_>) -> Vec<String> {
    view.bids_best_first()
        .map(|l| l.price.to_string())
        .collect()
}

pub fn ask_prices(view: &ingest::book::BookView<'_>) -> Vec<String> {
    view.asks_best_first()
        .map(|l| l.price.to_string())
        .collect()
}

fn json_lines(path: &str) -> Vec<serde_json::Value> {
    std::fs::read_to_string(path)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

/// Recorded frames `(recv_ns, text)` of a `frames.jsonl`, without those `drop` selects.
pub fn read_frames(path: &str, drop: impl Fn(&str) -> bool) -> Vec<(i64, String)> {
    json_lines(path)
        .iter()
        .map(|v| (v["recv_ns"].as_i64().unwrap(), v["text"].as_str().unwrap()))
        .filter(|(_, t)| !drop(t))
        .map(|(r, t)| (r, t.to_string()))
        .collect()
}

/// Like `read_frames` with the connection `(recv_ns, conn, text)`; `fix` rewrites the text first.
pub fn read_conn_frames(
    path: &str,
    fix: impl Fn(&str) -> String,
    drop: impl Fn(&str) -> bool,
) -> Vec<(i64, i64, String)> {
    json_lines(path)
        .iter()
        .map(|v| {
            (
                v["recv_ns"].as_i64().unwrap(),
                v["conn"].as_i64().unwrap(),
                fix(v["text"].as_str().unwrap()),
            )
        })
        .filter(|(_, _, t)| !drop(t))
        .collect()
}

pub fn conn_frames(frames: &[(i64, i64, String)], conn: i64) -> Vec<(i64, &str)> {
    frames
        .iter()
        .filter(|(_, c, _)| *c == conn)
        .map(|(r, _, t)| (*r, t.as_str()))
        .collect()
}

/// The committed excerpt of a venue (`tests/fixtures/<excerpt>/venue.jsonl`) and, when `INGEST_FIXTURES`
/// has `<full>/frames.jsonl`, the whole recording.
pub fn recordings<T>(
    excerpt: &str,
    full: &str,
    read: impl Fn(&str) -> T,
) -> Vec<(&'static str, T)> {
    let dir = env!("CARGO_MANIFEST_DIR");
    let mut all = vec![(
        "excerpt",
        read(&format!("{dir}/tests/fixtures/{excerpt}/venue.jsonl")),
    )];
    match std::env::var("INGEST_FIXTURES") {
        Ok(d) if std::path::Path::new(&format!("{d}/{full}/frames.jsonl")).exists() => {
            all.push(("full", read(&format!("{d}/{full}/frames.jsonl"))));
        }
        _ => eprintln!(
            "INGEST_FIXTURES not set or without {full}/frames.jsonl: full recording skipped"
        ),
    }
    all
}

/// `DUMP_TRADES=<file>` and the `INGEST_FIXTURES` directory of the stored row comparison, if asked for.
pub fn dump_trades_target() -> Option<(String, String)> {
    let path = std::env::var("DUMP_TRADES").ok()?;
    Some((path, std::env::var("INGEST_FIXTURES").unwrap()))
}

/// Every trade of the recorded events as a JSON line; `spec` and `symbol` look up the instrument.
pub fn trade_dump_lines(
    events: &[ingest::venues::testkit::Recorded],
    spec: impl Fn(InstrumentId) -> ingest::derive::convert::SizeSpec,
    symbol: impl Fn(InstrumentId) -> String,
) -> String {
    use ingest::venues::testkit::Recorded;
    let mut ids = ingest::derive::convert::TradeIds::default();
    let mut out = String::new();
    for e in events {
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
            let t = ids.trade(&spec(*instrument), &ev);
            out += &format!(
                "{}\n",
                serde_json::json!({"symbol": symbol(*instrument), "id": t.trade_id.as_str(), "price": t.price, "size": t.size,
                    "side": format!("{:?}", t.side), "size_native": t.size_native, "notional_usd": t.notional_usd,
                    "exchange_ns": stamp.exchange, "receipt_ns": stamp.receipt})
            );
        }
    }
    out
}

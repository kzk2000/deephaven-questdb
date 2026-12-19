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

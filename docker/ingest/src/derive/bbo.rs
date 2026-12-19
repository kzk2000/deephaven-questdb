//! Top-of-book rows (table `bbo`), port of the former Python `BboHandler` (removed at the switch; semantics pinned by the tests of this module).
//!
//! An unchanged quote and a 0 / 0 quote are skipped. With a conflation interval at most one row per
//! interval is written and the newest held quote is written when due.
//!
//! Frozen feeds: the "last seen" quote outlives reconnects, so a feed that only repeats its last
//! quote after a resubscribe writes nothing and never counts as a change; the first quote after a
//! service start is always written.

use super::conflate::Conflator;
use super::convert::SizeSpec;
use crate::events::{QuoteEvent, Stamp};
use crate::instrument::InstrumentId;
use crate::rows::{Nanos, Quote, Row, RowData};

#[derive(Clone, Copy, PartialEq)]
struct State {
    bid: f64,
    bid_size: f64,
    ask: f64,
    ask_size: f64,
}

pub struct BboRows {
    instrument: InstrumentId,
    spec: SizeSpec,
    conflator: Conflator,
    last_seen: Option<State>,
    held: Option<(State, Stamp)>,
    last_change: Option<Nanos>,
    skipped: u64,
}

impl BboRows {
    /// `interval` 0 writes every change.
    pub fn new(instrument: InstrumentId, spec: SizeSpec, interval: Nanos) -> Self {
        Self {
            instrument,
            spec,
            conflator: Conflator::new(interval),
            last_seen: None,
            held: None,
            last_change: None,
            skipped: 0,
        }
    }

    pub fn on_quote(&mut self, quote: &QuoteEvent) -> Option<Row> {
        let state = State {
            bid: quote.bid,
            bid_size: self.spec.to_base(quote.bid, quote.bid_size),
            ask: quote.ask,
            ask_size: self.spec.to_base(quote.ask, quote.ask_size),
        };
        if self.last_seen == Some(state) || (quote.bid == 0.0 && quote.ask == 0.0) {
            self.skipped += 1;
            return None;
        }
        self.last_seen = Some(state);
        self.last_change = Some(quote.stamp.receipt);
        if self.conflator.offer(quote.stamp.receipt) {
            self.held = None;
            Some(self.row(state, quote.stamp))
        } else {
            self.held = Some((state, quote.stamp));
            None
        }
    }

    /// When a held quote is to be written.
    pub fn due(&self, now: Nanos) -> Option<Nanos> {
        self.conflator.due(now)
    }

    /// Writes the held quote if it is due at `now`.
    pub fn poll(&mut self, now: Nanos) -> Option<Row> {
        if !self.conflator.take_due(now) {
            return None;
        }
        let (state, stamp) = self.held.take()?;
        Some(self.row(state, stamp))
    }

    /// Receipt time of the last quote that differed from the one before.
    pub fn last_change(&self) -> Option<Nanos> {
        self.last_change
    }

    /// Quotes dropped as unchanged or empty.
    pub fn skipped(&self) -> u64 {
        self.skipped
    }

    /// Held quotes replaced by a newer one before they were written.
    pub fn replaced(&self) -> u64 {
        self.conflator.replaced()
    }

    fn row(&self, s: State, stamp: Stamp) -> Row {
        Row {
            instrument: self.instrument,
            receipt: stamp.receipt,
            exchange_time: stamp.exchange,
            data: RowData::Quote(Quote {
                bid: s.bid,
                bid_size: s.bid_size,
                ask: s.ask,
                ask_size: s.ask_size,
            }),
        }
    }
}

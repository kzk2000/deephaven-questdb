//! What a venue adapter emits. Adapters parse and follow their protocol, nothing else: no clock, no
//! books, no QuestDB. Sizes are as the venue reports them (its `size_unit`); `derive` converts.
//!
//! A level the adapter cannot parse (`Decimal::parse` fails, e.g. out of range) must never be skipped: on a
//! venue without sequence or checksum the book would be silently wrong. The adapter calls
//! `Pipeline::unparsable` (`Book::reject_unparsable`) instead, publishes nothing and resubscribes; the
//! reason `unparsable` is counted.
//!
//! Book events borrow their levels, so an adapter parses into a reused scratch `Vec<Level>` and the
//! steady state allocates nothing per message.

use crate::decimal::Decimal;
use crate::instrument::InstrumentId;
use crate::rows::{Nanos, Side};

/// When a message happened. `exchange` is the venue's own time if the message has one.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Stamp {
    pub exchange: Option<Nanos>,
    /// Host time at which the frame was received (the same for all events of one frame).
    pub receipt: Nanos,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Level {
    pub price: Decimal,
    /// Venue units. Zero deletes the level in a delta.
    pub size: Decimal,
}

impl Level {
    pub fn new(price: Decimal, size: Decimal) -> Self {
        Self { price, size }
    }
}

/// What the venue gives to check a book message. A venue fills the parts its protocol has
/// (see `book::rules`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Marks {
    /// Update id of this message: OKX `seqId`, Deribit `change_id`, Bybit `u`.
    pub seq: Option<u64>,
    /// Update id the venue says came before: OKX `prevSeqId` (-1 in a snapshot becomes `None`),
    /// Deribit `prev_change_id`.
    pub prev_seq: Option<u64>,
    /// Checksum the venue computed over the book after this message (Kraken).
    pub checksum: Option<u32>,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct TradeEvent<'a> {
    pub instrument: InstrumentId,
    pub stamp: Stamp,
    pub price: f64,
    /// Venue units.
    pub size: f64,
    /// Taker side.
    pub side: Side,
    /// Venue trade id; `None` gets an `rx-...` id in `derive`.
    pub trade_id: Option<&'a str>,
}

/// Best bid and ask as the venue sends them (ticker, `bbo` channel, L1 book).
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct QuoteEvent {
    pub instrument: InstrumentId,
    pub stamp: Stamp,
    pub bid: f64,
    pub bid_size: f64,
    pub ask: f64,
    pub ask_size: f64,
}

/// The whole book, replacing what was there. Levels in any order, zero sizes ignored.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct BookSnapshot<'a> {
    pub instrument: InstrumentId,
    pub stamp: Stamp,
    pub bids: &'a [Level],
    pub asks: &'a [Level],
    pub marks: Marks,
}

/// Level changes: size > 0 inserts or replaces, size 0 deletes (an absent level is not an error).
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct BookDelta<'a> {
    pub instrument: InstrumentId,
    pub stamp: Stamp,
    pub bids: &'a [Level],
    pub asks: &'a [Level],
    pub marks: Marks,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Event<'a> {
    Trade(TradeEvent<'a>),
    Quote(QuoteEvent),
    Snapshot(BookSnapshot<'a>),
    Delta(BookDelta<'a>),
}

impl Event<'_> {
    pub fn instrument(&self) -> InstrumentId {
        match self {
            Self::Trade(e) => e.instrument,
            Self::Quote(e) => e.instrument,
            Self::Snapshot(e) => e.instrument,
            Self::Delta(e) => e.instrument,
        }
    }
}

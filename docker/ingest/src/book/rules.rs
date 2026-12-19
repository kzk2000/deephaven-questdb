//! Integrity rules: how a venue lets a client know that its local book is still right.
//!
//! | Venue | Rule | Source |
//! |---|---|---|
//! | Coinbase `level2_batch`, Bitstamp, Binance `depth20`, Hyperliquid `l2Book` | [`NoCheck`] (snapshots, or no sequence documented) | see below |
//! | OKX `books` | [`PrevEqualsLast`] on `prevSeqId` / `seqId` (the checksum field is deprecated, always 0) | <https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-order-book-channel> |
//! | Deribit `book.<instrument>.<interval>` | [`PrevEqualsLast`] on `prev_change_id` / `change_id` | <https://docs.deribit.com/subscriptions/orderbook/bookinstrument_nameinterval.md> |
//! | Bybit `orderbook.<depth>.<symbol>` | [`IncreasingSeq`] on `u` (strictly increasing; no gap rule or checksum is documented, `u == 1` and every `snapshot` reset the book) | <https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook> |
//! | Kraken `book` | [`ChecksumRule`] with [`kraken_checksum`]: CRC32 of the top 10 asks then top 10 bids as digit strings | <https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2.md> |
//!
//! Binance diff streams (`U` / `u` / `pu`,
//! <https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/How-to-manage-a-local-order-book-correctly>)
//! are not used: we subscribe to `depth20` snapshots. Coinbase documents no sequence on its level2
//! channels (<https://docs.cdp.coinbase.com/exchange/websocket-feed/channels>).

use super::BookView;
use crate::events::Marks;

/// What to do with a delta, decided before it is applied.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict {
    Apply,
    /// Already covered (a duplicate or older update): ignore, not an error.
    Stale,
    /// Updates are missing: the book cannot be trusted.
    Gap,
}

/// A venue's integrity rule, plugged into [`super::Book`].
pub trait Integrity {
    /// A snapshot was accepted: remember its sequence.
    fn on_snapshot(&mut self, marks: &Marks);
    /// Called for a delta on a live book; on `Apply` the rule moves its own state forward.
    fn check_delta(&mut self, marks: &Marks) -> Verdict;
    /// Called after a snapshot or delta was applied. False = the book disagrees with the venue.
    fn verify(&mut self, view: &BookView<'_>, marks: &Marks) -> bool;
    /// The connection restarted; forget the sequence.
    fn reset(&mut self);
}

/// No rule (snapshot feeds, or nothing documented).
#[derive(Clone, Copy, Debug, Default)]
pub struct NoCheck;

impl Integrity for NoCheck {
    fn on_snapshot(&mut self, _: &Marks) {}
    fn check_delta(&mut self, _: &Marks) -> Verdict {
        Verdict::Apply
    }
    fn verify(&mut self, _: &BookView<'_>, _: &Marks) -> bool {
        true
    }
    fn reset(&mut self) {}
}

/// Each delta names the id of the one before it (OKX, Deribit): `prev_seq` must equal the last
/// `seq`. This also accepts OKX's empty heartbeat (`prev == seq == last`) and its documented
/// sequence reset after maintenance (`seqId < prevSeqId`, `prevSeqId` still equal to the last).
/// A delta without ids, or after a snapshot without ids, cannot be checked: a missing id on a
/// delta is a gap, a missing last id adopts the delta's.
#[derive(Clone, Copy, Debug, Default)]
pub struct PrevEqualsLast {
    last: Option<u64>,
}

impl Integrity for PrevEqualsLast {
    fn on_snapshot(&mut self, marks: &Marks) {
        self.last = marks.seq;
    }

    fn check_delta(&mut self, marks: &Marks) -> Verdict {
        let (Some(seq), Some(prev)) = (marks.seq, marks.prev_seq) else {
            return Verdict::Gap;
        };
        match self.last {
            Some(last) if last != prev => Verdict::Gap,
            _ => {
                self.last = Some(seq);
                Verdict::Apply
            }
        }
    }

    fn verify(&mut self, _: &BookView<'_>, _: &Marks) -> bool {
        true
    }

    fn reset(&mut self) {
        self.last = None;
    }
}

/// Update ids only grow (Bybit `u`). Bybit documents neither a step size nor a gap rule, only that
/// a `snapshot` or `u == 1` replaces the book, so by default a delta whose id is not above the last
/// one is ignored as stale and a jump is accepted. [`IncreasingSeq::consecutive`] also calls a jump
/// a gap: on 1,812 recorded `orderbook.1000.BTCUSD` deltas `u` rose by exactly 1 every time, but
/// that is observed, not promised.
#[derive(Clone, Copy, Debug, Default)]
pub struct IncreasingSeq {
    last: Option<u64>,
    consecutive: bool,
}

impl IncreasingSeq {
    pub fn consecutive() -> Self {
        Self {
            last: None,
            consecutive: true,
        }
    }
}

impl Integrity for IncreasingSeq {
    fn on_snapshot(&mut self, marks: &Marks) {
        self.last = marks.seq;
    }

    fn check_delta(&mut self, marks: &Marks) -> Verdict {
        let Some(seq) = marks.seq else {
            return Verdict::Gap;
        };
        match self.last {
            Some(last) if seq <= last => Verdict::Stale,
            Some(last) if self.consecutive && seq != last + 1 => Verdict::Gap,
            _ => {
                self.last = Some(seq);
                Verdict::Apply
            }
        }
    }

    fn verify(&mut self, _: &BookView<'_>, _: &Marks) -> bool {
        true
    }

    fn reset(&mut self) {
        self.last = None;
    }
}

/// The venue sends a checksum of its book with each message; `compute` rebuilds it from ours.
/// `compute` gets a reusable text buffer so the check allocates nothing.
pub struct ChecksumRule<F> {
    compute: F,
    scratch: Vec<u8>,
}

impl<F: FnMut(&BookView<'_>, &mut Vec<u8>) -> u32> ChecksumRule<F> {
    pub fn new(compute: F) -> Self {
        Self {
            compute,
            scratch: Vec::with_capacity(512),
        }
    }
}

impl<F: FnMut(&BookView<'_>, &mut Vec<u8>) -> u32> Integrity for ChecksumRule<F> {
    fn on_snapshot(&mut self, _: &Marks) {}

    fn check_delta(&mut self, _: &Marks) -> Verdict {
        Verdict::Apply
    }

    fn verify(&mut self, view: &BookView<'_>, marks: &Marks) -> bool {
        match marks.checksum {
            Some(expected) => (self.compute)(view, &mut self.scratch) == expected,
            None => true,
        }
    }

    fn reset(&mut self) {}
}

/// Kraken v2: top 10 asks (low to high) then top 10 bids (high to low); each level contributes the
/// price then the quantity as sent, with the point and leading zeros removed; CRC32 of that text.
/// `scratch` is cleared first.
pub fn kraken_checksum(view: &BookView<'_>, scratch: &mut Vec<u8>) -> u32 {
    use crate::decimal::DIGITS_LEN;
    scratch.clear();
    let mut buf = [0u8; DIGITS_LEN];
    for level in view
        .asks_best_first()
        .take(10)
        .chain(view.bids_best_first().take(10))
    {
        scratch.extend_from_slice(level.price.digits(&mut buf));
        scratch.extend_from_slice(level.size.digits(&mut buf));
    }
    crc32fast::hash(scratch)
}

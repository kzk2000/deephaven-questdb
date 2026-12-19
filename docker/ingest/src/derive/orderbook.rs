//! Order book rows (table `orderbooks`): the top levels, optionally conflated.
//!
//! Conflation (port of `BookConflator`): the first update after a quiet interval is written at
//! once, later ones mark the symbol held and the latest state of the live book is written when
//! [`OrderbookRows::due`] has passed, so the last state is never lost. A held state whose book is no
//! longer live (reconnect, invalid) is dropped, nothing is published from a book we cannot trust.
//!
//! Frozen feed rule: after [`OrderbookRows::on_reset`] the first book is published only if its top
//! levels differ from what was last published, so a feed that repeats a frozen snapshot after every
//! reconnect never looks fresh. The first book after a service start is always published. "Differ"
//! is a 64-bit hash of the converted levels (a collision, 2^-64, would skip one real change).

use super::conflate::Conflator;
use super::convert::SizeSpec;
use crate::book::BookView;
use crate::events::Stamp;
use crate::instrument::InstrumentId;
use crate::rows::{BookTop, Nanos, Row, RowData, SideLevels};

pub struct OrderbookRows {
    instrument: InstrumentId,
    spec: SizeSpec,
    depth: usize,
    conflator: Conflator,
    held: Option<Stamp>,
    last_published: Option<u64>,
    after_reset: bool,
    suppressed: u64,
    dropped_held: u64,
}

impl OrderbookRows {
    /// `interval` 0 writes every update.
    pub fn new(instrument: InstrumentId, spec: SizeSpec, depth: usize, interval: Nanos) -> Self {
        Self {
            instrument,
            spec,
            depth,
            conflator: Conflator::new(interval),
            held: None,
            last_published: None,
            after_reset: false,
            suppressed: 0,
            dropped_held: 0,
        }
    }

    /// The connection restarted: apply the frozen feed rule to the next book.
    pub fn on_reset(&mut self) {
        self.after_reset = true;
    }

    /// The book was crossed and is uncrossed: its next state is written at once.
    pub fn on_recovered(&mut self) {
        self.conflator.open();
        self.held = None;
    }

    /// A message changed the live book.
    pub fn on_book(&mut self, view: &BookView<'_>, stamp: Stamp) -> Option<Row> {
        if self.after_reset {
            self.after_reset = false;
            // the new state supersedes anything held from before the reset
            self.conflator.cancel();
            self.held = None;
            if Some(self.signature(view)) == self.last_published {
                self.suppressed += 1;
                return None;
            }
        }
        if self.conflator.offer(stamp.receipt) {
            self.held = None;
            Some(self.publish(view, stamp))
        } else {
            self.held = Some(stamp);
            None
        }
    }

    pub fn due(&self, now: Nanos) -> Option<Nanos> {
        self.conflator.due(now)
    }

    /// Writes the newest state if a held one is due; `view` is the live book, `None` if it is not.
    pub fn poll(&mut self, now: Nanos, view: Option<&BookView<'_>>) -> Option<Row> {
        if !self.conflator.take_due(now) {
            return None;
        }
        let stamp = self.held.take()?;
        match view {
            Some(view) => Some(self.publish(view, stamp)),
            None => {
                self.dropped_held += 1;
                None
            }
        }
    }

    /// First books after a reset that repeated what was published.
    pub fn suppressed(&self) -> u64 {
        self.suppressed
    }

    /// States replaced by a newer one before they were written.
    pub fn replaced(&self) -> u64 {
        self.conflator.replaced()
    }

    fn levels<'a>(
        &'a self,
        side: impl ExactSizeIterator<Item = &'a crate::events::Level> + Clone + 'a,
    ) -> impl ExactSizeIterator<Item = (f64, f64)> + Clone + 'a {
        let spec = self.spec;
        side.take(self.depth).map(move |level| {
            let price = level.price.to_f64();
            (price, spec.to_base(price, level.size.to_f64()))
        })
    }

    fn publish(&mut self, view: &BookView<'_>, stamp: Stamp) -> Row {
        let bids = SideLevels::from_levels(self.levels(view.bids_best_first()));
        let asks = SideLevels::from_levels(self.levels(view.asks_best_first()));
        self.last_published = Some(hash_levels(bids.as_flat(), asks.as_flat()));
        Row {
            instrument: self.instrument,
            receipt: stamp.receipt,
            exchange_time: stamp.exchange,
            data: RowData::Book(Box::new(BookTop { bids, asks })),
        }
    }

    fn signature(&self, view: &BookView<'_>) -> u64 {
        let mut hash = SEED;
        for (price, size) in self.levels(view.bids_best_first()) {
            hash = mix(mix(hash, price.to_bits()), size.to_bits());
        }
        hash = mix(hash, LEN_MARK);
        for (price, size) in self.levels(view.asks_best_first()) {
            hash = mix(mix(hash, price.to_bits()), size.to_bits());
        }
        hash
    }
}

const SEED: u64 = 0xcbf2_9ce4_8422_2325;
const LEN_MARK: u64 = 0x5bd1_e995;

#[inline]
fn mix(hash: u64, word: u64) -> u64 {
    (hash ^ word)
        .wrapping_mul(0x9E37_79B9_7F4A_7C15)
        .rotate_left(29)
}

/// Same value as `signature` over the already flattened `prices ++ sizes` layout.
fn hash_levels(bids: &[f64], asks: &[f64]) -> u64 {
    let mut hash = SEED;
    let side = |hash: &mut u64, flat: &[f64]| {
        let n = flat.len() / 2;
        for i in 0..n {
            *hash = mix(mix(*hash, flat[i].to_bits()), flat[n + i].to_bits());
        }
    };
    side(&mut hash, bids);
    hash = mix(hash, LEN_MARK);
    side(&mut hash, asks);
    hash
}

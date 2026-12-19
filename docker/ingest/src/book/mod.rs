//! The order book, one implementation for every venue.
//!
//! A [`Book`] takes a snapshot, then deltas, and says what to do next ([`Outcome`]). It is
//! `WaitingSnapshot` until a snapshot is accepted, `Live` afterwards, and `Invalid` after a gap,
//! a checksum mismatch or a crossed book; an invalid book shows no view, so nothing can be
//! published from it, and the caller must resubscribe that symbol (the reason is counted).
//! A new snapshot always replaces the book and makes it live again.
//!
//! The venue's integrity rule is the type parameter ([`rules`]). Levels live in sorted `Vec`s with
//! the best level last ([`side`]); applying a delta allocates nothing once the vectors have grown to
//! the book's size.
//!
//! # Structure choice
//!
//! Measured in `benches/book.rs` (results in `docs/ingest-book.md`): a sorted `Vec` against a
//! `BTreeMap` for 20 to 20,000 levels with updates near the best price. The `Vec` wins at every size
//! tried for the delta mix we see, so it is the only implementation.
//!
//! # Crossed books
//!
//! After a message is fully applied a best bid at or above the best ask is a corrupt book, except
//! on venues documented to cross: OKX says the best ask "may be lower than the best bid during the
//! pre-open period". No other venue documents a crossed state. [`Config::allow_crossed`] turns the
//! check off for those.

pub mod rules;
mod side;

use crate::events::{BookDelta, BookSnapshot, Level, Marks};
use crate::rows::Nanos;
use rules::{Integrity, Verdict};
use side::Side;

/// Why a book became invalid. Counted per book, see [`Book::count`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reason {
    /// The rule saw a missing update.
    Gap,
    /// Our book disagrees with the venue's checksum.
    Checksum,
    /// Best bid at or above best ask after a complete message.
    Crossed,
    /// More deltas arrived before the snapshot than the buffer holds.
    BufferOverflow,
}

impl Reason {
    pub const ALL: [Reason; 4] = [
        Self::Gap,
        Self::Checksum,
        Self::Crossed,
        Self::BufferOverflow,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Gap => "gap",
            Self::Checksum => "checksum",
            Self::Crossed => "crossed",
            Self::BufferOverflow => "buffer_overflow",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum State {
    WaitingSnapshot,
    Live,
    Invalid(Reason),
}

/// What a message did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    /// Applied; `changed` is false when the book was already like this.
    Applied { changed: bool },
    /// Not applied and nothing wrong: before the snapshot, while invalid, buffered or stale.
    Ignored,
    /// The book just became invalid: resubscribe this symbol and publish nothing from it.
    Resubscribe(Reason),
}

#[derive(Clone, Debug, Default)]
pub struct Config {
    /// Keep only this many best levels per side after every message (Kraken requires its
    /// subscribed depth). `None` keeps everything.
    pub max_depth: Option<usize>,
    /// Keep up to this many deltas that arrive before the snapshot and replay them after it
    /// (venues whose snapshot comes over REST). 0 drops them.
    pub buffer_before_snapshot: usize,
    /// Do not treat a crossed book as corrupt (OKX pre-open).
    pub allow_crossed: bool,
}

/// Read access to both sides, best level last in the slices; use the iterators for best first.
#[derive(Clone, Copy, Debug)]
pub struct BookView<'a> {
    bids: &'a [Level],
    asks: &'a [Level],
}

impl<'a> BookView<'a> {
    pub fn new(bids_worst_first: &'a [Level], asks_worst_first: &'a [Level]) -> Self {
        Self {
            bids: bids_worst_first,
            asks: asks_worst_first,
        }
    }

    pub fn best_bid(&self) -> Option<&'a Level> {
        self.bids.last()
    }

    pub fn best_ask(&self) -> Option<&'a Level> {
        self.asks.last()
    }

    pub fn bid_count(&self) -> usize {
        self.bids.len()
    }

    pub fn ask_count(&self) -> usize {
        self.asks.len()
    }

    /// Every bid, best first; `.take(n)` is the top n.
    pub fn bids_best_first(&self) -> impl ExactSizeIterator<Item = &'a Level> + Clone {
        self.bids.iter().rev()
    }

    pub fn asks_best_first(&self) -> impl ExactSizeIterator<Item = &'a Level> + Clone {
        self.asks.iter().rev()
    }
}

struct Buffered {
    bids: Vec<Level>,
    asks: Vec<Level>,
    receipt: Nanos,
    marks: Marks,
}

pub struct Book<I> {
    bids: Side<true>,
    asks: Side<false>,
    state: State,
    integrity: I,
    config: Config,
    scratch: Vec<Level>,
    buffered: Vec<Buffered>,
    counts: [u64; Reason::ALL.len()],
    dropped: u64,
    stale: u64,
    last_change: Option<Nanos>,
}

impl<I: Integrity> Book<I> {
    pub fn new(integrity: I, config: Config) -> Self {
        Self {
            bids: Side::default(),
            asks: Side::default(),
            state: State::WaitingSnapshot,
            integrity,
            config,
            scratch: Vec::new(),
            buffered: Vec::new(),
            counts: [0; Reason::ALL.len()],
            dropped: 0,
            stale: 0,
            last_change: None,
        }
    }

    pub fn state(&self) -> State {
        self.state
    }

    /// The book, only while live.
    pub fn view(&self) -> Option<BookView<'_>> {
        (self.state == State::Live).then(|| self.raw_view())
    }

    fn raw_view(&self) -> BookView<'_> {
        BookView {
            bids: self.bids.as_slice(),
            asks: self.asks.as_slice(),
        }
    }

    /// Receipt time of the last message that really changed the book (not a repeated snapshot).
    pub fn last_change(&self) -> Option<Nanos> {
        self.last_change
    }

    /// How often the book became invalid for `reason`.
    pub fn count(&self, reason: Reason) -> u64 {
        self.counts[reason as usize]
    }

    /// Deltas dropped before a snapshot or while invalid.
    pub fn dropped(&self) -> u64 {
        self.dropped
    }

    /// Deltas ignored because the rule found them already covered.
    pub fn stale(&self) -> u64 {
        self.stale
    }

    /// The connection restarted: wait for a snapshot. The old levels stay, to tell whether the next
    /// snapshot changed anything, but no view is given.
    pub fn reset(&mut self) {
        self.state = State::WaitingSnapshot;
        self.integrity.reset();
        self.buffered.clear();
    }

    pub fn apply_snapshot(&mut self, snapshot: &BookSnapshot<'_>) -> Outcome {
        let receipt = snapshot.stamp.receipt;
        let changed = self.bids.replace(snapshot.bids, &mut self.scratch)
            | self.asks.replace(snapshot.asks, &mut self.scratch);
        self.integrity.on_snapshot(&snapshot.marks);
        self.state = State::Live;
        if let Some(reason) = self.check(&snapshot.marks) {
            return self.invalidate(reason);
        }
        if changed {
            self.last_change = Some(receipt);
        }
        let mut changed = changed;
        if !self.buffered.is_empty() {
            let base = snapshot.marks.seq;
            for pending in std::mem::take(&mut self.buffered) {
                if matches!((base, pending.marks.seq), (Some(base), Some(seq)) if seq <= base) {
                    self.stale += 1;
                    continue;
                }
                match self.apply_live(
                    &pending.bids,
                    &pending.asks,
                    &pending.marks,
                    pending.receipt,
                ) {
                    Outcome::Applied { changed: c } => changed |= c,
                    Outcome::Ignored => {}
                    resubscribe @ Outcome::Resubscribe(_) => return resubscribe,
                }
            }
        }
        Outcome::Applied { changed }
    }

    pub fn apply_delta(&mut self, delta: &BookDelta<'_>) -> Outcome {
        match self.state {
            State::Live => {
                self.apply_live(delta.bids, delta.asks, &delta.marks, delta.stamp.receipt)
            }
            State::WaitingSnapshot if self.config.buffer_before_snapshot > 0 => {
                if self.buffered.len() >= self.config.buffer_before_snapshot {
                    return self.invalidate(Reason::BufferOverflow);
                }
                self.buffered.push(Buffered {
                    bids: delta.bids.to_vec(),
                    asks: delta.asks.to_vec(),
                    receipt: delta.stamp.receipt,
                    marks: delta.marks,
                });
                Outcome::Ignored
            }
            State::WaitingSnapshot | State::Invalid(_) => {
                self.dropped += 1;
                Outcome::Ignored
            }
        }
    }

    fn apply_live(
        &mut self,
        bids: &[Level],
        asks: &[Level],
        marks: &Marks,
        receipt: Nanos,
    ) -> Outcome {
        match self.integrity.check_delta(marks) {
            Verdict::Apply => {}
            Verdict::Stale => {
                self.stale += 1;
                return Outcome::Ignored;
            }
            Verdict::Gap => return self.invalidate(Reason::Gap),
        }
        let mut changed = false;
        for &level in bids {
            changed |= self.bids.apply(level);
        }
        for &level in asks {
            changed |= self.asks.apply(level);
        }
        if let Some(reason) = self.check(marks) {
            return self.invalidate(reason);
        }
        if changed {
            self.last_change = Some(receipt);
        }
        Outcome::Applied { changed }
    }

    /// Truncation, crossed check and the venue's own check, after a whole message.
    fn check(&mut self, marks: &Marks) -> Option<Reason> {
        if let Some(depth) = self.config.max_depth {
            self.bids.truncate_worst(depth);
            self.asks.truncate_worst(depth);
        }
        if !self.config.allow_crossed
            && let (Some(bid), Some(ask)) = (self.bids.best(), self.asks.best())
            && bid.price >= ask.price
        {
            return Some(Reason::Crossed);
        }
        let view = BookView {
            bids: self.bids.as_slice(),
            asks: self.asks.as_slice(),
        };
        if self.integrity.verify(&view, marks) {
            None
        } else {
            Some(Reason::Checksum)
        }
    }

    fn invalidate(&mut self, reason: Reason) -> Outcome {
        self.state = State::Invalid(reason);
        self.counts[reason as usize] += 1;
        self.buffered.clear();
        Outcome::Resubscribe(reason)
    }
}

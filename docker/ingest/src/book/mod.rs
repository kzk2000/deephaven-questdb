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
//! Measured in `benches/book.rs` (results in `BOOK.md`): a sorted `Vec` against a `BTreeMap` for 20 to
//! 20,000 levels with updates near the best price. The `Vec` wins for the delta mix we see, so it is
//! the only implementation.
//!
//! # Crossed books
//!
//! A best bid at or above the best ask after a complete message is a real state of any venue whose
//! matching is paused (Coinbase during cancel-only maintenance, OKX pre-open), and a resubscribe does
//! not end it. So a crossed book keeps applying updates but is `State::Crossed`: no [`Book::view`], hence
//! no row, and the episode is counted. It asks for a resubscribe only when it stays crossed for
//! [`Config::crossed_resubscribe_after`], and then not again until it was uncrossed or
//! [`Config::crossed_resubscribe_every`] passed. [`Book::take_recovered`] says the first uncrossed state
//! arrived, which derivations publish at once.
//!
//! # Unparsable levels
//!
//! A level the adapter cannot parse must never be skipped: on a venue without sequence or checksum the
//! book would be silently wrong. The adapter calls [`Book::reject_unparsable`] instead, which invalidates
//! the book with its own counted reason.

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
    /// The adapter could not parse a level of the message.
    Unparsable,
    /// Crossed for longer than the configured time.
    Crossed,
}

impl Reason {
    pub const ALL: [Reason; 4] = [Self::Gap, Self::Checksum, Self::Unparsable, Self::Crossed];

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Gap => "gap",
            Self::Checksum => "checksum",
            Self::Crossed => "crossed",
            Self::Unparsable => "unparsable",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum State {
    WaitingSnapshot,
    Live,
    /// Best bid at or above best ask: updates are applied, nothing is published.
    Crossed,
    Invalid(Reason),
}

/// What a message did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    /// Applied; `changed` is false when the book was already like this.
    Applied { changed: bool },
    /// Not applied and nothing wrong: before the snapshot, while invalid or stale.
    Ignored,
    /// The book just became invalid: resubscribe this symbol and publish nothing from it.
    Resubscribe(Reason),
}

#[derive(Clone, Debug)]
pub struct Config {
    /// Keep only this many best levels per side after every message (Kraken requires its
    /// subscribed depth). `None` keeps everything.
    pub max_depth: Option<usize>,
    /// Ask for a resubscribe when the book stays crossed this long (ns).
    pub crossed_resubscribe_after: Nanos,
    /// After one such request, not again before this long (ns) unless the book was uncrossed.
    pub crossed_resubscribe_every: Nanos,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            max_depth: None,
            crossed_resubscribe_after: 10_000_000_000,
            crossed_resubscribe_every: 60_000_000_000,
        }
    }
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

pub struct Book<I> {
    bids: Side<true>,
    asks: Side<false>,
    state: State,
    integrity: I,
    config: Config,
    scratch: Vec<Level>,
    counts: [u64; Reason::ALL.len()],
    dropped: u64,
    stale: u64,
    last_change: Option<Nanos>,
    crossed_since: Option<Nanos>,
    last_crossed_resubscribe: Option<Nanos>,
    crossed_episodes: u64,
    recovered: bool,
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
            counts: [0; Reason::ALL.len()],
            dropped: 0,
            stale: 0,
            last_change: None,
            crossed_since: None,
            last_crossed_resubscribe: None,
            crossed_episodes: 0,
            recovered: false,
        }
    }

    pub fn state(&self) -> State {
        self.state
    }

    /// The book, only while live: nothing is published from a waiting, crossed or invalid book.
    pub fn view(&self) -> Option<BookView<'_>> {
        (self.state == State::Live).then(|| self.inspect())
    }

    /// The levels whatever the state, for diagnostics and tests; never publish from this.
    pub fn inspect(&self) -> BookView<'_> {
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

    /// Times the book became crossed (episodes, not messages).
    pub fn crossed_episodes(&self) -> u64 {
        self.crossed_episodes
    }

    /// True once after a crossed book became uncrossed: publish this state at once.
    pub fn take_recovered(&mut self) -> bool {
        std::mem::take(&mut self.recovered)
    }

    /// When a crossed book must be checked again (ns), `None` unless crossed. Wait for it, then
    /// call [`Self::poll`]. A caller whose clock stepped back should simply poll.
    pub fn due(&self, now: Nanos) -> Option<Nanos> {
        let since = self.crossed_since?;
        if self.state != State::Crossed {
            return None;
        }
        if now < since {
            return Some(now);
        }
        let mut due = since + self.config.crossed_resubscribe_after;
        if let Some(last) = self.last_crossed_resubscribe {
            due = due.max(last + self.config.crossed_resubscribe_every);
        }
        Some(due)
    }

    /// Time passes: a book crossed for too long asks for a resubscribe.
    pub fn poll(&mut self, now: Nanos) -> Outcome {
        if self.state == State::Crossed && self.crossed_resubscribe_due(now) {
            return self.crossed_resubscribe(now);
        }
        Outcome::Ignored
    }

    /// The adapter could not parse a level of a message: the book can no longer be trusted. Never skip
    /// the level; call this, publish nothing and resubscribe.
    pub fn reject_unparsable(&mut self) -> Outcome {
        self.invalidate(Reason::Unparsable)
    }

    fn crossed_resubscribe_due(&mut self, now: Nanos) -> bool {
        let Some(since) = self.crossed_since else {
            return false;
        };
        if now < since {
            // the clock stepped back: measure from here
            self.crossed_since = Some(now);
            return false;
        }
        now - since >= self.config.crossed_resubscribe_after
            && self.last_crossed_resubscribe.is_none_or(|last| {
                now < last || now - last >= self.config.crossed_resubscribe_every
            })
    }

    fn crossed_resubscribe(&mut self, now: Nanos) -> Outcome {
        self.last_crossed_resubscribe = Some(now);
        self.invalidate(Reason::Crossed)
    }

    /// The connection restarted: wait for a snapshot. The old levels stay, to tell whether the next
    /// snapshot changed anything, but no view is given.
    pub fn reset(&mut self) {
        self.state = State::WaitingSnapshot;
        self.integrity.reset();
    }

    pub fn apply_snapshot(&mut self, snapshot: &BookSnapshot<'_>) -> Outcome {
        let receipt = snapshot.stamp.receipt;
        let changed = self.bids.replace(snapshot.bids, &mut self.scratch)
            | self.asks.replace(snapshot.asks, &mut self.scratch);
        self.integrity.on_snapshot(&snapshot.marks);
        if let Err(outcome) = self.settle(&snapshot.marks, receipt) {
            return outcome;
        }
        if changed {
            self.last_change = Some(receipt);
        }
        Outcome::Applied { changed }
    }

    pub fn apply_delta(&mut self, delta: &BookDelta<'_>) -> Outcome {
        match self.state {
            State::Live | State::Crossed => {
                self.apply_live(delta.bids, delta.asks, &delta.marks, delta.stamp.receipt)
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
        if let Err(outcome) = self.settle(marks, receipt) {
            return outcome;
        }
        if changed {
            self.last_change = Some(receipt);
        }
        Outcome::Applied { changed }
    }

    /// After a whole message: truncation, the venue's own check, then live or crossed. `Err` is the
    /// resubscribe request.
    fn settle(&mut self, marks: &Marks, now: Nanos) -> Result<(), Outcome> {
        if let Some(depth) = self.config.max_depth {
            self.bids.truncate_worst(depth);
            self.asks.truncate_worst(depth);
        }
        let view = BookView {
            bids: self.bids.as_slice(),
            asks: self.asks.as_slice(),
        };
        let crossed = matches!((view.best_bid(), view.best_ask()), (Some(bid), Some(ask)) if bid.price >= ask.price);
        if !self.integrity.verify(&view, marks) {
            return Err(self.invalidate(Reason::Checksum));
        }
        if crossed {
            if self.crossed_since.is_none() {
                self.crossed_since = Some(now);
                self.crossed_episodes += 1;
            }
            self.state = State::Crossed;
            if self.crossed_resubscribe_due(now) {
                return Err(self.crossed_resubscribe(now));
            }
        } else {
            if self.crossed_since.take().is_some() {
                self.last_crossed_resubscribe = None;
                self.recovered = true;
            }
            self.state = State::Live;
        }
        Ok(())
    }

    fn invalidate(&mut self, reason: Reason) -> Outcome {
        self.state = State::Invalid(reason);
        self.counts[reason as usize] += 1;
        Outcome::Resubscribe(reason)
    }
}

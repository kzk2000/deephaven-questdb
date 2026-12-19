//! One instrument from events to rows: its book, the orderbook / bbo / liquidity derivations and the
//! trade conversion. A venue adapter owns one `Pipeline` per instrument, feeds it events and waits
//! for [`Pipeline::next_due`]; rows go to the caller's `Vec`.

use super::bbo::BboRows;
use super::convert::{SizeSpec, TradeIds};
use super::liquidity::{AggBooks, LiquidityRows, Pair};
use super::orderbook::OrderbookRows;
use crate::book::rules::Integrity;
use crate::book::{Book, Config as BookConfig, Outcome, Reason};
use crate::events::{BookDelta, BookSnapshot, QuoteEvent, Stamp, TradeEvent};
use crate::instrument::InstrumentId;
use crate::rows::{Nanos, Row, RowData};

/// What to derive; each part is optional.
#[derive(Clone, Debug)]
pub struct PipelineConfig {
    pub book: BookConfig,
    /// Orderbook rows: `(levels per side, conflation interval ns, 0 = every update)`.
    pub orderbook: Option<(usize, Nanos)>,
    /// Bbo rows from quote events: conflation interval ns, 0 = every change.
    pub bbo: Option<Nanos>,
    /// Liquidity rows at most this often (ns), from the whole book.
    pub liquidity: Option<Nanos>,
    /// Age after which an aggregated book no longer extends the liquidity book.
    pub aggregated_max_age: Nanos,
    /// How many aggregated books (distinct `sig_figs`) one raw snapshot of the venue is followed by; 0 = the liquidity
    /// row does not wait for any (every venue but Hyperliquid). See [`Pipeline::snapshot`].
    pub aggregated_expected: u8,
    /// The longest a liquidity row waits for them (ns).
    pub aggregated_wait: Nanos,
}

impl Default for PipelineConfig {
    fn default() -> Self {
        Self {
            book: BookConfig::default(),
            orderbook: None,
            bbo: None,
            liquidity: None,
            aggregated_max_age: 30_000_000_000,
            aggregated_expected: 0,
            aggregated_wait: 200_000_000,
        }
    }
}

/// A liquidity row that waits for the aggregated books of its snapshot's venue time.
#[derive(Clone, Copy, Debug)]
struct Waiting {
    /// The raw snapshot's stamps: the row carries them.
    stamp: Stamp,
    /// Venue time the aggregated books must have.
    exchange: Nanos,
    deadline: Nanos,
}

pub struct Pipeline<I> {
    instrument: InstrumentId,
    spec: SizeSpec,
    book: Book<I>,
    orderbook: Option<OrderbookRows>,
    bbo: Option<BboRows>,
    liquidity: Option<LiquidityRows>,
    aggregated: AggBooks,
    expected: u8,
    wait: Nanos,
    /// `(sig_figs, venue time)` of the newest aggregated book of each figure.
    aggregated_times: Vec<(u8, Nanos)>,
    waiting: Option<Waiting>,
    ids: TradeIds,
    /// Set by `reset`, cleared by the next snapshot: the frozen feed rule applies to it.
    after_reset: bool,
}

impl<I: Integrity> Pipeline<I> {
    pub fn new(
        instrument: InstrumentId,
        spec: SizeSpec,
        integrity: I,
        config: &PipelineConfig,
    ) -> Self {
        Self {
            instrument,
            spec,
            book: Book::new(integrity, config.book.clone()),
            orderbook: config
                .orderbook
                .map(|(depth, interval)| OrderbookRows::new(instrument, spec, depth, interval)),
            bbo: config
                .bbo
                .map(|interval| BboRows::new(instrument, spec, interval)),
            liquidity: config
                .liquidity
                .map(|interval| LiquidityRows::new(instrument, spec, interval)),
            aggregated: AggBooks::new(config.aggregated_max_age),
            expected: config.aggregated_expected,
            wait: config.aggregated_wait,
            aggregated_times: Vec::new(),
            waiting: None,
            ids: TradeIds::default(),
            after_reset: false,
        }
    }

    pub fn book(&self) -> &Book<I> {
        &self.book
    }

    pub fn trade(&mut self, event: &TradeEvent<'_>, out: &mut Vec<Row>) {
        out.push(Row {
            instrument: self.instrument,
            receipt: event.stamp.receipt,
            exchange_time: event.stamp.exchange,
            data: RowData::Trade(self.ids.trade(&self.spec, event)),
        });
    }

    pub fn quote(&mut self, event: &QuoteEvent, out: &mut Vec<Row>) {
        if let Some(bbo) = &mut self.bbo {
            out.extend(bbo.on_quote(event));
        }
    }

    /// `Some(reason)`: the book became invalid, resubscribe this symbol; nothing was published.
    ///
    /// With `aggregated_expected > 0` (Hyperliquid: the raw book comes first, the aggregated books of the same push
    /// follow within about 0.3 ms to 150 ms, or come before it) the orderbook row goes out at once, and the
    /// **liquidity row waits** until that many aggregated books with the snapshot's venue time are in, or
    /// `aggregated_wait` has passed since its receipt (then it uses what there is: [`Self::poll`], due at
    /// [`Self::next_due`]). The row carries the snapshot's stamps. Which row wins: the NEWEST snapshot. A newer
    /// snapshot while one waits, a reset, an invalid or crossed book drop the waiting row for good (no stale row, no
    /// duplicate; its orderbook row was already written). The throttle (`liquidity` interval) sees the snapshot's
    /// receipt as before. A snapshot without venue time does not wait.
    pub fn snapshot(&mut self, event: &BookSnapshot<'_>, out: &mut Vec<Row>) -> Option<Reason> {
        let outcome = self.book.apply_snapshot(event);
        let first_after_reset = std::mem::take(&mut self.after_reset);
        // a snapshot that repeats the book as it was before the reset is not a new state
        let repeated = first_after_reset && outcome == Outcome::Applied { changed: false };
        self.after_apply(outcome, event.stamp, Some(repeated), out)
    }

    pub fn delta(&mut self, event: &BookDelta<'_>, out: &mut Vec<Row>) -> Option<Reason> {
        let outcome = self.book.apply_delta(event);
        self.after_apply(outcome, event.stamp, None, out)
    }

    /// A snapshot of the venue's `sig_figs` aggregated book, native sizes; it only extends liquidity. It completes
    /// a waiting liquidity row when all expected books of its venue time are in; the row goes to `out`.
    pub fn aggregated(
        &mut self,
        sig_figs: u8,
        bids: &[Pair],
        asks: &[Pair],
        stamp: Stamp,
        out: &mut Vec<Row>,
    ) {
        self.aggregated
            .update(sig_figs, bids, asks, stamp.receipt, stamp.receipt);
        let Some(time) = stamp.exchange else {
            return;
        };
        match self
            .aggregated_times
            .iter_mut()
            .find(|(sig, _)| *sig == sig_figs)
        {
            Some(entry) => entry.1 = time,
            None => self.aggregated_times.push((sig_figs, time)),
        }
        if self.waiting.is_some_and(|w| w.exchange == time) && self.complete(time) {
            self.finish_waiting(out);
        }
    }

    /// All expected aggregated books have this venue time.
    fn complete(&self, time: Nanos) -> bool {
        self.aggregated_times
            .iter()
            .filter(|(_, t)| *t == time)
            .count()
            >= usize::from(self.expected)
    }

    /// The liquidity row of the waiting snapshot, from the book as it is now (the waiting snapshot is the newest).
    fn finish_waiting(&mut self, out: &mut Vec<Row>) {
        let Some(waiting) = self.waiting.take() else {
            return;
        };
        let (Some(view), Some(liquidity)) = (self.book.view(), self.liquidity.as_mut()) else {
            return;
        };
        out.extend(liquidity.on_book(&view, waiting.stamp, Some(&self.aggregated)));
    }

    /// The connection restarted: wait for a new snapshot and apply the frozen feed rule to it.
    pub fn reset(&mut self) {
        self.waiting = None;
        self.after_reset = true;
        self.book.reset();
        if let Some(orderbook) = &mut self.orderbook {
            orderbook.on_reset();
        }
    }

    /// The earliest time something must happen (a held row, a crossed book to re-check); wait until
    /// then and call [`Self::poll`]. `now` is the same clock as the stamps: after a step back everything
    /// is due at once.
    pub fn next_due(&self, now: Nanos) -> Option<Nanos> {
        [
            self.orderbook.as_ref().and_then(|o| o.due(now)),
            self.bbo.as_ref().and_then(|b| b.due(now)),
            self.book.due(now),
            self.waiting.map(|w| w.deadline),
        ]
        .into_iter()
        .flatten()
        .min()
    }

    /// Writes held rows that are due at `now`. `Some(reason)`: the book became invalid (a crossed book
    /// that stayed crossed), resubscribe this symbol.
    pub fn poll(&mut self, now: Nanos, out: &mut Vec<Row>) -> Option<Reason> {
        if let Outcome::Resubscribe(reason) = self.book.poll(now) {
            return Some(reason);
        }
        if let Some(orderbook) = &mut self.orderbook {
            let view = self.book.view();
            out.extend(orderbook.poll(now, view.as_ref()));
        }
        if let Some(bbo) = &mut self.bbo {
            out.extend(bbo.poll(now));
        }
        if self.waiting.is_some_and(|w| now >= w.deadline) {
            self.finish_waiting(out);
        }
        None
    }

    /// The adapter could not parse a level: invalidate the book (never skip the level).
    pub fn unparsable(&mut self) -> Reason {
        match self.book.reject_unparsable() {
            Outcome::Resubscribe(reason) => reason,
            _ => Reason::Unparsable,
        }
    }

    /// Receipt time of the last real change: the later of the book's and the quote's.
    pub fn last_change(&self) -> Option<Nanos> {
        self.book
            .last_change()
            .max(self.bbo.as_ref().and_then(BboRows::last_change))
    }

    fn after_apply(
        &mut self,
        outcome: Outcome,
        stamp: Stamp,
        snapshot: Option<bool>,
        out: &mut Vec<Row>,
    ) -> Option<Reason> {
        let changed = match outcome {
            Outcome::Resubscribe(reason) => {
                self.waiting = None;
                return Some(reason);
            }
            Outcome::Ignored => return None,
            Outcome::Applied { changed } => changed,
        };
        // A delta that changed nothing (a heartbeat) is not a new state. Every snapshot is one except
        // the repeat of the book as it was before a reconnect (`snapshot == Some(true)`).
        if self.book.take_recovered() {
            if let Some(orderbook) = &mut self.orderbook {
                orderbook.on_recovered();
            }
            if let Some(liquidity) = &mut self.liquidity {
                liquidity.on_recovered();
            }
        }
        // a new state replaces a waiting liquidity row (the newest snapshot wins); with no view nothing waits
        self.waiting = None;
        // no view while crossed or invalid: nothing is published
        let view = self.book.view()?;
        if let Some(orderbook) = &mut self.orderbook
            && (changed || snapshot.is_some())
        {
            // it applies the frozen feed rule itself
            out.extend(orderbook.on_book(&view, stamp));
        }
        if !changed && snapshot != Some(false) {
            return None;
        }
        let wait_for = stamp
            .exchange
            .filter(|&time| snapshot.is_some() && self.expected > 0 && !self.complete(time));
        if let Some(liquidity) = &mut self.liquidity {
            match wait_for {
                Some(time) => {
                    self.waiting = Some(Waiting {
                        stamp,
                        exchange: time,
                        deadline: stamp.receipt + self.wait,
                    });
                }
                None => out.extend(liquidity.on_book(&view, stamp, Some(&self.aggregated))),
            }
        }
        None
    }
}

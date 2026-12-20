//! The state of one connection's task that adapters talk to: pipelines, outbox, flags. It implements [`Ctx`].

use super::Sink;
use super::stats::ConnStats;
use crate::book::State;
use crate::book::rules::Integrity;
use crate::derive::convert::SizeSpec;
use crate::derive::liquidity::Pair;
use crate::derive::pipeline::Pipeline;
use crate::events::{BookDelta, BookSnapshot, QuoteEvent, Stamp, TradeEvent};
use crate::instrument::InstrumentId;
use crate::rows::{Nanos, Row, RowData};
use crate::time::SharedClock;
use crate::venues::{Adapter, Connection, Ctx, Stream, Venue};
use std::collections::VecDeque;
use std::sync::Arc;
use std::sync::atomic::Ordering::Relaxed;
use std::time::Duration;

type Pipe = Pipeline<Box<dyn Integrity + Send>>;

struct Slot {
    pipe: Pipe,
    /// Index into `ConnStats::symbols`.
    local: usize,
    /// A resubscribe of this book waits for this time.
    resub_due: Option<Nanos>,
    attempt: u32,
    last_resub: Nanos,
    /// The venue is asked for a snapshot of this book (the stream is carried here and the venue answers a subscribe
    /// with one): the book is watched.
    expects_snapshot: bool,
    /// Since when the book waits for the snapshot it asked for; `None` when it asks for nothing.
    waiting_since: Option<Nanos>,
}

pub(super) struct Core {
    slots: Vec<Option<Slot>>,
    sink: Arc<dyn Sink>,
    clock: SharedClock,
    pub stats: Arc<ConnStats>,
    rows: Vec<Row>,
    pub outbox: VecDeque<String>,
    /// A trade, quote, delta or heartbeat arrived on this socket.
    pub live: bool,
    /// Receipt time of the last data or heartbeat, for the watchdog.
    pub last_data: Nanos,
    pub reconnect: Option<String>,
    /// Lower bound of the next time something is due (a held row, a resubscribe).
    wake: Option<Nanos>,
    resub_backoff: (Duration, Duration),
    /// How long a book may wait for its snapshot before it is asked for again.
    snapshot_timeout: Duration,
    /// When the outbox was last empty: a subscribe that waits in it is not yet asked.
    outbox_free_since: Nanos,
}

fn channel(data: &RowData) -> usize {
    match data {
        RowData::Trade(_) => 0,
        RowData::Book(_) => 1,
        RowData::Quote(_) => 2,
        RowData::Liquidity(_) => 3,
    }
}

impl Core {
    pub fn new(
        adapter: &dyn Adapter,
        connection: &Connection,
        sink: Arc<dyn Sink>,
        clock: SharedClock,
        stats: Arc<ConnStats>,
        resub_backoff: (Duration, Duration),
        snapshot_timeout: Duration,
    ) -> Self {
        let watch = !adapter.snapshots_only();
        let mut slots: Vec<Option<Slot>> = Vec::new();
        for (local, m) in connection.members.iter().enumerate() {
            let Some(instrument) = connection.instruments.get(m.id) else {
                continue;
            };
            let pipe = Pipeline::new(
                m.id,
                SizeSpec::of(instrument),
                adapter.integrity(instrument),
                &m.pipeline,
            );
            if slots.len() <= m.id.index() {
                slots.resize_with(m.id.index() + 1, || None);
            }
            slots[m.id.index()] = Some(Slot {
                pipe,
                local,
                resub_due: None,
                attempt: 0,
                last_resub: 0,
                expects_snapshot: watch && m.streams.has(Stream::Books),
                waiting_since: None,
            });
        }
        let now = clock.now_ns();
        Self {
            slots,
            sink,
            clock,
            stats,
            rows: Vec::new(),
            outbox: VecDeque::new(),
            live: false,
            last_data: now,
            reconnect: None,
            wake: None,
            resub_backoff,
            snapshot_timeout,
            outbox_free_since: now,
        }
    }

    pub fn now(&self) -> Nanos {
        self.clock.now_ns()
    }

    /// A new socket: books wait for their snapshot, nothing is queued, the watchdog starts.
    pub fn begin(&mut self) {
        let now = self.now();
        for slot in self.slots.iter_mut().flatten() {
            slot.pipe.reset();
            slot.resub_due = None;
            slot.waiting_since = slot.expects_snapshot.then_some(now);
        }
        self.outbox.clear();
        self.outbox_free_since = now;
        self.live = false;
        self.reconnect = None;
        self.last_data = now;
        self.wake = None;
    }

    /// The transport took a message out of the outbox. Once it is empty the subscribes are with the venue and the
    /// time a book may wait for its snapshot starts to run.
    pub fn sent(&mut self) {
        if self.outbox.is_empty() {
            self.outbox_free_since = self.now();
            if let Some(due) = self.snapshot_due() {
                self.wake = Some(self.wake.map_or(due, |w| w.min(due)));
            }
        }
    }

    /// Whether this book asked the venue for a snapshot that has not come, and is not already scheduled again or
    /// refused for good.
    fn watching(&self, slot: &Slot) -> Option<Nanos> {
        let since = slot.waiting_since?;
        let refused = self.stats.symbols[slot.local].1.refused.load(Relaxed);
        (slot.resub_due.is_none() && !refused && slot.pipe.book().state() == State::WaitingSnapshot)
            .then_some(since)
    }

    /// When the first watched book runs out of time; `None` while the outbox still holds subscribes.
    fn snapshot_due(&self) -> Option<Nanos> {
        if !self.outbox.is_empty() {
            return None;
        }
        let limit = i64::try_from(self.snapshot_timeout.as_nanos()).unwrap_or(i64::MAX);
        self.slots
            .iter()
            .flatten()
            .filter_map(|s| self.watching(s))
            .map(|since| since.max(self.outbox_free_since).saturating_add(limit))
            .min()
    }

    /// Time until something is due, if anything.
    pub fn due_in(&self) -> Option<Duration> {
        let wake = self.wake?;
        Some(Duration::from_nanos(
            u64::try_from((wake - self.now()).max(0)).unwrap_or(0),
        ))
    }

    /// Writes held rows that are due and restarts books whose resubscribe time came.
    pub fn poll_due(&mut self, venue: &mut dyn Venue) {
        let now = self.now();
        let mut resub = Vec::new();
        let mut invalid = Vec::new();
        let mut wake: Option<Nanos> = None;
        for (i, slot) in self.slots.iter_mut().enumerate() {
            let Some(slot) = slot else { continue };
            if slot.resub_due.is_some_and(|due| due <= now) {
                slot.resub_due = None;
                slot.last_resub = now;
                slot.attempt = slot.attempt.saturating_add(1);
                slot.pipe.reset();
                slot.waiting_since = slot.expects_snapshot.then_some(now);
                resub.push(i);
            }
            if slot.pipe.next_due(now).is_some_and(|due| due <= now)
                && slot.pipe.poll(now, &mut self.rows).is_some()
            {
                invalid.push(i);
            }
            let due = [slot.pipe.next_due(now), slot.resub_due]
                .into_iter()
                .flatten()
                .min();
            wake = [wake, due].into_iter().flatten().min();
        }
        self.wake = wake;
        self.flush();
        for i in invalid {
            self.schedule(i);
        }
        for i in resub {
            if let Some(slot) = self.slots[i].as_ref() {
                let id = self.stats.symbols[slot.local].0;
                venue.resubscribe(id, self);
            }
        }
        self.ask_again_for_silent_books();
    }

    /// A book whose snapshot did not come in time is handled like an invalid one: counted in `book_errors`, asked
    /// for again after the backoff. Not while a subscribe waits in the outbox, nor for a refused symbol.
    fn ask_again_for_silent_books(&mut self) {
        let now = self.now();
        if let Some(due) = self.snapshot_due() {
            if due <= now {
                let late: Vec<usize> = self
                    .slots
                    .iter()
                    .enumerate()
                    .filter_map(|(i, s)| {
                        let slot = s.as_ref()?;
                        let since = self.watching(slot)?;
                        let limit = i64::try_from(self.snapshot_timeout.as_nanos()).ok()?;
                        (since.max(self.outbox_free_since).saturating_add(limit) <= now)
                            .then_some(i)
                    })
                    .collect();
                for i in late {
                    log::warn!(
                        "{} instrument #{}: no book snapshot for {:?}",
                        self.stats.exchange,
                        self.stats.symbols[self.slots[i].as_ref().map_or(0, |s| s.local)]
                            .0
                            .index(),
                        self.snapshot_timeout
                    );
                    self.schedule(i);
                }
            }
            if let Some(due) = self.snapshot_due() {
                self.wake = Some(self.wake.map_or(due, |w| w.min(due)));
            }
        }
    }

    fn flush(&mut self) {
        for row in self.rows.drain(..) {
            let ch = channel(&row.data);
            if self.sink.send(row) {
                self.stats.rows[ch].fetch_add(1, Relaxed);
            }
        }
    }

    /// The book in slot `index` became invalid: resubscribe it after a backoff.
    fn schedule(&mut self, index: usize) {
        let now = self.clock.now_ns();
        let (min, max) = self.resub_backoff;
        let Some(slot) = self.slots.get_mut(index).and_then(Option::as_mut) else {
            return;
        };
        if slot.resub_due.is_some() {
            return;
        }
        let delay = min
            .saturating_mul(1u32.checked_shl(slot.attempt.min(20)).unwrap_or(u32::MAX))
            .min(max);
        let due = now.saturating_add(i64::try_from(delay.as_nanos()).unwrap_or(i64::MAX));
        slot.resub_due = Some(due);
        slot.waiting_since = None;
        let local = slot.local;
        self.wake = Some(self.wake.map_or(due, |w| w.min(due)));
        self.stats.book_errors.fetch_add(1, Relaxed);
        log::warn!(
            "{} instrument #{}: book invalid, resubscribe in {delay:?}",
            self.stats.exchange,
            self.stats.symbols[local].0.index()
        );
    }

    fn touch(&mut self, id: InstrumentId, stamp: Stamp, live: bool, stream: usize) {
        self.stats.events[stream].fetch_add(1, Relaxed);
        if let Some(slot) = self.slots.get(id.index()).and_then(Option::as_ref) {
            let s = &self.stats.symbols[slot.local].1;
            if s.refused.load(Relaxed) {
                s.refused.store(false, Relaxed); // data flows: the refusal was transient
            }
            s.events.fetch_add(1, Relaxed);
            s.last_event_ns.store(stamp.receipt, Relaxed);
        }
        if let Some(exchange) = stamp.exchange {
            self.stats.delay((stamp.receipt - exchange) as f64 / 1e6);
        }
        if live {
            self.mark_live(stamp.receipt);
        }
    }

    fn mark_live(&mut self, receipt: Nanos) {
        self.live = true;
        self.last_data = receipt;
        self.stats.last_live_ns.store(receipt, Relaxed);
    }

    /// After an event for `id`: schedule a resubscribe if its book became invalid, track what is
    /// due next and hand the rows on.
    fn after(&mut self, id: InstrumentId, invalid: bool, receipt: Nanos) {
        if invalid {
            self.schedule(id.index());
        }
        if let Some(Some(slot)) = self.slots.get_mut(id.index()) {
            // a book that stayed live for a while forgives its earlier errors
            if !invalid
                && slot.attempt > 0
                && slot.pipe.book().state() == State::Live
                && receipt - slot.last_resub > 30_000_000_000
            {
                slot.attempt = 0;
            }
            if let Some(due) = slot.pipe.next_due(receipt) {
                self.wake = Some(self.wake.map_or(due, |w| w.min(due)));
            }
        }
        self.flush();
    }

    fn slot(&mut self, id: InstrumentId) -> Option<&mut Slot> {
        self.slots.get_mut(id.index()).and_then(Option::as_mut)
    }
}

impl Ctx for Core {
    fn send(&mut self, text: String) {
        self.outbox.push_back(text);
    }

    fn trade(&mut self, event: &TradeEvent<'_>) {
        self.touch(event.instrument, event.stamp, true, 0);
        let Self { slots, rows, .. } = self;
        if let Some(Some(slot)) = slots.get_mut(event.instrument.index()) {
            slot.pipe.trade(event, rows);
        }
        self.after(event.instrument, false, event.stamp.receipt);
    }

    fn quote(&mut self, event: &QuoteEvent) {
        self.touch(event.instrument, event.stamp, true, 1);
        let Self { slots, rows, .. } = self;
        if let Some(Some(slot)) = slots.get_mut(event.instrument.index()) {
            slot.pipe.quote(event, rows);
        }
        self.after(event.instrument, false, event.stamp.receipt);
    }

    fn snapshot(&mut self, event: &BookSnapshot<'_>) {
        // a snapshot is not live data: a feed that only repeats snapshots is frozen
        self.touch(event.instrument, event.stamp, false, 2);
        let Self { slots, rows, .. } = self;
        let invalid = match slots.get_mut(event.instrument.index()) {
            Some(Some(slot)) => slot.pipe.snapshot(event, rows).is_some(),
            _ => false,
        };
        self.after(event.instrument, invalid, event.stamp.receipt);
    }

    fn delta(&mut self, event: &BookDelta<'_>) {
        self.touch(event.instrument, event.stamp, true, 2);
        let Self { slots, rows, .. } = self;
        let invalid = match slots.get_mut(event.instrument.index()) {
            Some(Some(slot)) => slot.pipe.delta(event, rows).is_some(),
            _ => false,
        };
        self.after(event.instrument, invalid, event.stamp.receipt);
    }

    fn aggregated(
        &mut self,
        instrument: InstrumentId,
        sig_figs: u8,
        bids: &[Pair],
        asks: &[Pair],
        stamp: Stamp,
    ) {
        let Self { slots, rows, .. } = self;
        if let Some(Some(slot)) = slots.get_mut(instrument.index()) {
            slot.pipe.aggregated(sig_figs, bids, asks, stamp, rows);
        }
        // a waiting liquidity row may have completed
        self.after(instrument, false, stamp.receipt);
    }

    fn unparsable(&mut self, instrument: InstrumentId) {
        let invalid = self.slot(instrument).map(|s| s.pipe.unparsable()).is_some();
        let now = self.now();
        self.after(instrument, invalid, now);
    }

    fn malformed(&mut self, why: &str) {
        let n = self.stats.malformed.fetch_add(1, Relaxed);
        // the first few, then every 1000th: a venue that changed its format must be seen, not flood the log
        if n < 5 || n.is_multiple_of(1000) {
            log::warn!(
                "{}: malformed frame ({n} so far): {why}",
                self.stats.exchange
            );
        }
    }

    fn subscribed(&mut self, instrument: InstrumentId, stream: Stream) {
        if let Some(s) = self.stats.symbol(instrument) {
            s.subscribed.fetch_or(1 << stream as u8, Relaxed);
            s.refused.store(false, Relaxed);
        }
    }

    fn refused(&mut self, instrument: Option<InstrumentId>, reason: &str) {
        self.stats.refused.fetch_add(1, Relaxed);
        self.stats.error(reason);
        match instrument.and_then(|id| self.stats.symbol(id)) {
            Some(s) => s.refused.store(true, Relaxed),
            None => {
                for (_, s) in &self.stats.symbols {
                    s.refused.store(true, Relaxed);
                }
            }
        }
        log::warn!("{}: subscription refused: {reason}", self.stats.exchange);
    }

    fn alive(&mut self) {
        let now = self.now();
        self.mark_live(now);
    }

    fn resubscribe(&mut self, instrument: InstrumentId) {
        if self.slot(instrument).is_some() {
            self.schedule(instrument.index());
        }
    }

    fn reconnect(&mut self, reason: &str) {
        self.reconnect = Some(reason.into());
    }
}

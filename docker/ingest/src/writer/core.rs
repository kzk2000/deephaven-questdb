//! The writer's logic, without threads or sockets: stamp, guard, batch, flush policy, split, recover.
//!
//! The thread in `run.rs` feeds it rows and calls [`Core::tick`]; tests drive it with a fake [`Wire`] and fixed
//! instants. Rows live in `pending` from the moment they are stamped until their frame is in the spool, so a
//! connection that dies at any point loses none of them: they are encoded again on the next connection.

use super::config::{Config, FlushPolicy};
use super::guard::TradeGuard;
use super::metrics::{Channel, Metrics, State};
use super::stamp::Stamper;
use super::wire::{Connector, Stamped, Wire, WireError, WireStatus};
use crate::instrument::Instruments;
use crate::rows::{Row, RowData};
use std::sync::Arc;
use std::time::{Duration, Instant};

/// A `drive` call that took this long slept a reconnect backoff: stop driving and serve the queue.
const SLEPT: Duration = Duration::from_millis(20);
/// Most drive steps in one turn; a burst of frames is sent over a few turns.
const MAX_STEPS: usize = 256;

enum Link {
    Up(Box<dyn Wire>),
    Down { retry_at: Instant },
}

/// Sums of the counters of connections that were replaced.
#[derive(Default, Clone, Copy)]
struct Past {
    rejections: u64,
    reconnects: u64,
    resent: u64,
}

pub struct Core {
    cfg: Config,
    instruments: Arc<Instruments>,
    stamper: Stamper,
    guard: TradeGuard,
    pending: Vec<Stamped>,
    pub(super) metrics: Arc<Metrics>,
    connector: Box<dyn Connector>,
    link: Link,
    backoff: Duration,
    last_flush: Option<Instant>,
    // acknowledgement watch
    last_acked: Option<u64>,
    last_progress: Instant,
    unacked: u64,
    seen_attempts: u64,
    seen_reconnects: u64,
    past: Past,
    last_status: WireStatus,
}

impl Core {
    pub fn new(
        cfg: Config,
        instruments: Arc<Instruments>,
        stamper: Stamper,
        guard: TradeGuard,
        metrics: Arc<Metrics>,
        connector: Box<dyn Connector>,
        now: Instant,
    ) -> Self {
        let backoff = cfg.rebuild_backoff.0;
        Self {
            cfg,
            instruments,
            stamper,
            guard,
            pending: Vec::new(),
            metrics,
            connector,
            link: Link::Down { retry_at: now },
            backoff,
            last_flush: None,
            last_acked: None,
            last_progress: now,
            unacked: 0,
            seen_attempts: 0,
            seen_reconnects: 0,
            past: Past::default(),
            last_status: WireStatus::default(),
        }
    }

    /// Install the first connection (start sequence).
    pub fn attach(&mut self, wire: Box<dyn Wire>, now: Instant) {
        self.link = Link::Up(wire);
        self.last_progress = now;
        self.metrics.set_state(State::Live);
    }

    #[cfg(test)]
    fn stamper_mut(&mut self) -> &mut Stamper {
        &mut self.stamper
    }

    pub fn pending_len(&self) -> usize {
        self.pending.len()
    }

    /// False while `max_pending` rows wait: the run loop then stops reading the queue, which fills and drops.
    pub fn has_room(&self) -> bool {
        self.pending.len() < self.cfg.max_pending
    }

    pub fn is_up(&self) -> bool {
        matches!(self.link, Link::Up(_))
    }

    // -- rows in ----------------------------------------------------------------------------------------------

    /// Stamp a row and take it into the batch. A trade whose id was written before is dropped and counted.
    pub fn accept(&mut self, row: Row) {
        let channel = Channel::of(&row.data);
        if let RowData::Trade(t) = &row.data {
            if self.guard.seen(row.instrument, &t.trade_id) {
                self.metrics.skipped(channel);
                return;
            }
            self.guard.remember(row.instrument, &t.trade_id);
        }
        let stamp = self.stamper.stamp();
        self.metrics.accepted(channel, stamp);
        self.pending.push(Stamped { stamp, row });
    }

    // -- time -------------------------------------------------------------------------------------------------

    /// When the batch is due, by the flush policy.
    fn flush_at(&self, now: Instant) -> Instant {
        match self.cfg.flush {
            FlushPolicy::WhenIdle => now,
            FlushPolicy::Interval(every) => {
                self.last_flush.map_or(now, |last| (last + every).max(now))
            }
        }
    }

    /// The next moment `tick` has something to do if no row arrives.
    pub fn next_deadline(&self, now: Instant) -> Instant {
        match &self.link {
            Link::Down { retry_at } => (*retry_at).max(now),
            Link::Up(_) => {
                let mut at = now + self.cfg.idle_poll;
                if self.unacked > 0 {
                    at = at.min(now + self.cfg.ack_poll);
                }
                if !self.pending.is_empty() {
                    at = at.min(self.flush_at(now));
                }
                at
            }
        }
    }

    /// Publish what is due, advance the connection, replace it when it failed.
    pub fn tick(&mut self, now: Instant) {
        if let Link::Down { retry_at } = self.link {
            if now >= retry_at {
                self.reconnect(now);
            }
            return;
        }
        if !self.pending.is_empty() && now >= self.flush_at(now) {
            self.flush(now);
        }
        self.drive(now);
    }

    // -- connection -------------------------------------------------------------------------------------------

    fn reconnect(&mut self, now: Instant) {
        match self.connector.connect() {
            Ok(wire) => {
                self.metrics.rebuild();
                log::info!("QuestDB sender replaced; the spool replays what was not acknowledged");
                self.link = Link::Up(wire);
                self.last_progress = now;
                self.last_acked = None;
                self.seen_attempts = 0;
                self.seen_reconnects = 0;
                self.unacked = 0;
                self.metrics.set_state(State::Reconnecting);
            }
            Err(e) => {
                log::warn!(
                    "QuestDB sender cannot be built: {e}; retrying in {:?}",
                    self.backoff
                );
                self.go_down(now, State::Reconnecting);
            }
        }
    }

    /// Drop the connection and retry after the backoff, which doubles up to its limit.
    fn go_down(&mut self, now: Instant, state: State) {
        self.go_down_in(now, state, None);
    }

    /// `go_down` with an explicit wait; `None` is the current backoff.
    fn go_down_in(&mut self, now: Instant, state: State, wait: Option<Duration>) {
        if let Link::Up(wire) = &self.link {
            let st = wire.status();
            self.past.rejections += st.rejections;
            self.past.reconnects += st.reconnects + 1;
            self.past.resent += st.resent;
        }
        // a refused or lost connection retries soon; only a terminal rejection (a schema to fix) waits long
        let cap = if state == State::Rejected {
            self.cfg.rebuild_backoff.1
        } else {
            self.cfg.connect_backoff_max
        };
        self.link = Link::Down {
            retry_at: now + wait.unwrap_or(self.backoff.min(cap)),
        };
        if wait.is_none() {
            self.backoff = (self.backoff * 2).min(self.cfg.rebuild_backoff.1);
        }
        self.unacked = 0;
        self.metrics.set_state(state);
        self.publish_totals(WireStatus::default());
    }

    fn on_wire_error(&mut self, e: WireError, now: Instant) {
        match &e {
            WireError::Terminal(m) => {
                self.metrics.terminal();
                log::error!(
                    "QuestDB rejected data for good ({m}): every frame of every table fails on this connection. \
                     Replacing the sender in {:?}; the spool replays once the cause (a table's schema) is fixed",
                    self.backoff.min(self.cfg.rebuild_backoff.1)
                );
                self.go_down(now, State::Rejected);
            }
            _ => {
                self.metrics.flush_error();
                log::warn!(
                    "QuestDB connection failed: {e}; replacing the sender in {:?}",
                    self.backoff.min(self.cfg.connect_backoff_max)
                );
                self.go_down(now, State::Reconnecting);
            }
        }
    }

    /// Advance sending and acknowledgements; detect a stalled or dead connection.
    fn drive(&mut self, now: Instant) {
        let Link::Up(wire) = &mut self.link else {
            return;
        };
        let mut failed = None;
        for _ in 0..MAX_STEPS {
            let t = Instant::now();
            match wire.drive() {
                Ok(true) if t.elapsed() < SLEPT => {}
                Ok(_) => break,
                Err(e) => {
                    failed = Some(e);
                    break;
                }
            }
        }
        let st = wire.status();
        if let Some(e) = failed {
            self.on_wire_error(e, now);
            return;
        }
        self.after_status(st, now);
    }

    fn after_status(&mut self, st: WireStatus, now: Instant) {
        let unacked = st.unacked();
        // The sender retries a lost connection by itself (QuestDB down): that is not a stall, the frames wait in
        // the spool. Only a connection that is up and silent is.
        let reconnecting =
            st.reconnect_attempts > self.seen_attempts && st.reconnects == self.seen_reconnects;
        let progressed = st.acked != self.last_acked || unacked == 0 || reconnecting;
        if progressed {
            self.last_progress = now;
            if st.acked != self.last_acked {
                self.backoff = self.cfg.rebuild_backoff.0;
            }
        }
        if reconnecting {
            self.metrics.set_state(State::Reconnecting);
        } else if progressed || st.reconnects > self.seen_reconnects {
            self.metrics.set_state(State::Live);
        }
        self.last_acked = st.acked;
        self.seen_attempts = st.reconnect_attempts;
        self.seen_reconnects = st.reconnects;
        self.unacked = unacked;
        self.last_status = st;
        self.publish_totals(st);
        if unacked > 0 && now.duration_since(self.last_progress) >= self.cfg.stall_timeout {
            self.metrics.stall();
            log::warn!(
                "no acknowledgement from QuestDB for {:?} with {unacked} frames outstanding; replacing the sender",
                self.cfg.stall_timeout
            );
            self.go_down_in(now, State::Reconnecting, Some(Duration::ZERO));
        }
    }

    fn publish_totals(&self, st: WireStatus) {
        self.metrics.set_wire_totals(
            self.past.rejections + st.rejections,
            self.past.reconnects + st.reconnects,
            self.past.resent + st.resent,
            st.unacked(),
        );
    }

    // -- batch out --------------------------------------------------------------------------------------------

    /// Encode `pending` into frames no bigger than the connection accepts and publish them to the spool. Rows leave
    /// `pending` only once their frame is published.
    pub fn flush(&mut self, now: Instant) {
        self.last_flush = Some(now);
        let Link::Up(wire) = &mut self.link else {
            return;
        };
        let mut done = 0;
        let mut row_limit = usize::MAX;
        let mut failed = None;
        while done < self.pending.len() {
            let (used, skipped) = fill_frame(
                wire.as_mut(),
                &self.instruments,
                &self.pending[done..],
                row_limit,
            );
            let rows = wire.frame_rows();
            if rows == 0 {
                skipped.iter().for_each(|c| self.metrics.unsendable(*c));
                done += used; // everything in this stretch was unsendable
                continue;
            }
            match wire.publish() {
                Ok(()) => {
                    skipped.iter().for_each(|c| self.metrics.unsendable(*c));
                    self.metrics.frame();
                    done += used;
                }
                Err(WireError::TooLarge(m)) => {
                    wire.clear_frame();
                    if rows > 1 {
                        row_limit = rows / 2;
                    } else {
                        // one row alone does not fit: skip it
                        log::error!("a row does not fit a QWP frame and is skipped: {m}");
                        skipped.iter().for_each(|c| self.metrics.unsendable(*c));
                        if let Some(s) = self.pending.get(done) {
                            self.metrics.unsendable(Channel::of(&s.row.data));
                        }
                        done += used.max(1);
                    }
                }
                Err(e) => {
                    wire.clear_frame();
                    failed = Some(e);
                    break;
                }
            }
        }
        self.metrics.published(done);
        self.pending.drain(..done);
        self.metrics.set_pending(self.pending.len());
        if let Some(e) = failed {
            self.on_wire_error(e, now);
        }
    }

    // -- stop -------------------------------------------------------------------------------------------------

    /// Publish what is left and wait a bounded time for the acknowledgements.
    pub fn shutdown(&mut self, now: Instant) {
        if !self.is_up() && !self.pending.is_empty() {
            self.reconnect(now);
        }
        if self.is_up() {
            self.flush(now);
        }
        if let Link::Up(wire) = &mut self.link
            && !wire.settle(self.cfg.close_timeout)
        {
            log::warn!(
                "QuestDB has not acknowledged everything after {:?}; the spool keeps it",
                self.cfg.close_timeout
            );
        }
        if !self.pending.is_empty() {
            log::error!(
                "{} stamped rows could not be published at shutdown",
                self.pending.len()
            );
        }
        self.metrics.set_state(State::Stopped);
    }
}

/// Fill the connection's open frame from `rows`; returns how many rows it consumed (in the frame, or skipped as
/// unsendable) and the tables of the skipped ones. The caller counts the skipped only once the stretch is settled:
/// a frame that is thrown away and refilled would count them twice. Stops at the frame cap or `row_limit`.
fn fill_frame(
    wire: &mut dyn Wire,
    instruments: &Instruments,
    rows: &[Stamped],
    row_limit: usize,
) -> (usize, Vec<Channel>) {
    let cap = wire.frame_cap();
    let mut used = 0;
    let mut skipped = Vec::new();
    while used < rows.len() && wire.frame_rows() < row_limit {
        let s = &rows[used];
        let channel = Channel::of(&s.row.data);
        let Some(instrument) = instruments.get(s.row.instrument) else {
            skipped.push(channel);
            used += 1;
            continue;
        };
        if wire.append(instrument, s).is_err() {
            skipped.push(channel);
            used += 1;
            continue;
        }
        if wire.frame_len() > cap {
            wire.rewind_row();
            if wire.frame_rows() == 0 {
                skipped.push(channel); // alone it is over the cap
                used += 1;
                continue;
            }
            break; // the frame is full; this row opens the next one
        }
        used += 1;
    }
    (used, skipped)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::instrument::{ContractType, Instrument, InstrumentId, SizeUnit};
    use crate::rows::{Nanos, Quote, Side, Trade};
    use crate::time::ManualClock;
    use std::collections::VecDeque;
    use std::sync::Mutex;

    /// What the fake connection recorded, shared with the test.
    #[derive(Default)]
    struct World {
        frames: Vec<Vec<Stamped>>,
        cap: usize,
        publish_errors: VecDeque<WireError>,
        acked: Option<u64>,
        connects: usize,
        connect_errors: VecDeque<WireError>,
        attempts: u64,
    }

    const ROW_BYTES: usize = 100;

    struct FakeWire {
        world: Arc<Mutex<World>>,
        open: Vec<Stamped>,
    }

    impl Wire for FakeWire {
        fn frame_cap(&self) -> usize {
            self.world.lock().map_or(0, |w| w.cap)
        }
        fn frame_len(&self) -> usize {
            self.open.len() * ROW_BYTES
        }
        fn frame_rows(&self) -> usize {
            self.open.len()
        }
        fn append(&mut self, _: &Instrument, row: &Stamped) -> Result<(), WireError> {
            if row.row.exchange_time == Some(-1) {
                return Err(WireError::Other("unencodable".into()));
            }
            self.open.push(row.clone());
            Ok(())
        }
        fn rewind_row(&mut self) {
            self.open.pop();
        }
        fn publish(&mut self) -> Result<(), WireError> {
            let mut w = self
                .world
                .lock()
                .map_err(|_| WireError::Other("poisoned".into()))?;
            if let Some(e) = w.publish_errors.pop_front() {
                return Err(e);
            }
            if self.open.len() * ROW_BYTES > w.cap {
                return Err(WireError::TooLarge("over the cap".into()));
            }
            w.frames.push(std::mem::take(&mut self.open));
            Ok(())
        }
        fn clear_frame(&mut self) {
            self.open.clear();
        }
        fn drive(&mut self) -> Result<bool, WireError> {
            Ok(false)
        }
        fn status(&self) -> WireStatus {
            let w = self.world.lock().ok();
            let frames = w.as_ref().map_or(0, |w| w.frames.len() as u64);
            WireStatus {
                published: frames.checked_sub(1),
                reconnect_attempts: w.as_ref().map_or(0, |w| w.attempts),
                acked: w.and_then(|w| w.acked),
                ..WireStatus::default()
            }
        }
        fn settle(&mut self, _: Duration) -> bool {
            true
        }
    }

    struct FakeConnector(Arc<Mutex<World>>);

    impl Connector for FakeConnector {
        fn connect(&mut self) -> Result<Box<dyn Wire>, WireError> {
            let mut w = self
                .0
                .lock()
                .map_err(|_| WireError::Other("poisoned".into()))?;
            w.connects += 1;
            if let Some(e) = w.connect_errors.pop_front() {
                return Err(e);
            }
            Ok(Box::new(FakeWire {
                world: Arc::clone(&self.0),
                open: Vec::new(),
            }))
        }
    }

    struct Fixture {
        core: Core,
        world: Arc<Mutex<World>>,
        clock: ManualClock,
        t0: Instant,
        id: InstrumentId,
    }

    fn fixture(flush: FlushPolicy, cap_rows: usize) -> Fixture {
        let mut instruments = Instruments::default();
        let id = instruments.add(Instrument {
            exchange: "KRAKEN".into(),
            symbol: "BTC-USD".into(),
            contract_type: ContractType::Spot,
            size_unit: SizeUnit::Base,
            contract_size: 1.0,
        });
        let mut cfg = Config::new("localhost:9000", "/tmp/unused", "test");
        cfg.flush = flush;
        cfg.max_pending = 50;
        let world = Arc::new(Mutex::new(World {
            cap: cap_rows * ROW_BYTES,
            ..World::default()
        }));
        let clock = ManualClock::new(1_000_000);
        let t0 = Instant::now();
        let stamper = Stamper::new(Arc::new(clock.clone()));
        let guard = TradeGuard::new(instruments.len(), 100);
        let mut core = Core::new(
            cfg,
            Arc::new(instruments),
            stamper,
            guard,
            Arc::new(Metrics::default()),
            Box::new(FakeConnector(Arc::clone(&world))),
            t0,
        );
        let wire = FakeConnector(Arc::clone(&world)).connect().unwrap();
        core.attach(wire, t0);
        Fixture {
            core,
            world,
            clock,
            t0,
            id,
        }
    }

    fn quote(id: InstrumentId) -> Row {
        Row {
            instrument: id,
            receipt: 1,
            exchange_time: None,
            data: RowData::Quote(Quote {
                bid: 1.0,
                bid_size: 1.0,
                ask: 2.0,
                ask_size: 1.0,
            }),
        }
    }

    fn trade(id: InstrumentId, trade_id: &str) -> Row {
        Row {
            instrument: id,
            receipt: 1,
            exchange_time: None,
            data: RowData::Trade(Trade {
                price: 1.0,
                size: 1.0,
                side: Side::Buy,
                trade_id: trade_id.into(),
                size_native: 1.0,
                notional_usd: 1.0,
            }),
        }
    }

    fn stamps(f: &Fixture) -> Vec<Nanos> {
        f.world
            .lock()
            .unwrap()
            .frames
            .iter()
            .flatten()
            .map(|s| s.stamp)
            .collect()
    }

    fn frame_sizes(f: &Fixture) -> Vec<usize> {
        f.world
            .lock()
            .unwrap()
            .frames
            .iter()
            .map(Vec::len)
            .collect()
    }

    fn ms(n: u64) -> Duration {
        Duration::from_millis(n)
    }

    #[test]
    fn stamps_rise_strictly_across_tables_and_frames() {
        let mut f = fixture(FlushPolicy::WhenIdle, 3);
        let id = f.id;
        for i in 0..10 {
            f.core.accept(if i % 2 == 0 {
                quote(id)
            } else {
                trade(id, &i.to_string())
            });
        }
        f.core.tick(f.t0);
        let s = stamps(&f);
        assert_eq!(s.len(), 10);
        assert!(s.windows(2).all(|w| w[0] < w[1]), "{s:?}");
        assert_eq!(s[0], 1_000_000);
    }

    #[test]
    fn a_big_batch_splits_into_frames_that_fit_in_order() {
        let mut f = fixture(FlushPolicy::WhenIdle, 5);
        let id = f.id;
        for _ in 0..12 {
            f.core.accept(quote(id));
        }
        f.core.tick(f.t0);
        assert_eq!(frame_sizes(&f), [5, 5, 2]);
        assert!(stamps(&f).windows(2).all(|w| w[0] < w[1]));
        assert_eq!(f.core.pending_len(), 0);
        assert_eq!(f.core.metrics.snapshot().frames, 3);
        assert_eq!(f.core.metrics.snapshot().published, 12);
    }

    #[test]
    fn a_frame_the_connection_refuses_as_too_large_is_halved() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        for _ in 0..8 {
            f.core.accept(quote(id));
        }
        // the size hint said it fits; the connection disagrees once
        f.world
            .lock()
            .unwrap()
            .publish_errors
            .push_back(WireError::TooLarge("x".into()));
        f.core.tick(f.t0);
        assert_eq!(frame_sizes(&f), [4, 4]);
        assert_eq!(
            f.core.metrics.snapshot().channel(Channel::Bbo).unsendable,
            0
        );
    }

    #[test]
    fn a_row_that_cannot_fit_alone_is_skipped_and_counted() {
        let mut f = fixture(FlushPolicy::WhenIdle, 0); // cap 0: nothing fits
        let id = f.id;
        f.core.accept(quote(id));
        f.core.accept(quote(id));
        f.core.tick(f.t0);
        assert_eq!(f.core.pending_len(), 0);
        assert_eq!(
            f.core.metrics.snapshot().channel(Channel::Bbo).unsendable,
            2
        );
        assert!(stamps(&f).is_empty());
    }

    #[test]
    fn a_replayed_trade_is_dropped_and_counted() {
        let mut f = fixture(FlushPolicy::WhenIdle, 10);
        let id = f.id;
        f.core.accept(trade(id, "42"));
        f.core.accept(trade(id, "42"));
        f.core.accept(trade(id, "43"));
        f.core.tick(f.t0);
        assert_eq!(stamps(&f).len(), 2);
        let m = f.core.metrics.snapshot();
        assert_eq!(m.channel(Channel::Trades).skipped, 1);
        assert_eq!(m.channel(Channel::Trades).accepted, 2);
    }

    #[test]
    fn the_interval_policy_sends_the_first_row_at_once_and_then_one_flush_per_interval() {
        let mut f = fixture(FlushPolicy::Interval(ms(10)), 100);
        let id = f.id;
        f.core.accept(quote(id));
        f.core.tick(f.t0);
        assert_eq!(
            frame_sizes(&f),
            [1],
            "leading edge: no wait after a quiet spell"
        );
        f.core.accept(quote(id));
        f.core.tick(f.t0 + ms(3));
        assert_eq!(frame_sizes(&f), [1], "inside the interval: held");
        assert_eq!(f.core.next_deadline(f.t0 + ms(3)), f.t0 + ms(10));
        f.core.accept(quote(id));
        f.core.tick(f.t0 + ms(10));
        assert_eq!(frame_sizes(&f), [1, 2]);
    }

    #[test]
    fn the_idle_policy_publishes_on_every_tick() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        f.core.accept(quote(id));
        f.core.tick(f.t0);
        f.core.accept(quote(id));
        f.core.tick(f.t0 + ms(1));
        assert_eq!(frame_sizes(&f), [1, 1]);
    }

    #[test]
    fn a_terminal_rejection_keeps_every_row_and_replaces_only_the_sender() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        f.world
            .lock()
            .unwrap()
            .publish_errors
            .push_back(WireError::Terminal("schema".into()));
        for _ in 0..5 {
            f.core.accept(quote(id));
        }
        f.core.tick(f.t0);
        assert!(!f.core.is_up());
        assert_eq!(f.core.metrics.state(), State::Rejected);
        assert_eq!(f.core.pending_len(), 5, "rows wait, none is lost");
        f.core.accept(quote(id)); // rows keep arriving while the sender is down
        f.core.tick(f.t0 + ms(500)); // before the 1 s backoff: nothing happens
        assert!(!f.core.is_up());
        f.core.tick(f.t0 + ms(1_000));
        assert!(f.core.is_up());
        f.core.tick(f.t0 + ms(1_001));
        let s = stamps(&f);
        assert_eq!(s.len(), 6);
        assert!(s.windows(2).all(|w| w[0] < w[1]), "same stamps, same order");
        assert_eq!(f.core.metrics.snapshot().terminals, 1);
        assert_eq!(f.core.metrics.snapshot().rebuilds, 1);
    }

    #[test]
    fn the_rebuild_backoff_doubles_to_its_limit_and_resets_after_progress() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        let mut now = f.t0;
        let mut waits = Vec::new();
        for _ in 0..8 {
            f.world
                .lock()
                .unwrap()
                .publish_errors
                .push_back(WireError::Terminal("schema".into()));
            f.core.accept(quote(id));
            f.core.tick(now); // fails, goes down
            let Link::Down { retry_at } = f.core.link else {
                unreachable!("expected down")
            };
            waits.push(retry_at - now);
            now = retry_at;
            f.core.tick(now); // reconnects
        }
        let secs: Vec<u64> = waits.iter().map(Duration::as_secs).collect();
        assert_eq!(secs, [1, 2, 4, 8, 16, 32, 60, 60]);
        f.core.tick(now + ms(1)); // publishes the waiting rows
        f.world.lock().unwrap().acked = Some(0);
        f.core.tick(now + ms(2));
        assert_eq!(
            f.core.backoff,
            Duration::from_secs(1),
            "an acknowledged frame resets it"
        );
    }

    #[test]
    fn a_failed_connect_retries_with_backoff_and_loses_nothing() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        {
            let mut w = f.world.lock().unwrap();
            w.publish_errors
                .push_back(WireError::Other("closed".into()));
            w.connect_errors
                .push_back(WireError::Other("refused".into()));
        }
        f.core.accept(quote(id));
        f.core.tick(f.t0);
        assert_eq!(f.core.metrics.state(), State::Reconnecting);
        f.core.tick(f.t0 + ms(1_000)); // the connect fails
        assert!(!f.core.is_up());
        f.core.tick(f.t0 + ms(3_000)); // the next one succeeds
        f.core.tick(f.t0 + ms(3_001));
        assert_eq!(stamps(&f).len(), 1);
        assert_eq!(f.world.lock().unwrap().connects, 3);
    }

    #[test]
    fn frames_without_acknowledgement_for_the_stall_time_replace_the_sender() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        f.core.accept(quote(id));
        f.core.tick(f.t0); // published, never acknowledged
        f.core.tick(f.t0 + Duration::from_secs(29));
        assert!(f.core.is_up());
        f.core.tick(f.t0 + Duration::from_secs(31));
        assert!(!f.core.is_up());
        assert_eq!(f.core.metrics.snapshot().stalls, 1);
        f.core.tick(f.t0 + Duration::from_secs(31));
        assert!(f.core.is_up(), "a stall is replaced at once");
    }

    #[test]
    fn the_batch_is_bounded() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        assert!(f.core.has_room());
        for _ in 0..50 {
            f.core.accept(quote(id));
        }
        assert!(!f.core.has_room());
        f.core.tick(f.t0);
        assert!(f.core.has_room());
    }

    #[test]
    fn stamps_stay_above_the_seed_after_a_clock_step_back() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        f.core.stamper_mut().seed(9_000_000);
        f.clock.set(1);
        f.core.accept(quote(id));
        f.core.tick(f.t0);
        assert_eq!(stamps(&f), [9_000_001]);
    }

    #[test]
    fn shutdown_publishes_what_is_left() {
        let mut f = fixture(FlushPolicy::Interval(ms(50)), 100);
        let id = f.id;
        f.core.accept(quote(id));
        f.core.tick(f.t0);
        f.core.accept(quote(id)); // held by the interval
        f.core.shutdown(f.t0 + ms(1));
        assert_eq!(stamps(&f).len(), 2);
        assert_eq!(f.core.metrics.state(), State::Stopped);
    }

    #[test]
    fn a_sender_that_keeps_reconnecting_is_not_a_stalled_one() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        f.core.accept(quote(id));
        f.core.tick(f.t0); // published, QuestDB then goes away: nothing is acknowledged
        for s in 1..=120u64 {
            f.world.lock().unwrap().attempts = s; // one more reconnect attempt every second
            f.core.tick(f.t0 + Duration::from_secs(s));
        }
        assert!(
            f.core.is_up(),
            "a 2 minute outage must not replace the sender"
        );
        assert_eq!(f.core.metrics.snapshot().stalls, 0);
        // rows keep reaching the spool, nothing piles up in the batch
        f.core.accept(quote(id));
        f.core.tick(f.t0 + Duration::from_secs(121));
        assert_eq!(f.core.pending_len(), 0);
        // the attempts stop and the frames stay unacknowledged: now it is a stall
        f.core.tick(f.t0 + Duration::from_secs(125));
        f.core.tick(f.t0 + Duration::from_secs(160));
        assert_eq!(f.core.metrics.snapshot().stalls, 1);
    }

    #[test]
    fn plain_connection_failures_retry_within_five_seconds_terminal_ones_wait_longer() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let mut now = f.t0;
        {
            let mut w = f.world.lock().unwrap();
            for _ in 0..8 {
                w.connect_errors
                    .push_back(WireError::Other("refused".into()));
            }
        }
        f.core.go_down(now, State::Reconnecting);
        let mut waits = Vec::new();
        for _ in 0..8 {
            let Link::Down { retry_at } = f.core.link else {
                unreachable!("expected down")
            };
            waits.push(retry_at - now);
            now = retry_at;
            f.core.tick(now); // the connect fails again
        }
        let secs: Vec<u64> = waits.iter().map(Duration::as_secs).collect();
        assert!(secs.iter().all(|s| *s <= 5), "{secs:?}");
        assert_eq!(secs[..4], [1, 2, 4, 5]);
    }

    #[test]
    fn rows_skipped_in_a_frame_that_is_halved_are_counted_once() {
        let mut f = fixture(FlushPolicy::WhenIdle, 100);
        let id = f.id;
        for i in 0..8 {
            let mut r = quote(id);
            if i == 1 {
                r.exchange_time = Some(-1); // cannot be encoded
            }
            f.core.accept(r);
        }
        f.world
            .lock()
            .unwrap()
            .publish_errors
            .push_back(WireError::TooLarge("x".into()));
        f.core.tick(f.t0);
        assert_eq!(f.core.pending_len(), 0);
        assert_eq!(
            f.core.metrics.snapshot().channel(Channel::Bbo).unsendable,
            1
        );
    }
}

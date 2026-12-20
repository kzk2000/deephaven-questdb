//! The writer thread, the producers' handle and the start sequence.

use super::config::Config;
use super::core::Core;
use super::guard::TradeGuard;
use super::metrics::{Channel, Metrics, Snapshot};
use super::qwp::QwpConnector;
use super::stamp::Stamper;
use super::start::{self, STAMPED_TABLES};
use super::wire::{Connector, WireError};
use crate::instrument::Instruments;
use crate::rows::Row;
use crate::sql::Sql;
use crate::time::SharedClock;
use std::fmt;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{
    Receiver, RecvTimeoutError, SyncSender, TryRecvError, TrySendError, sync_channel,
};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

/// Most rows taken from the queue before a flush decision, so a flood cannot postpone publishing.
const DRAIN_MAX: usize = 4096;

enum Msg {
    Row(Row),
    Stop,
}

/// The producers' handle: cheap to clone, never blocks.
#[derive(Clone)]
pub struct Feed {
    tx: SyncSender<Msg>,
    metrics: Arc<Metrics>,
}

impl Feed {
    /// Queue a row. False when the queue is full (or the writer stopped): the row is dropped and counted
    /// `discarded` for its table.
    pub fn send(&self, row: Row) -> bool {
        let channel = Channel::of(&row.data);
        self.metrics.queue_in();
        match self.tx.try_send(Msg::Row(row)) {
            Ok(()) => true,
            Err(TrySendError::Full(_) | TrySendError::Disconnected(_)) => {
                self.metrics.queue_out();
                self.metrics.discarded(channel);
                false
            }
        }
    }
}

#[derive(Debug)]
pub enum StartError {
    /// No connection could be made.
    Connect(WireError),
    /// A query at start failed.
    Sql(crate::sql::SqlError),
    Thread(std::io::Error),
}

impl fmt::Display for StartError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Connect(e) => write!(f, "cannot connect the QuestDB sender: {e}"),
            Self::Sql(e) => write!(f, "cannot read QuestDB at start: {e}"),
            Self::Thread(e) => write!(f, "cannot start the writer thread: {e}"),
        }
    }
}

impl std::error::Error for StartError {}

pub struct Writer {
    stop: Arc<AtomicBool>,
    stop_timeout: Duration,
    feed: Feed,
    metrics: Arc<Metrics>,
    thread: Option<JoinHandle<()>>,
}

impl Writer {
    /// Run the start sequence and spawn the writer thread; rows are accepted when this returns.
    pub fn start(
        cfg: Config,
        instruments: Arc<Instruments>,
        sql: &dyn Sql,
        clock: SharedClock,
        mut connector: Box<dyn Connector>,
    ) -> Result<Self, StartError> {
        let metrics = Arc::new(Metrics::default());
        let began = Instant::now();
        let mut wire = connector.connect().map_err(StartError::Connect)?;
        if !wire.settle(cfg.start_wait) {
            log::warn!(
                "spool not confirmed after {:?}: a frame of a predecessor may still be unacknowledged",
                cfg.start_wait
            );
        }
        let poll = Duration::from_millis(100);
        if !start::wait_wal_applied(sql, &STAMPED_TABLES, cfg.start_wait, poll, 2) {
            log::warn!(
                "WAL of {STAMPED_TABLES:?} not applied after {:?}",
                cfg.start_wait
            );
        }
        let mut stamper = Stamper::new(clock);
        let newest = start::newest_stamp(sql, &STAMPED_TABLES).map_err(StartError::Sql)?;
        if let Some(ns) = newest {
            stamper.seed(ns);
        }
        let mut guard = TradeGuard::new(instruments.len(), cfg.guard_per_instrument);
        let seeded = start::seed_guard(
            sql,
            &instruments,
            &mut guard,
            cfg.seed_hours,
            cfg.seed_per_instrument,
        )
        .map_err(StartError::Sql)?;
        log::info!(
            "writer ready in {:.2} s: spool confirmed, WAL applied, {seeded} trade ids seeded, stamps start above {newest:?}",
            began.elapsed().as_secs_f64()
        );

        let (tx, rx) = sync_channel(cfg.queue_capacity);
        let stop = Arc::new(AtomicBool::new(false));
        let stop_timeout = cfg.stop_timeout;
        let mut core = Core::new(
            cfg,
            instruments,
            stamper,
            guard,
            Arc::clone(&metrics),
            connector,
            Instant::now(),
        );
        core.attach(wire, Instant::now());
        let thread = std::thread::Builder::new()
            .name("writer".into())
            .spawn({
                let stop = Arc::clone(&stop);
                move || run(core, &rx, &stop)
            })
            .map_err(StartError::Thread)?;
        Ok(Self {
            stop,
            stop_timeout,
            feed: Feed {
                tx,
                metrics: Arc::clone(&metrics),
            },
            metrics,
            thread: Some(thread),
        })
    }

    /// [`Writer::start`] with the real QWP connection.
    pub fn start_qwp(
        cfg: Config,
        instruments: Arc<Instruments>,
        sql: &dyn Sql,
        clock: SharedClock,
    ) -> Result<Self, StartError> {
        let connector = Box::new(QwpConnector::new(&cfg));
        Self::start(cfg, instruments, sql, clock, connector)
    }

    pub fn feed(&self) -> Feed {
        self.feed.clone()
    }

    pub fn metrics(&self) -> Arc<Metrics> {
        Arc::clone(&self.metrics)
    }

    /// Stop accepting, publish what is queued, wait a bounded time for acknowledgements, join the thread.
    pub fn stop(mut self) -> Snapshot {
        self.shut(self.stop_timeout);
        self.metrics.snapshot()
    }

    /// [`Writer::stop`] with a shorter limit when less than `stop_timeout` is left of the caller's budget.
    pub fn stop_within(mut self, left: Duration) -> Snapshot {
        let limit = self.stop_timeout.min(left).max(Duration::from_secs(1));
        self.shut(limit);
        self.metrics.snapshot()
    }

    /// Raise the stop flag (the loop sees it in every branch, also when the queue is full) and wait for the thread,
    /// but never longer than `stop_timeout`: a stuck connect must not outlast the container's grace period.
    fn shut(&mut self, limit: Duration) {
        let Some(thread) = self.thread.take() else {
            return;
        };
        self.stop.store(true, Ordering::SeqCst);
        let _ = self.feed.tx.try_send(Msg::Stop); // only wakes the thread; a full queue wakes it anyway
        let end = Instant::now() + limit;
        while !thread.is_finished() {
            if Instant::now() >= end {
                log::error!(
                    "the writer did not stop within {limit:?}; leaving it (published rows stay in the spool)"
                );
                return;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        let _ = thread.join();
    }
}

impl Drop for Writer {
    fn drop(&mut self) {
        self.shut(self.stop_timeout);
    }
}

/// The writer thread: block on the queue, take what is there, let the core decide.
fn run(mut core: Core, rx: &Receiver<Msg>, stop_flag: &AtomicBool) {
    let mut stop = false;
    while !stop && !stop_flag.load(Ordering::SeqCst) {
        let now = Instant::now();
        if core.has_room() {
            let wait = core.next_deadline(now).saturating_duration_since(now);
            match rx.recv_timeout(wait) {
                Ok(msg) => stop = take(&mut core, msg),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => stop = true,
            }
            let mut taken = 1;
            while !stop && taken < DRAIN_MAX && core.has_room() {
                match rx.try_recv() {
                    Ok(msg) => stop = take(&mut core, msg),
                    Err(TryRecvError::Empty) => break,
                    Err(TryRecvError::Disconnected) => stop = true,
                }
                taken += 1;
            }
        } else {
            // the batch is full (QuestDB unreachable): leave the queue to fill and drop
            std::thread::sleep(
                core.next_deadline(now)
                    .saturating_duration_since(now)
                    .min(Duration::from_millis(20)),
            );
        }
        core.tick(Instant::now());
        core.metrics.set_pending(core.pending_len());
    }
    // what is still queued goes into the last batch, as far as it has room
    let mut unread = 0usize;
    while let Ok(msg) = rx.try_recv() {
        if let Msg::Row(row) = msg {
            core.metrics.queue_out();
            if core.has_room() {
                core.accept(row);
            } else {
                unread += 1;
            }
        }
    }
    core.shutdown(Instant::now());
    let lost = core.pending_len() + unread;
    if lost > 0 {
        log::error!("{lost} rows were not published at shutdown ({unread} never left the queue)");
    }
}

/// Hand a message to the core; true for `Stop`.
fn take(core: &mut Core, msg: Msg) -> bool {
    match msg {
        Msg::Row(row) => {
            core.metrics.queue_out();
            core.accept(row);
            false
        }
        Msg::Stop => true,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::instrument::{ContractType, Instrument, InstrumentId, SizeUnit};
    use crate::rows::{Quote, RowData};

    fn feed(capacity: usize) -> (Feed, Receiver<Msg>, Arc<Metrics>) {
        let (tx, rx) = sync_channel(capacity);
        let metrics = Arc::new(Metrics::default());
        (
            Feed {
                tx,
                metrics: Arc::clone(&metrics),
            },
            rx,
            metrics,
        )
    }

    fn quote() -> Row {
        let mut all = Instruments::default();
        let id: InstrumentId = all.add(Instrument {
            exchange: "X".into(),
            symbol: "Y".into(),
            contract_type: ContractType::Spot,
            size_unit: SizeUnit::Base,
            contract_size: 1.0,
        });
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

    #[test]
    fn a_full_queue_drops_the_new_row_and_counts_it_per_table() {
        let (feed, _rx, metrics) = feed(2);
        assert!(feed.send(quote()));
        assert!(feed.send(quote()));
        assert!(!feed.send(quote()));
        assert!(!feed.send(quote()));
        let s = metrics.snapshot();
        assert_eq!(s.channel(Channel::Bbo).discarded, 2);
        assert_eq!(s.channel(Channel::Trades).discarded, 0);
        assert_eq!(s.queued, 2, "dropped rows are not in the queue");
    }

    #[test]
    fn sending_after_the_writer_ended_counts_as_discarded() {
        let (feed, rx, metrics) = feed(2);
        drop(rx);
        assert!(!feed.send(quote()));
        assert_eq!(metrics.snapshot().discarded(), 1);
    }

    #[test]
    fn stop_is_seen_while_the_batch_is_full_and_the_queue_is_full() {
        use super::super::wire::Wire;
        // a connector that never connects: the batch fills, then the queue
        struct Never;
        impl Connector for Never {
            fn connect(&mut self) -> Result<Box<dyn Wire>, WireError> {
                Err(WireError::Other("down".into()))
            }
        }
        let q = quote();
        let mut cfg = Config::new("x:1", "/tmp/unused", "t");
        cfg.max_pending = 5;
        cfg.queue_capacity = 8;
        cfg.stop_timeout = Duration::from_secs(5);
        let (tx, rx) = sync_channel(cfg.queue_capacity);
        let metrics = Arc::new(Metrics::default());
        let core = Core::new(
            cfg.clone(),
            Arc::new(Instruments::default()),
            Stamper::new(crate::time::system()),
            TradeGuard::new(0, 10),
            Arc::clone(&metrics),
            Box::new(Never),
            Instant::now(),
        );
        let stop = Arc::new(AtomicBool::new(false));
        let handle = std::thread::spawn({
            let stop = Arc::clone(&stop);
            move || run(core, &rx, &stop)
        });
        let feed = Feed {
            tx,
            metrics: Arc::clone(&metrics),
        };
        for _ in 0..100 {
            feed.send(q.clone());
        }
        std::thread::sleep(Duration::from_millis(100));
        let began = Instant::now();
        stop.store(true, Ordering::SeqCst);
        let _ = feed.tx.try_send(Msg::Stop);
        while !handle.is_finished() && began.elapsed() < Duration::from_secs(4) {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            handle.is_finished(),
            "the writer thread did not see the stop flag"
        );
        let _ = handle.join();
    }
}

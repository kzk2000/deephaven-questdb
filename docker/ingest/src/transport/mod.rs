//! Connections: one tokio task per venue connection owns the socket, the venue session and the books.
//!
//! ```text
//! connect (timeout) -> opened -> select { frame | paced send | due rows | 1 s tick | ping | stop } -> closed -> backoff
//! ```
//!
//! * Receipt time is read right after the frame is read, before any parsing.
//! * Backoff 1 s .. 30 s with jitter, reset only when the connection saw live data (a trade, quote, delta or
//!   heartbeat; a snapshot is not live data).
//! * Watchdog: no live data for `silence_timeout` reconnects (pongs and acks do not count), and so does nothing at all
//!   for `dead_socket`: every venue sends data, heartbeats or pongs at least every 30 s.
//! * Subscribe messages leave at the exchange's `messages_per_second`.
//! * A book that becomes invalid is reset and resubscribed alone, with its own backoff; the others go on.
//! * A book that asked for its snapshot (first subscribe, resubscribe, reconnect) and has none after
//!   `Timing::book_snapshot` (15 s) is asked for again the same way and counted in `book_errors`. The time runs only
//!   once the subscribe has left the paced outbox; it does not run for a book channel that sends snapshots only
//!   (`Adapter::snapshots_only`), a symbol flagged `refused`, or an instrument without a book stream.
//! * A failing or silent connection never touches another connection: every task is independent. Also when the code of
//!   one panics: [`supervise`] starts that connection again.

mod backoff;
mod core;
mod socket;
pub mod stats;

pub use backoff::{Backoff, Pacer, Rng};
pub use stats::{ConnStats, LinkState, Reservoir, SymbolStat};

use crate::rows::Row;
use crate::time::SharedClock;
use crate::venues::{Adapter, Connection, Venue};
use core::Core;
use futures_util::{SinkExt, StreamExt};
use socket::Ws;
use std::sync::Arc;
use std::sync::atomic::Ordering::Relaxed;
use std::time::Duration;
use tokio::sync::watch;
use tokio::time::{Instant, MissedTickBehavior, interval, sleep, sleep_until, timeout};
use tokio_tungstenite::tungstenite::Message;

/// Where rows go. The writer's `Feed` in production, a collector in tests.
pub trait Sink: Send + Sync {
    /// False = the row was dropped (and counted by the sink).
    fn send(&self, row: Row) -> bool;
}

impl Sink for crate::writer::Feed {
    fn send(&self, row: Row) -> bool {
        crate::writer::Feed::send(self, row)
    }
}

/// Timers of the transport itself (the venue's own come from its exchange file).
#[derive(Clone, Debug)]
pub struct Timing {
    pub connect_timeout: Duration,
    pub send_timeout: Duration,
    pub close_timeout: Duration,
    /// No frame of any kind for this long: the connection is dead although nobody closed it.
    pub dead_socket: Duration,
    /// Period of the venue tick, the watchdog check and the lag measurement.
    pub tick: Duration,
    /// Reconnect backoff.
    pub backoff: (Duration, Duration),
    /// Backoff of the resubscribe of one invalid book.
    pub resubscribe: (Duration, Duration),
    /// A book that asked for its snapshot and has none after this long is asked for again.
    pub book_snapshot: Duration,
}

impl Default for Timing {
    fn default() -> Self {
        let (min, max) = (Duration::from_secs(1), Duration::from_secs(30));
        Self {
            connect_timeout: Duration::from_secs(10),
            send_timeout: Duration::from_secs(5),
            close_timeout: Duration::from_secs(1),
            dead_socket: Duration::from_secs(40),
            tick: Duration::from_secs(1),
            backoff: (min, max),
            resubscribe: (min, max),
            book_snapshot: Duration::from_secs(15),
        }
    }
}

/// Everything one connection task needs.
#[derive(Clone)]
pub struct Task {
    pub adapter: &'static dyn Adapter,
    pub connection: Connection,
    pub sink: Arc<dyn Sink>,
    pub clock: SharedClock,
    pub stats: Arc<ConnStats>,
    pub timing: Timing,
}

/// A stop request, shared by all tasks.
pub fn stop_channel() -> (watch::Sender<bool>, watch::Receiver<bool>) {
    watch::channel(false)
}

async fn stopped(stop: &mut watch::Receiver<bool>) {
    loop {
        if *stop.borrow() || stop.changed().await.is_err() {
            return;
        }
    }
}

enum Exit {
    Stop,
    /// Ended by the venue, the network or a request; the reason is logged and shown in `ingest_stats`.
    Ended(String),
}

/// [`run`], started again when it panics (a bug in an adapter, say): the exchange comes back, the others never notice.
pub async fn supervise(task: Task, stop: watch::Receiver<bool>) {
    let name = format!("{} {}", task.connection.exchange, task.connection.endpoint);
    let (min, max) = task.timing.backoff;
    let mut backoff = Backoff::new(min, max, task.clock.now_ns().unsigned_abs());
    let mut stopping = stop.clone();
    loop {
        let began = Instant::now();
        match tokio::spawn(run(task.clone(), stop.clone())).await {
            Err(e) if e.is_panic() => {}
            _ => return,
        }
        if began.elapsed() > max * 2 {
            backoff.reset();
        }
        let delay = backoff.next_delay();
        log::error!(
            "{name}: the connection's code panicked (a bug, see above); starting it again in {delay:?}"
        );
        task.stats
            .error("the connection's code panicked; restarted");
        task.stats.reconnects.fetch_add(1, Relaxed);
        task.stats.set_state(LinkState::Backoff);
        tokio::select! {
            () = stopped(&mut stopping) => return,
            () = sleep(delay) => {}
        }
    }
}

/// Runs until `stop` is set. Reconnects forever.
pub async fn run(task: Task, mut stop: watch::Receiver<bool>) {
    let Task {
        adapter,
        connection,
        sink,
        clock,
        stats,
        timing,
    } = task;
    let name = format!("{} {}", connection.exchange, connection.endpoint);
    let mut venue = match adapter.connect(&connection) {
        Ok(v) => v,
        Err(e) => {
            log::error!("{name}: cannot start the session: {e}");
            stats.error(&e);
            stats.set_state(LinkState::Stopped);
            return;
        }
    };
    let mut core = Core::new(
        adapter,
        &connection,
        sink,
        clock.clone(),
        Arc::clone(&stats),
        timing.resubscribe,
        timing.book_snapshot,
    );
    let seed = clock.now_ns().unsigned_abs() ^ (connection.members.len() as u64) << 32;
    let mut backoff = Backoff::new(timing.backoff.0, timing.backoff.1, seed);
    let mut first = true;
    loop {
        if *stop.borrow() {
            break;
        }
        stats.set_state(LinkState::Connecting);
        let socket = tokio::select! {
            () = stopped(&mut stop) => break,
            r = socket::connect(&connection.url, timing.connect_timeout) => r,
        };
        match socket {
            Ok(ws) => {
                if !first {
                    stats.reconnects.fetch_add(1, Relaxed);
                }
                first = false;
                log::info!("{name}: connected");
                let exit = session(
                    venue.as_mut(),
                    &mut core,
                    ws,
                    &connection,
                    &timing,
                    &mut stop,
                )
                .await;
                venue.closed();
                match exit {
                    Exit::Stop => break,
                    Exit::Ended(reason) => {
                        log::warn!("{name}: connection ended: {reason}");
                        stats.error(&reason);
                    }
                }
                if core.live {
                    backoff.reset();
                }
            }
            Err(e) => {
                log::warn!("{name}: {e}");
                stats.error(&e);
            }
        }
        stats.set_state(LinkState::Backoff);
        let delay = backoff.next_delay();
        tokio::select! {
            () = stopped(&mut stop) => break,
            () = sleep(delay) => {}
        }
    }
    stats.set_state(LinkState::Stopped);
    log::info!("{name}: stopped");
}

async fn session(
    venue: &mut dyn Venue,
    core: &mut Core,
    mut ws: Ws,
    connection: &Connection,
    timing: &Timing,
    stop: &mut watch::Receiver<bool>,
) -> Exit {
    let limits = &connection.limits;
    let silence = i64::try_from(limits.silence_timeout.as_nanos()).unwrap_or(i64::MAX);
    let mut pacer = Pacer::new(limits.messages_per_second);
    let mut tick = interval(timing.tick);
    tick.set_missed_tick_behavior(MissedTickBehavior::Delay);
    let mut last_tick = Instant::now();
    let mut last_frame = Instant::now();
    let mut ping = limits.ping_interval.map(|d| {
        let mut i = interval(d);
        i.set_missed_tick_behavior(MissedTickBehavior::Delay);
        i
    });
    core.begin();
    core.stats.set_state(LinkState::Subscribing);
    venue.opened(core);
    loop {
        let send_at = core.outbox.front().map(|_| pacer.ready_at());
        let due = core.due_in();
        tokio::select! {
            biased;
            () = stopped(stop) => {
                let _ = timeout(timing.close_timeout, ws.close(None)).await;
                return Exit::Stop;
            }
            msg = ws.next() => {
                let receipt = core.now();
                last_frame = Instant::now();
                match msg {
                    None => return Exit::Ended("connection closed".into()),
                    Some(Err(e)) => return Exit::Ended(format!("read: {e}")),
                    Some(Ok(Message::Text(text))) => {
                        core.stats.frames.fetch_add(1, Relaxed);
                        venue.text(text.as_str(), receipt, core);
                    }
                    Some(Ok(Message::Close(frame))) => {
                        return Exit::Ended(format!("close frame {frame:?}"));
                    }
                    Some(Ok(Message::Binary(_))) => {
                        core.stats.frames.fetch_add(1, Relaxed);
                        venue.binary(receipt, core);
                    }
                    Some(Ok(_)) => {}
                }
                if core.due_in() == Some(Duration::ZERO) {
                    core.poll_due(venue);
                }
            }
            () = sleep_until(send_at.unwrap_or_else(Instant::now)), if send_at.is_some() => {
                if let Some(text) = core.outbox.pop_front() {
                    pacer.sent(Instant::now());
                    core.sent();
                    match timeout(timing.send_timeout, ws.send(Message::text(text))).await {
                        Ok(Ok(())) => {}
                        Ok(Err(e)) => return Exit::Ended(format!("send: {e}")),
                        Err(_) => return Exit::Ended("send timed out".into()),
                    }
                }
            }
            () = sleep(due.unwrap_or_default()), if due.is_some() => core.poll_due(venue),
            _ = tick.tick() => {
                let late = last_tick.elapsed().saturating_sub(timing.tick);
                last_tick = Instant::now();
                core.stats.lag(late.as_secs_f64() * 1e3);
                let now = core.now();
                venue.tick(now, core);
                if last_frame.elapsed() > timing.dead_socket {
                    return Exit::Ended(format!("nothing received for {:?}", timing.dead_socket));
                }
                if now - core.last_data > silence {
                    return Exit::Ended(format!("no live data for {:?}", limits.silence_timeout));
                }
            }
            () = async {
                match &mut ping {
                    Some(i) => { i.tick().await; }
                    None => std::future::pending::<()>().await,
                }
            } => venue.ping(core),
        }
        if let Some(reason) = core.reconnect.take() {
            return Exit::Ended(format!("requested: {reason}"));
        }
        if core.live && core.stats.state() == LinkState::Subscribing {
            core.stats.set_state(LinkState::Live);
        }
    }
}

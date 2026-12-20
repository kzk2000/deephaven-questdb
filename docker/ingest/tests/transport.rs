//! The transport against a fake exchange: connect, backoff, watchdog, pacing, resubscribe of one book, stop.
#![allow(clippy::expect_used)]

mod support;

use ingest::derive::pipeline::PipelineConfig;
use ingest::rows::{Row, RowData};
use ingest::time;
use ingest::transport::{ConnStats, LinkState, Sink, Task, Timing, run, stop_channel, supervise};
use ingest::venues::testkit::spot_connection;
use ingest::venues::{Stream, Streams};
use std::sync::atomic::Ordering::Relaxed;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::dummy::{DUMMY, DUMMY_SNAPSHOTS, Dummy};
use support::fake::{Fake, Mode};

#[derive(Default)]
struct Collect(Mutex<Vec<Row>>);

impl Sink for Collect {
    fn send(&self, row: Row) -> bool {
        self.0.lock().expect("rows").push(row);
        true
    }
}

impl Collect {
    fn count(&self, pick: impl Fn(&RowData) -> bool) -> usize {
        self.0
            .lock()
            .expect("rows")
            .iter()
            .filter(|r| pick(&r.data))
            .count()
    }
    fn trades(&self) -> usize {
        self.count(|d| matches!(d, RowData::Trade(_)))
    }
    fn books(&self) -> usize {
        self.count(|d| matches!(d, RowData::Book(_)))
    }
    fn trade_ids(&self) -> Vec<String> {
        self.0
            .lock()
            .expect("rows")
            .iter()
            .filter_map(|r| match &r.data {
                RowData::Trade(t) => Some(t.trade_id.to_string()),
                _ => None,
            })
            .collect()
    }
}

fn timing() -> Timing {
    Timing {
        connect_timeout: Duration::from_millis(500),
        send_timeout: Duration::from_millis(500),
        close_timeout: Duration::from_millis(200),
        dead_socket: Duration::from_secs(5),
        tick: Duration::from_millis(50),
        backoff: (Duration::from_millis(20), Duration::from_millis(100)),
        resubscribe: (Duration::from_millis(50), Duration::from_millis(200)),
        book_snapshot: Duration::from_millis(400),
    }
}

struct Run {
    sink: Arc<Collect>,
    stats: Arc<ConnStats>,
    stop: tokio::sync::watch::Sender<bool>,
    join: tokio::task::JoinHandle<()>,
}

fn start(url: &str, symbols: &[(&str, &str)], mps: Option<f64>) -> Run {
    start_with(&DUMMY, Streams::of(&Stream::ALL), url, symbols, mps)
}

fn start_with(
    adapter: &'static Dummy,
    streams: Streams,
    url: &str,
    symbols: &[(&str, &str)],
    mps: Option<f64>,
) -> Run {
    let mut connection = spot_connection("DUMMY", symbols, streams);
    url.clone_into(&mut connection.url);
    connection.limits.silence_timeout = Duration::from_millis(300);
    connection.limits.messages_per_second = mps;
    for m in &mut connection.members {
        m.pipeline = PipelineConfig {
            orderbook: Some((20, 0)),
            ..PipelineConfig::default()
        };
    }
    let ids: Vec<_> = connection.members.iter().map(|m| m.id).collect();
    let stats = Arc::new(ConnStats::new("DUMMY", "public", streams, &ids));
    let sink = Arc::new(Collect::default());
    let (stop, rx) = stop_channel();
    let task = Task {
        adapter,
        connection,
        sink: Arc::clone(&sink) as Arc<dyn Sink>,
        clock: time::system(),
        stats: Arc::clone(&stats),
        timing: timing(),
    };
    Run {
        sink,
        stats,
        stop,
        join: tokio::spawn(run(task, rx)),
    }
}

impl Run {
    /// Stops and returns how long the stop took.
    async fn finish(self) -> Duration {
        let t = Instant::now();
        self.stop.send(true).expect("stop");
        tokio::time::timeout(Duration::from_secs(3), self.join)
            .await
            .expect("stop in time")
            .expect("task");
        assert_eq!(self.stats.state(), LinkState::Stopped);
        t.elapsed()
    }
}

async fn until(what: &str, mut cond: impl FnMut() -> bool) {
    let t = Instant::now();
    while !cond() {
        assert!(
            t.elapsed() < Duration::from_secs(5),
            "timed out waiting for {what}"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

#[tokio::test]
async fn normal_feed_flows_and_stops_cleanly() {
    let fake = Fake::start(Mode::Normal).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC"), ("ETH-USD", "ETH")], None);
    until("rows", || r.sink.trades() >= 10 && r.sink.books() >= 5).await;
    assert_eq!(r.stats.state(), LinkState::Live);
    assert_eq!(fake.shared.subs_of("BTC"), 1);
    assert!(
        r.stats
            .live_age_s(time::system().now_ns())
            .is_some_and(|a| a < 1.0)
    );
    let ids = r.sink.trade_ids();
    assert!(
        ids.iter().all(|i| i.starts_with('t')),
        "venue ids are kept: {ids:?}"
    );
    assert!(
        r.stats
            .symbols
            .iter()
            .all(|(_, s)| s.subscribed.load(Relaxed) != 0)
    );
    assert!(r.finish().await < Duration::from_millis(500));
}

#[tokio::test]
async fn refused_connections_back_off_and_stop_promptly() {
    let fake = Fake::start(Mode::Refuse).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC")], None);
    until("three attempts", || fake.shared.accepts.load(Relaxed) >= 3).await;
    assert_eq!(r.sink.trades(), 0);
    assert!(r.finish().await < Duration::from_millis(500));
}

#[tokio::test]
async fn nothing_listening_does_not_stop_the_others() {
    let dead = {
        let l = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        format!("ws://{}", l.local_addr().expect("addr"))
    };
    let fake = Fake::start(Mode::Normal).await;
    let bad = start(&dead, &[("BTC-USD", "BTC")], None);
    let good = start(&fake.url, &[("ETH-USD", "ETH")], None);
    until("good feed", || good.sink.trades() >= 5).await;
    assert_ne!(bad.stats.state(), LinkState::Live);
    assert_eq!(bad.sink.trades(), 0);
    bad.finish().await;
    good.finish().await;
}

#[tokio::test]
async fn a_silent_server_is_reconnected_by_the_watchdog() {
    let fake = Fake::start(Mode::Silent).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC")], None);
    until("two reconnects", || r.stats.reconnects.load(Relaxed) >= 2).await;
    assert_eq!(r.sink.trades(), 0);
    r.finish().await;
}

#[tokio::test]
async fn a_dead_socket_is_noticed_before_the_silence_timeout() {
    let fake = Fake::start(Mode::Silent).await;
    let mut connection = spot_connection("DUMMY", &[("BTC-USD", "BTC")], Streams::of(&Stream::ALL));
    fake.url.clone_into(&mut connection.url);
    connection.limits.silence_timeout = Duration::from_secs(3600);
    let ids: Vec<_> = connection.members.iter().map(|m| m.id).collect();
    let stats = Arc::new(ConnStats::new(
        "DUMMY",
        "public",
        Streams::of(&Stream::ALL),
        &ids,
    ));
    let (stop, rx) = stop_channel();
    let task = Task {
        adapter: &DUMMY,
        connection,
        sink: Arc::new(Collect::default()),
        clock: time::system(),
        stats: Arc::clone(&stats),
        timing: Timing {
            dead_socket: Duration::from_millis(200),
            ..timing()
        },
    };
    let join = tokio::spawn(run(task, rx));
    until("two reconnects", || stats.reconnects.load(Relaxed) >= 2).await;
    stop.send(true).expect("stop");
    join.await.expect("task");
}

#[tokio::test]
async fn snapshots_alone_do_not_count_as_a_live_feed() {
    let fake = Fake::start(Mode::SnapshotOnly).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC")], None);
    until("a reconnect", || r.stats.reconnects.load(Relaxed) >= 1).await;
    assert_ne!(r.stats.state(), LinkState::Live);
    assert_eq!(r.stats.last_live_ns.load(Relaxed), 0);
    assert_eq!(r.sink.trades(), 0);
    r.finish().await;
}

/// Panics at the first row, then collects: a bug in a connection's own code.
#[derive(Default)]
struct PanicOnce(std::sync::atomic::AtomicBool, Collect);

impl Sink for PanicOnce {
    fn send(&self, row: Row) -> bool {
        assert!(self.0.swap(true, Relaxed), "simulated bug");
        self.1.send(row)
    }
}

#[tokio::test]
async fn a_connection_whose_code_panics_is_started_again() {
    let fake = Fake::start(Mode::Normal).await;
    let mut connection = spot_connection("DUMMY", &[("BTC-USD", "BTC")], Streams::of(&Stream::ALL));
    fake.url.clone_into(&mut connection.url);
    let ids: Vec<_> = connection.members.iter().map(|m| m.id).collect();
    let stats = Arc::new(ConnStats::new(
        "DUMMY",
        "public",
        Streams::of(&Stream::ALL),
        &ids,
    ));
    let sink = Arc::new(PanicOnce::default());
    let (stop, rx) = stop_channel();
    let task = Task {
        adapter: &DUMMY,
        connection,
        sink: Arc::clone(&sink) as Arc<dyn Sink>,
        clock: time::system(),
        stats: Arc::clone(&stats),
        timing: timing(),
    };
    let join = tokio::spawn(supervise(task, rx));
    until("rows after the panic", || sink.1.trades() >= 5).await;
    assert_eq!(stats.state(), LinkState::Live);
    assert_eq!(stats.reconnects.load(Relaxed), 1);
    stop.send(true).expect("stop");
    tokio::time::timeout(Duration::from_secs(3), join)
        .await
        .expect("stop in time")
        .expect("supervisor");
}

#[tokio::test]
async fn subscribes_are_paced() {
    let fake = Fake::start(Mode::Normal).await;
    let syms = [
        ("A-USD", "A"),
        ("B-USD", "B"),
        ("C-USD", "C"),
        ("D-USD", "D"),
    ];
    let r = start(&fake.url, &syms, Some(20.0));
    until("four subscribes", || {
        fake.shared.subs.lock().expect("subs").len() >= 4
    })
    .await;
    let subs = fake.shared.subs.lock().expect("subs").clone();
    let span = subs[3].0 - subs[0].0;
    assert!(
        span >= Duration::from_millis(140),
        "3 gaps of 50 ms, got {span:?}"
    );
    r.finish().await;
}

#[tokio::test]
async fn a_sequence_gap_resubscribes_that_book_only() {
    let fake = Fake::start(Mode::SequenceGap).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC"), ("ETH-USD", "ETH")], None);
    until("resubscribe", || fake.shared.subs_of("BTC") >= 2).await;
    assert_eq!(fake.shared.subs_of("ETH"), 1);
    assert_eq!(r.stats.book_errors.load(Relaxed), 1);
    assert_eq!(
        r.stats.reconnects.load(Relaxed),
        0,
        "no reconnect for one book"
    );
    let before = r.sink.books();
    until("book rows resume", || r.sink.books() > before + 5).await;
    r.finish().await;
}

#[tokio::test]
async fn a_dropped_connection_is_reopened_and_resubscribed() {
    let fake = Fake::start(Mode::Disconnect).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC")], None);
    // `reconnects` counts when a socket is open again, before its subscribe is sent and received: wait for what is
    // asserted (the third subscribe, the trades of the sessions), not for the counter that precedes it
    until("a subscribe on each of three connections", || {
        fake.shared.subs_of("BTC") >= 3
    })
    .await;
    until("trades of the sessions", || r.sink.trades() > 20).await;
    assert!(r.stats.reconnects.load(Relaxed) >= 2);
    r.finish().await;
}

#[tokio::test]
async fn a_venue_resend_reaches_the_sink_for_the_writer_guard_to_drop() {
    let fake = Fake::start(Mode::ResendLast).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC")], None);
    until("trades", || r.sink.trades() >= 5).await;
    until("resent ids", || {
        let ids = r.sink.trade_ids();
        let mut sorted = ids.clone();
        sorted.sort();
        sorted.dedup();
        sorted.len() < ids.len()
    })
    .await;
    r.finish().await;
}

#[tokio::test]
async fn a_book_that_gets_no_snapshot_is_asked_for_again_with_a_backoff() {
    let fake = Fake::start(Mode::NoSnapshot).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC"), ("ETH-USD", "ETH")], None);
    until("three subscribes of each book", || {
        fake.shared.subs_of("BTC") >= 3 && fake.shared.subs_of("ETH") >= 3
    })
    .await;
    assert!(r.stats.book_errors.load(Relaxed) >= 4);
    assert_eq!(
        r.stats.reconnects.load(Relaxed),
        0,
        "the socket is not touched"
    );
    assert!(r.sink.trades() > 0, "the feed is live while the books wait");
    r.finish().await;
}

#[tokio::test]
async fn a_late_snapshot_ends_the_waiting_after_one_new_request() {
    let fake = Fake::start(Mode::LateSnapshot).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC")], None);
    until("book rows", || r.sink.books() >= 1).await;
    tokio::time::sleep(Duration::from_millis(900)).await;
    assert_eq!(fake.shared.subs_of("BTC"), 2, "asked once more, then quiet");
    assert_eq!(r.stats.book_errors.load(Relaxed), 1);
    r.finish().await;
}

#[tokio::test]
async fn a_book_channel_of_snapshots_only_is_not_asked_again() {
    let fake = Fake::start(Mode::NoSnapshot).await;
    let r = start_with(
        &DUMMY_SNAPSHOTS,
        Streams::of(&Stream::ALL),
        &fake.url,
        &[("BTC-USD", "BTC")],
        None,
    );
    tokio::time::sleep(Duration::from_millis(1_500)).await;
    assert_eq!(fake.shared.subs_of("BTC"), 1);
    assert_eq!(r.stats.book_errors.load(Relaxed), 0);
    r.finish().await;
}

#[tokio::test]
async fn an_instrument_without_a_book_stream_is_not_watched() {
    let fake = Fake::start(Mode::NoSnapshot).await;
    let r = start_with(
        &DUMMY,
        Streams::of(&[Stream::Trades]),
        &fake.url,
        &[("BTC-USD", "BTC")],
        None,
    );
    tokio::time::sleep(Duration::from_millis(1_500)).await;
    assert_eq!(fake.shared.subs_of("BTC"), 1);
    assert_eq!(r.stats.book_errors.load(Relaxed), 0);
    r.finish().await;
}

#[tokio::test]
async fn a_symbol_the_venue_refused_is_not_asked_again() {
    let fake = Fake::start(Mode::RefuseSubscribe).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC")], None);
    until("the refusal", || r.stats.refused.load(Relaxed) >= 1).await;
    tokio::time::sleep(Duration::from_millis(1_500)).await;
    assert_eq!(fake.shared.subs_of("BTC"), 1);
    assert_eq!(r.stats.book_errors.load(Relaxed), 0);
    assert!(r.stats.symbols[0].1.refused.load(Relaxed));
    r.finish().await;
}

#[tokio::test]
async fn a_refusal_is_forgotten_when_the_symbol_delivers_data() {
    let fake = Fake::start(Mode::Normal).await;
    let r = start(&fake.url, &[("BTC-USD", "BTC")], None);
    r.stats.symbols[0].1.refused.store(true, Relaxed);
    until("data clears the flag", || {
        !r.stats.symbols[0].1.refused.load(Relaxed)
    })
    .await;
    r.finish().await;
}

#[tokio::test]
async fn subscribes_waiting_in_the_paced_outbox_do_not_start_the_clock() {
    let fake = Fake::start(Mode::NoSnapshot).await;
    let syms = [
        ("A-USD", "A"),
        ("B-USD", "B"),
        ("C-USD", "C"),
        ("D-USD", "D"),
    ];
    // 2 per second: the last subscribe leaves 1.5 s after the first, far beyond the 400 ms limit
    let r = start(&fake.url, &syms, Some(2.0));
    until("the fourth subscribe", || {
        fake.shared.subs.lock().expect("subs").len() >= 4
    })
    .await;
    assert_eq!(
        fake.shared.subs_of("A"),
        1,
        "A was not asked again while D waited to leave"
    );
    assert_eq!(r.stats.book_errors.load(Relaxed), 0);
    r.finish().await;
}

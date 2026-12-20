//! The program: load the plan, create the schema, start the writer, start the connections, report, stop.
//!
//! Order of a start (nothing is skipped, nothing starts before its predecessor succeeded): environment and plan ->
//! schema (retried until QuestDB answers) -> instruments and contract sizes -> writer (retried) -> connections ->
//! reporter and view threads (the health thread runs from the first second). SIGTERM stops the connections first,
//! then the writer; the whole stop is bounded at 27 s.

mod build;
mod env;
mod recover;
mod report;

pub use build::{Built, Disabled, Planned, Sizes, build};
pub use env::Env;
pub use report::{Feed, Reporter, check_health_file};

use crate::config::{self, ExchangePlan, Plan};
use crate::schema;
use crate::sql::{SqlClient, SqlConfig};
use crate::time::{self, SharedClock};
use crate::transport::{ConnStats, Sink, Task, Timing, stop_channel, supervise};
use crate::venues::{Adapter, Member, Registry, Stream};
use crate::writer::{self, Metrics, Writer};
use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

/// Exit codes of `run`: 0 clean stop, 2 configuration, 3 schema, 4 graceful stop on purpose because an instrument
/// list that failed at start has arrived: the container's restart policy starts the service again with those
/// symbols enabled (`recover.rs`).
pub const EXIT_CONFIG: i32 = 2;
pub const EXIT_SCHEMA: i32 = 3;
pub const EXIT_RESTART: i32 = 4;

fn sql_client(env: &Env) -> SqlClient {
    let mut cfg = SqlConfig::new(env.addr());
    cfg.token.clone_from(&env.token);
    SqlClient::new(&cfg)
}

pub fn load_plan(dir: &Path, env: &Env) -> Result<Plan, String> {
    config::load(dir, None, &env.load).map_err(|e| e.to_string())
}

/// One request for the venue's instrument list, parsed by its adapter.
fn fetch_once(
    ex: &ExchangePlan,
    adapter: &'static dyn Adapter,
    timeout: Duration,
) -> Result<Sizes, String> {
    let url = ex.connection.instruments_url.as_deref().ok_or_else(|| {
        format!(
            "{}: a symbol says from_instruments but the exchange file has no instruments.url",
            ex.name
        )
    })?;
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .timeout_global(Some(timeout))
        .build()
        .into();
    agent
        .get(url)
        .call()
        .map_err(|e| e.to_string())
        .and_then(|mut r| r.body_mut().read_to_string().map_err(|e| e.to_string()))
        .and_then(|body| adapter.contract_sizes(&body))
        .map(|list| list.into_iter().collect())
}

/// Tries and timeout of the instrument list at start. The list is fetched before the writer and any connection start,
/// so a slow venue delays all the others by at most `TRIES * LIST_TIMEOUT` plus the pauses; what fails here is
/// asked for again in the background ([`recover`]).
const LIST_TRIES: u64 = 2;
const LIST_TIMEOUT: Duration = Duration::from_secs(5);

/// The instrument list at start: two tries with a short timeout.
fn fetch_sizes(ex: &ExchangePlan, adapter: &'static dyn Adapter) -> Result<Sizes, String> {
    let url = ex.connection.instruments_url.clone().unwrap_or_default();
    let mut last = String::new();
    for attempt in 1..=LIST_TRIES {
        let got = fetch_once(ex, adapter, LIST_TIMEOUT);
        match got {
            Ok(list) => return Ok(list),
            Err(e) => {
                log::warn!(
                    "{}: instrument list from {url} failed (try {attempt}): {e}",
                    ex.name
                );
                last = e;
                if attempt < LIST_TRIES {
                    std::thread::sleep(Duration::from_secs(attempt));
                }
            }
        }
    }
    Err(last)
}

fn feeds_of(built: &Built, stats: &[Started], plan: &Plan) -> Vec<Feed> {
    let mut feeds = Vec::new();
    for ex in &plan.exchanges {
        let mine = || {
            stats
                .iter()
                .filter(|(i, _)| built.connections[*i].connection.exchange == ex.name)
        };
        for channel in ["trades", "bbo", "books", "liquidity"] {
            let carries = |m: &Member| match channel {
                "trades" => m.streams.has(Stream::Trades),
                "bbo" => m.streams.has(Stream::Bbo),
                "books" => m.pipeline.orderbook.is_some() && m.streams.has(Stream::Books),
                _ => m.pipeline.liquidity.is_some(),
            };
            let connections: Vec<Arc<ConnStats>> = mine()
                .filter(|(i, _)| built.connections[*i].connection.members.iter().any(carries))
                .map(|(_, s)| Arc::clone(s))
                .collect();
            if connections.is_empty() {
                continue;
            }
            let symbols = ex
                .symbols
                .iter()
                .filter(|s| match channel {
                    "trades" => ex.channels.trades,
                    "bbo" => ex.channels.bbo.is_some(),
                    "books" => {
                        plan.orderbook_rows
                            && ex
                                .channels
                                .books
                                .as_ref()
                                .is_some_and(|b| b.symbols.contains(&s.symbol))
                    }
                    _ => ex.channels.liquidity && s.is_perp(),
                })
                .count();
            feeds.push(Feed {
                exchange: ex.name.clone(),
                channel,
                symbols: i32::try_from(symbols).unwrap_or(i32::MAX),
                connections,
            });
        }
    }
    feeds
}

/// Index into `Built::connections` and the counters of the task started for it.
type Started = (usize, Arc<ConnStats>);

fn spawn_tasks(
    rt: &tokio::runtime::Runtime,
    built: &Built,
    sink: &Arc<dyn Sink>,
    clock: &SharedClock,
    stop: &tokio::sync::watch::Receiver<bool>,
) -> (Vec<tokio::task::JoinHandle<()>>, Vec<Started>) {
    let mut handles = Vec::new();
    let mut all = Vec::new();
    for (i, planned) in built.connections.iter().enumerate() {
        let c = &planned.connection;
        let streams = c.members.iter().fold(crate::venues::Streams::NONE, |s, m| {
            m.streams.iter().fold(s, |s, x| s.with(x))
        });
        let stats = Arc::new(ConnStats::new(
            &c.exchange,
            &c.endpoint,
            streams,
            &build::ids_of(c),
        ));
        all.push((i, Arc::clone(&stats)));
        let task = Task {
            adapter: planned.adapter,
            connection: c.clone(),
            sink: Arc::clone(sink),
            clock: Arc::clone(clock),
            stats,
            timing: Timing::default(),
        };
        handles.push(rt.spawn(supervise(task, stop.clone())));
    }
    (handles, all)
}

/// The whole stop (feeds, runtime, writer) ends within this, inside the container's `stop_grace_period` of 30 s.
const STOP_BUDGET: Duration = Duration::from_secs(27);

/// Name of the threads that run the connections.
const FEED_THREADS: &str = "feeds";

/// A panic on any thread but the connections' (which [`supervise`] restarts) ends the process: a service without its
/// writer or its health thread looks alive and is not. Docker starts it again; the spool keeps the published rows.
fn abort_on_panic() {
    let report = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        report(info);
        if std::thread::current().name() != Some(FEED_THREADS) {
            std::process::abort();
        }
    }));
}

fn runtime() -> std::io::Result<tokio::runtime::Runtime> {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .thread_name(FEED_THREADS)
        .enable_all()
        .build()
}

/// `ingest run`. Returns the exit code.
pub fn run(env: &Env, registry: &Registry) -> i32 {
    let plan = match load_plan(&env.config_dir, env) {
        Ok(p) => p,
        Err(e) => {
            log::error!("configuration:\n{e}");
            return EXIT_CONFIG;
        }
    };
    abort_on_panic();
    let halt = Arc::new(AtomicBool::new(false));
    // From the first second on: while the service waits for QuestDB the health file says so and is refreshed, so
    // that a slow QuestDB start does not make the container `unhealthy` (after `report::START_LIMIT` it does).
    let writer_metrics: Arc<OnceLock<Arc<Metrics>>> = Arc::new(OnceLock::new());
    let health = spawn_health(
        env,
        Arc::clone(&writer_metrics),
        Arc::clone(&time::system()),
        Arc::clone(&halt),
    );
    let Ok(rt) = runtime() else {
        log::error!("cannot start the async runtime");
        return 1;
    };
    let (stop_tx, stop_rx) = stop_channel();
    let stop_tx = Arc::new(stop_tx);
    let running = Arc::new(AtomicBool::new(false));
    rt.spawn(stop_on_signal(Arc::clone(&stop_tx), Arc::clone(&running)));
    let sql = sql_client(env);
    log::info!(
        "waiting for QuestDB at {} and creating the schema",
        env.addr()
    );
    if let Err(e) = schema::init_retrying(&sql, &env.settings, |e, next| {
        log::warn!("schema: {e}; next try in {next:?}");
    }) {
        log::error!("schema: {e}");
        return EXIT_SCHEMA;
    }
    let built = match build(&plan, registry, &mut |ex, adapter| fetch_sizes(ex, adapter)) {
        Ok(b) => b,
        Err(errors) => {
            log::error!("plan:\n{}", errors.join("\n"));
            return EXIT_CONFIG;
        }
    };
    for d in &built.disabled {
        log::warn!("{} {} disabled: {}", d.exchange, d.symbol, d.reason);
    }
    log::info!(
        "{} instruments on {} connections",
        built.instruments.len(),
        built.connections.len()
    );
    let clock = time::system();
    let mut cfg = writer::Config::new(env.addr(), env.sf_dir.clone(), "ingest");
    cfg.token.clone_from(&env.token);
    cfg.flush = env.flush;
    let writer = {
        let mut delay = Duration::from_secs(1);
        loop {
            match Writer::start_qwp(
                cfg.clone(),
                Arc::clone(&built.instruments),
                &sql,
                Arc::clone(&clock),
            ) {
                Ok(w) => break w,
                Err(e) => {
                    log::warn!("writer: {e}; next try in {delay:?}");
                    std::thread::sleep(delay);
                    delay = (delay * 2).min(Duration::from_secs(15));
                }
            }
        }
    };
    // From here a SIGTERM takes the normal way out below, which stops the writer; before, nothing was taken yet
    let _ = writer_metrics.set(writer.metrics());
    running.store(true, Ordering::SeqCst);
    let sink: Arc<dyn Sink> = Arc::new(writer.feed());
    let (handles, stats) = spawn_tasks(&rt, &built, &sink, &clock, &stop_rx);
    drop(sink);

    let disabled: Vec<_> = built
        .disabled
        .iter()
        .map(|d| (d.exchange.clone(), d.symbol.clone(), d.reason.clone()))
        .collect();
    let feeds = feeds_of(&built, &stats, &plan);
    let reporter = Reporter::new(
        feeds,
        disabled,
        writer.metrics(),
        Arc::clone(&built.instruments),
    );
    let threads = [
        spawn_stats(env, &plan, reporter, Arc::clone(&clock), Arc::clone(&halt)),
        spawn_view_refresh(env, Arc::clone(&clock), Arc::clone(&halt)),
    ];
    log::info!("running");
    // detached on purpose: a request in flight must not hold up the stop; the process exit ends it
    let restart = Arc::new(AtomicBool::new(false));
    spawn_list_recovery(
        &plan,
        registry,
        &built.disabled,
        Arc::clone(&halt),
        Arc::clone(&stop_tx),
        Arc::clone(&restart),
    );
    let mut signalled = stop_rx.clone();
    let _ = rt.block_on(signalled.wait_for(|stop| *stop));
    log::info!("stopping");
    let began = Instant::now();
    rt.block_on(async {
        let end = tokio::time::Instant::now() + Duration::from_secs(8);
        for h in handles {
            let _ = tokio::time::timeout_at(end, h).await;
        }
    });
    rt.shutdown_timeout(Duration::from_secs(1));
    halt.store(true, Ordering::SeqCst);
    // the writer gets what is left of the stop budget: the whole stop ends inside the container's grace period
    let snapshot = writer.stop_within(STOP_BUDGET.saturating_sub(began.elapsed()));
    // the stats, views and health threads are not waited for: one may sit in an HTTP request to a QuestDB that
    // does not answer (30 s), and they hold nothing that must be written; the process exit ends them
    drop((threads, health));
    log::info!(
        "stopped after {:.1} s: {} rows published, {} discarded, writer {}",
        began.elapsed().as_secs_f64(),
        snapshot.published,
        snapshot.discarded(),
        snapshot.state.name()
    );
    if restart.load(Ordering::SeqCst) {
        EXIT_RESTART
    } else {
        0
    }
}

/// When an instrument list failed at start, asks for it again in the background ([`recover`]). When a list arrives
/// that enables a disabled symbol, it logs one line and stops the service the way SIGTERM does; `run` then returns
/// [`EXIT_RESTART`]. No thread when nothing failed.
fn spawn_list_recovery(
    plan: &Plan,
    registry: &Registry,
    disabled: &[Disabled],
    halt: Arc<AtomicBool>,
    stop: Arc<tokio::sync::watch::Sender<bool>>,
    restart: Arc<AtomicBool>,
) {
    let waits = recover::waiting(disabled);
    if waits.is_empty() {
        return;
    }
    let sources: Vec<_> = waits
        .iter()
        .filter_map(|w| {
            let ex = plan.exchanges.iter().find(|e| e.name == w.exchange)?;
            Some((w.exchange.clone(), ex.clone(), registry.get(&w.exchange)?))
        })
        .collect();
    let spawned = std::thread::Builder::new()
        .name("lists".into())
        .spawn(move || {
            let mut fetch = |w: &recover::Waiting| {
                let (_, ex, adapter) = sources
                    .iter()
                    .find(|(name, _, _)| *name == w.exchange)
                    .ok_or_else(|| "no adapter".to_string())?;
                fetch_once(ex, *adapter, Duration::from_secs(10))
            };
            let mut sleep = |d: Duration| pause(&halt, d);
            if let Some(exchange) = recover::run(&waits, &mut fetch, &mut sleep) {
                log::warn!(
                    "{exchange}: the instrument list arrived; stopping so that the service restarts with its symbols enabled"
                );
                restart.store(true, Ordering::SeqCst);
                let _ = stop.send(true);
            }
        });
    if let Err(e) = spawned {
        log::error!("cannot start the instrument list thread: {e}");
    }
}

/// Raises the stop flag on SIGTERM / SIGINT. Before the feeds run (QuestDB still away) it ends the process: nothing
/// was received yet, and what an earlier run left in the spool stays there. Without a handler PID 1 ignores SIGTERM.
async fn stop_on_signal(stop: Arc<tokio::sync::watch::Sender<bool>>, running: Arc<AtomicBool>) {
    wait_for_signal().await;
    if !running.load(Ordering::SeqCst) {
        log::info!("stopped before the feeds started");
        std::process::exit(0);
    }
    let _ = stop.send(true);
    stop.closed().await; // keep the channel open until the last connection has seen the flag
}

async fn wait_for_signal() {
    use tokio::signal::unix::{SignalKind, signal};
    match (
        signal(SignalKind::terminate()),
        signal(SignalKind::interrupt()),
    ) {
        (Ok(mut term), Ok(mut int)) => {
            tokio::select! { _ = term.recv() => {}, _ = int.recv() => {} }
        }
        _ => std::future::pending::<()>().await,
    }
}

/// Sleep up to `time`; false as soon as the service stops, so that no background thread holds up the stop.
fn pause(halt: &AtomicBool, time: Duration) -> bool {
    let end = Instant::now() + time;
    loop {
        if halt.load(Ordering::SeqCst) {
            return false;
        }
        let left = end.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return true;
        }
        std::thread::sleep(left.min(Duration::from_millis(50)));
    }
}

/// Tracks an outage of the view refresh: the error to log once when it starts, `None` while it goes on. Only a
/// refresh that really ran (`Ok(n)` with `n > 0`) ends the outage; a tick with no view due says nothing.
fn refresh_outage<'a>(
    failing: &mut bool,
    result: &'a Result<usize, crate::sql::SqlError>,
) -> Option<&'a crate::sql::SqlError> {
    match result {
        Err(e) => {
            let first = !*failing;
            *failing = true;
            first.then_some(e)
        }
        Ok(0) => None,
        Ok(_) => {
            *failing = false;
            None
        }
    }
}

/// Keeps the materialized views up to date ([`schema::Schedule`]).
fn spawn_view_refresh(
    env: &Env,
    clock: SharedClock,
    halt: Arc<AtomicBool>,
) -> Option<std::thread::JoinHandle<()>> {
    let sql = sql_client(env);
    std::thread::Builder::new()
        .name("views".into())
        .spawn(move || {
            let mut schedule = schema::Schedule::new(clock.now_ns());
            let mut failing = false;
            while pause(&halt, Duration::from_millis(100)) {
                let result = schedule.run_due(&sql, clock.now_ns());
                if let Some(e) = refresh_outage(&mut failing, &result) {
                    log::warn!("materialized views not refreshed, retrying: {e}");
                }
            }
        })
        .map_err(|e| log::error!("cannot start the view refresh thread: {e}"))
        .ok()
}

fn spawn_stats(
    env: &Env,
    plan: &Plan,
    mut reporter: Reporter,
    clock: SharedClock,
    halt: Arc<AtomicBool>,
) -> Option<std::thread::JoinHandle<()>> {
    let every = Duration::from_secs_f64(plan.stats_seconds.max(1.0));
    let sql = sql_client(env);
    std::thread::Builder::new()
        .name("stats".into())
        .spawn(move || {
            let mut next = Instant::now() + every;
            while pause(&halt, next.saturating_duration_since(Instant::now())) {
                next += every;
                let now = clock.now_ns();
                if let Err(e) = reporter.write(&sql, now) {
                    log::warn!("ingest_stats not written: {e}");
                }
            }
        })
        .map_err(|e| log::error!("cannot start the stats thread: {e}"))
        .ok()
}

/// Writes the health file every 5 s from the writer's own counters: it takes no lock the stats thread holds, which a
/// QuestDB that hangs keeps for the length of its HTTP timeout. Before the writer exists ([`OnceLock`] unset) the file
/// says `starting`.
fn spawn_health(
    env: &Env,
    metrics: Arc<OnceLock<Arc<Metrics>>>,
    clock: SharedClock,
    halt: Arc<AtomicBool>,
) -> Option<std::thread::JoinHandle<()>> {
    let path = env.health_file.clone();
    std::thread::Builder::new()
        .name("health".into())
        .spawn(move || {
            let mut watch = report::WriterHealth::default();
            let began = Instant::now();
            loop {
                let text = watch.beat(metrics.get().map(|m| &**m), began.elapsed(), clock.now_ns());
                let tmp = path.with_extension("tmp");
                if std::fs::write(&tmp, &text)
                    .and_then(|()| std::fs::rename(&tmp, &path))
                    .is_err()
                {
                    log::warn!("cannot write {}", path.display());
                }
                if !pause(&halt, Duration::from_secs(5)) {
                    break;
                }
            }
        })
        .map_err(|e| log::error!("cannot start the health thread: {e}"))
        .ok()
}

/// `ingest healthcheck`: 0 when the service loop is alive and the writer is not stuck.
pub fn healthcheck(env: &Env) -> i32 {
    match check_health_file(&env.health_file, time::system().now_ns(), 30) {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("unhealthy: {e}");
            1
        }
    }
}

/// `ingest check-config [dir] [--online]`.
pub fn check_config(env: &Env, dir: &Path, online: bool, registry: &Registry) -> i32 {
    let plan = match load_plan(dir, env) {
        Ok(p) => p,
        Err(e) => {
            eprintln!("{e}");
            return EXIT_CONFIG;
        }
    };
    print!("{}", config::check_config(&plan));
    let mut sizes = |ex: &ExchangePlan, adapter: &'static dyn Adapter| {
        if online {
            fetch_sizes(ex, adapter)
        } else {
            Err("not fetched offline".to_owned())
        }
    };
    let built = match build(&plan, registry, &mut sizes) {
        Ok(b) => b,
        Err(errors) => {
            eprintln!("{}", errors.join("\n"));
            return EXIT_CONFIG;
        }
    };
    println!("\nconnections ({}):", built.connections.len());
    for p in &built.connections {
        let c = &p.connection;
        println!(
            "  {} {} {} symbols {}",
            c.exchange,
            c.endpoint,
            c.url,
            c.members.len()
        );
    }
    for d in &built.disabled {
        println!("  disabled {} {}: {}", d.exchange, d.symbol, d.reason);
    }
    if online { check_online(&built) } else { 0 }
}

/// Subscribe briefly and say per symbol whether data or a refusal came back.
fn check_online(built: &Built) -> i32 {
    struct Count(std::sync::atomic::AtomicU64);
    impl Sink for Count {
        fn send(&self, _: crate::rows::Row) -> bool {
            self.0.fetch_add(1, Ordering::Relaxed);
            true
        }
    }
    let Ok(rt) = runtime() else { return 1 };
    let sink: Arc<dyn Sink> = Arc::new(Count(0.into()));
    let (stop_tx, stop_rx) = stop_channel();
    let clock = time::system();
    let (handles, stats) = spawn_tasks(&rt, built, &sink, &clock, &stop_rx);
    println!("\nlistening for 10 s ...");
    rt.block_on(async { tokio::time::sleep(Duration::from_secs(10)).await });
    let _ = stop_tx.send(true);
    rt.block_on(async {
        for h in handles {
            let _ = tokio::time::timeout(Duration::from_secs(3), h).await;
        }
    });
    let mut bad = 0;
    let names: HashMap<_, _> = built
        .instruments
        .iter()
        .map(|(id, i)| (id, format!("{} {}", i.exchange, i.symbol)))
        .collect();
    for (_, s) in &stats {
        for (id, sym) in &s.symbols {
            let events = sym.events.load(Ordering::Relaxed);
            let verdict = if sym.refused.load(Ordering::Relaxed) {
                "REFUSED"
            } else if events > 0 {
                "data"
            } else if sym.subscribed.load(Ordering::Relaxed) != 0 {
                "subscribed, NO DATA"
            } else {
                "NO ANSWER"
            };
            if verdict != "data" {
                bad += 1;
            }
            println!(
                "  {:<32} {} ({events} events)",
                names.get(id).map_or("?", String::as_str),
                verdict
            );
        }
    }
    i32::from(bad > 0)
}

#[cfg(test)]
mod tests {
    use super::refresh_outage;
    use crate::sql::SqlError;

    #[test]
    fn the_refresh_warning_appears_once_per_outage() {
        let down: Result<usize, SqlError> = Err(SqlError::Transport("down".into()));
        let idle: Result<usize, SqlError> = Ok(0);
        let done: Result<usize, SqlError> = Ok(2);
        let mut failing = false;
        assert!(
            refresh_outage(&mut failing, &down).is_some(),
            "first failure is logged"
        );
        // ticks with no view due in between do not end the outage
        assert!(refresh_outage(&mut failing, &idle).is_none());
        assert!(
            refresh_outage(&mut failing, &down).is_none(),
            "same outage: not logged again"
        );
        assert!(refresh_outage(&mut failing, &idle).is_none());
        // a refresh that ran ends it; the next failure is a new outage
        assert!(refresh_outage(&mut failing, &done).is_none());
        assert!(refresh_outage(&mut failing, &down).is_some());
    }
}

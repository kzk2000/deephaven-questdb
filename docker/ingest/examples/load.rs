//! Flush policy measurement: a realistic load into the writer, append -> visible latency, CPU and commits.
//!
//! `cargo run --release --example load -- addr=127.0.0.1:39400 container=rust-writer-q1 policy=10ms secs=60`
//! Load: about 400 rows/s over four tables (books 40 %, quotes 40 %, trades 15 %, liquidity 5 %) and a 10x burst of
//! one second every ten. Latency: each row's `receipt_timestamp` is the host time it was made; an observer thread per
//! table polls QuestDB for new rows and records now - receipt. Prints one summary line.

#![allow(clippy::expect_used, clippy::unwrap_used)]

mod common;

use common::{Rng, arg, instruments, row};
use ingest::schema::{self, Settings};
use ingest::sql::{Sql, SqlClient, SqlConfig};
use ingest::time::{SharedClock, system};
use ingest::writer::{Config, FlushPolicy, Writer};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

fn thread_cpu_ticks(name: &str) -> u64 {
    let Ok(dir) = std::fs::read_dir("/proc/self/task") else {
        return 0;
    };
    dir.flatten()
        .filter_map(|e| {
            let p = e.path();
            let comm = std::fs::read_to_string(p.join("comm")).ok()?;
            if !comm.trim().starts_with(name) {
                return None;
            }
            let stat = std::fs::read_to_string(p.join("stat")).ok()?;
            let f: Vec<&str> = stat.rsplit(')').next()?.split_whitespace().collect();
            Some(f[11].parse::<u64>().ok()? + f[12].parse::<u64>().ok()?)
        })
        .sum()
}

fn process_cpu_ticks() -> u64 {
    let Ok(s) = std::fs::read_to_string("/proc/self/stat") else {
        return 0;
    };
    let f: Vec<&str> = s
        .rsplit(')')
        .next()
        .unwrap_or("")
        .split_whitespace()
        .collect();
    f.get(11).and_then(|v| v.parse::<u64>().ok()).unwrap_or(0)
        + f.get(12).and_then(|v| v.parse::<u64>().ok()).unwrap_or(0)
}

fn questdb_cpu_us(container: &str) -> u64 {
    let out = std::process::Command::new("docker")
        .args(["exec", container, "cat", "/sys/fs/cgroup/cpu.stat"])
        .output();
    out.ok()
        .and_then(|o| String::from_utf8(o.stdout).ok())
        .and_then(|t| {
            t.lines().find_map(|l| {
                l.strip_prefix("usage_usec ")
                    .and_then(|v| v.trim().parse().ok())
            })
        })
        .unwrap_or(0)
}

fn commits(sql: &dyn Sql) -> u64 {
    sql.query("SELECT name, sequencerTxn FROM wal_tables() WHERE name IN ('trades','orderbooks','bbo','perps_liquidity')")
        .map(|r| r.iter().filter_map(|row| row[1].as_u64()).sum())
        .unwrap_or(0)
}

fn pct(v: &[u64], p: f64) -> f64 {
    if v.is_empty() {
        return f64::NAN;
    }
    v[((v.len() - 1) as f64 * p).round() as usize] as f64 / 1e6
}

fn main() {
    let addr = arg("addr", "127.0.0.1:39400");
    let container = arg("container", "");
    let policy: FlushPolicy = arg("policy", "10ms").parse().expect("policy");
    let secs: u64 = arg("secs", "60").parse().expect("secs");
    let warm: u64 = arg("warm", "20").parse().expect("warm");
    let base_rate: f64 = arg("rate", "400").parse().expect("rate");
    let sf = arg("sf", "/tmp/ingest-load-spool");
    let _ = std::fs::remove_dir_all(&sf);

    let sql = SqlClient::new(&SqlConfig::new(&addr));
    schema::init(&sql, &Settings::default()).expect("schema");
    let (all, ids) = instruments(12);
    let clock: SharedClock = system();
    let mut cfg = Config::new(&addr, &sf, "load");
    cfg.flush = policy;
    let writer = Writer::start_qwp(cfg, Arc::new(all), &sql, clock.clone()).expect("start");
    let feed = writer.feed();

    // observers
    let latencies = Arc::new(Mutex::new(Vec::<u64>::new()));
    let stop = Arc::new(AtomicBool::new(false));
    let seen = Arc::new(AtomicU64::new(0));
    // `observe=` lists the tables to watch, `poll_ms=` how often; none for a CPU-only run (the observers' own
    // queries cost QuestDB CPU, so CPU and commits are read from runs without them)
    let watched = arg("observe", "trades,bbo");
    let poll_ms: u64 = arg("poll_ms", "5").parse().expect("poll_ms");
    let observers: Vec<_> = watched
        .split(',')
        .filter(|t| !t.is_empty())
        .map(String::from)
        .map(|table| {
            let (latencies, stop, seen, clock) = (latencies.clone(), stop.clone(), seen.clone(), clock.clone());
            let measure_from = clock.now_ns() + warm as i64 * 1_000_000_000;
            let client = SqlClient::new(&SqlConfig::new(&addr));
            std::thread::spawn(move || {
                let mut last = client
                    .query(&format!("SELECT max(cast(timestamp AS LONG)) FROM {table}"))
                    .ok()
                    .and_then(|r| r.scalar().and_then(|v| v.as_i64()))
                    .unwrap_or(0);
                let mut local = Vec::new();
                while !stop.load(Ordering::Relaxed) {
                    let q = format!(
                        "SELECT cast(timestamp AS LONG), cast(receipt_timestamp AS LONG) FROM {table} \
                         WHERE timestamp > cast({last} AS timestamp_ns)"
                    );
                    if let Ok(rows) = client.query(&q) {
                        let now = clock.now_ns();
                        for r in rows.iter() {
                            if let (Some(ts), Some(rx)) = (r[0].as_i64(), r[1].as_i64()) {
                                last = last.max(ts);
                                if rx >= measure_from {
                                    local.push((now - rx).max(0) as u64);
                                }
                            }
                        }
                    }
                    std::thread::sleep(Duration::from_millis(poll_ms));
                }
                seen.fetch_add(local.len() as u64, Ordering::Relaxed);
                latencies.lock().expect("lock").extend(local);
            })
        })
        .collect();

    let t0 = Instant::now();
    let sent = Arc::new(AtomicU64::new(0));
    // trade ids differ from run to run, or the replay guard would drop them
    let run_id = (clock.now_ns() as u64 / 1_000_000_000 % 1_000_000) * 1_000_000_000_000;
    let generators: Vec<_> = (0..4u64)
        .map(|g| {
            let (feed, ids, clock, sent) = (feed.clone(), ids.clone(), clock.clone(), sent.clone());
            std::thread::spawn(move || {
                let mut rng = Rng(0x9E37_79B9_7F4A_7C15 ^ (g + 1));
                let mut next = Instant::now();
                let mut n = 0u64;
                while t0.elapsed() < Duration::from_secs(warm + secs) {
                    let burst = t0.elapsed().as_secs() % 10 == 9;
                    let rate = base_rate / 4.0 * if burst { 10.0 } else { 1.0 };
                    next += Duration::from_secs_f64(-rng.unit().max(1e-9).ln() / rate);
                    if let Some(w) = next.checked_duration_since(Instant::now()) {
                        std::thread::sleep(w);
                    }
                    n += 1;
                    feed.send(row(
                        &mut rng,
                        clock.as_ref(),
                        &ids,
                        run_id + g * 1_000_000_000 + n,
                    ));
                    sent.fetch_add(1, Ordering::Relaxed);
                }
            })
        })
        .collect();
    std::thread::sleep(Duration::from_secs(warm));
    let (ticks0, proc0, qdb0, commits0) = (
        thread_cpu_ticks("writer"),
        process_cpu_ticks(),
        questdb_cpu_us(&container),
        commits(&sql),
    );
    let t1 = Instant::now();
    for g in generators {
        let _ = g.join();
    }
    let elapsed = t1.elapsed().as_secs_f64();
    let (ticks1, proc1, qdb1, commits1) = (
        thread_cpu_ticks("writer"),
        process_cpu_ticks(),
        questdb_cpu_us(&container),
        commits(&sql),
    );
    std::thread::sleep(Duration::from_secs(3));
    stop.store(true, Ordering::Relaxed);
    for o in observers {
        let _ = o.join();
    }
    let snap = writer.stop();
    let mut lat = latencies.lock().expect("lock").clone();
    lat.sort_unstable();
    println!(
        "policy={policy} secs={elapsed:.0} sent={} accepted={} skipped={} unsendable={} discarded={} frames={} observed={} \
         lat_ms p50={:.1} p99={:.1} p99.9={:.1} max={:.1} writer_cpu={:.2}% process_cpu={:.2}% questdb_cpu={:.1}% commits/s={:.1}",
        sent.load(Ordering::Relaxed),
        accepted_total(&snap),
        ingest::writer::Channel::ALL
            .iter()
            .map(|c| snap.channel(*c).skipped)
            .sum::<u64>(),
        ingest::writer::Channel::ALL
            .iter()
            .map(|c| snap.channel(*c).unsendable)
            .sum::<u64>(),
        snap.discarded(),
        snap.frames,
        seen.load(Ordering::Relaxed),
        pct(&lat, 0.5),
        pct(&lat, 0.99),
        pct(&lat, 0.999),
        pct(&lat, 1.0),
        (ticks1 - ticks0) as f64 / elapsed,
        (proc1 - proc0) as f64 / elapsed,
        (qdb1.saturating_sub(qdb0)) as f64 / 1e4 / elapsed,
        (commits1 - commits0) as f64 / elapsed,
    );
}

fn accepted_total(s: &ingest::writer::Snapshot) -> u64 {
    ingest::writer::Channel::ALL
        .iter()
        .map(|c| s.channel(*c).accepted)
        .sum()
}

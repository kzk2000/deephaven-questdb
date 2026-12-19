#![allow(clippy::expect_used, clippy::unwrap_used)]
//! Test helper of `tests/integration.py`: runs the writer against a QuestDB the test controls.
//!
//! `probe init addr=...`      create the schema, print what changed
//! `probe stream addr=... sf=... start=1 count=2000 rate=200 status=/path`
//!                            write trades with ids start..start+count at `rate` per second to one instrument;
//!                            `status` is rewritten every 20 ms with `sent published state`
//! `probe recover addr=... sf=...`  start the writer (replays the spool), wait for the acknowledgements, stop

mod common;

use common::arg;
use ingest::instrument::{ContractType, Instrument, Instruments, SizeUnit};
use ingest::rows::{Row, RowData, Side, Trade};
use ingest::schema::{self, Settings};
use ingest::sql::{SqlClient, SqlConfig};
use ingest::time::{SharedClock, system};
use ingest::writer::{Config, FlushPolicy, Writer};
use std::sync::Arc;
use std::time::{Duration, Instant};

fn main() {
    let mode = std::env::args().nth(1).unwrap_or_default();
    let addr = arg("addr", "");
    let live = ["9000", "9009", "9010", "8812"];
    assert!(
        !addr.is_empty() && !live.iter().any(|p| addr.ends_with(&format!(":{p}"))),
        "refusing {addr:?}"
    );
    let sql = SqlClient::new(&SqlConfig::new(&addr));
    if mode == "init" {
        let report = schema::init(&sql, &Settings::default()).expect("init");
        println!(
            "altered={:?} warnings={:?}",
            report.altered, report.warnings
        );
        return;
    }
    if mode == "stats" {
        let row = ingest::stats::StatsRow {
            worker: "probe-writer".into(),
            channel: "trades".into(),
            venues: "all".into(),
            state: Some("live".into()),
            detail: Some("disabled: SOME-SYMBOL refused by the venue".into()),
            ..Default::default()
        };
        ingest::stats::write(&sql, system().now_ns(), &[row]).expect("stats insert");
        println!("stats row written");
        return;
    }
    let mut all = Instruments::default();
    let id = all.add(Instrument {
        exchange: "PROBEX".into(),
        symbol: "PROBE-USD".into(),
        contract_type: ContractType::Spot,
        size_unit: SizeUnit::Base,
        contract_size: 1.0,
    });
    let mut cfg = Config::new(&addr, arg("sf", "/tmp/probe-spool"), "probe");
    cfg.flush = arg("policy", "10ms")
        .parse::<FlushPolicy>()
        .expect("policy");
    cfg.stall_timeout = Duration::from_secs(arg("stall", "30").parse().expect("stall"));
    let clock: SharedClock = system();
    let writer = Writer::start_qwp(cfg, Arc::new(all), &sql, clock.clone()).expect("start");
    if mode == "recover" {
        let snap = writer.stop();
        println!("recovered: state={:?} unacked={}", snap.state, snap.unacked);
        return;
    }
    if mode == "emptybook" {
        use ingest::rows::{BookTop, SideLevels};
        let book = |bids: &[(f64, f64)], asks: &[(f64, f64)]| Row {
            instrument: id,
            receipt: clock.now_ns(),
            exchange_time: None,
            data: RowData::Book(Box::new(BookTop {
                bids: SideLevels::from_levels(bids.iter().copied()),
                asks: SideLevels::from_levels(asks.iter().copied()),
            })),
        };
        let feed = writer.feed();
        feed.send(book(&[(1.0, 2.0)], &[(1.5, 1.0)]));
        feed.send(book(&[], &[]));
        feed.send(book(&[], &[(1.5, 1.0)]));
        let snap = writer.stop();
        println!(
            "unsendable={} state={:?}",
            snap.channel(ingest::writer::Channel::Orderbooks).unsendable,
            snap.state
        );
        return;
    }
    let (start, count): (u64, u64) = (
        arg("start", "1").parse().expect("start"),
        arg("count", "1000").parse().expect("count"),
    );
    let rate: f64 = arg("rate", "200").parse().expect("rate");
    let status = arg("status", "");
    let (feed, metrics) = (writer.feed(), writer.metrics());
    let t0 = Instant::now();
    let mut last_status = Instant::now();
    for n in 0..count {
        let due = t0 + Duration::from_secs_f64(n as f64 / rate);
        while let Some(w) = due.checked_duration_since(Instant::now()) {
            std::thread::sleep(w.min(Duration::from_millis(5)));
        }
        let ts = clock.now_ns();
        let accepted = feed.send(Row {
            instrument: id,
            receipt: ts,
            exchange_time: None,
            data: RowData::Trade(Trade {
                price: 1.0,
                size: 1.0,
                side: Side::Buy,
                trade_id: (start + n).to_string().into(),
                size_native: 1.0,
                notional_usd: 1.0,
            }),
        });
        assert!(accepted, "queue full");
        if !status.is_empty() && last_status.elapsed() >= Duration::from_millis(20) {
            let s = metrics.snapshot();
            let tmp = format!("{status}.tmp");
            let _ = std::fs::write(
                &tmp,
                format!("{} {} {}\n", n + 1, s.published, s.state.name()),
            );
            let _ = std::fs::rename(&tmp, &status);
            last_status = Instant::now();
        }
    }
    let snap = writer.stop();
    println!(
        "DONE sent={count} discarded={} accepted={} published={} unacked={} state={:?} terminals={} rebuilds={}",
        snap.discarded(),
        snap.channel(ingest::writer::Channel::Trades).accepted,
        snap.published,
        snap.unacked,
        snap.state,
        snap.terminals,
        snap.rebuilds
    );
}

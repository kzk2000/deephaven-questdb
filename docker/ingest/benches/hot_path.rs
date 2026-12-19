//! Cost of one row through the writer's CPU path, without a network: stamp, guard, encode into a QWP frame.
//! `cargo bench --bench hot_path`. Prints nanoseconds per row for each table's row.

#![allow(clippy::expect_used, clippy::unwrap_used)]

#[path = "../examples/common/mod.rs"]
mod common;

use common::{Rng, instruments, row};
use ingest::time::{Clock, SystemClock};
use ingest::writer::{Stamper, TradeGuard, encode_for_bench};
use std::hint::black_box;
use std::sync::Arc;
use std::time::Instant;

fn main() {
    let (all, ids) = instruments(500);
    let clock = SystemClock;
    let mut rng = Rng(42);
    let rows: Vec<_> = (0..20_000u64)
        .map(|n| row(&mut rng, &clock, &ids, n))
        .collect();
    let mut stamper = Stamper::new(Arc::new(SystemClock));
    let mut guard = TradeGuard::new(all.len(), 20_000);
    let mut buf = questdb::ingress::Buffer::new_qwp_ws();

    let t = Instant::now();
    let mut n = 0u64;
    for _ in 0..20 {
        for r in &rows {
            let stamp = stamper.stamp();
            let stamped = ingest::writer::Stamped {
                stamp,
                row: r.clone(),
            };
            if let ingest::rows::RowData::Trade(tr) = &stamped.row.data {
                if guard.seen(stamped.row.instrument, &tr.trade_id) {
                    continue;
                }
                guard.remember(stamped.row.instrument, &tr.trade_id);
            }
            let instrument = all.get(stamped.row.instrument).unwrap();
            encode_for_bench(&mut buf, instrument, &stamped).unwrap();
            n += 1;
            if buf.row_count() >= 2_000 {
                black_box(buf.len());
                buf.clear();
            }
        }
    }
    let ns = t.elapsed().as_nanos() as f64 / n as f64;
    println!(
        "stamp + guard + encode (500 instruments, live mix): {ns:.0} ns/row, {:.2} M rows/s",
        1e3 / ns
    );
    println!(
        "(for scale: the live load is a few hundred rows/s, {:.4} % of one core)",
        ns * 400.0 / 1e7
    );
    let _ = clock.now_ns();
}

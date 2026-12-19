//! The start sequence's steps that read QuestDB: WAL applied, the stamp seed, the replay guard seed.
//!
//! Order matters (`Writer::start` runs them): the spool is confirmed first, so a killed predecessor's last frames are
//! in the tables; then the WAL is applied, so `max(timestamp)` and the trade ids include them; only then rows are
//! accepted. A step that cannot finish within its bound logs a warning and the start goes on: a resent trade may
//! then be stored twice, which is better than not starting.

use super::guard::TradeGuard;
use crate::instrument::Instruments;
use crate::rows::Nanos;
use crate::sql::{Sql, SqlError};
use serde_json::Value;
use std::time::{Duration, Instant};

/// The tables whose newest stamp the clock must start above.
pub const STAMPED_TABLES: [&str; 4] = ["trades", "orderbooks", "bbo", "perps_liquidity"];

/// Until every table's WAL is applied up to a sequencer txn that held still for `stable_polls` polls (a killed
/// predecessor's last frame may still be committing). True when settled, false after `timeout`.
pub fn wait_wal_applied(
    sql: &dyn Sql,
    tables: &[&str],
    timeout: Duration,
    poll: Duration,
    stable_polls: u32,
) -> bool {
    let names = tables
        .iter()
        .map(|t| format!("'{t}'"))
        .collect::<Vec<_>>()
        .join(",");
    let query =
        format!("SELECT name, writerTxn, sequencerTxn FROM wal_tables() WHERE name IN ({names})");
    let end = Instant::now() + timeout;
    let mut last: Option<Vec<Value>> = None;
    let mut same = 0;
    loop {
        if let Ok(rows) = sql.query(&query) {
            let seq: Vec<Value> = rows.iter().map(|r| r[2].clone()).collect();
            let applied = rows.iter().all(|r| r[1].as_i64() >= r[2].as_i64());
            same = if last.as_ref() == Some(&seq) {
                same + 1
            } else {
                0
            };
            last = Some(seq);
            if applied && same >= stable_polls {
                return true;
            }
        }
        if Instant::now() >= end {
            return false;
        }
        std::thread::sleep(poll);
    }
}

/// The newest designated timestamp stored in any of `tables`, in nanoseconds; `None` when they are empty.
pub fn newest_stamp(sql: &dyn Sql, tables: &[&str]) -> Result<Option<Nanos>, SqlError> {
    let mut newest = None;
    for table in tables {
        let rows = sql.query(&format!("SELECT max(cast(timestamp AS LONG)) FROM {table}"))?;
        if let Some(ns) = rows.scalar().and_then(Value::as_i64) {
            newest = newest.max(Some(ns));
        }
    }
    Ok(newest)
}

/// The newest trade ids (replays are of recent trades): at most `per_key` per (exchange, symbol) within `hours`,
/// newest first.
pub fn seed_query(hours: u32, per_key: u32) -> String {
    format!(
        "SELECT exchange, symbol, trade_id FROM (SELECT exchange, symbol, trade_id, timestamp, row_number() OVER \
         (PARTITION BY exchange, symbol ORDER BY timestamp DESC) AS rn FROM trades \
         WHERE timestamp > dateadd('h', -{hours}, now())) WHERE rn <= {per_key} ORDER BY timestamp DESC"
    )
}

/// Load recent trade ids into the guard; returns how many. Oldest first, so the newest are the last to leave.
pub fn seed_guard(
    sql: &dyn Sql,
    instruments: &Instruments,
    guard: &mut TradeGuard,
    hours: u32,
    per_key: u32,
) -> Result<usize, SqlError> {
    let rows = sql.query(&seed_query(hours, per_key))?;
    let index: std::collections::HashMap<(&str, &str), _> = instruments
        .iter()
        .map(|(id, i)| ((i.exchange.as_str(), i.symbol.as_str()), id))
        .collect();
    let mut loaded = 0;
    let all: Vec<_> = rows.iter().collect();
    for r in all.into_iter().rev() {
        let (Some(ex), Some(sym), Some(id)) = (r[0].as_str(), r[1].as_str(), r[2].as_str()) else {
            continue;
        };
        if let Some(instrument) = index.get(&(ex, sym)) {
            guard.remember(*instrument, id);
            loaded += 1;
        }
    }
    Ok(loaded)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::instrument::{ContractType, Instrument, SizeUnit};
    use crate::sql::{Answer, Rows};

    struct Canned(Answer);

    impl Sql for Canned {
        fn exec(&self, _: &str) -> Result<Answer, SqlError> {
            Ok(match &self.0 {
                Answer::Ok => Answer::Ok,
                Answer::Rows(r) => Answer::Rows(r.clone()),
            })
        }
    }

    fn rows(v: serde_json::Value) -> Answer {
        Answer::Rows(Rows(
            v.as_array()
                .unwrap()
                .iter()
                .map(|r| r.as_array().unwrap().clone())
                .collect(),
        ))
    }

    fn one() -> (Instruments, crate::instrument::InstrumentId) {
        let mut all = Instruments::default();
        let id = all.add(Instrument {
            exchange: "KRAKEN".into(),
            symbol: "BTC-USD".into(),
            contract_type: ContractType::Spot,
            size_unit: SizeUnit::Base,
            contract_size: 1.0,
        });
        (all, id)
    }

    #[test]
    fn seeding_loads_known_instruments_and_ignores_the_rest() {
        let (all, id) = one();
        let mut guard = TradeGuard::new(all.len(), 10);
        let db = Canned(rows(serde_json::json!([
            ["KRAKEN", "BTC-USD", "7"],
            ["KRAKEN", "ETH-USD", "9"],
            ["KRAKEN", "BTC-USD", "6"]
        ])));
        assert_eq!(seed_guard(&db, &all, &mut guard, 6, 100).unwrap(), 2);
        assert!(guard.seen(id, "7") && guard.seen(id, "6"));
    }

    #[test]
    fn seeding_keeps_the_newest_when_the_guard_is_small() {
        let (all, id) = one();
        let mut guard = TradeGuard::new(all.len(), 2);
        // newest first, as the query returns them
        let db = Canned(rows(serde_json::json!([
            ["KRAKEN", "BTC-USD", "3"],
            ["KRAKEN", "BTC-USD", "2"],
            ["KRAKEN", "BTC-USD", "1"]
        ])));
        seed_guard(&db, &all, &mut guard, 6, 100).unwrap();
        assert!(guard.seen(id, "3") && guard.seen(id, "2") && !guard.seen(id, "1"));
    }

    #[test]
    fn newest_stamp_is_the_maximum_over_tables() {
        let db = Canned(rows(serde_json::json!([[1_700_000_000_000_000_123_i64]])));
        assert_eq!(
            newest_stamp(&db, &STAMPED_TABLES).unwrap(),
            Some(1_700_000_000_000_000_123)
        );
        let empty = Canned(rows(serde_json::json!([[null]])));
        assert_eq!(newest_stamp(&empty, &STAMPED_TABLES).unwrap(), None);
    }

    #[test]
    fn wal_wait_returns_when_applied_and_stable() {
        let db = Canned(rows(serde_json::json!([["trades", 5, 5], ["bbo", 3, 3]])));
        assert!(wait_wal_applied(
            &db,
            &["trades", "bbo"],
            Duration::from_secs(2),
            Duration::from_millis(1),
            2
        ));
        let lagging = Canned(rows(serde_json::json!([["trades", 4, 5]])));
        assert!(!wait_wal_applied(
            &lagging,
            &["trades"],
            Duration::from_millis(20),
            Duration::from_millis(1),
            2
        ));
    }
}

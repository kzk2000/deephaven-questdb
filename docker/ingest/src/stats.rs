//! Health rows for `ingest_stats`, written over plain HTTP so they stay visible when the QWP writer is stuck.
//!
//! One row per worker and channel every `stats_seconds`. The columns and their meaning are the Python service's
//! (`msgs`, `rows`, `skipped`, `rejections`, `discarded`, `resent` are cumulative, the rates are per interval);
//! `state`, `last_live_age_s`, `reconnects` and `book_errors` are new and come last, so every reader that names its
//! columns (the `ingest_health` view, `scripts/health_check.py`, `ingest_dashboard.py`) is unaffected.
//! Stats rows are lost while QuestDB is down: a short outage is exactly when nobody could read them anyway.

use crate::rows::Nanos;
use crate::sql::{Sql, SqlError, quote};

/// One `ingest_stats` row. `None` is stored as NULL.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct StatsRow {
    pub worker: String,
    pub channel: String,
    pub venues: String,
    pub symbols: i32,
    pub msgs: i64,
    pub rows: i64,
    pub skipped: i64,
    pub msgs_per_s: f64,
    pub rows_per_s: f64,
    pub delay_p50_ms: Option<f64>,
    pub delay_p99_ms: Option<f64>,
    pub loop_lag_p99_ms: Option<f64>,
    pub loop_lag_max_ms: Option<f64>,
    pub rejections: i64,
    pub rss_mb: Option<f64>,
    pub discarded: i64,
    /// Frames sent again after a reconnect (the writer), or 0.
    pub resent: i64,
    /// `live`, `reconnecting`, `rejected`, ...: the feed's or the writer's own word for it.
    pub state: Option<String>,
    /// Seconds since the last live update (not a snapshot) on this channel.
    pub last_live_age_s: Option<f64>,
    pub reconnects: i64,
    pub book_errors: i64,
    /// Free text for what `state` cannot say, e.g. `disabled: BTC-USD refused by the venue`. Any venue, any
    /// symbol: no schema change when one is added.
    pub detail: Option<String>,
}

const COLUMNS: &str = "timestamp, worker, channel, venues, symbols, msgs, rows, skipped, msgs_per_s, rows_per_s, \
    delay_p50_ms, delay_p99_ms, loop_lag_p99_ms, loop_lag_max_ms, rejections, rss_mb, discarded, resent, state, \
    last_live_age_s, reconnects, book_errors, detail";

fn num(v: Option<f64>) -> String {
    match v {
        Some(x) if x.is_finite() => x.to_string(),
        _ => "null".into(),
    }
}

fn row_values(micros: i64, r: &StatsRow) -> String {
    let cells = [
        format!("cast({micros} as timestamp)"),
        quote(&r.worker),
        quote(&r.channel),
        quote(&r.venues),
        r.symbols.to_string(),
        r.msgs.to_string(),
        r.rows.to_string(),
        r.skipped.to_string(),
        num(Some(r.msgs_per_s)),
        num(Some(r.rows_per_s)),
        num(r.delay_p50_ms),
        num(r.delay_p99_ms),
        num(r.loop_lag_p99_ms),
        num(r.loop_lag_max_ms),
        r.rejections.to_string(),
        num(r.rss_mb),
        r.discarded.to_string(),
        r.resent.to_string(),
        r.state.as_deref().map_or_else(|| "null".into(), quote),
        num(r.last_live_age_s),
        r.reconnects.to_string(),
        r.book_errors.to_string(),
        r.detail.as_deref().map_or_else(|| "null".into(), quote),
    ];
    format!("({})", cells.join(", "))
}

/// `INSERT INTO ingest_stats ... VALUES (...), (...)` for `rows`, all stamped `now_ns` (stored as microseconds).
pub fn insert_sql(now_ns: Nanos, rows: &[StatsRow]) -> String {
    let micros = now_ns / 1000;
    let values: Vec<String> = rows.iter().map(|r| row_values(micros, r)).collect();
    format!(
        "INSERT INTO ingest_stats ({COLUMNS}) VALUES {}",
        values.join(", ")
    )
}

/// Write `rows` to `ingest_stats`. An empty slice writes nothing.
pub fn write(sql: &dyn Sql, now_ns: Nanos, rows: &[StatsRow]) -> Result<(), SqlError> {
    if rows.is_empty() {
        return Ok(());
    }
    sql.run(&insert_sql(now_ns, rows))
}

/// Rates over an interval, from cumulative counters: `(msgs_per_s, rows_per_s)`.
pub fn rates(prev: (i64, i64), now: (i64, i64), seconds: f64) -> (f64, f64) {
    if seconds <= 0.0 {
        return (0.0, 0.0);
    }
    (
        (now.0 - prev.0) as f64 / seconds,
        (now.1 - prev.1) as f64 / seconds,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row() -> StatsRow {
        StatsRow {
            worker: "host-writer".into(),
            channel: "trades".into(),
            venues: "all".into(),
            symbols: 3,
            msgs: 10,
            rows: 9,
            skipped: 1,
            msgs_per_s: 1.5,
            rows_per_s: 2.0,
            delay_p50_ms: Some(12.5),
            rejections: 2,
            state: Some("live".into()),
            ..StatsRow::default()
        }
    }

    #[test]
    fn insert_has_one_value_per_column() {
        let sql = insert_sql(1_700_000_000_123_456_789, &[row()]);
        assert!(sql.starts_with("INSERT INTO ingest_stats (timestamp, worker,"));
        assert!(sql.contains("cast(1700000000123456 as timestamp)"), "{sql}");
        let values = sql.split(" VALUES ").nth(1).unwrap_or_default();
        let cells = values
            .trim_matches(|c| c == '(' || c == ')')
            .split(", ")
            .count();
        assert_eq!(cells, COLUMNS.split(',').count(), "{sql}");
    }

    #[test]
    fn missing_values_are_null_and_text_is_quoted() {
        let mut r = row();
        r.worker = "it's".into();
        r.delay_p99_ms = Some(f64::NAN);
        let sql = insert_sql(0, &[r]);
        assert!(sql.contains("'it''s'"));
        assert!(sql.contains("12.5, null, null, null"), "{sql}");
    }

    #[test]
    fn several_rows_share_one_statement() {
        let sql = insert_sql(0, &[row(), row()]);
        assert_eq!(sql.matches("cast(0 as timestamp)").count(), 2);
    }

    #[test]
    fn rates_are_per_second() {
        assert_eq!(rates((10, 5), (30, 15), 10.0), (2.0, 1.0));
        assert_eq!(rates((0, 0), (5, 5), 0.0), (0.0, 0.0));
    }
}

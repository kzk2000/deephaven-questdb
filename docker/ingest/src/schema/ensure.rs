//! Bring QuestDB to the schema: create what is missing, alter only what differs.

use super::ddl::{self, BOOKS_DEDUP_KEYS, TIMES_COLUMNS, TRADES_DEDUP_KEYS};
use super::refresh::{VIEW_REFRESHES, ViewRefresh};
use super::settings::{Settings, Table, parse_ttl};
use crate::sql::{Sql, SqlError};
use serde_json::Value;
use std::fmt;
use std::time::{Duration, Instant};

#[derive(Debug)]
pub enum SchemaError {
    /// A setting is wrong; retrying does not help.
    Config(String),
    /// QuestDB did not answer or refused a statement.
    Sql { statement: String, source: SqlError },
    /// The database holds something the writer cannot work with: a `timestamp` that is not TIMESTAMP_NS. No retry
    /// repairs it; drop the table. The process ends with `EXIT_SCHEMA`.
    Wrong(String),
    /// A table that init has just created is not (yet) visible. Treated like a transient error: retried.
    Missing(String),
}

impl SchemaError {
    /// True when a retry cannot help: the caller must stop.
    pub fn is_fatal(&self) -> bool {
        matches!(self, Self::Config(_) | Self::Wrong(_))
    }
}

impl fmt::Display for SchemaError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Config(m) => write!(f, "bad schema setting: {m}"),
            Self::Sql { statement, source } => {
                let head: String = statement.split_whitespace().collect::<Vec<_>>().join(" ");
                write!(
                    f,
                    "{source} (statement: {})",
                    head.chars().take(120).collect::<String>()
                )
            }
            Self::Wrong(m) | Self::Missing(m) => write!(f, "{m}"),
        }
    }
}

impl std::error::Error for SchemaError {}

/// What an init run did.
#[derive(Debug, Default)]
pub struct InitReport {
    /// ALTER statements that ran. A second run on an unchanged database must leave this empty.
    pub altered: Vec<String>,
    /// Things that need attention but do not stop the start (e.g. a table partitioned differently than configured).
    pub warnings: Vec<String>,
}

struct Ctx<'a> {
    sql: &'a dyn Sql,
    settings: &'a Settings,
    report: InitReport,
}

fn text(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}

impl Ctx<'_> {
    fn run(&self, statement: &str) -> Result<(), SchemaError> {
        self.sql.run(statement).map_err(|source| SchemaError::Sql {
            statement: statement.to_string(),
            source,
        })
    }

    fn query(&self, statement: &str) -> Result<crate::sql::Rows, SchemaError> {
        self.sql
            .query(statement)
            .map_err(|source| SchemaError::Sql {
                statement: statement.to_string(),
                source,
            })
    }

    fn alter(&mut self, statement: String) -> Result<(), SchemaError> {
        self.run(&statement)?;
        self.report.altered.push(statement);
        Ok(())
    }

    /// Block until the WAL has applied every transaction of `table`: `table_columns()` and `tables()` show the
    /// applied state, so reading them right after an ALTER would make us ALTER again for nothing.
    fn wait_applied(&mut self, table: &str) {
        let deadline = Instant::now() + Duration::from_secs(10);
        let q = format!("SELECT writerTxn, sequencerTxn FROM wal_tables() WHERE name = '{table}'");
        loop {
            match self.sql.query(&q) {
                Ok(rows) => match rows.iter().next() {
                    Some(r) if r.first() != r.get(1) => {}
                    _ => return,
                },
                Err(_) => return,
            }
            if Instant::now() >= deadline {
                self.report
                    .warnings
                    .push(format!("{table}: WAL not applied after 10 s"));
                return;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    /// `(column, type, upsertKey)` of a table; empty when it does not exist.
    fn columns(&self, table: &str) -> Result<Vec<(String, String, bool)>, SchemaError> {
        let rows = self.query(&format!(
            "SELECT \"column\", type, upsertKey FROM table_columns('{table}')"
        ))?;
        Ok(rows
            .iter()
            .map(|r| {
                (
                    text(&r[0]).to_string(),
                    text(&r[1]).to_string(),
                    r.get(2).and_then(Value::as_bool).unwrap_or(false),
                )
            })
            .collect())
    }

    fn ensure_ttl(&mut self, name: &str, is_view: bool, ttl: &str) -> Result<(), SchemaError> {
        let (value, unit) = parse_ttl(ttl)?;
        self.wait_applied(name);
        let rows = self.query(&format!(
            "SELECT ttlValue, ttlUnit FROM tables() WHERE table_name = '{name}'"
        ))?;
        let current = rows
            .iter()
            .next()
            .map(|r| (r[0].as_u64(), text(&r[1]).to_uppercase()));
        let same = current
            .as_ref()
            .is_some_and(|(v, u)| *v == Some(value) && u.strip_suffix('S').unwrap_or(u) == unit);
        if same {
            return Ok(());
        }
        let kind = if is_view {
            "MATERIALIZED VIEW"
        } else {
            "TABLE"
        };
        self.alter(format!("ALTER {kind} {name} SET TTL {ttl}"))
    }

    fn ensure_columns(&mut self, table: &str, wanted: &[(&str, &str)]) -> Result<(), SchemaError> {
        self.wait_applied(table);
        let have = self.columns(table)?;
        if have.is_empty() {
            return Ok(());
        }
        for (name, typ) in wanted {
            if !have.iter().any(|(c, _, _)| c == name) {
                self.alter(format!(
                    "ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {typ}"
                ))?;
            }
        }
        Ok(())
    }

    fn ensure_dedup(&mut self, table: &str, keys: &[&str]) -> Result<(), SchemaError> {
        self.wait_applied(table);
        let have = self.columns(table)?;
        if have.is_empty() {
            return Ok(());
        }
        let current: Vec<&str> = have
            .iter()
            .filter(|(_, _, k)| *k)
            .map(|(c, _, _)| c.as_str())
            .collect();
        let same = current.len() == keys.len() && keys.iter().all(|k| current.contains(k));
        if same {
            return Ok(());
        }
        self.alter(format!(
            "ALTER TABLE {table} DEDUP ENABLE UPSERT KEYS({})",
            keys.join(", ")
        ))
    }

    /// The views are refreshed by the ingest ([`super::refresh`]), not by QuestDB on every base commit.
    fn ensure_refresh(&mut self, refresh: &ViewRefresh) -> Result<(), SchemaError> {
        let rows = self.query(&format!(
            "SELECT refresh_type, period_length, period_delay FROM materialized_views() WHERE view_name = '{}'",
            refresh.view.name()
        ))?;
        let Some(r) = rows.iter().next() else {
            return Ok(());
        };
        let (length, delay) = refresh.period();
        let same = text(&r[0]).eq_ignore_ascii_case("manual")
            && r[1].as_u64().unwrap_or(0) == u64::from(length)
            && r[2].as_u64().unwrap_or(0) == u64::from(delay);
        if same {
            return Ok(());
        }
        self.alter(refresh.alter_sql())
    }

    /// The table exists and its designated `timestamp` has the type the writer sends.
    fn check_timestamp(&self, table: &str, expected: &str) -> Result<(), SchemaError> {
        let cols = self.columns(table)?;
        let Some((_, typ, _)) = cols.iter().find(|(c, _, _)| c == "timestamp") else {
            return Err(SchemaError::Missing(format!(
                "table {table} is missing or has no timestamp column"
            )));
        };
        if typ != expected {
            return Err(SchemaError::Wrong(format!(
                "{table}.timestamp has type {typ}, expected {expected}: nanosecond stamps would lose precision. \
                 Drop the table (and its views) and let init recreate it, or run `make build_with_drop`"
            )));
        }
        Ok(())
    }

    /// ALTER ... SYMBOL CAPACITY on a column created with a smaller one.
    fn raise_symbol_capacity(&mut self, table: &str) -> Result<(), SchemaError> {
        let rows = self.query(&format!(
            "SELECT symbolCapacity FROM table_columns('{table}') WHERE \"column\" = 'symbol'"
        ))?;
        let cap = u64::from(self.settings.symbol_capacity);
        if let Some(have) = rows.scalar().and_then(Value::as_u64)
            && have < cap
        {
            self.alter(format!(
                "ALTER TABLE {table} ALTER COLUMN symbol SYMBOL CAPACITY {cap}"
            ))?;
        }
        Ok(())
    }

    /// A materialized view goes `invalid` after e.g. TRUNCATE of its base table and then stops refreshing.
    fn refresh_invalid_views(&mut self) -> Result<(), SchemaError> {
        let rows =
            self.query("SELECT view_name FROM materialized_views() WHERE view_status = 'invalid'")?;
        for r in rows.iter() {
            self.run(&format!("REFRESH MATERIALIZED VIEW {} FULL", text(&r[0])))?;
        }
        Ok(())
    }

    fn warn_partitions(&mut self) -> Result<(), SchemaError> {
        let rows = self.query("SELECT table_name, partitionBy FROM tables()")?;
        for r in rows.iter() {
            let name = text(&r[0]);
            let Some(table) = Table::ALL.into_iter().find(|t| t.name() == name) else {
                continue;
            };
            let actual = text(&r[1]);
            let norm =
                super::settings::normalize_partition(actual).unwrap_or_else(|_| actual.to_string());
            if !actual.is_empty() && norm != self.settings.partition(table) {
                self.report.warnings.push(format!(
                    "{name} is partitioned by {actual}, configured {}: partitioning cannot be changed, drop and \
                     recreate the table (and its views) to apply it",
                    self.settings.partition(table)
                ));
            }
        }
        Ok(())
    }

    fn steps(&mut self) -> Result<(), SchemaError> {
        let s = self.settings;
        // trades
        self.run(&ddl::trades(s))?;
        self.wait_applied("trades");
        self.check_timestamp("trades", "TIMESTAMP_NS")?;
        self.ensure_ttl("trades", false, &s.retention)?;
        self.ensure_dedup("trades", &TRADES_DEDUP_KEYS)?;
        // orderbooks
        self.run(&ddl::orderbooks(s))?;
        self.check_timestamp("orderbooks", "TIMESTAMP_NS")?;
        self.ensure_ttl("orderbooks", false, s.ttl(Table::Orderbooks))?;
        self.ensure_columns("orderbooks", &TIMES_COLUMNS[1..])?;
        self.ensure_dedup("orderbooks", &BOOKS_DEDUP_KEYS)?;
        // bbo
        self.run(&ddl::bbo(s))?;
        self.check_timestamp("bbo", "TIMESTAMP_NS")?;
        self.ensure_ttl("bbo", false, &s.bbo_ttl)?;
        self.ensure_dedup("bbo", &BOOKS_DEDUP_KEYS)?;
        // orderbooks_1s
        self.run(&ddl::orderbooks_1s(s))?;
        self.ensure_ttl("orderbooks_1s", true, &s.retention)?;
        // perps liquidity and its views
        self.run(&ddl::perps_liquidity(s))?;
        self.ensure_ttl("perps_liquidity", false, &s.retention)?;
        self.run(&ddl::perps_liquidity_1m(s))?;
        self.ensure_ttl("perps_liquidity_1m", true, &s.retention)?;
        self.run(&ddl::perps_trades_10s(s))?;
        self.ensure_ttl("perps_trades_10s", true, s.ttl(Table::PerpsTrades10s))?;
        self.ensure_columns("perps_liquidity", &TIMES_COLUMNS)?;
        self.ensure_dedup("perps_liquidity", &BOOKS_DEDUP_KEYS)?;
        self.check_timestamp("perps_liquidity", "TIMESTAMP_NS")?;
        for refresh in &VIEW_REFRESHES {
            self.ensure_refresh(refresh)?;
        }
        // ingest health
        self.run(&ddl::ingest_stats(s))?;
        self.run(ddl::INGEST_HEALTH_VIEW)?;
        self.ensure_columns("ingest_stats", &ddl::STATS_EXTRA_COLUMNS)?;
        for table in ["trades", "orderbooks", "bbo"] {
            self.raise_symbol_capacity(table)?;
        }
        self.refresh_invalid_views()?;
        self.warn_partitions()
    }
}

/// Create or bring up to date every table and view. Safe to run at every start.
pub fn init(sql: &dyn Sql, settings: &Settings) -> Result<InitReport, SchemaError> {
    let mut ctx = Ctx {
        sql,
        settings,
        report: InitReport::default(),
    };
    ctx.steps()?;
    Ok(ctx.report)
}

/// [`init`] until it succeeds; `on_error(error, next_try_in)` reports each failure that is retried. A start waits
/// for QuestDB; a setting or a timestamp type that is wrong ([`SchemaError::is_fatal`]) is returned at once, since no
/// retry repairs it. It never goes on with a bad schema.
pub fn init_retrying(
    sql: &dyn Sql,
    settings: &Settings,
    mut on_error: impl FnMut(&SchemaError, Duration),
) -> Result<InitReport, SchemaError> {
    let mut delay = Duration::from_secs(1);
    loop {
        match init(sql, settings) {
            Ok(report) => return Ok(report),
            Err(e) if e.is_fatal() => return Err(e),
            Err(e) => {
                on_error(&e, delay);
                std::thread::sleep(delay);
                delay = (delay * 2).min(Duration::from_secs(15));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sql::{Answer, Rows};
    use std::cell::RefCell;

    /// A scripted database: answers by the first matching fragment, records every statement.
    struct Fake {
        script: Vec<(&'static str, Answer)>,
        seen: RefCell<Vec<String>>,
    }

    impl Fake {
        fn new(script: Vec<(&'static str, Answer)>) -> Self {
            Self {
                script,
                seen: RefCell::new(Vec::new()),
            }
        }
    }

    impl Sql for Fake {
        fn exec(&self, sql: &str) -> Result<Answer, SqlError> {
            self.seen.borrow_mut().push(sql.to_string());
            for (needle, answer) in &self.script {
                if sql.contains(needle) {
                    return Ok(match answer {
                        Answer::Ok => Answer::Ok,
                        Answer::Rows(r) => Answer::Rows(r.clone()),
                    });
                }
            }
            Ok(Answer::Ok)
        }
    }

    fn rows(v: Value) -> Answer {
        Answer::Rows(Rows(
            v.as_array()
                .unwrap()
                .iter()
                .map(|r| r.as_array().unwrap().clone())
                .collect(),
        ))
    }

    fn ctx<'a>(sql: &'a Fake, settings: &'a Settings) -> Ctx<'a> {
        Ctx {
            sql,
            settings,
            report: InitReport::default(),
        }
    }

    #[test]
    fn ttl_is_altered_only_when_it_differs() {
        let settings = Settings::default();
        let same = Fake::new(vec![("ttlValue", rows(serde_json::json!([[3, "DAYS"]])))]);
        let mut c = ctx(&same, &settings);
        c.ensure_ttl("trades", false, "3 DAYS").unwrap();
        assert!(c.report.altered.is_empty());

        let other = Fake::new(vec![("ttlValue", rows(serde_json::json!([[1, "DAY"]])))]);
        let mut c = ctx(&other, &settings);
        c.ensure_ttl("trades", false, "3 DAYS").unwrap();
        assert_eq!(c.report.altered, ["ALTER TABLE trades SET TTL 3 DAYS"]);

        let none = Fake::new(vec![]);
        let mut c = ctx(&none, &settings);
        c.ensure_ttl("orderbooks_1s", true, "3 DAYS").unwrap();
        assert_eq!(
            c.report.altered,
            ["ALTER MATERIALIZED VIEW orderbooks_1s SET TTL 3 DAYS"]
        );
    }

    #[test]
    fn dedup_is_compared_as_a_set() {
        let settings = Settings::default();
        let cols = serde_json::json!([
            ["timestamp", "TIMESTAMP_NS", true],
            ["trade_id", "VARCHAR", true],
            ["symbol", "SYMBOL", true],
            ["exchange", "SYMBOL", true],
            ["price", "DOUBLE", false]
        ]);
        let db = Fake::new(vec![("table_columns", rows(cols))]);
        let mut c = ctx(&db, &settings);
        c.ensure_dedup("trades", &TRADES_DEDUP_KEYS).unwrap();
        assert!(c.report.altered.is_empty());
        c.ensure_dedup("trades", &BOOKS_DEDUP_KEYS).unwrap();
        assert_eq!(c.report.altered.len(), 1);
    }

    #[test]
    fn only_missing_columns_are_added() {
        let settings = Settings::default();
        let cols = serde_json::json!([
            ["timestamp", "TIMESTAMP_NS", false],
            ["discarded", "LONG", false]
        ]);
        let db = Fake::new(vec![("table_columns", rows(cols))]);
        let mut c = ctx(&db, &settings);
        c.ensure_columns("ingest_stats", &[("discarded", "LONG"), ("resent", "LONG")])
            .unwrap();
        assert_eq!(
            c.report.altered,
            ["ALTER TABLE ingest_stats ADD COLUMN IF NOT EXISTS resent LONG"]
        );
    }

    #[test]
    fn a_microsecond_or_missing_timestamp_stops_the_start() {
        let settings = Settings::default();
        let micro = Fake::new(vec![(
            "table_columns",
            rows(serde_json::json!([["timestamp", "TIMESTAMP", false]])),
        )]);
        let err = ctx(&micro, &settings)
            .check_timestamp("trades", "TIMESTAMP_NS")
            .unwrap_err();
        assert!(
            matches!(err, SchemaError::Wrong(ref m) if m.contains("trades.timestamp has type TIMESTAMP")),
            "{err}"
        );
        let missing = Fake::new(vec![]);
        assert!(matches!(
            ctx(&missing, &settings).check_timestamp("bbo", "TIMESTAMP_NS"),
            Err(SchemaError::Missing(_))
        ));
    }

    #[test]
    fn only_a_wrong_setting_or_timestamp_type_is_fatal() {
        assert!(SchemaError::Config("x".into()).is_fatal());
        assert!(SchemaError::Wrong("x".into()).is_fatal());
        assert!(!SchemaError::Missing("x".into()).is_fatal());
        let sql = SchemaError::Sql {
            statement: "SELECT 1".into(),
            source: SqlError::Transport("down".into()),
        };
        assert!(!sql.is_fatal());
    }

    #[test]
    fn a_wrong_timestamp_type_ends_init_retrying_at_once() {
        let settings = Settings::default();
        let micro = Fake::new(vec![(
            "table_columns",
            rows(serde_json::json!([["timestamp", "TIMESTAMP", false]])),
        )]);
        let mut reported = 0;
        let began = Instant::now();
        let err = init_retrying(&micro, &settings, |_, _| reported += 1).unwrap_err();
        assert!(matches!(err, SchemaError::Wrong(_)), "{err}");
        assert_eq!(reported, 0, "a fatal error is not retried");
        assert!(began.elapsed() < Duration::from_millis(900));
    }

    #[test]
    fn the_refresh_mode_is_altered_only_when_it_differs() {
        let settings = Settings::default();
        let view = |state: Value| Fake::new(vec![("materialized_views", rows(state))]);
        let [books, _, liquidity] = &VIEW_REFRESHES;
        let right = view(serde_json::json!([["manual", 5, 1]]));
        let mut c = ctx(&right, &settings);
        c.ensure_refresh(books).unwrap();
        assert!(c.report.altered.is_empty());
        let old = view(serde_json::json!([["immediate", 5, 1]]));
        let mut c = ctx(&old, &settings);
        c.ensure_refresh(books).unwrap();
        assert_eq!(
            c.report.altered,
            [
                "ALTER MATERIALIZED VIEW orderbooks_1s SET REFRESH MANUAL PERIOD (LENGTH 5s DELAY 1s)"
            ]
        );
        let plain = view(serde_json::json!([["immediate", 0, 0]]));
        let mut c = ctx(&plain, &settings);
        c.ensure_refresh(liquidity).unwrap();
        assert_eq!(
            c.report.altered,
            ["ALTER MATERIALIZED VIEW perps_liquidity_1m SET REFRESH MANUAL"]
        );
    }

    #[test]
    fn symbol_capacity_is_only_raised() {
        let settings = Settings::default();
        let low = Fake::new(vec![("symbolCapacity", rows(serde_json::json!([[256]])))]);
        let mut c = ctx(&low, &settings);
        c.raise_symbol_capacity("trades").unwrap();
        assert_eq!(
            c.report.altered,
            ["ALTER TABLE trades ALTER COLUMN symbol SYMBOL CAPACITY 16384"]
        );
        let high = Fake::new(vec![("symbolCapacity", rows(serde_json::json!([[16384]])))]);
        let mut c = ctx(&high, &settings);
        c.raise_symbol_capacity("trades").unwrap();
        assert!(c.report.altered.is_empty());
    }

    #[test]
    fn partition_mismatch_warns_without_altering() {
        let settings = Settings::default();
        let db = Fake::new(vec![(
            "partitionBy",
            rows(serde_json::json!([
                ["orderbooks", "HOUR"],
                ["trades", "HOUR"],
                ["other", "DAY"]
            ])),
        )]);
        let mut c = ctx(&db, &settings);
        c.warn_partitions().unwrap();
        assert_eq!(c.report.warnings.len(), 1);
        assert!(c.report.warnings[0].contains("orderbooks is partitioned by HOUR"));
        assert!(c.report.altered.is_empty());
    }
}

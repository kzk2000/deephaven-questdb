//! The DDL text, as `init_questdb_tables.py` has it (symbol capacities included).

use super::settings::{Settings, Table};

/// Dedup key of `trades`: the id is part of the key because thousands of timestamps hold several trades.
pub const TRADES_DEDUP_KEYS: [&str; 4] = ["timestamp", "exchange", "symbol", "trade_id"];
/// `orderbooks`, `bbo`, `perps_liquidity`: a replayed frame repeats its stamp and collapses.
pub const BOOKS_DEDUP_KEYS: [&str; 4] = ["timestamp", "exchange", "symbol", "receipt_timestamp"];

pub const TRADES_EXTRA_COLUMNS: [(&str, &str); 7] = [
    ("size_native", "DOUBLE"),
    ("size_unit", "SYMBOL CAPACITY 16 CACHE"),
    ("contract_size", "DOUBLE"),
    ("contract_type", "SYMBOL CAPACITY 16 CACHE"),
    ("notional_usd", "DOUBLE"),
    ("exchange_timestamp", "TIMESTAMP_NS"),
    ("receipt_timestamp", "TIMESTAMP_NS"),
];
pub const TIMES_COLUMNS: [(&str, &str); 2] = [
    ("exchange_timestamp", "TIMESTAMP_NS"),
    ("receipt_timestamp", "TIMESTAMP_NS"),
];

/// `ingest_stats` columns added after the first release (`discarded`, `resent`) and the ones of this service:
/// the writer's and each feed's state, how stale the last live update is, reconnects and book errors.
pub const STATS_EXTRA_COLUMNS: [(&str, &str); 7] = [
    ("discarded", "LONG"),
    ("resent", "LONG"),
    ("state", "SYMBOL CAPACITY 16 CACHE"),
    ("last_live_age_s", "DOUBLE"),
    ("reconnects", "LONG"),
    ("book_errors", "LONG"),
    ("detail", "VARCHAR"),
];

/// Depth within N bps of mid, and the notionals of the market orders whose slippage is measured.
const DEPTH_BPS: [u32; 8] = [1, 2, 3, 5, 10, 25, 50, 100];
const SLIPPAGE_NOTIONALS: [u32; 7] = [
    10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 5_000_000,
];

/// `10_000 -> "10k"`, `1_000_000 -> "1m"`, `50 -> "50"`.
fn notional_label(n: u32) -> String {
    if n >= 1_000_000 {
        format!("{}m", n / 1_000_000)
    } else if n >= 1000 {
        format!("{}k", n / 1000)
    } else {
        n.to_string()
    }
}

pub const LIQUIDITY_LONG_COLUMNS: [&str; 2] = ["bid_levels", "ask_levels"];

/// The DOUBLE columns of `perps_liquidity` in table order (after the LONG ones).
pub fn liquidity_double_columns() -> Vec<String> {
    let mut cols: Vec<String> = [
        "mid",
        "best_bid",
        "best_ask",
        "spread_bps",
        "bid_reach_bps",
        "ask_reach_bps",
    ]
    .map(String::from)
    .into();
    cols.extend(DEPTH_BPS.iter().map(|n| format!("bid_usd_{n}bp")));
    cols.extend(DEPTH_BPS.iter().map(|n| format!("ask_usd_{n}bp")));
    cols.extend(
        SLIPPAGE_NOTIONALS
            .iter()
            .map(|n| format!("buy_slip_bps_{}", notional_label(*n))),
    );
    cols.extend(
        SLIPPAGE_NOTIONALS
            .iter()
            .map(|n| format!("sell_slip_bps_{}", notional_label(*n))),
    );
    cols
}

pub fn trades(s: &Settings) -> String {
    format!(
        "CREATE TABLE IF NOT EXISTS trades (
            timestamp TIMESTAMP_NS,
            exchange SYMBOL CAPACITY 256 CACHE,
            symbol SYMBOL CAPACITY 256 CACHE,
            price DOUBLE,
            size DOUBLE,
            side SYMBOL CAPACITY 256 CACHE,
            trade_id VARCHAR,
            size_native DOUBLE,
            size_unit SYMBOL CAPACITY 16 CACHE,
            contract_size DOUBLE,
            contract_type SYMBOL CAPACITY 16 CACHE,
            notional_usd DOUBLE,
            exchange_timestamp TIMESTAMP_NS,
            receipt_timestamp TIMESTAMP_NS
        ) TIMESTAMP(timestamp) PARTITION BY {} TTL {} WAL",
        s.partition(Table::Trades),
        s.retention
    )
}

pub fn orderbooks(s: &Settings) -> String {
    format!(
        "CREATE TABLE IF NOT EXISTS orderbooks (
            timestamp TIMESTAMP_NS,
            exchange SYMBOL CAPACITY 256 CACHE,
            symbol SYMBOL CAPACITY 256 CACHE,
            bids DOUBLE[][],
            asks DOUBLE[][],
            exchange_timestamp TIMESTAMP_NS
        ) TIMESTAMP(timestamp) PARTITION BY {} WAL",
        s.partition(Table::Orderbooks)
    )
}

pub fn bbo(s: &Settings) -> String {
    format!(
        "CREATE TABLE IF NOT EXISTS bbo (
            timestamp TIMESTAMP_NS,
            exchange SYMBOL CAPACITY 256 CACHE,
            symbol SYMBOL CAPACITY {} CACHE,
            bid DOUBLE,
            bid_size DOUBLE,
            ask DOUBLE,
            ask_size DOUBLE,
            exchange_timestamp TIMESTAMP_NS,
            receipt_timestamp TIMESTAMP_NS
        ) TIMESTAMP(timestamp) PARTITION BY {} TTL {} WAL",
        s.symbol_capacity,
        s.partition(Table::Bbo),
        s.bbo_ttl
    )
}

pub fn orderbooks_1s(s: &Settings) -> String {
    format!(
        "CREATE MATERIALIZED VIEW IF NOT EXISTS orderbooks_1s AS (
        SELECT
            timestamp,
            exchange,
            symbol,
            last(bids) AS bids,
            last(asks) AS asks
        FROM orderbooks
        SAMPLE BY 1s
        ) PARTITION BY {} TTL {}",
        s.partition(Table::Orderbooks1s),
        s.retention
    )
}

pub fn perps_liquidity(s: &Settings) -> String {
    let mut columns = vec![
        "timestamp TIMESTAMP_NS".to_string(),
        "exchange SYMBOL CAPACITY 256 CACHE".into(),
        "symbol SYMBOL CAPACITY 256 CACHE".into(),
        "contract_type SYMBOL CAPACITY 16 CACHE".into(),
    ];
    columns.extend(LIQUIDITY_LONG_COLUMNS.iter().map(|c| format!("{c} LONG")));
    columns.extend(
        liquidity_double_columns()
            .iter()
            .map(|c| format!("{c} DOUBLE")),
    );
    columns.extend(TIMES_COLUMNS.iter().map(|(c, t)| format!("{c} {t}")));
    format!(
        "CREATE TABLE IF NOT EXISTS perps_liquidity (\n        {}\n) TIMESTAMP(timestamp) PARTITION BY {} WAL",
        columns.join(",\n        "),
        s.partition(Table::PerpsLiquidity)
    )
}

/// 1-minute averages of every liquidity metric; reach is the worst (minimum) coverage.
pub fn perps_liquidity_1m(s: &Settings) -> String {
    let mut select: Vec<String> = liquidity_double_columns()
        .iter()
        .filter(|c| !c.ends_with("reach_bps"))
        .map(|c| format!("avg({c}) AS {c}"))
        .collect();
    select.extend(["bid_reach_bps", "ask_reach_bps"].map(|c| format!("min({c}) AS {c}")));
    select.push("min(spread_bps) AS spread_bps_min".into());
    select.push("max(spread_bps) AS spread_bps_max".into());
    select.push("count() AS samples".into());
    format!(
        "CREATE MATERIALIZED VIEW IF NOT EXISTS perps_liquidity_1m AS (
    SELECT timestamp, exchange, symbol,
        {}
    FROM perps_liquidity
    SAMPLE BY 1m
) PARTITION BY {} TTL {}",
        select.join(",\n        "),
        s.partition(Table::PerpsLiquidity1m),
        s.retention
    )
}

pub fn perps_trades_10s(s: &Settings) -> String {
    format!(
        "CREATE MATERIALIZED VIEW IF NOT EXISTS perps_trades_10s AS (
    SELECT timestamp, exchange, symbol,
        first(price) AS open, max(price) AS high, min(price) AS low, last(price) AS close,
        sum(size) AS volume_base,
        sum(notional_usd) AS notional_usd,
        sum(CASE WHEN side = 'buy' THEN notional_usd ELSE 0.0 END) AS buy_notional_usd,
        sum(CASE WHEN side = 'sell' THEN notional_usd ELSE 0.0 END) AS sell_notional_usd,
        count() AS trades
    FROM trades
    WHERE contract_type <> 'spot'
    SAMPLE BY 10s
    ) PARTITION BY {}",
        s.partition(Table::PerpsTrades10s)
    )
}

pub fn ingest_stats(s: &Settings) -> String {
    format!(
        "CREATE TABLE IF NOT EXISTS ingest_stats (
        timestamp TIMESTAMP,
        worker SYMBOL CAPACITY 1024 CACHE,
        channel SYMBOL CAPACITY 16 CACHE,
        venues VARCHAR,
        symbols INT,
        msgs LONG,
        rows LONG,
        skipped LONG,
        msgs_per_s DOUBLE,
        rows_per_s DOUBLE,
        delay_p50_ms DOUBLE,
        delay_p99_ms DOUBLE,
        loop_lag_p99_ms DOUBLE,
        loop_lag_max_ms DOUBLE,
        rejections LONG,
        rss_mb DOUBLE
    ) TIMESTAMP(timestamp) PARTITION BY {} TTL 30 DAYS WAL",
        s.partition(Table::IngestStats)
    )
}

pub const INGEST_HEALTH_VIEW: &str = "CREATE VIEW IF NOT EXISTS ingest_health AS (
        SELECT * FROM ingest_stats LATEST ON timestamp PARTITION BY worker, channel
    )";

/// Views that are no longer created; dropped when a database still has them.
pub const RETIRED_VIEWS: [&str; 1] = ["spot_trades_10s"];

/// View -> (period, delay) in seconds of `REFRESH IMMEDIATE PERIOD`.
pub fn period_refresh(table: Table) -> Option<(u32, u32)> {
    match table {
        Table::Orderbooks1s => Some((5, 1)),
        Table::PerpsTrades10s => Some((10, 2)),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn liquidity_columns_follow_the_live_table() {
        let cols = liquidity_double_columns();
        assert_eq!(cols.len(), 6 + 8 + 8 + 7 + 7);
        assert_eq!(cols[6], "bid_usd_1bp");
        assert_eq!(cols[6 + 8], "ask_usd_1bp");
        assert_eq!(cols[6 + 16], "buy_slip_bps_10k");
        assert_eq!(cols[6 + 16 + 5], "buy_slip_bps_1m");
        assert_eq!(cols.last().map(String::as_str), Some("sell_slip_bps_5m"));
    }

    #[test]
    fn liquidity_view_averages_all_but_reach_and_spread() {
        let sql = perps_liquidity_1m(&Settings::default());
        assert!(sql.contains("avg(mid) AS mid"));
        assert!(sql.contains("min(bid_reach_bps) AS bid_reach_bps"));
        assert!(!sql.contains("avg(bid_reach_bps)"));
        assert!(sql.contains("count() AS samples"));
        assert!(sql.ends_with("PARTITION BY HOUR TTL 3 DAYS"));
    }

    #[test]
    fn table_ttl_and_partition_come_from_settings() {
        let s = Settings::default();
        assert!(trades(&s).ends_with("PARTITION BY HOUR TTL 3 DAYS WAL"));
        assert!(orderbooks(&s).ends_with("PARTITION BY 5 MINUTES WAL"));
        assert!(bbo(&s).contains("symbol SYMBOL CAPACITY 16384 CACHE"));
        assert!(ingest_stats(&s).contains("PARTITION BY DAY TTL 30 DAYS WAL"));
    }
}

//! Retention, partition sizes and symbol capacity: the environment variables of the Python init.

use super::SchemaError;
use std::collections::BTreeMap;

/// The tables and views this stack creates.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Table {
    Trades,
    Orderbooks,
    Bbo,
    PerpsLiquidity,
    IngestStats,
    Orderbooks1s,
    PerpsLiquidity1m,
    PerpsTrades10s,
}

impl Table {
    pub const ALL: [Table; 8] = [
        Self::Trades,
        Self::Orderbooks,
        Self::Bbo,
        Self::PerpsLiquidity,
        Self::IngestStats,
        Self::Orderbooks1s,
        Self::PerpsLiquidity1m,
        Self::PerpsTrades10s,
    ];

    pub fn name(self) -> &'static str {
        match self {
            Self::Trades => "trades",
            Self::Orderbooks => "orderbooks",
            Self::Bbo => "bbo",
            Self::PerpsLiquidity => "perps_liquidity",
            Self::IngestStats => "ingest_stats",
            Self::Orderbooks1s => "orderbooks_1s",
            Self::PerpsLiquidity1m => "perps_liquidity_1m",
            Self::PerpsTrades10s => "perps_trades_10s",
        }
    }

    fn default_partition(self) -> &'static str {
        match self {
            Self::Orderbooks => "5 MINUTES",
            Self::IngestStats => "DAY",
            _ => "HOUR",
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Settings {
    /// `QUESTDB_RETENTION`: TTL of trades, perps_liquidity and the views without their own.
    pub retention: String,
    /// `QUESTDB_BBO_TTL`.
    pub bbo_ttl: String,
    /// `QUESTDB_SYMBOL_CAPACITY`.
    pub symbol_capacity: u32,
    partitions: BTreeMap<Table, String>,
}

impl Default for Settings {
    fn default() -> Self {
        Self::from_lookup(|_| None).unwrap_or_else(|_| Self {
            retention: "3 DAYS".into(),
            bbo_ttl: "1 DAYS".into(),
            symbol_capacity: 16384,
            partitions: BTreeMap::new(),
        })
    }
}

const PARTITION_UNITS: [&str; 5] = ["HOUR", "DAY", "WEEK", "MONTH", "YEAR"];
const PARTITION_MINUTES: [u32; 5] = [5, 10, 15, 20, 30];

/// `hour` -> `HOUR`, `5 minute` / `5MINUTES` -> `5 MINUTES`: QuestDB's own spelling, or an error.
pub fn normalize_partition(value: &str) -> Result<String, SchemaError> {
    let text = value
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_uppercase();
    if PARTITION_UNITS.contains(&text.as_str()) {
        return Ok(text);
    }
    let digits: String = text.chars().take_while(char::is_ascii_digit).collect();
    let rest = text[digits.len()..].trim();
    if let Ok(n) = digits.parse::<u32>()
        && (rest == "MINUTE" || rest == "MINUTES")
        && PARTITION_MINUTES.contains(&n)
    {
        return Ok(format!("{n} MINUTES"));
    }
    Err(SchemaError::Config(format!(
        "unsupported partition size {value:?}: HOUR, DAY, WEEK, MONTH, YEAR or 5, 10, 15, 20, 30 MINUTES"
    )))
}

/// Whether QuestDB accepts TTL `ttl` (`3 DAYS`) on a table partitioned by `partition`: a whole number of partitions.
pub fn ttl_fits_partition(ttl: &str, partition: &str) -> Result<bool, SchemaError> {
    let (n, unit) = parse_ttl(ttl)?;
    let partition = normalize_partition(partition)?;
    if partition == "HOUR" || partition.ends_with("MINUTES") {
        return Ok(true); // the smallest TTL unit is 1 HOUR
    }
    let hours = |unit: &str| match unit {
        "HOUR" => Some(1),
        "DAY" => Some(24),
        "WEEK" => Some(24 * 7),
        _ => None,
    };
    if unit == "MONTH" || unit == "YEAR" {
        let months = n * if unit == "YEAR" { 12 } else { 1 };
        return Ok(partition != "YEAR" || months % 12 == 0);
    }
    if partition == "MONTH" || partition == "YEAR" {
        return Ok(false);
    }
    match (hours(&unit), hours(&partition)) {
        (Some(t), Some(p)) => Ok((n * t) % p == 0),
        _ => Ok(false),
    }
}

/// `3 DAYS` -> `(3, "DAY")`.
pub fn parse_ttl(ttl: &str) -> Result<(u64, String), SchemaError> {
    let mut parts = ttl.split_whitespace();
    let (Some(n), Some(unit), None) = (parts.next(), parts.next(), parts.next()) else {
        return Err(SchemaError::Config(format!(
            "TTL {ttl:?}: expected '<n> <UNIT>', e.g. '3 DAYS'"
        )));
    };
    let n = n
        .parse::<u64>()
        .map_err(|_| SchemaError::Config(format!("TTL {ttl:?}: {n:?} is not a whole number")))?;
    let unit = unit.to_uppercase();
    let unit = unit.strip_suffix('S').unwrap_or(&unit).to_string();
    if !["HOUR", "DAY", "WEEK", "MONTH", "YEAR"].contains(&unit.as_str()) {
        return Err(SchemaError::Config(format!(
            "TTL {ttl:?}: unknown unit {unit:?}"
        )));
    }
    Ok((n, unit))
}

impl Settings {
    /// Read the settings through `get` (the environment in production, a map in tests).
    pub fn from_lookup(get: impl Fn(&str) -> Option<String>) -> Result<Self, SchemaError> {
        let non_empty = |key: &str| get(key).filter(|v| !v.trim().is_empty());
        let retention = non_empty("QUESTDB_RETENTION").unwrap_or_else(|| "3 DAYS".into());
        let bbo_ttl = non_empty("QUESTDB_BBO_TTL").unwrap_or_else(|| "1 DAYS".into());
        let symbol_capacity = match non_empty("QUESTDB_SYMBOL_CAPACITY") {
            None => 16384,
            Some(v) => v.trim().parse().map_err(|_| {
                SchemaError::Config(format!("QUESTDB_SYMBOL_CAPACITY {v:?} is not a number"))
            })?,
        };
        let mut partitions: BTreeMap<Table, String> = Table::ALL
            .iter()
            .map(|t| (*t, t.default_partition().to_string()))
            .collect();
        for part in non_empty("QUESTDB_PARTITIONS")
            .unwrap_or_default()
            .split(',')
        {
            if part.trim().is_empty() {
                continue;
            }
            let bad = || {
                SchemaError::Config(format!(
                    "QUESTDB_PARTITIONS entry {:?}: expected <table>=<size>, table one of {}",
                    part.trim(),
                    Table::ALL.map(Table::name).join(", ")
                ))
            };
            let (table, size) = part.split_once('=').ok_or_else(bad)?;
            let table = Table::ALL
                .into_iter()
                .find(|t| t.name() == table.trim())
                .ok_or_else(bad)?;
            partitions.insert(table, normalize_partition(size)?);
        }
        let settings = Self {
            retention,
            bbo_ttl,
            symbol_capacity,
            partitions,
        };
        settings.check()?;
        Ok(settings)
    }

    pub fn from_env() -> Result<Self, SchemaError> {
        Self::from_lookup(|k| std::env::var(k).ok())
    }

    pub fn partition(&self, table: Table) -> &str {
        self.partitions.get(&table).map_or("HOUR", String::as_str)
    }

    /// The TTL init gives each table and view.
    pub fn ttl(&self, table: Table) -> &str {
        match table {
            Table::Orderbooks => "1 HOURS",
            Table::Bbo => &self.bbo_ttl,
            Table::IngestStats => "30 DAYS",
            Table::PerpsTrades10s => "2 DAYS",
            _ => &self.retention,
        }
    }

    /// A TTL that is not a whole number of its table's partitions would make QuestDB refuse the DDL.
    fn check(&self) -> Result<(), SchemaError> {
        let mut bad = Vec::new();
        for table in Table::ALL {
            if !ttl_fits_partition(self.ttl(table), self.partition(table))? {
                bad.push(format!(
                    "{}: TTL {} is not a whole number of {} partitions",
                    table.name(),
                    self.ttl(table),
                    self.partition(table)
                ));
            }
        }
        if bad.is_empty() {
            Ok(())
        } else {
            Err(SchemaError::Config(bad.join("; ")))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn lookup(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<String> {
        let map: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        move |k| map.get(k).cloned()
    }

    #[test]
    fn defaults_match_the_python_init() {
        let s = Settings::default();
        assert_eq!(s.retention, "3 DAYS");
        assert_eq!(s.partition(Table::Orderbooks), "5 MINUTES");
        assert_eq!(s.partition(Table::IngestStats), "DAY");
        assert_eq!(s.partition(Table::Trades), "HOUR");
        assert_eq!(s.ttl(Table::Orderbooks), "1 HOURS");
        assert_eq!(s.ttl(Table::Bbo), "1 DAYS");
        assert_eq!(s.symbol_capacity, 16384);
    }

    #[test]
    fn partitions_normalise_and_override() {
        assert_eq!(normalize_partition("5 minute").unwrap(), "5 MINUTES");
        assert_eq!(normalize_partition("15MINUTES").unwrap(), "15 MINUTES");
        assert_eq!(normalize_partition("hour").unwrap(), "HOUR");
        assert!(normalize_partition("7 MINUTES").is_err());
        let s = Settings::from_lookup(lookup(&[(
            "QUESTDB_PARTITIONS",
            "bbo=15 MINUTES, trades=DAY",
        )]))
        .unwrap();
        assert_eq!(s.partition(Table::Bbo), "15 MINUTES");
        assert_eq!(s.partition(Table::Trades), "DAY");
    }

    #[test]
    fn unknown_table_in_partitions_is_an_error() {
        assert!(Settings::from_lookup(lookup(&[("QUESTDB_PARTITIONS", "nope=HOUR")])).is_err());
        assert!(Settings::from_lookup(lookup(&[("QUESTDB_PARTITIONS", "bbo")])).is_err());
    }

    #[test]
    fn ttl_must_be_whole_partitions() {
        assert!(ttl_fits_partition("3 DAYS", "DAY").unwrap());
        assert!(ttl_fits_partition("36 HOURS", "HOUR").unwrap());
        assert!(!ttl_fits_partition("36 HOURS", "DAY").unwrap());
        assert!(ttl_fits_partition("1 HOURS", "5 MINUTES").unwrap());
        assert!(!ttl_fits_partition("1 WEEKS", "MONTH").unwrap());
        assert!(ttl_fits_partition("12 MONTHS", "YEAR").unwrap());
        let err =
            Settings::from_lookup(lookup(&[("QUESTDB_PARTITIONS", "orderbooks=DAY")])).unwrap_err();
        assert!(err.to_string().contains("orderbooks"), "{err}");
    }

    #[test]
    fn ttl_parses_plural_units() {
        assert_eq!(parse_ttl("3 DAYS").unwrap(), (3, "DAY".into()));
        assert_eq!(parse_ttl("1 hour").unwrap(), (1, "HOUR".into()));
        assert!(parse_ttl("DAYS").is_err());
        assert!(parse_ttl("3 FORTNIGHTS").is_err());
    }
}

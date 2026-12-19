//! The typed plan: what `config/feeds.yaml` and `config/exchanges/*.yaml` say the service does.
//!
//! The loader (`load`) turns both files into a [`Plan`] or reports every problem at once; the
//! rest of the program only sees these types. Nothing here knows an exchange by name.

use std::collections::BTreeMap;
use std::path::PathBuf;

use crate::instrument::{ContractType, Instrument, SizeUnit};

/// The table names a freshness limit can be set for.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Table {
    Trades,
    Orderbooks,
    Bbo,
    PerpsLiquidity,
}

impl Table {
    pub const ALL: [Table; 4] = [
        Self::Trades,
        Self::Orderbooks,
        Self::Bbo,
        Self::PerpsLiquidity,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Trades => "trades",
            Self::Orderbooks => "orderbooks",
            Self::Bbo => "bbo",
            Self::PerpsLiquidity => "perps_liquidity",
        }
    }
}

/// A data channel an exchange can offer (`channels:` of its file) and feeds.yaml can switch on.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Channel {
    Trades,
    Bbo,
    Books,
    Liquidity,
}

impl Channel {
    pub const ALL: [Channel; 4] = [Self::Trades, Self::Bbo, Self::Books, Self::Liquidity];

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Trades => "trades",
            Self::Bbo => "bbo",
            Self::Books => "books",
            Self::Liquidity => "liquidity",
        }
    }
}

/// A dashboard a symbol can be restricted to (`dashboards:` of a symbol).
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Dashboard {
    Crossarb,
    Perps,
    Spot,
}

impl Dashboard {
    pub const ALL: [Dashboard; 3] = [Self::Crossarb, Self::Perps, Self::Spot];

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Crossarb => "crossarb",
            Self::Perps => "perps",
            Self::Spot => "spot",
        }
    }
}

/// Contract size of a symbol: a number from the files, or still to be read from the venue.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum ContractSize {
    /// Native units to base coin (to USD for inverse contracts); 1 for spot.
    Fixed(f64),
    /// `from_instruments` in the exchange file: the venue's instrument list fills it at start.
    /// Until then the symbol has no usable size; [`SymbolPlan::to_instrument`] refuses it.
    FromInstruments,
}

/// One configured symbol with everything the files say about it.
#[derive(Clone, Debug, PartialEq)]
pub struct SymbolPlan {
    /// Stored exchange name, e.g. `OKX`.
    pub exchange: String,
    /// Stored symbol, e.g. `BTC-USDT-PERP`.
    pub symbol: String,
    pub base: String,
    pub quote: String,
    /// The venue's own name for it, e.g. `BTC-USDT-SWAP`.
    pub native: String,
    pub contract_type: ContractType,
    pub size_unit: SizeUnit,
    pub contract_size: ContractSize,
    /// Empty = eligible for every dashboard.
    pub dashboards: Vec<Dashboard>,
}

/// A contract size that is still `from_instruments`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UnresolvedSize {
    pub exchange: String,
    pub symbol: String,
}

impl SymbolPlan {
    /// The instrument for the `Instruments` table. `resolved` is the size read from the venue's
    /// instrument list; it is only used (and required) when the plan says `FromInstruments`.
    pub fn to_instrument(&self, resolved: Option<f64>) -> Result<Instrument, UnresolvedSize> {
        let contract_size = match self.contract_size {
            ContractSize::Fixed(size) => size,
            ContractSize::FromInstruments => resolved.ok_or_else(|| UnresolvedSize {
                exchange: self.exchange.clone(),
                symbol: self.symbol.clone(),
            })?,
        };
        Ok(Instrument {
            exchange: self.exchange.clone(),
            symbol: self.symbol.clone(),
            contract_type: self.contract_type,
            size_unit: self.size_unit,
            contract_size,
        })
    }

    pub fn is_perp(&self) -> bool {
        self.contract_type != ContractType::Spot
    }
}

/// Connection facts of one exchange (`connection:` of its file).
#[derive(Clone, Debug, PartialEq)]
pub struct ConnectionFacts {
    /// Named endpoints, file order; the adapter picks one per instrument and channel.
    pub endpoints: Vec<(String, String)>,
    /// Effective limit: `max_symbols_per_connection` of the venue block, else of the exchange file.
    pub max_symbols_per_connection: usize,
    pub messages_per_second: Option<f64>,
    pub messages_per_minute: Option<f64>,
    pub subscribes_per_hour: Option<f64>,
    pub ping_interval_s: Option<f64>,
    pub heartbeat_interval_s: Option<f64>,
    pub silence_timeout_s: f64,
    /// `instruments.url`: where `from_instruments` sizes come from.
    pub instruments_url: Option<String>,
}

impl ConnectionFacts {
    pub fn endpoint(&self, key: &str) -> Option<&str> {
        self.endpoints
            .iter()
            .find(|(k, _)| k == key)
            .map(|(_, url)| url.as_str())
    }
}

/// What the venue publishes (`books:` of its file); informational.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct BookFacts {
    pub levels: Option<u32>,
    pub whole_book: bool,
    pub note: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct BooksSettings {
    /// Stored symbols with a book, in `symbols` order.
    pub symbols: Vec<String>,
    pub depth: u32,
    /// 0 = every update.
    pub interval_ms: u32,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct BboSettings {
    /// 0 = every change.
    pub conflate_ms: u32,
}

/// The channels feeds.yaml switches on for one exchange.
#[derive(Clone, Debug, PartialEq)]
pub struct ChannelSettings {
    pub trades: bool,
    pub bbo: Option<BboSettings>,
    pub books: Option<BooksSettings>,
    /// One `perps_liquidity` row per second and instrument, computed from the book.
    pub liquidity: bool,
}

/// One exchange of the plan: facts from its file, settings from feeds.yaml.
#[derive(Clone, Debug, PartialEq)]
pub struct ExchangePlan {
    /// Stored name, e.g. `BINANCE_FUTURES`.
    pub name: String,
    pub display_name: String,
    pub color: String,
    pub color_alt: String,
    pub docs: String,
    /// What the exchange file says the venue offers.
    pub offered: Vec<Channel>,
    pub connection: ConnectionFacts,
    pub book_facts: BookFacts,
    pub stale_after_s: f64,
    pub no_data_note: String,
    /// Freshness limits this exchange overrides.
    pub max_age_s: BTreeMap<Table, f64>,
    pub fees_bps: Vec<(String, f64)>,
    pub channels: ChannelSettings,
    /// In feeds.yaml order.
    pub symbols: Vec<SymbolPlan>,
}

impl ExchangePlan {
    /// Whether the book of this exchange is maintained at all: for `orderbooks` rows, or for
    /// liquidity rows when `orderbook_rows` is off (`INGEST_ORDERBOOKS=0`).
    pub fn needs_books(&self, orderbook_rows: bool) -> bool {
        self.channels.books.is_some() && (orderbook_rows || self.channels.liquidity)
    }
}

/// The complete result of loading.
#[derive(Clone, Debug, PartialEq)]
pub struct Plan {
    /// Directory feeds.yaml came from.
    pub directory: PathBuf,
    pub stats_seconds: f64,
    /// Default freshness limit per table (`defaults.health.max_age_s`).
    pub max_age_s: BTreeMap<Table, f64>,
    /// `false` with `INGEST_ORDERBOOKS=0`: no `orderbooks` rows, liquidity is still computed.
    pub orderbook_rows: bool,
    /// In feeds.yaml order.
    pub exchanges: Vec<ExchangePlan>,
}

impl Plan {
    pub fn exchange(&self, name: &str) -> Option<&ExchangePlan> {
        self.exchanges.iter().find(|e| e.name == name)
    }
}

/// Every problem of a load, one line each: `file: key.path: message`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ConfigError {
    pub errors: Vec<String>,
}

impl std::fmt::Display for ConfigError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.errors.join("\n"))
    }
}

impl std::error::Error for ConfigError {}

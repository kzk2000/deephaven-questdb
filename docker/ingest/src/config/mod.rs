//! The typed plan: what `config/feeds.yaml` and `config/exchanges/*.yaml` say the service does.
//!
//! The loader (`load`) turns both files into a [`Plan`] or reports every problem at once; the
//! rest of the program only sees these types. Nothing here knows an exchange by name.

mod load;
mod report;
mod split;
mod yaml;

pub use load::{LoadOptions, Source, load, load_sources};
pub use report::check_config;
pub use split::split_symbols;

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
    /// `books.depths`: the only depths the venue's channel accepts; empty when absent.
    pub depths: Vec<u32>,
    /// `books.aggregated_sig_figs`: extra price-aggregated books (`nSigFigs`); empty when absent.
    pub aggregated_sig_figs: Vec<u8>,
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
    /// Whether the book of `symbol` must be maintained: for an `orderbooks` row (when
    /// `orderbook_rows` is on and the symbol is in `books.symbols`), or because liquidity is
    /// computed from the book (`liquidity` and the symbol is a perpetual; `books:` is irrelevant).
    pub fn needs_book(&self, symbol: &str, orderbook_rows: bool) -> bool {
        let for_rows = orderbook_rows
            && self
                .channels
                .books
                .as_ref()
                .is_some_and(|b| b.symbols.iter().any(|s| s == symbol));
        let for_liquidity = self.channels.liquidity
            && self
                .symbols
                .iter()
                .any(|s| s.symbol == symbol && s.is_perp());
        for_rows || for_liquidity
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

#[cfg(test)]
mod tests {
    use super::*;

    fn exchange(books: bool, liquidity: bool) -> ExchangePlan {
        let sym = |name: &str| SymbolPlan {
            exchange: "X".into(),
            symbol: name.into(),
            base: "BTC".into(),
            quote: "USDT".into(),
            native: name.into(),
            contract_type: ContractType::Linear,
            size_unit: SizeUnit::Base,
            contract_size: ContractSize::Fixed(1.0),
            dashboards: vec![],
        };
        ExchangePlan {
            name: "X".into(),
            display_name: "X".into(),
            color: String::new(),
            color_alt: String::new(),
            docs: String::new(),
            offered: vec![],
            connection: ConnectionFacts {
                endpoints: vec![],
                max_symbols_per_connection: 10,
                messages_per_second: None,
                messages_per_minute: None,
                subscribes_per_hour: None,
                ping_interval_s: None,
                heartbeat_interval_s: None,
                silence_timeout_s: 30.0,
                instruments_url: None,
            },
            book_facts: BookFacts::default(),
            stale_after_s: 15.0,
            no_data_note: String::new(),
            max_age_s: BTreeMap::new(),
            fees_bps: vec![],
            channels: ChannelSettings {
                trades: true,
                bbo: None,
                books: books.then(|| BooksSettings {
                    symbols: vec!["A-PERP".into()],
                    depth: 20,
                    interval_ms: 0,
                }),
                liquidity,
            },
            symbols: vec![sym("A-PERP"), sym("B-PERP")],
        }
    }

    #[test]
    fn needs_book_four_combinations() {
        // books subset [A], liquidity on: rows only for A, liquidity for both
        let e = exchange(true, true);
        assert!(e.needs_book("A-PERP", true) && e.needs_book("B-PERP", true));
        assert!(e.needs_book("A-PERP", false) && e.needs_book("B-PERP", false));
        // books on, liquidity off: only A, and only with rows
        let e = exchange(true, false);
        assert!(e.needs_book("A-PERP", true) && !e.needs_book("B-PERP", true));
        assert!(!e.needs_book("A-PERP", false));
        // books off, liquidity on: all symbols, with or without rows
        let e = exchange(false, true);
        assert!(e.needs_book("A-PERP", true) && e.needs_book("B-PERP", false));
        // neither
        let e = exchange(false, false);
        assert!(!e.needs_book("A-PERP", true) && !e.needs_book("B-PERP", false));
        assert!(!e.needs_book("unknown", true));
    }
}

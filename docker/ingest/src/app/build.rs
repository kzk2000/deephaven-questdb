//! From the plan to what runs: instruments, and per exchange the connections (one per endpoint key and symbol chunk).

use crate::book::Config as BookConfig;
use crate::config::{ContractSize, ExchangePlan, Plan, SymbolPlan, split_symbols};
use crate::derive::pipeline::PipelineConfig;
use crate::instrument::{InstrumentId, Instruments};
use crate::venues::{Adapter, Connection, Limits, Member, Registry, Stream, Streams};
use std::collections::{BTreeMap, HashMap};
use std::num::NonZeroUsize;
use std::sync::Arc;
use std::time::Duration;

/// One connection to run.
pub struct Planned {
    pub adapter: &'static dyn Adapter,
    pub connection: Connection,
}

/// A symbol that will not run, and why: visible in `ingest_stats` and the log.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Disabled {
    pub exchange: String,
    pub symbol: String,
    pub reason: String,
    /// The venue's name of the symbol.
    pub native: String,
    /// Disabled because the exchange's instrument list could not be fetched (and is retried in the background).
    pub list_failed: bool,
}

pub struct Built {
    pub instruments: Arc<Instruments>,
    pub connections: Vec<Planned>,
    pub disabled: Vec<Disabled>,
}

/// Native name -> contract size of an exchange, from its instrument list.
pub type Sizes = HashMap<String, f64>;

fn pipeline(ex: &ExchangePlan, sym: &SymbolPlan, orderbook_rows: bool) -> PipelineConfig {
    let books = ex
        .channels
        .books
        .as_ref()
        .filter(|b| b.symbols.contains(&sym.symbol));
    PipelineConfig {
        book: BookConfig::default(),
        orderbook: books
            .filter(|_| orderbook_rows)
            .map(|b| (b.depth as usize, i64::from(b.interval_ms) * 1_000_000)),
        bbo: ex
            .channels
            .bbo
            .map(|b| i64::from(b.conflate_ms) * 1_000_000),
        liquidity: (ex.channels.liquidity && sym.is_perp()).then_some(1_000_000_000),
        ..PipelineConfig::default()
    }
}

fn streams_of(ex: &ExchangePlan, sym: &SymbolPlan, orderbook_rows: bool) -> Streams {
    let mut s = Streams::NONE;
    if ex.channels.trades {
        s = s.with(Stream::Trades);
    }
    if ex.channels.bbo.is_some() {
        s = s.with(Stream::Bbo);
    }
    if ex.needs_book(&sym.symbol, orderbook_rows) {
        s = s.with(Stream::Books);
    }
    s
}

/// `sizes(exchange)` is asked only for exchanges with a `from_instruments` symbol; an `Err` disables those symbols.
pub fn build(
    plan: &Plan,
    registry: &Registry,
    sizes: &mut dyn FnMut(&ExchangePlan, &'static dyn Adapter) -> Result<Sizes, String>,
) -> Result<Built, Vec<String>> {
    let mut errors = Vec::new();
    let mut instruments = Instruments::default();
    let mut disabled = Vec::new();
    // (adapter, exchange plan, members of that exchange with their endpoint per stream)
    let mut staged: Vec<(&'static dyn Adapter, &ExchangePlan, Vec<Member>)> = Vec::new();
    for ex in &plan.exchanges {
        let Some(adapter) = registry.get(&ex.name) else {
            errors.push(format!(
                "exchange {}: no adapter in this build (known: {})",
                ex.name,
                registry.exchanges().collect::<Vec<_>>().join(", ")
            ));
            continue;
        };
        let lacking: Vec<_> = Stream::ALL
            .into_iter()
            .filter(|s| {
                let wanted = match s {
                    Stream::Trades => ex.channels.trades,
                    Stream::Bbo => ex.channels.bbo.is_some(),
                    Stream::Books => ex.channels.books.is_some() || ex.channels.liquidity,
                };
                wanted && !adapter.streams().has(*s)
            })
            .map(Stream::name)
            .collect();
        if !lacking.is_empty() {
            errors.push(format!(
                "exchange {}: the adapter has no {}",
                ex.name,
                lacking.join(", ")
            ));
            continue;
        }
        let table = if ex
            .symbols
            .iter()
            .any(|s| s.contract_size == ContractSize::FromInstruments)
        {
            sizes(ex, adapter)
        } else {
            Ok(Sizes::new())
        };
        let mut members = Vec::new();
        for sym in &ex.symbols {
            let resolved = match (&table, sym.contract_size) {
                (Ok(t), ContractSize::FromInstruments) => t.get(&sym.native).copied(),
                _ => None,
            };
            let instrument = match sym.to_instrument(resolved) {
                Ok(i) => i,
                Err(_) => {
                    let list_failed = table.is_err();
                    let why = match &table {
                        Err(e) => format!(
                            "the instrument list could not be fetched ({e}); it is retried in the background and the ingest restarts itself when it arrives"
                        ),
                        Ok(_) => format!("{} is not in the venue's instrument list", sym.native),
                    };
                    disabled.push(Disabled {
                        exchange: ex.name.clone(),
                        symbol: sym.symbol.clone(),
                        reason: why,
                        native: sym.native.clone(),
                        list_failed,
                    });
                    continue;
                }
            };
            let streams = streams_of(ex, sym, plan.orderbook_rows);
            let id = instruments.add(instrument);
            members.push(Member {
                id,
                symbol: sym.symbol.clone(),
                native: sym.native.clone(),
                streams,
                pipeline: adapter.tune(pipeline(ex, sym, plan.orderbook_rows), &ex.book_facts),
            });
        }
        staged.push((adapter, ex, members));
    }
    if !errors.is_empty() {
        return Err(errors);
    }
    let instruments = Arc::new(instruments);
    let mut connections = Vec::new();
    for (adapter, ex, members) in staged {
        // group the (member, stream) pairs by the endpoint that serves them
        let mut by_endpoint: BTreeMap<&'static str, Vec<Member>> = BTreeMap::new();
        for m in members {
            let Some(instrument) = instruments.get(m.id) else {
                continue;
            };
            for stream in m.streams.iter() {
                let key = adapter.endpoint(stream, instrument);
                let group = by_endpoint.entry(key).or_default();
                match group.iter_mut().find(|g| g.id == m.id) {
                    Some(g) => g.streams = g.streams.with(stream),
                    None => group.push(Member {
                        streams: Streams::of(&[stream]),
                        ..m.clone()
                    }),
                }
            }
        }
        let facts = &ex.connection;
        let Some(max) = NonZeroUsize::new(facts.max_symbols_per_connection) else {
            errors.push(format!(
                "exchange {}: max_symbols_per_connection is 0",
                ex.name
            ));
            continue;
        };
        for (key, group) in by_endpoint {
            let Some(url) = facts.endpoint(key) else {
                errors.push(format!(
                    "exchange {}: the adapter uses endpoint `{key}`, the exchange file has none",
                    ex.name
                ));
                continue;
            };
            for chunk in split_symbols(&group, max) {
                let connection = Connection {
                    exchange: ex.name.clone(),
                    endpoint: key.to_owned(),
                    url: url.to_owned(),
                    members: chunk.to_vec(),
                    limits: Limits {
                        max_symbols_per_connection: max.get(),
                        messages_per_second: facts.messages_per_second,
                        ping_interval: facts.ping_interval_s.map(Duration::from_secs_f64),
                        heartbeat_interval: facts.heartbeat_interval_s.map(Duration::from_secs_f64),
                        silence_timeout: Duration::from_secs_f64(facts.silence_timeout_s),
                    },
                    book_facts: ex.book_facts.clone(),
                    instruments: Arc::clone(&instruments),
                };
                // the adapter checks its settings here, so a wrong one stops the start instead of one exchange
                match adapter.connect(&connection) {
                    Ok(_) => connections.push(Planned {
                        adapter,
                        connection,
                    }),
                    Err(e) => errors.push(format!("exchange {}: {e}", ex.name)),
                }
            }
        }
    }
    if errors.is_empty() {
        Ok(Built {
            instruments,
            connections,
            disabled,
        })
    } else {
        Err(errors)
    }
}

/// Ids of an exchange's instruments, for the stats rows.
pub fn ids_of(connection: &Connection) -> Vec<InstrumentId> {
    connection.members.iter().map(|m| m.id).collect()
}

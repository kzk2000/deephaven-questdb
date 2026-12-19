//! From feeds.yaml and an exchange file to connections: what the app would start.

#![allow(clippy::expect_used)]

use ingest::app::build;
use ingest::config::{LoadOptions, Source, load, load_sources};
use ingest::venues::{Registry, Stream};

const DEFAULTS: &str = "
defaults:
  books: {depth: 20, interval_ms: 50}
  bbo: {conflate_ms: 0}
  stats_seconds: 10
  health: {max_age_s: {trades: 120, orderbooks: 30, bbo: 30, perps_liquidity: 30}}
";

const FEEDS: &str = "
venues:
  - exchange: COINBASE
    symbols: [BTC-USD, ETH-USD, SOL-USD]
    trades: true
    bbo: true
    books: {symbols: [BTC-USD]}
";

fn plan(feeds: &str) -> ingest::config::Plan {
    let ok = |name: &str, text: &str| Source {
        name: name.into(),
        text: Ok(text.into()),
    };
    let exchange = include_str!("fixtures/coinbase/exchange.yaml");
    load_sources(
        &ok("feeds.yaml", &format!("{DEFAULTS}{feeds}")),
        &[ok("coinbase.yaml", exchange)],
        &LoadOptions::default(),
    )
    .expect("plan")
}

#[test]
fn coinbase_becomes_one_connection_with_the_configured_channels() {
    let built = build(&plan(FEEDS), &Registry::builtin(), &mut |_, _| {
        Err("no".into())
    })
    .expect("build");
    assert_eq!(built.connections.len(), 1);
    assert!(built.disabled.is_empty());
    let c = &built.connections[0].connection;
    assert_eq!(
        (c.exchange.as_str(), c.endpoint.as_str(), c.url.as_str()),
        ("COINBASE", "public", "wss://ws-feed.exchange.coinbase.com")
    );
    assert_eq!(c.members.len(), 3);
    let btc = &c.members[0];
    assert!(
        btc.streams.has(Stream::Trades)
            && btc.streams.has(Stream::Bbo)
            && btc.streams.has(Stream::Books)
    );
    assert_eq!(btc.pipeline.orderbook, Some((20, 50_000_000)));
    assert_eq!(btc.pipeline.bbo, Some(0));
    let sol = &c.members[2];
    assert!(!sol.streams.has(Stream::Books), "only BTC-USD has a book");
    assert_eq!(sol.pipeline.orderbook, None);
    assert_eq!(c.limits.silence_timeout.as_secs(), 15);
    assert_eq!(built.instruments.len(), 3);
}

#[test]
fn an_exchange_without_an_adapter_is_a_start_error() {
    let errors = build(&plan(FEEDS), &Registry::new(), &mut |_, _| Err("no".into()))
        .err()
        .expect("error");
    assert!(errors[0].contains("COINBASE") && errors[0].contains("no adapter"));
}

#[test]
fn symbols_split_over_connections_by_the_limit() {
    let feeds = "
venues:
  - exchange: COINBASE
    max_symbols_per_connection: 2
    symbols: [BTC-USD, ETH-USD, SOL-USD, AVAX-USD, DOGE-USD]
    trades: true
";
    let built = build(&plan(feeds), &Registry::builtin(), &mut |_, _| {
        Err("no".into())
    })
    .expect("build");
    let sizes: Vec<_> = built
        .connections
        .iter()
        .map(|c| c.connection.members.len())
        .collect();
    assert_eq!(sizes.iter().sum::<usize>(), 5);
    assert!(sizes.iter().all(|n| *n <= 2));
}

/// The files as shipped: every adapter accepts the connections planned for it (a replay test builds its own).
#[test]
fn the_shipped_configuration_is_accepted_by_every_adapter() {
    let root = std::env::var("INGEST_REPO_ROOT")
        .unwrap_or_else(|_| concat!(env!("CARGO_MANIFEST_DIR"), "/../..").into());
    let registry = Registry::builtin();
    let mut plan = load(
        &std::path::Path::new(&root).join("config"),
        None,
        &LoadOptions::default(),
    )
    .expect("shipped config");
    plan.exchanges.retain(|e| registry.get(&e.name).is_some());
    // the instrument lists of the venues that need one: the committed excerpt of the response, if any
    let mut lists = |ex: &ingest::config::ExchangePlan,
                     adapter: &'static dyn ingest::venues::Adapter| {
        let file = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures")
            .join(ex.name.to_lowercase())
            .join("instruments.json");
        let body =
            std::fs::read_to_string(&file).map_err(|e| format!("{}: {e}", file.display()))?;
        Ok(adapter.contract_sizes(&body)?.into_iter().collect())
    };
    let built = build(&plan, &registry, &mut lists).expect("build");
    assert!(built.connections.len() >= registry.exchanges().count());
    let okx: Vec<_> = built
        .connections
        .iter()
        .filter(|c| c.connection.exchange == "OKX")
        .collect();
    assert_eq!(okx.len(), 1);
    let members: Vec<_> = okx[0]
        .connection
        .members
        .iter()
        .map(|m| (m.symbol.as_str(), m.native.as_str()))
        .collect();
    assert_eq!(
        members,
        [
            ("BTC-USD-PERP", "BTC-USD-SWAP"),
            ("BTC-USDT-PERP", "BTC-USDT-SWAP"),
            ("ETH-USD-PERP", "ETH-USD-SWAP"),
            ("ETH-USDT-PERP", "ETH-USDT-SWAP"),
            ("SOL-USDT-PERP", "SOL-USDT-SWAP"),
        ]
    );
    let sizes: Vec<_> = okx[0]
        .connection
        .members
        .iter()
        .map(|m| {
            okx[0]
                .connection
                .instruments
                .get(m.id)
                .map(|i| i.contract_size)
        })
        .collect();
    assert_eq!(
        sizes,
        [100.0, 0.01, 10.0, 0.1, 1.0].map(Some),
        "ctVal * ctMult of the committed instrument list"
    );
    assert!(
        built.disabled.iter().all(|d| d.exchange != "OKX"),
        "{:?}",
        built.disabled
    );
    let deribit = built
        .connections
        .iter()
        .find(|c| c.connection.exchange == "DERIBIT")
        .expect("DERIBIT");
    let natives: Vec<_> = deribit
        .connection
        .members
        .iter()
        .map(|m| m.native.as_str())
        .collect();
    assert_eq!(
        natives,
        [
            "BTC-PERPETUAL",
            "BTC_USDC-PERPETUAL",
            "ETH-PERPETUAL",
            "ETH_USDC-PERPETUAL",
            "SOL_USDC-PERPETUAL"
        ]
    );
    assert_eq!(
        deribit.connection.limits.heartbeat_interval,
        Some(std::time::Duration::from_secs(30)),
        "connection.heartbeat_interval_s reaches the adapter"
    );
    let kraken = built
        .connections
        .iter()
        .find(|c| c.connection.exchange == "KRAKEN")
        .expect("KRAKEN");
    let btc = &kraken.connection.members[0].pipeline;
    assert_eq!(btc.orderbook.map(|o| o.0), Some(20), "stored levels");
    assert_eq!(
        btc.book.max_depth,
        Some(25),
        "subscribed and truncated depth"
    );
}

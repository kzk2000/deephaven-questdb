//! From feeds.yaml and an exchange file to connections: what the app would start.

#![allow(clippy::expect_used)]

use ingest::app::build;
use ingest::config::{LoadOptions, Source, load_sources};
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

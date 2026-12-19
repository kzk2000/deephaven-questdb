//! The offline output of `ingest check-config`: what the plan does, as text.

use std::fmt::Write;
use std::num::NonZeroUsize;

use super::{ContractSize, ExchangePlan, Plan, split_symbols};

fn opt(label: &str, v: Option<f64>, unit: &str) -> String {
    v.map(|v| format!(", {label} {v}{unit}"))
        .unwrap_or_default()
}

fn exchange_block(out: &mut String, e: &ExchangePlan, orderbook_rows: bool) {
    let c = &e.connection;
    let _ = writeln!(
        out,
        "{} ({}): {} symbols",
        e.name,
        e.display_name,
        e.symbols.len()
    );
    let endpoints: Vec<String> = c
        .endpoints
        .iter()
        .map(|(k, u)| format!("{k}={u}"))
        .collect();
    let _ = writeln!(
        out,
        "  endpoints: {}; silence {}s{}{}{}",
        endpoints.join(", "),
        c.silence_timeout_s,
        opt("ping every", c.ping_interval_s, "s"),
        opt("heartbeat every", c.heartbeat_interval_s, "s"),
        opt("max", c.messages_per_second, " msg/s"),
    );
    let mut channels = Vec::new();
    if e.channels.trades {
        channels.push("trades".to_string());
    }
    if let Some(b) = &e.channels.bbo {
        channels.push(format!("bbo (conflate {} ms)", b.conflate_ms));
    }
    if let Some(b) = &e.channels.books {
        let rows = if orderbook_rows {
            "orderbooks rows"
        } else {
            "no orderbooks rows: INGEST_ORDERBOOKS=0"
        };
        channels.push(format!(
            "books (depth {}, interval {} ms, {} of {} symbols, {rows})",
            b.depth,
            b.interval_ms,
            b.symbols.len(),
            e.symbols.len()
        ));
    }
    if e.channels.liquidity {
        channels.push("liquidity (from the book)".to_string());
    }
    let _ = writeln!(out, "  channels: {}", channels.join(", "));
    let max = NonZeroUsize::new(c.max_symbols_per_connection).unwrap_or(NonZeroUsize::MIN);
    let chunks = split_symbols(&e.symbols, max);
    let _ = writeln!(
        out,
        "  connections: {} (at most {} symbols each; the adapter opens one per endpoint it needs)",
        chunks.len(),
        max
    );
    for (i, chunk) in chunks.iter().enumerate() {
        let _ = writeln!(out, "  connection {}: {} symbols", i + 1, chunk.len());
        for s in *chunk {
            let size = match s.contract_size {
                ContractSize::Fixed(f) => format!("{f}"),
                ContractSize::FromInstruments => "from the venue's instrument list".to_string(),
            };
            let mut flags = String::new();
            if e.channels
                .books
                .as_ref()
                .is_some_and(|b| b.symbols.contains(&s.symbol))
            {
                flags.push_str(" book");
            }
            if !s.dashboards.is_empty() {
                let d: Vec<&str> = s.dashboards.iter().map(|d| d.as_str()).collect();
                let _ = write!(flags, " dashboards={}", d.join("/"));
            }
            let _ = writeln!(
                out,
                "    {} -> {}  {} {} size {}{}",
                s.symbol,
                s.native,
                s.contract_type.as_str(),
                s.size_unit.as_str(),
                size,
                flags
            );
        }
    }
}

/// The plan as text: exchanges, connections, channels, symbols with their native names.
pub fn check_config(plan: &Plan) -> String {
    let mut out = String::new();
    let symbols: usize = plan.exchanges.iter().map(|e| e.symbols.len()).sum();
    let _ = writeln!(
        out,
        "config {}: {} exchanges, {} symbols, orderbooks rows {}",
        plan.directory.display(),
        plan.exchanges.len(),
        symbols,
        if plan.orderbook_rows {
            "on"
        } else {
            "off (INGEST_ORDERBOOKS=0, liquidity still computed)"
        }
    );
    for e in &plan.exchanges {
        exchange_block(&mut out, e, plan.orderbook_rows);
    }
    out
}

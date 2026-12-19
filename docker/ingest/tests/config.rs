//! The configuration loader against config/testdata, the shipped files, and the Python reader.
//!
//! Needs the repository's config/ directory: found from the crate (two levels up) or from
//! INGEST_REPO_ROOT (when only docker/ingest is mounted, as cargo.sh does).
//!
//! Differences from the Python reader (deliberate, the Python one is the looser):
//! - integer settings (depth, interval_ms, conflate_ms, levels, max_symbols_per_connection)
//!   reject fractions (`20.5`); venue `max_symbols_per_connection: 0` is an error (Python
//!   silently takes the exchange's value); `books: {}` / `bbo: {}` switch the channel ON with
//!   the defaults (Python: an empty mapping is falsy, so OFF); an exchange rule's
//!   `contract_size` must be > 0; list items of `books.depths` / `aggregated_sig_figs` must
//!   be integers; YAML tags, merge keys (`<<`) and sexagesimal numbers (`1:30`) are not supported.
//! - a key written twice: `file: venues[0].trades: ...` is not available (the parser sees keys
//!   in order), the message is `file: invalid YAML: duplicate key 'k' (line N)` in both.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

use std::path::{Path, PathBuf};
use std::process::Command;

use ingest::config::{ContractSize, LoadOptions, Plan, Source, check_config, load, load_sources};
use serde_json::{Value, json};

fn repo() -> PathBuf {
    if let Ok(r) = std::env::var("INGEST_REPO_ROOT") {
        return PathBuf::from(r);
    }
    let r = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    assert!(
        r.join("config/feeds.yaml").exists(),
        "config/ not found next to docker/ingest: set INGEST_REPO_ROOT to the repository root"
    );
    r
}

fn cases(kind: &str) -> Vec<(String, PathBuf, PathBuf)> {
    let base = repo().join("config/testdata").join(kind);
    let mut out = Vec::new();
    for e in std::fs::read_dir(&base).unwrap() {
        let dir = e.unwrap().path();
        let own = dir.join("exchanges");
        let xdir = if own.is_dir() {
            own
        } else {
            repo().join("config/exchanges")
        };
        out.push((
            dir.file_name().unwrap().to_string_lossy().into_owned(),
            dir,
            xdir,
        ));
    }
    out.sort();
    out
}

fn fragments(dir: &Path) -> Vec<String> {
    std::fs::read_to_string(dir.join("expected_error.txt"))
        .unwrap()
        .lines()
        .filter(|l| !l.trim().is_empty())
        .map(str::to_string)
        .collect()
}

#[test]
fn shipped_config_loads() {
    let plan = load(&repo().join("config"), None, &LoadOptions::default()).unwrap();
    assert_eq!(plan.exchanges.len(), 8);
    let okx = plan.exchange("OKX").unwrap();
    let btc = okx
        .symbols
        .iter()
        .find(|s| s.symbol == "BTC-USDT-PERP")
        .unwrap();
    assert_eq!(btc.native, "BTC-USDT-SWAP");
    assert_eq!(btc.contract_size, ContractSize::FromInstruments);
    assert!(btc.to_instrument(None).is_err());
    assert_eq!(btc.to_instrument(Some(0.01)).unwrap().contract_size, 0.01);
    let bybit = plan.exchange("BYBIT").unwrap();
    let usdc = bybit
        .symbols
        .iter()
        .find(|s| s.symbol == "BTC-USDC-PERP")
        .unwrap();
    assert_eq!(usdc.native, "BTCPERP");
    assert_eq!(usdc.contract_size, ContractSize::Fixed(1.0));
    let hl = plan.exchange("HYPERLIQUID").unwrap();
    assert_eq!(hl.book_facts.aggregated_sig_figs, vec![4, 3]);
    assert_eq!(hl.channels.bbo.unwrap().conflate_ms, 100);
    let kr = plan.exchange("KRAKEN").unwrap();
    assert!(!kr.book_facts.depths.is_empty());
}

#[test]
fn valid_cases_load() {
    let list = cases("valid");
    assert!(list.len() >= 2);
    for (name, dir, xdir) in list {
        let plan = load(&dir, Some(&xdir), &LoadOptions::default())
            .unwrap_or_else(|e| panic!("valid/{name}: {e}"));
        assert!(!plan.exchanges.is_empty(), "valid/{name}");
    }
    let extra = cases("valid")
        .into_iter()
        .find(|c| c.0 == "extra_ticker")
        .unwrap();
    let plan = load(&extra.1, Some(&extra.2), &LoadOptions::default()).unwrap();
    assert!(
        plan.exchanges
            .iter()
            .flat_map(|e| &e.symbols)
            .any(|s| s.base == "DOGE")
    );
}

#[test]
fn invalid_cases_are_rejected_with_the_expected_fragments() {
    let list = cases("invalid");
    assert!(list.len() >= 11);
    for (name, dir, xdir) in list {
        let err = load(&dir, Some(&xdir), &LoadOptions::default())
            .expect_err(&format!("invalid/{name} must be rejected"));
        let text = err.to_string();
        for frag in fragments(&dir) {
            assert!(
                text.contains(&frag),
                "invalid/{name}: {frag:?} not in:\n{text}"
            );
        }
    }
}

// ---- small cases from text ----------------------------------------------------------------

const EXCHANGE: &str = r##"
exchange: ABC
display_name: Abc
color: "#fff"
docs: https://example.com
channels: [trades, books, liquidity]
connection:
  endpoints: {public: "wss://example.com/ws"}
  max_symbols_per_connection: 2
  silence_timeout_s: 30
symbols:
  - {match: "{base}-{quote}-PERP", native: "{base}{quote}", quote: USDT, contract: linear, unit: BASE}
  - {match: "{base}-{quote}-PERP", native: "{base}{quote}", quote: USD, contract: inverse, unit: USD}
"##;

fn feeds(venue: &str) -> String {
    format!(
        "defaults:\n  health: {{max_age_s: {{trades: 1, orderbooks: 1, bbo: 1, perps_liquidity: 1}}}}\n\
         venues:\n  - exchange: ABC\n{venue}\n"
    )
}

fn src(name: &str, text: &str) -> Source {
    Source {
        name: name.into(),
        text: Ok(text.into()),
    }
}

fn run(venue: &str, opts: &LoadOptions) -> Result<Plan, String> {
    load_sources(
        &src("feeds.yaml", &feeds(venue)),
        &[src("abc.yaml", EXCHANGE)],
        opts,
    )
    .map_err(|e| e.to_string())
}

const OK_VENUE: &str = "    symbols: [BTC-USDT-PERP, ETH-USD-PERP]\n    trades: true\n    books: true\n    liquidity: true";

#[test]
fn small_case_loads_and_reports() {
    let plan = run(OK_VENUE, &LoadOptions::default()).unwrap();
    let e = &plan.exchanges[0];
    assert_eq!(e.symbols[1].native, "ETHUSD");
    assert_eq!(e.channels.books.as_ref().unwrap().depth, 20);
    let text = check_config(&plan);
    assert!(text.contains("ABC (Abc): 2 symbols"), "{text}");
    assert!(text.contains("BTC-USDT-PERP -> BTCUSDT"), "{text}");
    assert!(text.contains("connections: 1"), "{text}");
}

#[test]
fn symbols_are_split_over_connections_in_the_report() {
    let v = "    symbols: [A-USDT-PERP, B-USDT-PERP, C-USDT-PERP]\n    trades: true";
    let text = check_config(&run(v, &LoadOptions::default()).unwrap());
    assert!(text.contains("connections: 2"), "{text}");
    assert!(text.contains("connection 1: 2 symbols") && text.contains("connection 2: 1 symbols"));
}

#[test]
fn all_errors_come_together() {
    let v = "    symbols: [BTC-USDT-PERP, BTC-USDT-PERP, X-EUR]\n    trades: 1\n    tradez: true\n    bbo: true";
    let e = run(v, &LoadOptions::default()).unwrap_err();
    for frag in [
        "feeds.yaml: venues[0].symbols[1]: duplicate symbol 'BTC-USDT-PERP'",
        "feeds.yaml: venues[0].symbols[2]: symbol 'X-EUR' matches no symbol rule",
        "feeds.yaml: venues[0].trades: expected bool, got int (1)",
        "feeds.yaml: venues[0].tradez: unknown key",
        "feeds.yaml: venues[0].bbo: ABC has no bbo channel",
    ] {
        assert!(e.contains(frag), "{frag}\n{e}");
    }
}

#[test]
fn retired_keys_and_environment_name_the_replacement() {
    let feeds_text = format!("{}processes: [perps]\n", feeds(OK_VENUE));
    let e = load_sources(
        &src("feeds.yaml", &feeds_text),
        &[src("abc.yaml", EXCHANGE)],
        &LoadOptions::default(),
    )
    .unwrap_err()
    .to_string();
    assert!(
        e.contains("feeds.yaml: processes: unknown key (retired: perpetual exchanges"),
        "{e}"
    );

    let env = |k: &str| match k {
        "PERP_VENUES" => Some("deribit,okx".to_string()),
        "QUESTDB_AUTO_FLUSH_MS" => Some("50".to_string()),
        "QUESTDB_FLUSH_MODE" => Some("adaptive".to_string()),
        _ => None,
    };
    let e = run(OK_VENUE, &LoadOptions::from_env(env)).unwrap_err();
    assert!(
        e.contains("environment: PERP_VENUES: retired: list the perpetual exchanges"),
        "{e}"
    );
    assert!(
        e.contains("environment: QUESTDB_AUTO_FLUSH_MS: retired") && e.contains("INGEST_FLUSH")
    );
    assert!(e.contains("environment: QUESTDB_FLUSH_MODE: retired"));
    // empty = not set
    assert!(run(OK_VENUE, &LoadOptions::from_env(|_| Some(String::new()))).is_ok());
}

#[test]
fn ingest_orderbooks_zero_keeps_liquidity() {
    let off = LoadOptions::from_env(|k| (k == "INGEST_ORDERBOOKS").then(|| "0".to_string()));
    let plan = run(OK_VENUE, &off).unwrap();
    assert!(!plan.orderbook_rows);
    let e = &plan.exchanges[0];
    assert!(e.channels.liquidity && e.channels.books.is_some());
    assert!(e.needs_book("BTC-USDT-PERP", plan.orderbook_rows));
    assert!(check_config(&plan).contains("INGEST_ORDERBOOKS=0"));
    let bad = LoadOptions::from_env(|k| (k == "INGEST_ORDERBOOKS").then(|| "maybe".to_string()));
    assert!(
        run(OK_VENUE, &bad)
            .unwrap_err()
            .contains("INGEST_ORDERBOOKS: expected 0 or 1")
    );
    for v in ["false", "no", "off", "OFF"] {
        let o = LoadOptions::from_env(|k| (k == "INGEST_ORDERBOOKS").then(|| v.to_string()));
        assert!(!o.orderbook_rows, "{v}");
    }
}

#[test]
fn duplicate_yaml_key_is_an_error() {
    let e = load_sources(
        &src(
            "feeds.yaml",
            &format!("{}\n    trades: false\n", feeds(OK_VENUE)),
        ),
        &[src("abc.yaml", EXCHANGE)],
        &LoadOptions::default(),
    )
    .unwrap_err()
    .to_string();
    assert!(
        e.contains("feeds.yaml: invalid YAML: duplicate key 'trades'"),
        "{e}"
    );
}

#[test]
fn unreadable_and_non_mapping_files() {
    let missing = Source {
        name: "feeds.yaml".into(),
        text: Err("No such file or directory".into()),
    };
    let e = load_sources(&missing, &[], &LoadOptions::default())
        .unwrap_err()
        .to_string();
    assert_eq!(
        e,
        "feeds.yaml: cannot read the file (No such file or directory)"
    );
    let e = load_sources(&src("feeds.yaml", "- a\n"), &[], &LoadOptions::default())
        .unwrap_err()
        .to_string();
    assert_eq!(e, "feeds.yaml: the file must be a mapping");
}

// ---- the Python reader --------------------------------------------------------------------

fn num(v: &Value) -> Value {
    match v {
        Value::Number(n) => json!(n.as_f64()),
        Value::Array(a) => Value::Array(a.iter().map(num).collect()),
        Value::Object(m) => Value::Object(m.iter().map(|(k, v)| (k.clone(), num(v))).collect()),
        other => other.clone(),
    }
}

fn plan_json(p: &Plan) -> Value {
    let table = |m: &std::collections::BTreeMap<ingest::config::Table, f64>| {
        Value::Object(
            m.iter()
                .map(|(t, v)| (t.as_str().to_string(), json!(v)))
                .collect(),
        )
    };
    let exchanges: Vec<Value> = p
        .exchanges
        .iter()
        .map(|e| {
            let size = |s: &ingest::config::SymbolPlan| match s.contract_size {
                ContractSize::Fixed(f) => json!(f),
                ContractSize::FromInstruments => json!("from_instruments"),
            };
            json!({
                "name": e.name, "display_name": e.display_name, "color": e.color,
                "color_alt": e.color_alt, "docs": e.docs,
                "channels": e.offered.iter().map(|c| c.as_str()).collect::<Vec<_>>(),
                "endpoints": e.connection.endpoints.iter().cloned().collect::<std::collections::BTreeMap<_, _>>(),
                "max_symbols_per_connection": e.connection.max_symbols_per_connection,
                "levels": e.book_facts.levels, "whole_book": e.book_facts.whole_book,
                "stale_after_s": e.stale_after_s,
                "fees_bps": e.fees_bps.iter().cloned().collect::<std::collections::BTreeMap<_, _>>(),
                "overrides_max_age_s": table(&e.max_age_s),
                "trades": e.channels.trades,
                "bbo_conflate_ms": e.channels.bbo.map(|b| b.conflate_ms),
                "books": e.channels.books.as_ref().map(|b| json!({
                    "symbols": b.symbols, "depth": b.depth, "interval_ms": b.interval_ms})),
                "liquidity": e.channels.liquidity,
                "instruments": e.symbols.iter().map(|s| json!({
                    "symbol": s.symbol, "base": s.base, "quote": s.quote, "native": s.native,
                    "contract": s.contract_type.as_str(), "unit": s.size_unit.as_str(),
                    "contract_size": size(s),
                    "dashboards": s.dashboards.iter().map(|d| d.as_str()).collect::<Vec<_>>(),
                })).collect::<Vec<_>>(),
            })
        })
        .collect();
    json!({"stats_seconds": p.stats_seconds, "max_age_s": table(&p.max_age_s), "exchanges": exchanges})
}

/// A python3 that has PyYAML: INGEST_TEST_PYTHON, python3, /usr/bin/python3.
fn python() -> Option<String> {
    let mut candidates = Vec::new();
    candidates.extend(std::env::var("INGEST_TEST_PYTHON").ok());
    candidates.extend(["python3".to_string(), "/usr/bin/python3".to_string()]);
    candidates.into_iter().find(|p| {
        pycmd(p)
            .args(["-c", "import yaml"])
            .output()
            .is_ok_and(|o| o.status.success())
    })
}

fn pycmd(p: &str) -> Command {
    let mut c = Command::new(p);
    if let Ok(extra) = std::env::var("INGEST_TEST_PYTHONPATH") {
        c.env("PYTHONPATH", extra);
    }
    c
}

fn python_reads(py: &str, dir: &Path, xdir: &Path) -> Value {
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/feeds_dump.py");
    let lib = repo().join("data/deephaven/notebooks/lib");
    let out = pycmd(py)
        .arg(&script)
        .arg(&lib)
        .arg(dir)
        .arg(xdir)
        .output()
        .expect("run python");
    assert!(
        out.status.success(),
        "python failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).expect("python output is JSON")
}

#[test]
fn python_reader_agrees_on_every_case() {
    let Some(py) = python() else {
        eprintln!(
            "SKIPPED python_reader_agrees_on_every_case: no python3 with PyYAML found \
             (set INGEST_TEST_PYTHON, and INGEST_TEST_PYTHONPATH for a PyYAML directory)"
        );
        return;
    };
    let mut all = cases("valid");
    all.extend(cases("invalid"));
    let shipped = repo().join("config");
    all.push(("shipped".into(), shipped.clone(), shipped.join("exchanges")));
    let (mut compared, mut rejected) = (0, 0);
    for (name, dir, xdir) in all {
        let theirs = python_reads(&py, &dir, &xdir);
        let ours = load(&dir, Some(&xdir), &LoadOptions::default());
        match (&theirs["ok"], ours) {
            (Value::Null, Err(e)) => {
                let py_errors: Vec<String> = theirs["errors"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|v| v.as_str().unwrap().to_string())
                    .collect();
                // every fragment the testdata expects is in both messages
                let (a, b) = (py_errors.join("\n"), e.to_string());
                if dir.join("expected_error.txt").exists() {
                    for frag in fragments(&dir) {
                        assert!(a.contains(&frag), "{name}: python lacks {frag:?}:\n{a}");
                        assert!(b.contains(&frag), "{name}: rust lacks {frag:?}:\n{b}");
                    }
                }
                rejected += 1;
            }
            (ok, Ok(plan)) if !ok.is_null() => {
                assert_eq!(num(ok), num(&plan_json(&plan)), "{name}: plans differ");
                compared += 1;
            }
            (ok, ours) => panic!(
                "{name}: readers disagree. python ok={} errors={}; rust {:?}",
                !ok.is_null(),
                theirs["errors"],
                ours.map(|_| "ok")
            ),
        }
    }
    eprintln!("python comparison: {compared} plans equal, {rejected} rejections agree");
    assert!(compared >= 3 && rejected >= 11);
}

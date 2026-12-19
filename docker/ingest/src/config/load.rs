//! Loading and validation of `feeds.yaml` + `exchanges/*.yaml` into a [`Plan`].
//!
//! The rules and message fragments are those of the Python reader
//! (`data/deephaven/notebooks/lib/feeds_config.py`); every problem is reported, as
//! `file: key.path: message`. Deliberate differences are listed in `tests/config.rs`.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use super::yaml::{self, Node};
use super::{
    BboSettings, BookFacts, BooksSettings, Channel, ChannelSettings, ConfigError, ConnectionFacts,
    ContractSize, Dashboard, ExchangePlan, Plan, SymbolPlan, Table,
};
use crate::instrument::{ContractType, SizeUnit};

/// How the process environment changes the plan.
#[derive(Clone, Debug)]
pub struct LoadOptions {
    /// `INGEST_ORDERBOOKS` (default on).
    pub orderbook_rows: bool,
    /// Problems of the environment itself (retired variables, a bad value).
    pub env_errors: Vec<String>,
}

impl Default for LoadOptions {
    fn default() -> Self {
        Self {
            orderbook_rows: true,
            env_errors: Vec::new(),
        }
    }
}

const RETIRED_ENV: [(&str, &str); 3] = [
    (
        "QUESTDB_AUTO_FLUSH_MS",
        "retired: the flush interval is INGEST_FLUSH (a duration such as 10ms, or idle)",
    ),
    (
        "QUESTDB_FLUSH_MODE",
        "retired: the flush mode is INGEST_FLUSH (a duration such as 10ms, or idle)",
    ),
    (
        "PERP_VENUES",
        "retired: list the perpetual exchanges and their symbols under venues: in feeds.yaml",
    ),
];

impl LoadOptions {
    /// From an environment lookup (`std::env::var` in the program, a map in tests).
    pub fn from_env(get: impl Fn(&str) -> Option<String>) -> Self {
        let mut o = Self::default();
        for (name, hint) in RETIRED_ENV {
            if get(name).is_some_and(|v| !v.trim().is_empty()) {
                o.env_errors.push(format!("environment: {name}: {hint}"));
            }
        }
        if let Some(v) = get("INGEST_ORDERBOOKS") {
            match v.trim().to_ascii_lowercase().as_str() {
                "" | "1" | "true" | "yes" | "on" => {}
                "0" | "false" | "no" | "off" => o.orderbook_rows = false,
                _ => o.env_errors.push(format!(
                    "environment: INGEST_ORDERBOOKS: expected 0 or 1 (also false, no, off), got {v:?}"
                )),
            }
        }
        o
    }

    pub fn from_process_env() -> Self {
        Self::from_env(|k| std::env::var(k).ok())
    }
}

/// A file of the configuration as read: its name in messages and its text or the read error.
pub struct Source {
    pub name: String,
    pub text: Result<String, String>,
}

fn read(path: &Path, name: String) -> Source {
    let text = std::fs::read_to_string(path).map_err(|e| match e.kind() {
        std::io::ErrorKind::NotFound => "No such file or directory".to_string(),
        std::io::ErrorKind::PermissionDenied => "Permission denied".to_string(),
        _ => e.to_string(),
    });
    Source { name, text }
}

/// Load `<dir>/feeds.yaml` and the exchange files (`exchanges`, default `<dir>/exchanges`).
pub fn load(dir: &Path, exchanges: Option<&Path>, opts: &LoadOptions) -> Result<Plan, ConfigError> {
    let xdir = exchanges.map_or_else(|| dir.join("exchanges"), Path::to_path_buf);
    let mut files: Vec<PathBuf> = std::fs::read_dir(&xdir)
        .map(|rd| {
            rd.filter_map(Result::ok)
                .map(|e| e.path())
                .filter(|p| p.extension().is_some_and(|x| x == "yaml"))
                .collect()
        })
        .unwrap_or_default();
    files.sort();
    let sources: Vec<Source> = files
        .iter()
        .map(|p| {
            read(
                p,
                p.file_name()
                    .map(|n| n.to_string_lossy().into_owned())
                    .unwrap_or_default(),
            )
        })
        .collect();
    let feeds = read(&dir.join("feeds.yaml"), "feeds.yaml".into());
    let mut plan = load_sources(&feeds, &sources, opts)?;
    plan.directory = dir.to_path_buf();
    Ok(plan)
}

/// The same from texts already read; `exchanges` in file name order, names without `exchanges/`.
pub fn load_sources(
    feeds: &Source,
    exchanges: &[Source],
    opts: &LoadOptions,
) -> Result<Plan, ConfigError> {
    let mut errors = opts.env_errors.clone();
    let mut known: Vec<ExchangePlan> = Vec::new();
    let mut rules: BTreeMap<String, Vec<Rule>> = BTreeMap::new();
    for src in exchanges {
        let file = format!("exchanges/{}", src.name);
        let Some(data) = read_yaml(src, &file, &mut errors) else {
            continue;
        };
        if let Some((ex, r)) = exchange(&data, &file, &src.name, &mut errors) {
            rules.insert(ex.name.clone(), r);
            known.retain(|k| k.name != ex.name);
            known.push(ex);
        }
    }
    let plan = feeds_file(feeds, &known, &rules, opts, &mut errors);
    match plan {
        Some(p) if errors.is_empty() => Ok(p),
        _ => Err(ConfigError { errors }),
    }
}

fn read_yaml(src: &Source, file: &str, errors: &mut Vec<String>) -> Option<Vec<(String, Node)>> {
    let text = match &src.text {
        Ok(t) => t,
        Err(e) => {
            errors.push(format!("{file}: cannot read the file ({e})"));
            return None;
        }
    };
    match yaml::parse(text) {
        Ok(Node::Map(m)) => Some(m),
        Ok(_) => {
            errors.push(format!("{file}: the file must be a mapping"));
            None
        }
        Err(e) => {
            errors.push(format!("{file}: invalid YAML: {e}"));
            None
        }
    }
}

// ---- typed access -------------------------------------------------------------------------

const RETIRED_KEYS: [(&str, &str); 6] = [
    (
        "processes",
        "retired: perpetual exchanges are venues like the others, list them under venues:",
    ),
    (
        "defaults.workers",
        "retired: one task per connection, there are no worker processes",
    ),
    (
        "defaults.flush_ms",
        "retired: set INGEST_FLUSH (a duration such as 10ms, or idle)",
    ),
    (
        "defaults.flush_mode",
        "retired: set INGEST_FLUSH (a duration such as 10ms, or idle)",
    ),
    (
        "defaults.max_symbols_per_connection",
        "retired here: set it per venue in feeds.yaml or in exchanges/<name>.yaml",
    ),
    (
        "defaults.books.options",
        "retired: venue options live in exchanges/<name>.yaml",
    ),
];

type Map = [(String, Node)];

struct Checker<'a> {
    data: &'a Map,
    file: &'a str,
    prefix: String,
    used: Vec<&'static str>,
}

impl<'a> Checker<'a> {
    fn new(data: &'a Map, file: &'a str, prefix: String) -> Self {
        Self {
            data,
            file,
            prefix,
            used: Vec::new(),
        }
    }

    fn err(&self, errs: &mut Vec<String>, key: &str, msg: &str) {
        let path = if key.is_empty() {
            self.prefix.trim_end_matches('.').to_string()
        } else {
            format!("{}{key}", self.prefix)
        };
        errs.push(if path.is_empty() {
            format!("{}: {msg}", self.file)
        } else {
            format!("{}: {path}: {msg}", self.file)
        });
    }

    fn raw(&mut self, key: &'static str) -> Option<&'a Node> {
        self.used.push(key);
        self.data.iter().find(|(k, _)| k == key).map(|(_, v)| v)
    }

    fn has(&self, key: &str) -> bool {
        self.data.iter().any(|(k, _)| k == key)
    }

    /// The value, or None (with an error when `required` and missing).
    fn value(
        &mut self,
        key: &'static str,
        required: bool,
        errs: &mut Vec<String>,
    ) -> Option<&'a Node> {
        let v = self.raw(key);
        if v.is_none() && required {
            self.err(errs, key, "missing");
        }
        v
    }

    fn wrong(&self, errs: &mut Vec<String>, key: &str, want: &str, got: &Node) {
        self.err(
            errs,
            key,
            &format!("expected {want}, got {} ({})", got.type_name(), got.repr()),
        );
    }

    fn string(
        &mut self,
        key: &'static str,
        required: bool,
        errs: &mut Vec<String>,
    ) -> Option<String> {
        match self.value(key, required, errs)? {
            Node::Str(s) => Some(s.clone()),
            other => {
                self.wrong(errs, key, "str", other);
                None
            }
        }
    }

    fn boolean(&mut self, key: &'static str, errs: &mut Vec<String>) -> Option<bool> {
        match self.value(key, false, errs)? {
            Node::Bool(b) => Some(*b),
            other => {
                self.wrong(errs, key, "bool", other);
                None
            }
        }
    }

    /// An integer (a float without fraction is accepted: `20.0`).
    fn integer(
        &mut self,
        key: &'static str,
        required: bool,
        errs: &mut Vec<String>,
    ) -> Option<i64> {
        match self.value(key, required, errs)? {
            Node::Int(i) => Some(*i),
            Node::Float(f) if f.fract() == 0.0 && f.abs() < 1e15 => Some(*f as i64),
            other => {
                self.wrong(errs, key, "an integer", other);
                None
            }
        }
    }

    /// An int or float above 0.
    fn positive(
        &mut self,
        key: &'static str,
        required: bool,
        errs: &mut Vec<String>,
    ) -> Option<f64> {
        let node = self.value(key, required, errs)?;
        let v = match node {
            Node::Int(i) => *i as f64,
            Node::Float(f) => *f,
            other => {
                self.wrong(errs, key, "a number", other);
                return None;
            }
        };
        if v.is_nan() || v <= 0.0 {
            self.err(errs, key, &format!("must be > 0, got {}", node.repr()));
            return None;
        }
        Some(v)
    }

    fn list(
        &mut self,
        key: &'static str,
        required: bool,
        errs: &mut Vec<String>,
    ) -> Option<&'a [Node]> {
        match self.value(key, required, errs)? {
            Node::Seq(v) => Some(v),
            other => {
                self.wrong(errs, key, "a list", other);
                None
            }
        }
    }

    /// A list of integers in `1..=max`.
    fn ints(&mut self, key: &'static str, max: i64, errs: &mut Vec<String>) -> Vec<u32> {
        let mut out = Vec::new();
        for (n, item) in self
            .list(key, false, errs)
            .unwrap_or(&[])
            .iter()
            .enumerate()
        {
            let k = format!("{key}[{n}]");
            match item {
                Node::Int(i) if (1..=max).contains(i) => out.push(*i as u32),
                Node::Int(i) => self.err(errs, &k, &format!("must be 1..={max}, got {i}")),
                other => self.err(
                    errs,
                    &k,
                    &format!(
                        "expected an integer, got {} ({})",
                        other.type_name(),
                        other.repr()
                    ),
                ),
            }
        }
        out
    }

    fn strings(
        &mut self,
        key: &'static str,
        allowed: Option<&[&str]>,
        required: bool,
        errs: &mut Vec<String>,
    ) -> Vec<String> {
        let mut out = Vec::new();
        for (n, item) in self
            .list(key, required, errs)
            .unwrap_or(&[])
            .iter()
            .enumerate()
        {
            let k = format!("{key}[{n}]");
            match item {
                Node::Str(s) => match allowed {
                    Some(a) if !a.contains(&s.as_str()) => {
                        self.err(errs, &k, &format!("'{s}' is not one of {}", a.join(", ")));
                    }
                    _ => out.push(s.clone()),
                },
                other => self.err(
                    errs,
                    &k,
                    &format!(
                        "expected a string, got {} ({})",
                        other.type_name(),
                        other.repr()
                    ),
                ),
            }
        }
        out
    }

    /// A nested mapping; absent or of the wrong type gives an empty one.
    fn sub(&mut self, key: &'static str, required: bool, errs: &mut Vec<String>) -> Checker<'a> {
        let data: &'a Map = match self.value(key, required, errs) {
            Some(Node::Map(m)) => m,
            Some(other) => {
                self.wrong(errs, key, "dict", other);
                &[]
            }
            None => &[],
        };
        Checker::new(data, self.file, format!("{}{key}.", self.prefix))
    }

    fn finish(&self, errs: &mut Vec<String>) {
        for (key, _) in self.data {
            if self.used.contains(&key.as_str()) {
                continue;
            }
            let full = format!("{}{key}", self.prefix);
            let hint = RETIRED_KEYS
                .iter()
                .find(|(k, _)| *k == full && self.file == "feeds.yaml");
            match hint {
                Some((_, h)) => self.err(errs, key, &format!("unknown key ({h})")),
                None => self.err(errs, key, "unknown key"),
            }
        }
    }
}

fn nonneg(c: &Checker<'_>, key: &str, v: i64, errs: &mut Vec<String>) -> Option<u32> {
    let r = u32::try_from(v).ok();
    if r.is_none() {
        c.err(errs, key, &format!("must be >= 0, got {v}"));
    }
    r
}

// ---- exchange files -----------------------------------------------------------------------

#[derive(Clone, Copy, PartialEq)]
enum Case {
    None,
    Lower,
    Upper,
}

#[derive(Clone)]
struct Rule {
    pattern: String,
    native: String,
    quote: String,
    contract: ContractType,
    unit: SizeUnit,
    size: ContractSize,
    case: Case,
}

/// The first placeholder in `text` that is not `{base}` or `{quote}`.
fn bad_placeholder(text: &str) -> Option<String> {
    let mut rest = text;
    while let Some(i) = rest.find('{') {
        let tail = &rest[i + 1..];
        let end = tail.find('}')?;
        let word = &tail[..end];
        let is_word = !word.is_empty() && word.chars().all(|c| c.is_alphanumeric() || c == '_');
        if is_word && word != "base" && word != "quote" {
            return Some(word.to_string());
        }
        rest = &tail[end + 1..];
    }
    None
}

fn rule(raw: &Node, c: &Checker<'_>, n: usize, errs: &mut Vec<String>) -> Option<Rule> {
    let key = format!("symbols[{n}]");
    let Node::Map(m) = raw else {
        c.err(
            errs,
            &key,
            &format!("expected a mapping, got {}", raw.type_name()),
        );
        return None;
    };
    let mut r = Checker::new(m, c.file, format!("{}{key}.", c.prefix));
    let pattern = r.string("match", true, errs);
    let native = r.string("native", true, errs);
    let quote = r.string("quote", true, errs);
    let contract = r.string("contract", true, errs);
    let unit = r.string("unit", true, errs);
    let size = match r.raw("contract_size") {
        None => Some(ContractSize::Fixed(1.0)),
        Some(Node::Str(s)) if s == "from_instruments" => Some(ContractSize::FromInstruments),
        Some(Node::Str(s)) => {
            r.err(
                errs,
                "contract_size",
                &format!("'{s}' must be a number or from_instruments"),
            );
            None
        }
        Some(Node::Int(i)) => Some(ContractSize::Fixed(*i as f64)),
        Some(Node::Float(f)) => Some(ContractSize::Fixed(*f)),
        Some(other) => {
            r.wrong(errs, "contract_size", "a number or from_instruments", other);
            None
        }
    };
    let case = r.string("native_case", false, errs).unwrap_or_default();
    r.finish(errs);
    let contract_t = match contract.as_deref() {
        Some("spot") => Some(ContractType::Spot),
        Some("linear") => Some(ContractType::Linear),
        Some("inverse") => Some(ContractType::Inverse),
        Some(other) => {
            r.err(
                errs,
                "contract",
                &format!("'{other}' is not one of spot, linear, inverse"),
            );
            return None;
        }
        None => None,
    };
    let unit_t = match unit.as_deref() {
        Some("BASE") => Some(SizeUnit::Base),
        Some("USD") => Some(SizeUnit::Usd),
        Some("CONTRACTS") => Some(SizeUnit::Contracts),
        Some(other) => {
            r.err(
                errs,
                "unit",
                &format!("'{other}' is not one of BASE, USD, CONTRACTS"),
            );
            return None;
        }
        None => None,
    };
    let case_t = match case.as_str() {
        "" => Case::None,
        "lower" => Case::Lower,
        "upper" => Case::Upper,
        other => {
            r.err(
                errs,
                "native_case",
                &format!("'{other}' is not one of lower, upper"),
            );
            return None;
        }
    };
    let size = size?;
    if let ContractSize::Fixed(f) = size
        && !(f.is_finite() && f > 0.0)
    {
        r.err(errs, "contract_size", &format!("must be > 0, got {f}"));
        return None;
    }
    let (pattern, native, quote) = (pattern?, native?, quote?);
    for (key, text) in [("match", &pattern), ("native", &native)] {
        if let Some(bad) = bad_placeholder(text) {
            r.err(
                errs,
                key,
                &format!("unknown placeholder {{{bad}}} (only {{base}} and {{quote}})"),
            );
            return None;
        }
    }
    if !pattern.contains("{base}") {
        r.err(errs, "match", "must contain {base}");
        return None;
    }
    Some(Rule {
        pattern,
        native,
        quote,
        contract: contract_t?,
        unit: unit_t?,
        size,
        case: case_t,
    })
}

const CHANNEL_NAMES: [&str; 4] = ["trades", "bbo", "books", "liquidity"];

fn exchange(
    data: &Map,
    file: &str,
    file_name: &str,
    errors: &mut Vec<String>,
) -> Option<(ExchangePlan, Vec<Rule>)> {
    let n0 = errors.len();
    let mut c = Checker::new(data, file, String::new());
    let name = c.string("exchange", true, errors);
    let display = c.string("display_name", true, errors);
    let color = c.string("color", true, errors);
    let color_alt = c
        .string("color_alt", false, errors)
        .or_else(|| color.clone());
    let docs = c.string("docs", true, errors);
    let offered: Vec<Channel> = c
        .strings("channels", Some(&CHANNEL_NAMES), true, errors)
        .iter()
        .filter_map(|s| Channel::ALL.into_iter().find(|c| c.as_str() == s))
        .collect();

    let mut cc = c.sub("connection", true, errors);
    let mut endpoints: Vec<(String, String)> = Vec::new();
    match cc.value("endpoints", true, errors) {
        Some(Node::Map(m)) => {
            if m.is_empty() {
                cc.err(errors, "endpoints", "at least one endpoint");
            }
            for (k, v) in m {
                match v {
                    Node::Str(u) if u.starts_with("wss://") || u.starts_with("ws://") => {
                        endpoints.push((k.clone(), u.clone()));
                    }
                    _ => {
                        cc.err(
                            errors,
                            &format!("endpoints.{k}"),
                            "expected a ws:// or wss:// URL",
                        );
                    }
                }
            }
        }
        Some(other) => cc.wrong(errors, "endpoints", "dict", other),
        None => {}
    }
    let per_conn = cc.integer("max_symbols_per_connection", true, errors);
    if per_conn.is_some_and(|p| p < 1) {
        cc.err(errors, "max_symbols_per_connection", "must be >= 1");
    }
    let mps = cc.positive("messages_per_second", false, errors);
    let mpm = cc.positive("messages_per_minute", false, errors);
    let sph = cc.positive("subscribes_per_hour", false, errors);
    let ping = cc.positive("ping_interval_s", false, errors);
    let heartbeat = cc.positive("heartbeat_interval_s", false, errors);
    let silence = cc.positive("silence_timeout_s", true, errors);
    cc.finish(errors);

    let mut ic = c.sub("instruments", false, errors);
    let url = ic.string("url", !ic.data.is_empty(), errors);
    ic.finish(errors);

    let mut rules = Vec::new();
    let raw_rules = c.list("symbols", true, errors).unwrap_or(&[]);
    if c.has("symbols") && raw_rules.is_empty() {
        c.err(errors, "symbols", "at least one rule");
    }
    for (n, raw) in raw_rules.iter().enumerate() {
        if let Some(r) = rule(raw, &c, n, errors) {
            rules.push(r);
        }
    }
    let keys: Vec<String> = rules
        .iter()
        .map(|r| r.pattern.replace("{quote}", &r.quote))
        .collect();
    let mut dup: Vec<&String> = keys
        .iter()
        .filter(|k| keys.iter().filter(|x| x == k).count() > 1)
        .collect();
    dup.sort();
    dup.dedup();
    for k in dup {
        c.err(errors, "symbols", &format!("two rules match '{k}'"));
    }

    let mut bc = c.sub("books", false, errors);
    let levels = bc.integer("levels", false, errors);
    if let Some(v) = levels.filter(|v| *v < 1) {
        bc.err(errors, "levels", &format!("must be >= 1, got {v}"));
    }
    let whole = bc.boolean("whole_book", errors).unwrap_or(false);
    let note = bc.string("note", false, errors).unwrap_or_default();
    let depths = bc.ints("depths", i64::from(u32::MAX), errors);
    let sig_figs: Vec<u8> = bc
        .ints("aggregated_sig_figs", 255, errors)
        .iter()
        .map(|v| *v as u8)
        .collect();
    bc.finish(errors);

    let mut dc = c.sub("dashboard", false, errors);
    let stale = dc.positive("stale_after_s", false, errors).unwrap_or(15.0);
    let no_data = dc.string("no_data_note", false, errors).unwrap_or_default();
    dc.finish(errors);

    let mut hc = c.sub("health", false, errors);
    let mut ac = hc.sub("max_age_s", false, errors);
    let mut ages = BTreeMap::new();
    for t in Table::ALL {
        if let Some(v) = ac.positive(t.as_str(), false, errors) {
            ages.insert(t, v);
        }
    }
    ac.finish(errors);
    hc.finish(errors);

    let fc = c.sub("fees_bps", false, errors);
    let mut fees = Vec::new();
    for (k, v) in fc.data {
        let x = match v {
            Node::Int(i) => *i as f64,
            Node::Float(f) => *f,
            other => {
                fc.wrong(errors, k, "a number", other);
                continue;
            }
        };
        if x < 0.0 || x.is_nan() {
            fc.err(errors, k, &format!("must be >= 0, got {}", v.repr()));
        } else {
            fees.push((k.clone(), x));
        }
    }
    c.finish(errors);

    if let Some(n) = &name {
        let expected = file_name
            .strip_suffix(".yaml")
            .unwrap_or(file_name)
            .to_uppercase();
        if *n != expected {
            c.err(
                errors,
                "exchange",
                &format!("'{n}' does not match the file name {file_name}"),
            );
        }
    }
    if errors.len() > n0 {
        return None;
    }
    let plan = ExchangePlan {
        name: name?,
        display_name: display?,
        color: color?,
        color_alt: color_alt?,
        docs: docs?,
        offered,
        connection: ConnectionFacts {
            endpoints,
            max_symbols_per_connection: usize::try_from(per_conn?).ok()?,
            messages_per_second: mps,
            messages_per_minute: mpm,
            subscribes_per_hour: sph,
            ping_interval_s: ping,
            heartbeat_interval_s: heartbeat,
            silence_timeout_s: silence?,
            instruments_url: url,
        },
        book_facts: BookFacts {
            levels: levels.and_then(|l| u32::try_from(l).ok()),
            whole_book: whole,
            note,
            depths,
            aggregated_sig_figs: sig_figs,
        },
        stale_after_s: stale,
        no_data_note: no_data,
        max_age_s: ages,
        fees_bps: fees,
        channels: ChannelSettings {
            trades: false,
            bbo: None,
            books: None,
            liquidity: false,
        },
        symbols: Vec::new(),
    };
    Some((plan, rules))
}

// ---- feeds.yaml ---------------------------------------------------------------------------

fn is_base(s: &str) -> bool {
    !s.is_empty()
        && s.chars()
            .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit())
}

/// `{base}` of `symbol` under the rule's pattern (Python: fullmatch with `[A-Z0-9]+`).
fn match_rule(rule: &Rule, symbol: &str) -> Option<String> {
    let pat = rule.pattern.replace("{quote}", &rule.quote);
    let (pre, post) = pat.split_once("{base}")?;
    let mid = symbol.strip_prefix(pre)?.strip_suffix(post)?;
    is_base(mid).then(|| mid.to_string())
}

fn symbol_entry(
    ex: &ExchangePlan,
    rules: &[Rule],
    entry: &Node,
    c: &Checker<'_>,
    k: usize,
    errs: &mut Vec<String>,
) -> Option<SymbolPlan> {
    let key = format!("symbols[{k}]");
    let owned;
    let map: &Map = match entry {
        Node::Str(s) => {
            owned = [("symbol".to_string(), Node::Str(s.clone()))];
            &owned
        }
        Node::Map(m) => m,
        other => {
            c.err(
                errs,
                &key,
                &format!("expected a symbol or a mapping, got {}", other.type_name()),
            );
            return None;
        }
    };
    let mut s = Checker::new(map, c.file, format!("{}{key}.", c.prefix));
    let symbol = s.string("symbol", true, errs);
    let native = s.string("native", false, errs);
    let size = s.positive("contract_size", false, errs);
    let dashboards: Vec<Dashboard> = s
        .strings(
            "dashboards",
            Some(&["crossarb", "perps", "spot"]),
            false,
            errs,
        )
        .iter()
        .filter_map(|d| Dashboard::ALL.into_iter().find(|x| x.as_str() == d))
        .collect();
    s.finish(errs);
    let symbol = symbol?;
    for r in rules {
        let Some(base) = match_rule(r, &symbol) else {
            continue;
        };
        let nat = match &native {
            Some(n) => n.clone(),
            None => {
                let n = r
                    .native
                    .replace("{base}", &base)
                    .replace("{quote}", &r.quote);
                match r.case {
                    Case::Lower => n.to_lowercase(),
                    Case::Upper => n.to_uppercase(),
                    Case::None => n,
                }
            }
        };
        return Some(SymbolPlan {
            exchange: ex.name.clone(),
            symbol,
            base,
            quote: r.quote.clone(),
            native: nat,
            contract_type: r.contract,
            size_unit: r.unit,
            contract_size: size.map_or(r.size, ContractSize::Fixed),
            dashboards,
        });
    }
    c.err(
        errs,
        &key,
        &format!(
            "symbol '{symbol}' matches no symbol rule of exchanges/{}.yaml",
            ex.name.to_lowercase()
        ),
    );
    None
}

#[derive(Default)]
struct Defaults {
    depth: Option<u32>,
    interval_ms: Option<u32>,
    conflate_ms: Option<u32>,
}

fn feeds_file(
    feeds: &Source,
    known: &[ExchangePlan],
    rules: &BTreeMap<String, Vec<Rule>>,
    opts: &LoadOptions,
    errors: &mut Vec<String>,
) -> Option<Plan> {
    let file = "feeds.yaml";
    let data = read_yaml(feeds, file, errors)?;
    let mut c = Checker::new(&data, file, String::new());
    let mut dc = c.sub("defaults", false, errors);
    let mut d = Defaults::default();
    let mut bd = dc.sub("books", false, errors);
    d.depth = bd
        .integer("depth", false, errors)
        .and_then(|v| nonneg(&bd, "depth", v, errors));
    d.interval_ms = bd
        .integer("interval_ms", false, errors)
        .and_then(|v| nonneg(&bd, "interval_ms", v, errors));
    bd.finish(errors);
    let mut bb = dc.sub("bbo", false, errors);
    d.conflate_ms = bb
        .integer("conflate_ms", false, errors)
        .and_then(|v| nonneg(&bb, "conflate_ms", v, errors));
    bb.finish(errors);
    let stats = dc.positive("stats_seconds", false, errors).unwrap_or(10.0);
    let mut hc = dc.sub("health", false, errors);
    let mut ac = hc.sub("max_age_s", false, errors);
    let mut ages = BTreeMap::new();
    for t in Table::ALL {
        if let Some(v) = ac.positive(t.as_str(), true, errors) {
            ages.insert(t, v);
        }
    }
    ac.finish(errors);
    hc.finish(errors);
    dc.finish(errors);
    let raw_venues = c.list("venues", true, errors).unwrap_or(&[]);
    c.finish(errors);

    let mut exchanges: Vec<ExchangePlan> = Vec::new();
    for (n, raw) in raw_venues.iter().enumerate() {
        let Some(v) = venue(raw, n, known, rules, &d, errors) else {
            continue;
        };
        if exchanges.iter().any(|e| e.name == v.name) {
            errors.push(format!(
                "{file}: venues[{n}].exchange: duplicate exchange '{}'",
                v.name
            ));
            continue;
        }
        exchanges.push(v);
    }
    Some(Plan {
        directory: PathBuf::new(),
        stats_seconds: stats,
        max_age_s: ages,
        orderbook_rows: opts.orderbook_rows,
        exchanges,
    })
}

/// `true` / a mapping switch a channel on; `false` or absent off.
fn switch<'a>(
    c: &mut Checker<'a>,
    key: &'static str,
    want: &str,
    errs: &mut Vec<String>,
) -> Option<&'a Map> {
    match c.raw(key) {
        None | Some(Node::Bool(false)) => None,
        Some(Node::Bool(true)) => Some(&[]),
        Some(Node::Map(m)) => Some(m),
        Some(other) => {
            c.wrong(errs, key, want, other);
            None
        }
    }
}

fn venue(
    raw: &Node,
    n: usize,
    known: &[ExchangePlan],
    rules: &BTreeMap<String, Vec<Rule>>,
    d: &Defaults,
    errs: &mut Vec<String>,
) -> Option<ExchangePlan> {
    let file = "feeds.yaml";
    let Node::Map(m) = raw else {
        errs.push(format!(
            "{file}: venues[{n}]: expected a mapping, got {}",
            raw.type_name()
        ));
        return None;
    };
    let mut c = Checker::new(m, file, format!("venues[{n}]."));
    let name = c.string("exchange", true, errs);
    let ex = name
        .as_ref()
        .and_then(|nm| known.iter().find(|e| e.name == *nm));
    if let (Some(nm), None) = (&name, ex) {
        c.err(
            errs,
            "exchange",
            &format!(
                "unknown exchange '{nm}' (no exchanges/{}.yaml)",
                nm.to_lowercase()
            ),
        );
    }
    let symbols_raw = c.list("symbols", true, errs);
    let trades = c.boolean("trades", errs).unwrap_or(false);
    let bbo_raw = switch(&mut c, "bbo", "true, false or {conflate_ms: N}", errs);
    let books_raw = switch(&mut c, "books", "true, false or a mapping", errs);
    let liquidity = c.boolean("liquidity", errs).unwrap_or(false);
    let per_conn = c.integer("max_symbols_per_connection", false, errs);
    c.finish(errs);
    let ex = ex?;
    let mut out = ex.clone();
    let rl = rules.get(&ex.name).map_or(&[][..], Vec::as_slice);
    if let Some(p) = per_conn {
        match usize::try_from(p) {
            Ok(p) if p >= 1 => out.connection.max_symbols_per_connection = p,
            _ => c.err(errs, "max_symbols_per_connection", "must be >= 1"),
        }
    }
    let symbols_raw = symbols_raw.unwrap_or(&[]);
    if c.has("symbols") && symbols_raw.is_empty() {
        c.err(errs, "symbols", "at least one symbol");
    }
    for (k, entry) in symbols_raw.iter().enumerate() {
        let Some(inst) = symbol_entry(ex, rl, entry, &c, k, errs) else {
            continue;
        };
        if out.symbols.iter().any(|s| s.symbol == inst.symbol) {
            c.err(
                errs,
                &format!("symbols[{k}]"),
                &format!("duplicate symbol '{}'", inst.symbol),
            );
            continue;
        }
        out.symbols.push(inst);
    }
    for (on, ch) in [
        (trades, Channel::Trades),
        (liquidity, Channel::Liquidity),
        (bbo_raw.is_some(), Channel::Bbo),
        (books_raw.is_some(), Channel::Books),
    ] {
        if on && !ex.offered.contains(&ch) {
            c.err(
                errs,
                ch.as_str(),
                &format!("{} has no {} channel", ex.name, ch.as_str()),
            );
        }
    }
    if liquidity && out.symbols.iter().any(|s| !s.is_perp()) {
        c.err(
            errs,
            "liquidity",
            "only perpetual contracts have liquidity rows",
        );
    }
    out.channels.trades = trades;
    out.channels.liquidity = liquidity;
    if let Some(m) = bbo_raw {
        let mut b = Checker::new(m, file, format!("venues[{n}].bbo."));
        let ms = b
            .integer("conflate_ms", false, errs)
            .and_then(|v| nonneg(&b, "conflate_ms", v, errs))
            .or(d.conflate_ms)
            .unwrap_or(0);
        b.finish(errs);
        out.channels.bbo = Some(BboSettings { conflate_ms: ms });
    }
    if let Some(m) = books_raw {
        let mut b = Checker::new(m, file, format!("venues[{n}].books."));
        let depth = match b.integer("depth", false, errs) {
            Some(v) if v >= 1 => u32::try_from(v).ok(),
            Some(v) => {
                b.err(errs, "depth", &format!("must be >= 1, got {v}"));
                None
            }
            None => None,
        };
        let interval = b
            .integer("interval_ms", false, errs)
            .and_then(|v| nonneg(&b, "interval_ms", v, errs));
        let subset = b.strings("symbols", None, false, errs);
        b.finish(errs);
        for (k, s) in subset.iter().enumerate() {
            if !out.symbols.iter().any(|x| x.symbol == *s) {
                b.err(
                    errs,
                    &format!("symbols[{k}]"),
                    &format!("'{s}' is not in symbols"),
                );
            }
        }
        let mut uniq = subset.clone();
        uniq.sort();
        uniq.dedup();
        if uniq.len() != subset.len() {
            b.err(errs, "symbols", "duplicate symbol");
        }
        let symbols = if subset.is_empty() {
            out.symbols.iter().map(|s| s.symbol.clone()).collect()
        } else {
            subset
        };
        out.channels.books = Some(BooksSettings {
            symbols,
            depth: depth.or(d.depth).unwrap_or(20),
            interval_ms: interval.or(d.interval_ms).unwrap_or(50),
        });
    }
    Some(out)
}

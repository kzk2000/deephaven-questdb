//! Shared code is venue-agnostic: no exchange name in a string literal of `decimal`, `events`, `book`
//! or `derive`. Venue differences are parameters (integrity rule, `Config`, `PipelineConfig`).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

const NAMES: [&str; 8] = [
    "COINBASE",
    "BITSTAMP",
    "KRAKEN",
    "DERIBIT",
    "OKX",
    "BINANCE",
    "BYBIT",
    "HYPERLIQUID",
];

fn rust_files(dir: &std::path::Path, out: &mut Vec<std::path::PathBuf>) {
    for entry in std::fs::read_dir(dir).unwrap() {
        let path = entry.unwrap().path();
        if path.is_dir() {
            rust_files(&path, out);
        } else if path.extension().is_some_and(|e| e == "rs") {
            out.push(path);
        }
    }
}

#[test]
fn no_exchange_name_in_a_string_literal() {
    let src = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
    let mut files = Vec::new();
    for module in ["book", "derive"] {
        rust_files(&src.join(module), &mut files);
    }
    files.push(src.join("decimal.rs"));
    files.push(src.join("events.rs"));
    for file in files {
        let text = std::fs::read_to_string(&file).unwrap();
        // tests inside a source file may name venues
        let code = text.split("#[cfg(test)]").next().unwrap();
        for (n, line) in code.lines().enumerate() {
            let line = line.trim_start();
            if line.starts_with("//") {
                continue;
            }
            let upper = line.to_uppercase();
            for name in NAMES {
                if upper.contains(name) && line.contains('"') {
                    panic!(
                        "{}:{}: exchange name {name} in code: {line}",
                        file.display(),
                        n + 1
                    );
                }
            }
        }
    }
}

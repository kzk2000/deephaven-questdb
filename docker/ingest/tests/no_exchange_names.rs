//! Shared code is venue-agnostic: no exchange name in a string literal anywhere in `src/` except `venues/`. Venue
//! differences are parameters (integrity rule, `Config`, `PipelineConfig`). The names are those of the exchange
//! files `config/exchanges/*.yaml` (the file name, upper case, and its first `_` segment: `BINANCE`).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::panic)]

use std::path::{Path, PathBuf};

fn repo() -> PathBuf {
    if let Ok(r) = std::env::var("INGEST_REPO_ROOT") {
        return PathBuf::from(r);
    }
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

/// Upper-case exchange names from `config/exchanges/*.yaml`.
fn names() -> Vec<String> {
    let dir = repo().join("config/exchanges");
    let mut names = Vec::new();
    for entry in std::fs::read_dir(&dir).unwrap_or_else(|e| panic!("{}: {e}", dir.display())) {
        let path = entry.unwrap().path();
        if path.extension().is_some_and(|e| e == "yaml") {
            let stem = path.file_stem().unwrap().to_string_lossy().to_uppercase();
            names.push(stem.split('_').next().unwrap().to_string());
            names.push(stem);
        }
    }
    names.sort();
    names.dedup();
    names
}

fn rust_files(dir: &Path, out: &mut Vec<PathBuf>) {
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
    let names = names();
    assert!(names.len() >= 8, "exchange files found: {names:?}");
    let src = Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
    let mut files = Vec::new();
    rust_files(&src, &mut files);
    files.retain(|f| !f.starts_with(src.join("venues")));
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
            for name in &names {
                if upper.contains(name.as_str()) && line.contains('"') {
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

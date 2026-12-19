//! The service as a process: a stop request while QuestDB is still away.

#![allow(clippy::expect_used)]

use std::io::{BufRead, BufReader};
use std::process::{Command, Stdio};

#[test]
fn sigterm_while_waiting_for_questdb_ends_the_service_cleanly() {
    let root = std::env::var("INGEST_REPO_ROOT")
        .unwrap_or_else(|_| concat!(env!("CARGO_MANIFEST_DIR"), "/../..").into());
    let mut service = Command::new(env!("CARGO_BIN_EXE_ingest"))
        .arg("run")
        .env("FEEDS_CONFIG_DIR", format!("{root}/config"))
        .env("QUESTDB_HOST", "127.0.0.1")
        .env("QUESTDB_PORT", "1") // nothing listens there
        .env("RUST_LOG", "info")
        .stderr(Stdio::piped())
        .spawn()
        .expect("start");
    let mut log = BufReader::new(service.stderr.take().expect("stderr")).lines();
    assert!(
        log.by_ref()
            .map_while(Result::ok)
            .any(|l| l.contains("next try in")),
        "it retries while QuestDB is away"
    );
    let killed = Command::new("kill")
        .arg(service.id().to_string())
        .status()
        .expect("kill");
    assert!(killed.success());
    // exit code 0, not "killed by signal 15" (None)
    assert_eq!(service.wait().expect("wait").code(), Some(0));
}

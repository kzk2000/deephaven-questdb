//! `ingest run` (default) | `ingest check-config [dir] [--online]` | `ingest healthcheck`

use ingest::app::{self, Env};
use ingest::venues::Registry;
use std::path::PathBuf;
use std::process::ExitCode;

fn main() -> ExitCode {
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).init();
    let args: Vec<String> = std::env::args().skip(1).collect();
    let command = args.first().map_or("run", String::as_str);
    let env = match Env::from_process() {
        Ok(e) => e,
        Err(e) => {
            eprintln!("{e}");
            return ExitCode::from(2);
        }
    };
    let registry = Registry::builtin();
    let code = match command {
        "run" => app::run(&env, &registry),
        "healthcheck" => app::healthcheck(&env),
        "check-config" => {
            let online = args.iter().any(|a| a == "--online");
            let dir = args
                .iter()
                .skip(1)
                .find(|a| !a.starts_with("--"))
                .map_or_else(|| env.config_dir.clone(), PathBuf::from);
            app::check_config(&env, &dir, online, &registry)
        }
        other => {
            eprintln!(
                "unknown command {other:?}; use run, check-config [dir] [--online] or healthcheck"
            );
            2
        }
    };
    ExitCode::from(u8::try_from(code).unwrap_or(1))
}

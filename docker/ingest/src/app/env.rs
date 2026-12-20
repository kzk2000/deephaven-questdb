//! The process environment; the variables are listed in `docker/ingest/README.md`.

use crate::config::LoadOptions;
use crate::schema::Settings;
use crate::writer::FlushPolicy;
use std::path::PathBuf;

#[derive(Clone, Debug)]
pub struct Env {
    pub host: String,
    pub port: u16,
    pub token: Option<String>,
    pub sf_dir: PathBuf,
    pub config_dir: PathBuf,
    pub flush: FlushPolicy,
    /// A file the service refreshes every few seconds; `healthcheck` reads it.
    pub health_file: PathBuf,
    pub load: LoadOptions,
    pub settings: Settings,
}

impl Env {
    pub fn from_lookup(get: impl Fn(&str) -> Option<String> + Copy) -> Result<Self, String> {
        let text = |name: &str, default: &str| {
            get(name)
                .filter(|v| !v.trim().is_empty())
                .unwrap_or_else(|| default.to_owned())
        };
        let port = text("QUESTDB_PORT", "9000");
        let port = port
            .trim()
            .parse::<u16>()
            .map_err(|_| format!("environment: QUESTDB_PORT: not a port: {port:?}"))?;
        let flush = text("INGEST_FLUSH", "10ms")
            .parse::<FlushPolicy>()
            .map_err(|e| format!("environment: INGEST_FLUSH: {e}"))?;
        let settings = Settings::from_lookup(get).map_err(|e| format!("environment: {e}"))?;
        Ok(Self {
            host: text("QUESTDB_HOST", "questdb"),
            port,
            token: get("QUESTDB_TOKEN").filter(|v| !v.trim().is_empty()),
            sf_dir: text("QUESTDB_SF_DIR", "/var/spool/qdb").into(),
            config_dir: text("FEEDS_CONFIG_DIR", "/config").into(),
            flush,
            health_file: text("INGEST_HEALTH_FILE", "/tmp/ingest.health").into(),
            load: LoadOptions::from_env(get),
            settings,
        })
    }

    pub fn from_process() -> Result<Self, String> {
        Self::from_lookup(|k| std::env::var(k).ok())
    }

    /// `host:port` of QuestDB's HTTP and QWP port.
    pub fn addr(&self) -> String {
        format!("{}:{}", self.host, self.port)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn env(pairs: &[(&str, &str)]) -> Result<Env, String> {
        let map: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| ((*k).into(), (*v).into()))
            .collect();
        Env::from_lookup(|k| map.get(k).cloned())
    }

    #[test]
    fn defaults() {
        let e = env(&[]).expect("defaults");
        assert_eq!(e.addr(), "questdb:9000");
        assert_eq!(e.flush, FlushPolicy::default());
        assert_eq!(e.config_dir, PathBuf::from("/config"));
        assert_eq!(e.sf_dir, PathBuf::from("/var/spool/qdb"));
        assert!(e.token.is_none());
    }

    #[test]
    fn values_are_read_and_bad_ones_named() {
        let e = env(&[
            ("QUESTDB_HOST", "h"),
            ("QUESTDB_PORT", "1234"),
            ("INGEST_FLUSH", "idle"),
            ("QUESTDB_TOKEN", "t"),
        ])
        .expect("env");
        assert_eq!(
            (e.addr().as_str(), e.flush, e.token.as_deref()),
            ("h:1234", FlushPolicy::WhenIdle, Some("t"))
        );
        assert!(env(&[("QUESTDB_PORT", "x")]).is_err_and(|m| m.contains("QUESTDB_PORT")));
        assert!(env(&[("INGEST_FLUSH", "fast")]).is_err_and(|m| m.contains("INGEST_FLUSH")));
    }

    #[test]
    fn retired_variables_fail_with_the_replacement() {
        let e = env(&[("PERP_VENUES", "okx")]).expect("env");
        assert!(e.load.env_errors.iter().any(|m| m.contains("PERP_VENUES")));
    }
}

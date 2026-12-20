//! Everything the writer can be tuned with, in one place.

use std::fmt;
use std::path::PathBuf;
use std::str::FromStr;
use std::time::Duration;

/// When buffered rows are published to the spool (one WAL commit per table per frame on the server).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FlushPolicy {
    /// Take everything queued, publish, repeat: batches form by themselves under load, an idle row goes out at once.
    WhenIdle,
    /// Adaptive: the first row after a quiet interval goes out at once, later rows at most one flush per interval.
    Interval(Duration),
}

impl Default for FlushPolicy {
    fn default() -> Self {
        Self::Interval(Duration::from_millis(10))
    }
}

impl FromStr for FlushPolicy {
    type Err = String;

    /// `idle`, or a number of milliseconds (`25`, `25ms`).
    fn from_str(s: &str) -> Result<Self, String> {
        let s = s.trim().to_lowercase();
        if s == "idle" {
            return Ok(Self::WhenIdle);
        }
        let digits = s.strip_suffix("ms").unwrap_or(&s);
        match digits.trim().parse::<u64>() {
            Ok(ms) if ms > 0 => Ok(Self::Interval(Duration::from_millis(ms))),
            _ => Err(format!(
                "flush policy {s:?}: expected `idle` or a number of milliseconds like `10ms`"
            )),
        }
    }
}

impl fmt::Display for FlushPolicy {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::WhenIdle => f.write_str("idle"),
            Self::Interval(d) => write!(f, "{}ms", d.as_millis()),
        }
    }
}

#[derive(Clone, Debug)]
pub struct Config {
    /// QuestDB `host:port` (HTTP and QWP share it).
    pub addr: String,
    pub token: Option<String>,
    /// Store-and-forward spool: published frames survive a kill of this process here.
    pub sf_dir: PathBuf,
    /// Stable per process: the spool slot is named after it.
    pub sender_id: String,
    pub flush: FlushPolicy,
    /// Rows the feeds may have queued; beyond it new rows are dropped and counted as `discarded`.
    pub queue_capacity: usize,
    /// Rows stamped but not yet in the spool (QuestDB down, sender being replaced); beyond it the queue backs up.
    pub max_pending: usize,
    /// Trade ids remembered per instrument.
    pub guard_per_instrument: usize,
    /// Start: bound of each wait (spool confirmed, WAL applied).
    pub start_wait: Duration,
    /// Start: trades of the last hours seed the replay guard, at most this many per instrument.
    pub seed_hours: u32,
    pub seed_per_instrument: u32,
    /// Sender replacement after a terminal rejection or a stall: first and longest wait.
    pub rebuild_backoff: (Duration, Duration),
    /// Longest wait before replacing a sender after a refused or lost connection (a terminal rejection waits up to
    /// `rebuild_backoff.1`).
    pub connect_backoff_max: Duration,
    /// Largest size of the spool on disk. When QuestDB stays away until it is full, publishing fails after
    /// `sf_append_deadline` (30 s), rows wait in the batch, then the queue, then are dropped and counted `discarded`.
    pub spool_max_bytes: u64,
    /// How long one connect may block the writer thread (the sender cannot connect in the background).
    pub connect_budget: Duration,
    /// Poll for acknowledgements this often while frames are unacknowledged, and this often when idle.
    pub ack_poll: Duration,
    pub idle_poll: Duration,
    /// Frames outstanding and no acknowledgement for this long: ask whether QuestDB answers at all
    /// ([`Connector::responds`](super::wire::Connector::responds)). If it does, the connection is dead and the sender
    /// is replaced; if it does not, QuestDB is hung and the sender stays, so that frames keep going to the spool.
    pub stall_timeout: Duration,
    /// The question is asked at most this often (it runs on the writer thread and blocks for up to a second).
    pub probe_every: Duration,
    /// Shutdown: how long to wait for the last acknowledgements.
    pub close_timeout: Duration,
    /// Shutdown: the whole stop is abandoned after this (the compose grace period is 30 s).
    pub stop_timeout: Duration,
}

impl Config {
    pub fn new(
        addr: impl Into<String>,
        sf_dir: impl Into<PathBuf>,
        sender_id: impl Into<String>,
    ) -> Self {
        Self {
            addr: addr.into(),
            token: None,
            sf_dir: sf_dir.into(),
            sender_id: sender_id.into(),
            flush: FlushPolicy::default(),
            queue_capacity: 65_536,
            max_pending: 100_000,
            guard_per_instrument: 20_000,
            start_wait: Duration::from_secs(60),
            seed_hours: 6,
            seed_per_instrument: 20_000,
            rebuild_backoff: (Duration::from_secs(1), Duration::from_secs(60)),
            connect_backoff_max: Duration::from_secs(5),
            spool_max_bytes: 2 << 30,
            connect_budget: Duration::from_secs(2),
            ack_poll: Duration::from_millis(10),
            idle_poll: Duration::from_millis(200),
            stall_timeout: Duration::from_secs(30),
            probe_every: Duration::from_secs(5),
            close_timeout: Duration::from_secs(5),
            stop_timeout: Duration::from_secs(20),
        }
    }

    /// The QWP connection string. `qwp_ws_progress=manual` means no background thread: the writer thread drives
    /// the sender itself and sleeps while idle (the background runner wakes up to 20,000 times a second).
    pub fn qwp_conf(&self) -> String {
        let mut conf = format!(
            "ws::addr={};qwp_ws_progress=manual;sf_dir={};sender_id={};sf_durability=memory;sf_max_total_bytes={};\
             reconnect_max_duration_millis={};reconnect_initial_backoff_millis=50;reconnect_max_backoff_millis=250;\
             connect_timeout=1000;",
            self.addr,
            self.sf_dir.display(),
            self.sender_id,
            self.spool_max_bytes,
            self.connect_budget.as_millis()
        );
        if let Some(token) = &self.token {
            conf.push_str(&format!("token={token};"));
        }
        conf
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flush_policy_parses_and_prints() {
        assert_eq!("idle".parse(), Ok(FlushPolicy::WhenIdle));
        assert_eq!(
            "25".parse(),
            Ok(FlushPolicy::Interval(Duration::from_millis(25)))
        );
        assert_eq!(
            "50ms".parse(),
            Ok(FlushPolicy::Interval(Duration::from_millis(50)))
        );
        assert!("0".parse::<FlushPolicy>().is_err());
        assert!("fast".parse::<FlushPolicy>().is_err());
        assert_eq!(
            FlushPolicy::Interval(Duration::from_millis(10)).to_string(),
            "10ms"
        );
        assert_eq!(FlushPolicy::WhenIdle.to_string(), "idle");
    }

    #[test]
    fn conf_selects_manual_progress_and_the_spool() {
        let mut c = Config::new("questdb:9000", "/var/spool/qdb", "ingest-writer");
        let conf = c.qwp_conf();
        assert!(conf.starts_with("ws::addr=questdb:9000;qwp_ws_progress=manual;"));
        assert!(conf.contains("sf_dir=/var/spool/qdb;sender_id=ingest-writer;"));
        assert!(!conf.contains("token="));
        c.token = Some("abc".into());
        assert!(c.qwp_conf().ends_with("token=abc;"));
    }
}

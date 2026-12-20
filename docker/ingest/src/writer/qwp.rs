//! The real connection: the QuestDB QWP sender in manual progress mode.
//!
//! Manual mode has no runner thread (the background one wakes 20,000 times a second when idle); the writer thread
//! calls [`Wire::drive`]. One call sends at most one frame and reads what has arrived. While the connection is down
//! a call sleeps one reconnect backoff (at most about 375 ms with our settings) and returns, so the caller serves its
//! queue between calls. `flush` itself never waits for the network: it writes the frame to the spool.
//!
//! One thing can still block a `drive` call: the sender's socket is blocking with a write timeout of 30 s that
//! the connection string cannot change (`request_timeout` needs the client's HTTP feature), so a QuestDB that stops
//! reading while the socket's send buffer is full stalls the writer thread for up to that long, once; the write then
//! fails and the sender reconnects. Rows queue meanwhile (queue capacity, then `discarded`).

use super::config::Config;
use super::reserve::{Reserve, ReserveFile, is_full};
use super::wire::{Connector, Stamped, Wire, WireError, WireStatus};
use crate::instrument::Instrument;
use questdb::ErrorCode;
use questdb::ingress::{Buffer, QwpWsErrorPolicy, Sender};
use std::time::{Duration, Instant};

/// Map a client error to what the writer decides on.
pub fn classify(err: &questdb::Error) -> WireError {
    if let Some(r) = err.qwp_ws_rejection()
        && r.applied_policy == QwpWsErrorPolicy::Terminal
    {
        return WireError::Terminal(err.msg().to_string());
    }
    match err.code() {
        ErrorCode::BatchTooLarge => WireError::TooLarge(err.msg().to_string()),
        _ => WireError::Other(err.msg().to_string()),
    }
}

pub struct QwpWire {
    sender: Sender,
    buf: Buffer,
    cap: usize,
    marker: bool,
}

impl QwpWire {
    fn new(sender: Sender) -> Self {
        let buf = sender.new_buffer();
        let cap = sender.effective_frame_cap().map_or(1 << 20, |(c, _)| c);
        Self {
            sender,
            buf,
            cap,
            marker: false,
        }
    }

    /// Log rejections the sender reports; a terminal one also fails the next call.
    fn drain_diagnostics(&mut self) {
        while let Ok(Some(e)) = self.sender.poll_qwp_ws_error() {
            log::warn!(
                "QuestDB rejected frames {}..={}: {:?} ({:?}): {}",
                e.from_fsn,
                e.to_fsn,
                e.category,
                e.applied_policy,
                e.message.as_deref().unwrap_or("")
            );
        }
    }
}

impl Wire for QwpWire {
    fn frame_cap(&self) -> usize {
        self.cap
    }

    fn frame_len(&self) -> usize {
        self.buf.len()
    }

    fn frame_rows(&self) -> usize {
        self.buf.row_count()
    }

    fn append(&mut self, instrument: &Instrument, row: &Stamped) -> Result<(), WireError> {
        self.buf.set_marker().map_err(|e| classify(&e))?;
        self.marker = true;
        super::encode::encode(&mut self.buf, instrument, row).map_err(|e| {
            let _ = self.buf.rewind_to_marker();
            self.marker = false;
            classify(&e)
        })
    }

    fn rewind_row(&mut self) {
        if self.marker {
            let _ = self.buf.rewind_to_marker();
            self.marker = false;
        }
    }

    fn publish(&mut self) -> Result<(), WireError> {
        self.marker = false;
        let result = self.sender.flush(&mut self.buf).map_err(|e| classify(&e));
        if let Ok((cap, _)) = self.sender.effective_frame_cap() {
            self.cap = cap;
        }
        result
    }

    fn clear_frame(&mut self) {
        self.buf.clear();
        self.marker = false;
    }

    fn drive(&mut self) -> Result<bool, WireError> {
        let result = self.sender.drive_once().map_err(|e| classify(&e));
        self.drain_diagnostics();
        result
    }

    fn status(&self) -> WireStatus {
        let totals = self.sender.qwp_ws_totals().unwrap_or_default();
        WireStatus {
            published: self.sender.published_fsn().ok().flatten(),
            acked: self.sender.acked_fsn().ok().flatten(),
            reconnect_attempts: totals.reconnect_attempts,
            reconnects: totals.reconnects_succeeded,
            resent: totals.frames_replayed,
            rejections: totals.server_errors,
        }
    }

    fn settle(&mut self, timeout: Duration) -> bool {
        let end = Instant::now() + timeout;
        loop {
            match self.drive() {
                Ok(true) => continue,
                Ok(false) => {}
                Err(_) => return false,
            }
            if self.status().unacked() == 0 {
                return true;
            }
            if Instant::now() >= end {
                return false;
            }
            std::thread::sleep(Duration::from_millis(2));
        }
    }
}

/// Opens QWP connections for a [`Config`].
pub struct QwpConnector {
    conf: String,
    addr: String,
    token: Option<String>,
    sf_dir: std::path::PathBuf,
    reserve: Reserve<ReserveFile>,
    http: ureq::Agent,
}

/// How long the question "does QuestDB answer" waits: it runs on the writer thread.
const ANSWER_TIMEOUT: Duration = Duration::from_millis(1_000);

impl QwpConnector {
    pub fn new(config: &Config) -> Self {
        Self {
            conf: config.qwp_conf(),
            addr: config.addr.clone(),
            token: config.token.clone(),
            http: ureq::Agent::config_builder()
                .timeout_global(Some(ANSWER_TIMEOUT))
                .http_status_as_error(false)
                .build()
                .into(),
            sf_dir: config.sf_dir.clone(),
            reserve: Reserve::new(ReserveFile::new(&config.sf_dir)),
        }
    }
}

impl Connector for QwpConnector {
    fn connect(&mut self) -> Result<Box<dyn Wire>, WireError> {
        std::fs::create_dir_all(&self.sf_dir).map_err(|e| {
            WireError::Other(format!("spool directory {}: {e}", self.sf_dir.display()))
        })?;
        let open = || -> Result<Box<dyn Wire>, WireError> {
            let sender = Sender::from_conf(&self.conf).map_err(|e| classify(&e))?;
            Ok(Box::new(QwpWire::new(sender)))
        };
        let (http, addr, token) = (&self.http, &self.addr, &self.token);
        self.reserve
            .connect(open, is_full, || answers(http, addr, token.as_deref()))
    }

    fn responds(&mut self) -> bool {
        answers(&self.http, &self.addr, self.token.as_deref())
    }
}

/// Whether QuestDB answers `SELECT 1` over HTTP within [`ANSWER_TIMEOUT`]; any status counts as an answer. A QuestDB
/// that is paused (`docker pause`, a long stall) still accepts TCP connections, so a connect proves nothing.
fn answers(http: &ureq::Agent, addr: &str, token: Option<&str>) -> bool {
    let mut request = http
        .get(format!("http://{addr}/exec"))
        .query("query", "SELECT 1");
    if let Some(token) = token {
        request = request.header("Authorization", format!("Bearer {token}"));
    }
    request.call().is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn errors_are_classified_by_code() {
        let big = questdb::Error::new(ErrorCode::BatchTooLarge, "frame 5 MiB");
        assert!(matches!(classify(&big), WireError::TooLarge(_)));
        let other = questdb::Error::new(ErrorCode::SocketError, "closed");
        assert!(matches!(classify(&other), WireError::Other(m) if m == "closed"));
    }
}

//! What the writer needs from a QWP connection, so the batching, splitting and recovery logic runs without a server.

use crate::instrument::Instrument;
use crate::rows::{Nanos, Row};
use std::fmt;

/// A row with the stamp the writer gave it.
#[derive(Clone, Debug, PartialEq)]
pub struct Stamped {
    pub stamp: Nanos,
    pub row: Row,
}

#[derive(Debug)]
pub enum WireError {
    /// QuestDB refused the data for good (schema mismatch): this connection fails every later frame of every
    /// table, also after the cause is fixed. Replace the sender; the spool replays.
    Terminal(String),
    /// The frame exceeds what the connection accepts.
    TooLarge(String),
    /// Anything else (a closed socket, a full spool): the connection is replaced.
    Other(String),
}

impl fmt::Display for WireError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Terminal(m) => write!(f, "rejected for good: {m}"),
            Self::TooLarge(m) => write!(f, "frame too large: {m}"),
            Self::Other(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for WireError {}

/// Counters and positions of a connection; the writer derives its state and stall detection from them.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct WireStatus {
    /// Newest frame in the spool.
    pub published: Option<u64>,
    /// Newest frame QuestDB acknowledged (committed to the WAL, or rejected and dropped).
    pub acked: Option<u64>,
    pub reconnect_attempts: u64,
    pub reconnects: u64,
    pub resent: u64,
    pub rejections: u64,
}

impl WireStatus {
    /// Frames published and not acknowledged.
    pub fn unacked(&self) -> u64 {
        match (self.published, self.acked) {
            (Some(p), Some(a)) => p.saturating_sub(a),
            (Some(p), None) => p + 1,
            _ => 0,
        }
    }
}

/// One connection with one open frame.
pub trait Wire: Send {
    /// Largest frame the connection accepts; may change after a reconnect.
    fn frame_cap(&self) -> usize;
    /// Size hint of the open frame, in bytes.
    fn frame_len(&self) -> usize;
    fn frame_rows(&self) -> usize;
    /// Add a row to the open frame.
    fn append(&mut self, instrument: &Instrument, row: &Stamped) -> Result<(), WireError>;
    /// Take the row appended last out of the open frame again.
    fn rewind_row(&mut self);
    /// Publish the open frame to the spool; on error the rows stay in the frame.
    fn publish(&mut self) -> Result<(), WireError>;
    /// Throw the open frame away.
    fn clear_frame(&mut self);
    /// One step of progress: send a frame, read acknowledgements. `Ok(true)` means it did something. May sleep a
    /// reconnect backoff (up to a few hundred milliseconds) when the connection is down.
    fn drive(&mut self) -> Result<bool, WireError>;
    fn status(&self) -> WireStatus;
    /// Wait until everything published is acknowledged, at most `timeout`. True when it is.
    fn settle(&mut self, timeout: std::time::Duration) -> bool;
}

/// Opens connections: the first one, and each replacement.
pub trait Connector: Send {
    fn connect(&mut self) -> Result<Box<dyn Wire>, WireError>;

    /// Whether QuestDB answers a trivial HTTP request now (it blocks for at most about a second). False: it is
    /// paused, hung or away, which is not the same as a connection that died. A QuestDB that is merely paused still
    /// accepts TCP connections, so a connect says nothing.
    fn responds(&mut self) -> bool {
        true
    }
}

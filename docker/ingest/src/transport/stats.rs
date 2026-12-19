//! What one connection counts, read by the stats reporter from another thread.

use super::backoff::Rng;
use crate::instrument::InstrumentId;
use crate::rows::Nanos;
use crate::venues::Streams;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicI64, AtomicU8, AtomicU64, Ordering::Relaxed};

/// Where a connection is in its life.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum LinkState {
    Connecting = 0,
    /// Socket open, no live data yet.
    Subscribing = 1,
    Live = 2,
    /// Waiting before the next connect.
    Backoff = 3,
    Stopped = 4,
}

impl LinkState {
    pub fn name(self) -> &'static str {
        match self {
            Self::Connecting => "connecting",
            Self::Subscribing => "subscribing",
            Self::Live => "live",
            Self::Backoff => "backoff",
            Self::Stopped => "stopped",
        }
    }

    fn from_u8(v: u8) -> Self {
        match v {
            0 => Self::Connecting,
            1 => Self::Subscribing,
            2 => Self::Live,
            3 => Self::Backoff,
            _ => Self::Stopped,
        }
    }
}

/// Fixed-size uniform sample of a stream of values (Algorithm R), for percentiles.
#[derive(Debug)]
pub struct Reservoir {
    values: Vec<f64>,
    seen: u64,
    rng: Rng,
}

const RESERVOIR: usize = 2048;

impl Reservoir {
    pub fn new(seed: u64) -> Self {
        Self {
            values: Vec::new(),
            seen: 0,
            rng: Rng::new(seed),
        }
    }

    pub fn push(&mut self, v: f64) {
        self.seen += 1;
        if self.values.len() < RESERVOIR {
            self.values.push(v);
        } else {
            let j = (self.rng.next_u64() % self.seen) as usize;
            if let Some(slot) = self.values.get_mut(j) {
                *slot = v;
            }
        }
    }

    /// The sample, emptied: for merging the samples of several connections.
    pub fn take_values(&mut self) -> Vec<f64> {
        self.seen = 0;
        std::mem::take(&mut self.values)
    }

    /// Percentiles `qs` (each in `[0, 1]`) of the sample; empties it, so each report covers its own interval.
    pub fn take_percentiles(&mut self, qs: &[f64]) -> Vec<Option<f64>> {
        let mut v = std::mem::take(&mut self.values);
        self.seen = 0;
        v.sort_by(f64::total_cmp);
        qs.iter()
            .map(|q| {
                v.get(((v.len().max(1) - 1) as f64 * q).round() as usize)
                    .copied()
            })
            .collect()
    }
}

/// Per instrument of the connection: did the venue confirm, did data come.
#[derive(Debug, Default)]
pub struct SymbolStat {
    /// Bit per `Stream` the venue confirmed.
    pub subscribed: AtomicU8,
    pub refused: AtomicBool,
    pub events: AtomicU64,
    pub last_event_ns: AtomicI64,
}

/// Counters of one connection. Written by its task, read by anyone.
#[derive(Debug)]
pub struct ConnStats {
    pub exchange: String,
    pub endpoint: String,
    /// Streams this connection carries (union over its members).
    pub streams: Streams,
    pub symbols: Vec<(InstrumentId, SymbolStat)>,
    state: AtomicU8,
    pub frames: AtomicU64,
    pub malformed: AtomicU64,
    pub reconnects: AtomicU64,
    /// Books that became invalid and were resubscribed.
    pub book_errors: AtomicU64,
    pub refused: AtomicU64,
    /// Rows handed to the writer per table: trades, orderbooks, bbo, perps_liquidity.
    pub rows: [AtomicU64; 4],
    /// Events handed to the pipelines: trades, quotes, book snapshots and deltas.
    pub events: [AtomicU64; 3],
    /// Receipt time of the last live event (trade, quote, delta, heartbeat); 0 = none yet.
    pub last_live_ns: AtomicI64,
    /// Receipt - exchange time in ms, trades and book messages.
    pub delay_ms: Mutex<Reservoir>,
    /// How late the connection's timer fired, ms.
    pub lag_ms: Mutex<Reservoir>,
    pub last_error: Mutex<String>,
}

impl ConnStats {
    pub fn new(exchange: &str, endpoint: &str, streams: Streams, ids: &[InstrumentId]) -> Self {
        Self {
            exchange: exchange.into(),
            endpoint: endpoint.into(),
            streams,
            symbols: ids.iter().map(|id| (*id, SymbolStat::default())).collect(),
            state: AtomicU8::new(LinkState::Connecting as u8),
            frames: 0.into(),
            malformed: 0.into(),
            reconnects: 0.into(),
            book_errors: 0.into(),
            refused: 0.into(),
            rows: Default::default(),
            events: Default::default(),
            last_live_ns: 0.into(),
            delay_ms: Mutex::new(Reservoir::new(1)),
            lag_ms: Mutex::new(Reservoir::new(2)),
            last_error: Mutex::new(String::new()),
        }
    }

    pub fn state(&self) -> LinkState {
        LinkState::from_u8(self.state.load(Relaxed))
    }

    pub fn set_state(&self, s: LinkState) {
        self.state.store(s as u8, Relaxed);
    }

    pub fn error(&self, text: &str) {
        if let Ok(mut e) = self.last_error.lock() {
            text.clone_into(&mut e);
        }
    }

    pub fn delay(&self, ms: f64) {
        if let Ok(mut r) = self.delay_ms.lock() {
            r.push(ms);
        }
    }

    pub fn lag(&self, ms: f64) {
        if let Ok(mut r) = self.lag_ms.lock() {
            r.push(ms);
        }
    }

    /// Seconds since the last live event, or `None` before the first.
    pub fn live_age_s(&self, now: Nanos) -> Option<f64> {
        let last = self.last_live_ns.load(Relaxed);
        (last > 0).then(|| (now - last).max(0) as f64 / 1e9)
    }

    pub fn symbol(&self, id: InstrumentId) -> Option<&SymbolStat> {
        self.symbols.iter().find(|(i, _)| *i == id).map(|(_, s)| s)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reservoir_percentiles_and_reset() {
        let mut r = Reservoir::new(5);
        for i in 0..10_000 {
            r.push(f64::from(i % 100));
        }
        let p = r.take_percentiles(&[0.5, 0.99]);
        assert!((p[0].unwrap_or(-1.0) - 50.0).abs() < 8.0, "{p:?}");
        assert!(p[1].unwrap_or(0.0) > 90.0);
        assert_eq!(r.take_percentiles(&[0.5]), [None]);
    }
}

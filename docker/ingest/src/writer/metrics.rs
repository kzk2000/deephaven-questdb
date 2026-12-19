//! Counters the writer keeps, readable from any thread (the stats reporter, tests).

use crate::rows::{Nanos, RowData};
use std::sync::atomic::{AtomicI64, AtomicU8, AtomicU64, Ordering::Relaxed};

/// The four market data tables, as the writer counts them.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Channel {
    Trades,
    Orderbooks,
    Bbo,
    Liquidity,
}

impl Channel {
    pub const ALL: [Channel; 4] = [Self::Trades, Self::Orderbooks, Self::Bbo, Self::Liquidity];

    pub fn of(data: &RowData) -> Self {
        match data {
            RowData::Trade(_) => Self::Trades,
            RowData::Book(_) => Self::Orderbooks,
            RowData::Quote(_) => Self::Bbo,
            RowData::Liquidity(_) => Self::Liquidity,
        }
    }

    /// The table the rows go to.
    pub fn table(self) -> &'static str {
        match self {
            Self::Trades => "trades",
            Self::Orderbooks => "orderbooks",
            Self::Bbo => "bbo",
            Self::Liquidity => "perps_liquidity",
        }
    }

    fn index(self) -> usize {
        self as usize
    }
}

/// What the writer is doing with its connection.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum State {
    /// Spool, WAL and guards are being prepared; no row is accepted yet.
    Starting,
    Live,
    /// The connection to QuestDB is down and being retried; rows go to the spool.
    Reconnecting,
    /// QuestDB rejected a frame for good (schema mismatch); the sender is replaced with backoff.
    Rejected,
    Stopped,
}

impl State {
    pub fn name(self) -> &'static str {
        match self {
            Self::Starting => "starting",
            Self::Live => "live",
            Self::Reconnecting => "reconnecting",
            Self::Rejected => "rejected",
            Self::Stopped => "stopped",
        }
    }

    fn from_u8(v: u8) -> Self {
        match v {
            0 => Self::Starting,
            1 => Self::Live,
            2 => Self::Reconnecting,
            3 => Self::Rejected,
            _ => Self::Stopped,
        }
    }
}

#[derive(Default)]
struct PerChannel {
    accepted: AtomicU64,
    discarded: AtomicU64,
    skipped: AtomicU64,
    unsendable: AtomicU64,
    last_accept: AtomicI64,
}

/// Shared by the writer thread (which counts) and everyone who reads.
#[derive(Default)]
pub struct Metrics {
    channels: [PerChannel; 4],
    state: AtomicU8,
    queued: AtomicI64,
    pending: AtomicU64,
    frames: AtomicU64,
    flush_errors: AtomicU64,
    rejections: AtomicU64,
    terminals: AtomicU64,
    rebuilds: AtomicU64,
    stalls: AtomicU64,
    reconnects: AtomicU64,
    resent: AtomicU64,
    unacked: AtomicU64,
    published: AtomicU64,
}

impl Metrics {
    fn ch(&self, c: Channel) -> &PerChannel {
        &self.channels[c.index()]
    }

    // -- writes ----------------------------------------------------------------------------------------------
    pub fn accepted(&self, c: Channel, at: Nanos) {
        self.ch(c).accepted.fetch_add(1, Relaxed);
        self.ch(c).last_accept.store(at, Relaxed);
    }
    /// A row the feeds could not queue because the queue was full.
    pub fn discarded(&self, c: Channel) {
        self.ch(c).discarded.fetch_add(1, Relaxed);
    }
    /// A trade dropped by the replay guard.
    pub fn skipped(&self, c: Channel) {
        self.ch(c).skipped.fetch_add(1, Relaxed);
    }
    /// A row that cannot be sent: it does not fit a frame on its own, or its instrument or encoding is invalid.
    pub fn unsendable(&self, c: Channel) {
        self.ch(c).unsendable.fetch_add(1, Relaxed);
    }
    pub fn set_state(&self, s: State) {
        self.state.store(s as u8, Relaxed);
    }
    pub fn queue_in(&self) {
        self.queued.fetch_add(1, Relaxed);
    }
    pub fn queue_out(&self) {
        self.queued.fetch_sub(1, Relaxed);
    }
    pub fn set_pending(&self, n: usize) {
        self.pending.store(n as u64, Relaxed);
    }
    pub fn frame(&self) {
        self.frames.fetch_add(1, Relaxed);
    }
    /// Rows now in the spool.
    pub fn published(&self, rows: usize) {
        self.published.fetch_add(rows as u64, Relaxed);
    }
    pub fn flush_error(&self) {
        self.flush_errors.fetch_add(1, Relaxed);
    }
    pub fn terminal(&self) {
        self.terminals.fetch_add(1, Relaxed);
    }
    pub fn rebuild(&self) {
        self.rebuilds.fetch_add(1, Relaxed);
    }
    pub fn stall(&self) {
        self.stalls.fetch_add(1, Relaxed);
    }
    /// Lifetime totals of the current sender, added to the ones of the senders before it.
    pub fn set_wire_totals(&self, rejections: u64, reconnects: u64, resent: u64, unacked: u64) {
        self.rejections.store(rejections, Relaxed);
        self.reconnects.store(reconnects, Relaxed);
        self.resent.store(resent, Relaxed);
        self.unacked.store(unacked, Relaxed);
    }

    // -- reads -----------------------------------------------------------------------------------------------
    pub fn state(&self) -> State {
        State::from_u8(self.state.load(Relaxed))
    }

    pub fn snapshot(&self) -> Snapshot {
        let per = |c: Channel| {
            let m = self.ch(c);
            ChannelSnapshot {
                accepted: m.accepted.load(Relaxed),
                discarded: m.discarded.load(Relaxed),
                skipped: m.skipped.load(Relaxed),
                unsendable: m.unsendable.load(Relaxed),
                last_accept: m.last_accept.load(Relaxed),
            }
        };
        Snapshot {
            channels: Channel::ALL.map(per),
            state: self.state(),
            queued: self.queued.load(Relaxed).max(0) as u64,
            pending: self.pending.load(Relaxed),
            frames: self.frames.load(Relaxed),
            flush_errors: self.flush_errors.load(Relaxed),
            rejections: self.rejections.load(Relaxed),
            terminals: self.terminals.load(Relaxed),
            rebuilds: self.rebuilds.load(Relaxed),
            stalls: self.stalls.load(Relaxed),
            reconnects: self.reconnects.load(Relaxed),
            resent: self.resent.load(Relaxed),
            unacked: self.unacked.load(Relaxed),
            published: self.published.load(Relaxed),
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ChannelSnapshot {
    pub accepted: u64,
    pub discarded: u64,
    pub skipped: u64,
    pub unsendable: u64,
    /// Stamp of the newest accepted row, 0 if none.
    pub last_accept: Nanos,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Snapshot {
    channels: [ChannelSnapshot; 4],
    pub state: State,
    /// Rows in the queue between the feeds and the writer thread.
    pub queued: u64,
    /// Rows stamped but not yet in the spool.
    pub pending: u64,
    pub frames: u64,
    pub flush_errors: u64,
    /// Server rejections, any policy (sender totals).
    pub rejections: u64,
    /// Terminal rejections: each replaced the sender.
    pub terminals: u64,
    pub rebuilds: u64,
    pub stalls: u64,
    /// Successful reconnects of the sender, plus replacements.
    pub reconnects: u64,
    /// Frames sent again after a reconnect.
    pub resent: u64,
    /// Frames published but not yet acknowledged.
    pub unacked: u64,
    /// Rows published to the spool (they survive a kill of this process).
    pub published: u64,
}

impl Snapshot {
    pub fn channel(&self, c: Channel) -> ChannelSnapshot {
        self.channels[c as usize]
    }

    pub fn discarded(&self) -> u64 {
        self.channels.iter().map(|c| c.discarded).sum()
    }
}

impl Default for Snapshot {
    fn default() -> Self {
        Metrics::default().snapshot()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn counters_are_per_channel() {
        let m = Metrics::default();
        m.accepted(Channel::Trades, 5);
        m.accepted(Channel::Trades, 9);
        m.discarded(Channel::Bbo);
        m.skipped(Channel::Trades);
        let s = m.snapshot();
        assert_eq!(s.channel(Channel::Trades).accepted, 2);
        assert_eq!(s.channel(Channel::Trades).last_accept, 9);
        assert_eq!(s.channel(Channel::Bbo).discarded, 1);
        assert_eq!(s.discarded(), 1);
        assert_eq!(s.channel(Channel::Orderbooks), ChannelSnapshot::default());
    }

    #[test]
    fn state_round_trips() {
        let m = Metrics::default();
        assert_eq!(m.state(), State::Starting);
        for s in [
            State::Live,
            State::Reconnecting,
            State::Rejected,
            State::Stopped,
        ] {
            m.set_state(s);
            assert_eq!(m.state(), s);
        }
        assert_eq!(State::Rejected.name(), "rejected");
    }

    #[test]
    fn queue_depth_never_reads_negative() {
        let m = Metrics::default();
        m.queue_out();
        assert_eq!(m.snapshot().queued, 0);
    }
}

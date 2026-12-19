//! The clock, injectable so tests control time.
//!
//! The writer stamps rows from a [`Clock`]; production uses [`SystemClock`], tests use
//! [`ManualClock`] and move time by hand.

use crate::rows::Nanos;
use std::sync::Arc;
use std::sync::atomic::{AtomicI64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

/// Wall clock in nanoseconds since the Unix epoch.
pub trait Clock: Send + Sync + 'static {
    fn now_ns(&self) -> Nanos;
}

/// The host clock.
#[derive(Clone, Copy, Debug, Default)]
pub struct SystemClock;

impl Clock for SystemClock {
    fn now_ns(&self) -> Nanos {
        // A clock before 1970 reads as 0; the writer's `previous + 1` rule still keeps stamps rising.
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |d| d.as_nanos() as Nanos)
    }
}

/// A clock that only moves when told to. Cloning shares the same time.
#[derive(Clone, Debug, Default)]
pub struct ManualClock(Arc<AtomicI64>);

impl ManualClock {
    pub fn new(start: Nanos) -> Self {
        Self(Arc::new(AtomicI64::new(start)))
    }

    pub fn set(&self, ns: Nanos) {
        self.0.store(ns, Ordering::SeqCst);
    }

    pub fn advance(&self, ns: Nanos) {
        self.0.fetch_add(ns, Ordering::SeqCst);
    }
}

impl Clock for ManualClock {
    fn now_ns(&self) -> Nanos {
        self.0.load(Ordering::SeqCst)
    }
}

/// Shared clock handle as the modules pass it around.
pub type SharedClock = Arc<dyn Clock>;

/// The production clock as a [`SharedClock`].
pub fn system() -> SharedClock {
    Arc::new(SystemClock)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn manual_clock_moves_only_when_told() {
        let c = ManualClock::new(10);
        let shared = c.clone();
        assert_eq!(shared.now_ns(), 10);
        c.advance(5);
        assert_eq!(shared.now_ns(), 15);
        c.set(3);
        assert_eq!(shared.now_ns(), 3);
    }

    #[test]
    fn system_clock_is_after_2020() {
        assert!(SystemClock.now_ns() > 1_577_836_800_000_000_000);
    }
}

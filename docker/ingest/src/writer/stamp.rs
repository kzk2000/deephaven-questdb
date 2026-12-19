//! The designated timestamp: one strictly increasing counter for all four tables.

use crate::rows::Nanos;
use crate::time::SharedClock;

/// `max(now, previous + 1)`, taken when a row is appended, so append order is stamp order. A host clock that is
/// behind the newest stored stamp (after a restart, a clock step) never puts new rows below `max(timestamp)`.
pub struct Stamper {
    clock: SharedClock,
    last: Nanos,
}

impl Stamper {
    pub fn new(clock: SharedClock) -> Self {
        Self { clock, last: 0 }
    }

    pub fn stamp(&mut self) -> Nanos {
        let now = self.clock.now_ns();
        self.last = if now > self.last { now } else { self.last + 1 };
        self.last
    }

    /// Start above a stamp already stored: the next stamp is at least `newest + 1`.
    pub fn seed(&mut self, newest: Nanos) {
        self.last = self.last.max(newest);
    }

    pub fn last(&self) -> Nanos {
        self.last
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::time::ManualClock;
    use std::sync::Arc;

    #[test]
    fn stamps_follow_the_clock_and_never_repeat() {
        let clock = ManualClock::new(1000);
        let mut s = Stamper::new(Arc::new(clock.clone()));
        assert_eq!(s.stamp(), 1000);
        assert_eq!(s.stamp(), 1001, "same instant: previous + 1");
        assert_eq!(s.stamp(), 1002);
        clock.advance(500);
        assert_eq!(s.stamp(), 1500);
    }

    #[test]
    fn a_clock_that_steps_back_keeps_stamps_rising() {
        let clock = ManualClock::new(10_000);
        let mut s = Stamper::new(Arc::new(clock.clone()));
        let a = s.stamp();
        clock.set(5_000);
        let b = s.stamp();
        let c = s.stamp();
        assert!(a < b && b < c);
    }

    #[test]
    fn seed_lifts_the_start_above_stored_stamps() {
        let clock = ManualClock::new(100);
        let mut s = Stamper::new(Arc::new(clock));
        s.seed(5_000);
        assert_eq!(s.stamp(), 5_001);
        s.seed(10); // a lower seed never lowers it
        assert_eq!(s.stamp(), 5_002);
    }
}

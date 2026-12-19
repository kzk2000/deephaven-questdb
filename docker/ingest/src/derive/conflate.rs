//! Time conflation: at most one write per interval, the newest state is never lost.
//!
//! The first update after a quiet interval is written at once. Updates inside the interval only mark
//! the key pending; the owner writes the latest state when [`Conflator::due`] has passed. The caller
//! waits for that time instead of polling a timer, and passes the current time in.

use crate::rows::Nanos;

#[derive(Clone, Debug, Default)]
pub struct Conflator {
    interval: Nanos,
    last_write: Option<Nanos>,
    pending: bool,
    replaced: u64,
}

impl Conflator {
    /// `interval` 0 writes every update.
    pub fn new(interval: Nanos) -> Self {
        Self {
            interval: interval.max(0),
            ..Self::default()
        }
    }

    /// An update arrived at `now`: true = write now, false = held until [`Self::due`]. A `now` before the
    /// last write (the clock was set back) counts as an open interval, so nothing stalls.
    pub fn offer(&mut self, now: Nanos) -> bool {
        let open = self
            .last_write
            .is_none_or(|last| now < last || now - last >= self.interval);
        if open {
            self.last_write = Some(now);
            self.pending = false;
            true
        } else {
            if self.pending {
                self.replaced += 1;
            }
            self.pending = true;
            false
        }
    }

    /// When the held state should be written, if any. After a clock step back (`now` before the last
    /// write) it is due at once.
    pub fn due(&self, now: Nanos) -> Option<Nanos> {
        if !self.pending {
            return None;
        }
        match self.last_write {
            Some(last) if now >= last => Some(last + self.interval),
            Some(_) => Some(now),
            None => Some(0),
        }
    }

    /// True once if a held state is due at `now`: write the newest state.
    pub fn take_due(&mut self, now: Nanos) -> bool {
        match self.due(now) {
            Some(due) if now >= due => {
                self.pending = false;
                self.last_write = Some(now);
                true
            }
            _ => false,
        }
    }

    pub fn is_pending(&self) -> bool {
        self.pending
    }

    /// The next update is written at once, whatever was written last (the first uncrossed state).
    pub fn open(&mut self) {
        self.last_write = None;
        self.pending = false;
    }

    /// Drops a held state (its source is gone).
    pub fn cancel(&mut self) {
        self.pending = false;
    }

    /// Held states that a newer one replaced before they were written.
    pub fn replaced(&self) -> u64 {
        self.replaced
    }
}

/// Earliest deadline over many keys: the caller sleeps until [`DueQueue::earliest`], then pops due keys.
#[derive(Debug, Default)]
pub struct DueQueue {
    current: Vec<Option<Nanos>>,
    heap: std::collections::BinaryHeap<std::cmp::Reverse<(Nanos, usize)>>,
}

impl DueQueue {
    /// Sets the deadline of `key` (a small index, e.g. the pipeline's slot); `None` clears it.
    pub fn set(&mut self, key: usize, due: Option<Nanos>) {
        if self.current.len() <= key {
            self.current.resize(key + 1, None);
        }
        if self.current[key] == due {
            return;
        }
        self.current[key] = due;
        if let Some(due) = due {
            self.heap.push(std::cmp::Reverse((due, key)));
        }
    }

    fn drop_stale(&mut self) {
        while let Some(&std::cmp::Reverse((due, key))) = self.heap.peek() {
            if self.current.get(key) == Some(&Some(due)) {
                break;
            }
            self.heap.pop();
        }
    }

    /// The earliest deadline, to sleep until.
    pub fn earliest(&mut self) -> Option<Nanos> {
        self.drop_stale();
        self.heap.peek().map(|r| r.0.0)
    }

    /// A key whose deadline is at or before `now`; it is cleared, `set` it again after servicing.
    pub fn pop_due(&mut self, now: Nanos) -> Option<usize> {
        self.drop_stale();
        let &std::cmp::Reverse((due, key)) = self.heap.peek()?;
        if due > now {
            return None;
        }
        self.heap.pop();
        self.current[key] = None;
        Some(key)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn first_update_is_written_then_held_then_flushed_when_due() {
        let mut c = Conflator::new(50);
        assert!(c.offer(1000));
        assert!(!c.offer(1010));
        assert!(!c.offer(1020));
        assert_eq!(c.replaced(), 1);
        assert_eq!(c.due(1020), Some(1050));
        assert!(!c.take_due(1049));
        assert!(c.take_due(1060));
        assert_eq!(c.due(1060), None);
        // the interval restarts from the write at 1060
        assert!(!c.offer(1100));
        assert_eq!(c.due(1100), Some(1110));
        assert!(c.offer(1111));
    }

    #[test]
    fn zero_interval_writes_every_update() {
        let mut c = Conflator::new(0);
        assert!(c.offer(5));
        assert!(c.offer(5));
        assert_eq!(c.due(5), None);
    }

    #[test]
    fn a_clock_set_back_does_not_stall_held_states() {
        let mut c = Conflator::new(50);
        assert!(c.offer(10_000));
        assert!(!c.offer(10_010));
        // the clock is set back a minute: the held state is due now, a new update writes at once
        assert_eq!(c.due(4_000), Some(4_000));
        assert!(c.take_due(4_000));
        assert!(c.offer(3_000));
        assert!(c.offer(3_000 + 50));
    }

    #[test]
    fn due_queue_orders_and_ignores_superseded_deadlines() {
        let mut q = DueQueue::default();
        q.set(0, Some(300));
        q.set(1, Some(100));
        q.set(2, Some(200));
        q.set(1, Some(400));
        assert_eq!(q.earliest(), Some(200));
        assert_eq!(q.pop_due(150), None);
        assert_eq!(q.pop_due(250), Some(2));
        assert_eq!(q.pop_due(250), None);
        q.set(0, None);
        assert_eq!(q.earliest(), Some(400));
        assert_eq!(q.pop_due(400), Some(1));
        assert_eq!(q.earliest(), None);
    }
}

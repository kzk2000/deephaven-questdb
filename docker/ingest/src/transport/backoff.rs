//! Reconnect backoff with jitter, subscribe pacing and the small random source they share.

use std::time::Duration;
use tokio::time::Instant;

/// xorshift64*: jitter does not need more, and it keeps a dependency out.
#[derive(Clone, Debug)]
pub struct Rng(u64);

impl Rng {
    pub fn new(seed: u64) -> Self {
        Self(seed | 1)
    }

    pub fn next_u64(&mut self) -> u64 {
        self.0 ^= self.0 >> 12;
        self.0 ^= self.0 << 25;
        self.0 ^= self.0 >> 27;
        self.0.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }

    /// Uniform in `[0, 1)`.
    pub fn unit(&mut self) -> f64 {
        (self.next_u64() >> 11) as f64 / (1u64 << 53) as f64
    }
}

/// `min`, `2 min`, `4 min` ... up to `max`, each delay between 50 % and 100 % of that value.
#[derive(Clone, Debug)]
pub struct Backoff {
    min: Duration,
    max: Duration,
    attempt: u32,
    rng: Rng,
}

impl Backoff {
    pub fn new(min: Duration, max: Duration, seed: u64) -> Self {
        Self {
            min,
            max,
            attempt: 0,
            rng: Rng::new(seed),
        }
    }

    pub fn next_delay(&mut self) -> Duration {
        let full = self
            .min
            .saturating_mul(1u32.checked_shl(self.attempt.min(20)).unwrap_or(u32::MAX))
            .min(self.max);
        self.attempt = self.attempt.saturating_add(1);
        full.mul_f64(0.5 + 0.5 * self.rng.unit())
    }

    /// Live data was seen: the next failure starts from `min` again.
    pub fn reset(&mut self) {
        self.attempt = 0;
    }
}

/// Spaces sends at least `gap` apart.
#[derive(Clone, Copy, Debug)]
pub struct Pacer {
    gap: Duration,
    next: Instant,
}

impl Pacer {
    /// `per_second` of `None` or not positive: no pacing.
    pub fn new(per_second: Option<f64>) -> Self {
        let gap = per_second
            .filter(|r| *r > 0.0)
            .map_or(Duration::ZERO, |r| Duration::from_secs_f64(1.0 / r));
        Self {
            gap,
            next: Instant::now(),
        }
    }

    /// When the next message may go out.
    pub fn ready_at(&self) -> Instant {
        self.next
    }

    /// A message went out at `now`.
    pub fn sent(&mut self, now: Instant) {
        self.next = now + self.gap;
    }

    /// A new connection: nothing was sent yet.
    pub fn restart(&mut self) {
        self.next = Instant::now();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn backoff_doubles_to_the_cap_with_jitter_and_resets() {
        let mut b = Backoff::new(Duration::from_secs(1), Duration::from_secs(60), 7);
        let delays: Vec<_> = (0..10).map(|_| b.next_delay()).collect();
        for (i, d) in delays.iter().enumerate() {
            let full = Duration::from_secs(1 << i.min(6)).min(Duration::from_secs(60));
            assert!(*d >= full / 2 && *d <= full, "{i}: {d:?} vs {full:?}");
        }
        b.reset();
        assert!(b.next_delay() <= Duration::from_secs(1));
    }

    #[test]
    fn jitter_varies() {
        let mut b = Backoff::new(Duration::from_secs(10), Duration::from_secs(10), 3);
        let a = b.next_delay();
        assert!((0..20).any(|_| b.next_delay() != a));
    }

    #[test]
    fn pacer_spaces_sends() {
        let mut p = Pacer::new(Some(10.0));
        let t = Instant::now();
        p.sent(t);
        assert_eq!(p.ready_at() - t, Duration::from_millis(100));
        assert_eq!(Pacer::new(None).gap, Duration::ZERO);
    }
}

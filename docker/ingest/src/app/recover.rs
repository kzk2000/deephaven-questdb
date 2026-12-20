//! Recovery of symbols that were disabled at start because their exchange's instrument list could not be fetched.
//!
//! The service starts without those symbols. A background thread asks for the list again (backoff 15 s doubling to
//! 5 min). When a list arrives that has a usable contract size for at least one disabled symbol, the service stops
//! gracefully with [`super::EXIT_RESTART`] so the container's restart policy starts it again with the symbols
//! enabled. A list that has none of the disabled symbols, or a failed request, never triggers a stop: that is what
//! keeps a restart loop from forming.

use super::build::{Disabled, Sizes};
use std::time::Duration;

/// First wait and cap of the retry backoff.
pub const FIRST_DELAY: Duration = Duration::from_secs(15);
pub const MAX_DELAY: Duration = Duration::from_secs(300);

/// The disabled symbols of one exchange whose list could not be fetched: the venue names to look for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Waiting {
    pub exchange: String,
    pub natives: Vec<String>,
}

/// Groups the symbols disabled for a failed list by exchange; empty when nothing failed.
pub fn waiting(disabled: &[Disabled]) -> Vec<Waiting> {
    let mut out: Vec<Waiting> = Vec::new();
    for d in disabled.iter().filter(|d| d.list_failed) {
        match out.iter_mut().find(|w| w.exchange == d.exchange) {
            Some(w) => w.natives.push(d.native.clone()),
            None => out.push(Waiting {
                exchange: d.exchange.clone(),
                natives: vec![d.native.clone()],
            }),
        }
    }
    out
}

/// True when `sizes` gives a usable (finite, positive) size for at least one waiting symbol.
pub fn helps(wait: &Waiting, sizes: &Sizes) -> bool {
    wait.natives
        .iter()
        .any(|n| sizes.get(n).is_some_and(|s| s.is_finite() && *s > 0.0))
}

/// Retries until a list helps (returns the exchange to log) or `sleep` says stop (returns `None`).
/// `fetch` asks one exchange for its list once; `sleep(d)` waits and returns false when the service stops.
pub fn run(
    waits: &[Waiting],
    fetch: &mut dyn FnMut(&Waiting) -> Result<Sizes, String>,
    sleep: &mut dyn FnMut(Duration) -> bool,
) -> Option<String> {
    if waits.is_empty() {
        return None;
    }
    let mut delay = FIRST_DELAY;
    loop {
        if !sleep(delay) {
            return None;
        }
        for w in waits {
            match fetch(w) {
                Ok(sizes) if helps(w, &sizes) => return Some(w.exchange.clone()),
                Ok(_) => log::warn!(
                    "{}: the instrument list has none of the disabled symbols; still disabled",
                    w.exchange
                ),
                Err(e) => log::warn!(
                    "{}: instrument list still not fetched ({e}); next try in {:?}",
                    w.exchange,
                    (delay * 2).min(MAX_DELAY)
                ),
            }
        }
        delay = (delay * 2).min(MAX_DELAY);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::time::Instant;

    fn w(ex: &str, natives: &[&str]) -> Waiting {
        Waiting {
            exchange: ex.into(),
            natives: natives.iter().map(|s| (*s).into()).collect(),
        }
    }

    fn sizes(pairs: &[(&str, f64)]) -> Sizes {
        pairs.iter().map(|(k, v)| ((*k).to_string(), *v)).collect()
    }

    /// Runs with `calls` answers, one per fetch; the sleeper stops after `max_sleeps` waits.
    fn drive(
        waits: &[Waiting],
        mut answers: Vec<Result<Sizes, String>>,
        max_sleeps: usize,
    ) -> (Option<String>, Vec<Duration>, usize) {
        answers.reverse();
        let mut fetched = 0;
        let mut slept = Vec::new();
        let got = run(
            waits,
            &mut |_| {
                fetched += 1;
                answers.pop().unwrap_or_else(|| Err("down".into()))
            },
            &mut |d| {
                slept.push(d);
                slept.len() <= max_sleeps
            },
        );
        (got, slept, fetched)
    }

    #[test]
    fn failure_then_success_triggers_once() {
        let waits = [w("OKX", &["BTC-USDT-SWAP"])];
        let (got, slept, fetched) = drive(
            &waits,
            vec![
                Err("timeout".into()),
                Err("timeout".into()),
                Ok(sizes(&[("BTC-USDT-SWAP", 0.01)])),
            ],
            10,
        );
        assert_eq!(got.as_deref(), Some("OKX"));
        assert_eq!(fetched, 3);
        assert_eq!(
            slept,
            [
                Duration::from_secs(15),
                Duration::from_secs(30),
                Duration::from_secs(60)
            ]
        );
    }

    #[test]
    fn permanent_failure_never_triggers_and_the_backoff_is_capped() {
        let waits = [w("OKX", &["BTC-USDT-SWAP"])];
        let (got, slept, fetched) = drive(&waits, vec![], 12);
        assert_eq!(got, None);
        assert_eq!(fetched, 12);
        assert_eq!(slept.iter().max(), Some(&MAX_DELAY));
        assert_eq!(slept[0], FIRST_DELAY);
    }

    #[test]
    fn a_list_without_our_symbols_or_with_no_usable_size_never_triggers() {
        let waits = [w("OKX", &["BTC-USDT-SWAP"])];
        let other = Ok(sizes(&[("ETH-USDT-SWAP", 0.1)]));
        let zero = Ok(sizes(&[("BTC-USDT-SWAP", 0.0)]));
        let nan = Ok(sizes(&[("BTC-USDT-SWAP", f64::NAN)]));
        let (got, _, fetched) = drive(&waits, vec![other, zero, nan, Ok(Sizes::new())], 4);
        assert_eq!(got, None);
        assert_eq!(fetched, 4);
    }

    #[test]
    fn nothing_waiting_means_no_work() {
        let (got, slept, fetched) = drive(&[], vec![], 3);
        assert_eq!((got, slept.len(), fetched), (None, 0, 0));
    }

    #[test]
    fn only_symbols_disabled_for_a_failed_list_are_waited_for() {
        let d = |ex: &str, native: &str, failed: bool| Disabled {
            exchange: ex.into(),
            symbol: native.into(),
            native: native.into(),
            reason: String::new(),
            list_failed: failed,
        };
        let list = [
            d("OKX", "A", true),
            d("OKX", "B", true),
            d("OKX", "C", false),
            d("DERIBIT", "D", false),
        ];
        assert_eq!(waiting(&list), [w("OKX", &["A", "B"])]);
        assert!(waiting(&[d("OKX", "C", false)]).is_empty());
    }

    #[test]
    fn halt_ends_the_thread_quickly() {
        let halt = Arc::new(AtomicBool::new(false));
        let h = Arc::clone(&halt);
        let waits = vec![w("OKX", &["X"])];
        let began = Instant::now();
        let t = std::thread::spawn(move || {
            run(&waits, &mut |_| Err("down".into()), &mut |d| {
                super::super::pause(&h, d)
            })
        });
        std::thread::sleep(Duration::from_millis(100));
        halt.store(true, Ordering::SeqCst);
        assert_eq!(t.join().unwrap(), None);
        assert!(began.elapsed() < Duration::from_secs(2));
    }
}

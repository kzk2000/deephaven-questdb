//! When the materialized views are refreshed: the ingest asks for it on a timer.
//!
//! QuestDB's own `REFRESH IMMEDIATE` runs a refresh on every commit of the base table. With `PERIOD` it writes rows
//! only for closed periods, but still makes two empty commits per base commit, and without it the open bucket is
//! rewritten every time. The views are therefore `MANUAL`, and [`Schedule`] triggers one incremental refresh per
//! interval. A view lags at most `every + delay` seconds.

use super::settings::Table;
use crate::sql::{Sql, SqlError};

const NS: i64 = 1_000_000_000;

/// How one view is refreshed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ViewRefresh {
    pub view: Table,
    /// Seconds between refreshes, aligned to the clock.
    pub every: u32,
    /// Seconds after the interval ends, so that the last commits of the interval are in.
    pub delay: u32,
    /// Write closed periods (of `every` seconds) only; otherwise the open bucket is written too.
    pub closed_only: bool,
}

pub const VIEW_REFRESHES: [ViewRefresh; 3] = [
    ViewRefresh {
        view: Table::Orderbooks1s,
        every: 5,
        delay: 1,
        closed_only: true,
    },
    ViewRefresh {
        view: Table::PerpsTrades10s,
        every: 10,
        delay: 2,
        closed_only: true,
    },
    ViewRefresh {
        view: Table::PerpsLiquidity1m,
        every: 5,
        delay: 0,
        closed_only: false,
    },
];

impl ViewRefresh {
    /// `(period length, period delay)` as `materialized_views()` reports them; zeros without a period.
    pub fn period(&self) -> (u32, u32) {
        if self.closed_only {
            (self.every, self.delay)
        } else {
            (0, 0)
        }
    }

    pub fn alter_sql(&self) -> String {
        let period = if self.closed_only {
            format!(" PERIOD (LENGTH {}s DELAY {}s)", self.every, self.delay)
        } else {
            String::new()
        };
        format!(
            "ALTER MATERIALIZED VIEW {} SET REFRESH MANUAL{period}",
            self.view.name()
        )
    }

    /// The first refresh time after `now` (epoch nanoseconds).
    fn next_after(&self, now: i64) -> i64 {
        let (every, delay) = (i64::from(self.every) * NS, i64::from(self.delay) * NS);
        ((now - delay).div_euclid(every) + 1) * every + delay
    }
}

/// The due times of all views.
pub struct Schedule {
    due: [(ViewRefresh, i64); VIEW_REFRESHES.len()],
}

impl Schedule {
    /// Every view is due at once: the first refresh catches up with what was written while the service was away.
    pub fn new(now: i64) -> Self {
        Self {
            due: VIEW_REFRESHES.map(|r| (r, now)),
        }
    }

    /// Refresh the views that are due. A failed one is tried again at its next time (a refresh covers everything
    /// since the last one, so nothing is lost); the first error is returned after all were tried. `Ok(n)` is the
    /// number of views refreshed: 0 means none was due, which says nothing about whether QuestDB is reachable.
    pub fn run_due(&mut self, sql: &dyn Sql, now: i64) -> Result<usize, SqlError> {
        let mut result = Ok(());
        let mut refreshed = 0;
        for (refresh, due) in &mut self.due {
            if now < *due {
                continue;
            }
            *due = refresh.next_after(now);
            let done = sql.run(&format!(
                "REFRESH MATERIALIZED VIEW {} INCREMENTAL",
                refresh.view.name()
            ));
            if done.is_ok() {
                refreshed += 1;
            }
            if result.is_ok() {
                result = done;
            }
        }
        result.map(|()| refreshed)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sql::Answer;
    use std::cell::RefCell;

    struct Fake {
        seen: RefCell<Vec<String>>,
        fail: bool,
    }

    impl Sql for Fake {
        fn exec(&self, sql: &str) -> Result<Answer, SqlError> {
            self.seen.borrow_mut().push(sql.to_string());
            if self.fail {
                return Err(SqlError::Transport("down".into()));
            }
            Ok(Answer::Ok)
        }
    }

    fn fake(fail: bool) -> Fake {
        Fake {
            seen: RefCell::new(Vec::new()),
            fail,
        }
    }

    fn refreshed(sql: &Fake) -> Vec<String> {
        sql.seen
            .borrow_mut()
            .drain(..)
            .map(|s| s.split(' ').nth(3).unwrap().to_string())
            .collect()
    }

    #[test]
    fn a_refresh_follows_the_end_of_each_period() {
        let trades = VIEW_REFRESHES[1];
        assert_eq!(trades.next_after(100 * NS), 102 * NS);
        assert_eq!(trades.next_after(102 * NS), 112 * NS);
        assert_eq!(trades.next_after(111 * NS + 1), 112 * NS);
        let liquidity = VIEW_REFRESHES[2];
        assert_eq!(liquidity.next_after(100 * NS), 105 * NS);
    }

    #[test]
    fn every_view_is_refreshed_at_start_and_then_at_its_own_pace() {
        let sql = fake(false);
        let mut s = Schedule::new(100 * NS);
        assert_eq!(s.run_due(&sql, 100 * NS).unwrap(), 3);
        assert_eq!(
            refreshed(&sql),
            ["orderbooks_1s", "perps_trades_10s", "perps_liquidity_1m"]
        );
        assert_eq!(s.run_due(&sql, 100 * NS + 1).unwrap(), 0);
        assert!(refreshed(&sql).is_empty());
        assert_eq!(s.run_due(&sql, 101 * NS).unwrap(), 1);
        assert_eq!(refreshed(&sql), ["orderbooks_1s"]);
        assert_eq!(s.run_due(&sql, 102 * NS).unwrap(), 1);
        assert_eq!(refreshed(&sql), ["perps_trades_10s"]);
        assert_eq!(s.run_due(&sql, 105 * NS).unwrap(), 1);
        assert_eq!(refreshed(&sql), ["perps_liquidity_1m"]);
    }

    #[test]
    fn an_error_is_reported_and_does_not_stop_the_other_views() {
        let sql = fake(true);
        let mut s = Schedule::new(100 * NS);
        assert!(s.run_due(&sql, 100 * NS).is_err());
        assert_eq!(refreshed(&sql).len(), 3);
        assert_eq!(s.run_due(&sql, 100 * NS + 1).unwrap(), 0);
        assert!(refreshed(&sql).is_empty()); // not retried in a tight loop
    }
}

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

/// The statement that rebuilds a view in full from its base table; also what `ensure` runs for an invalid view at
/// start. It never touches the base table.
pub(super) fn full_refresh_sql(view: &str) -> String {
    format!("REFRESH MATERIALIZED VIEW {view} FULL")
}

/// The query for the status of one view (`valid` or `invalid`).
fn status_sql(view: &str) -> String {
    format!("SELECT view_status FROM materialized_views() WHERE view_name = '{view}'")
}

/// The least time between two repairs of the same view.
const REPAIR_EVERY: i64 = 5 * 60 * NS;

/// The due times of all views.
pub struct Schedule {
    due: [(ViewRefresh, i64); VIEW_REFRESHES.len()],
    /// When each view was last repaired (a full refresh).
    repaired: [Option<i64>; VIEW_REFRESHES.len()],
}

impl Schedule {
    /// Every view is due at once: the first refresh catches up with what was written while the service was away.
    pub fn new(now: i64) -> Self {
        Self {
            due: VIEW_REFRESHES.map(|r| (r, now)),
            repaired: [None; VIEW_REFRESHES.len()],
        }
    }

    /// A view whose incremental refresh failed may have become invalid (its base table was truncated, say): the
    /// incremental refresh then fails for ever. Ask for its status and, when invalid, rebuild it in full, at most
    /// once every few minutes. Only the view is touched. True when the view is valid again.
    fn repair(&mut self, sql: &dyn Sql, index: usize, now: i64) -> bool {
        if self.repaired[index].is_some_and(|at| now.saturating_sub(at) < REPAIR_EVERY) {
            return false;
        }
        let name = self.due[index].0.view.name();
        let invalid = sql
            .query(&status_sql(name))
            .ok()
            .and_then(|rows| rows.scalar().and_then(|v| v.as_str().map(str::to_owned)))
            .is_some_and(|status| status.eq_ignore_ascii_case("invalid"));
        if !invalid {
            return false;
        }
        self.repaired[index] = Some(now);
        log::warn!("materialized view {name} is invalid; rebuilding it in full");
        match sql.run(&full_refresh_sql(name)) {
            Ok(()) => {
                log::info!("materialized view {name} rebuilt");
                true
            }
            Err(e) => {
                log::warn!("materialized view {name} could not be rebuilt: {e}");
                false
            }
        }
    }

    /// Refresh the views that are due. A failed one is tried again at its next time (a refresh covers everything
    /// since the last one, so nothing is lost); the first error is returned after all were tried. `Ok(n)` is the
    /// number of views refreshed: 0 means none was due, which says nothing about whether QuestDB is reachable.
    pub fn run_due(&mut self, sql: &dyn Sql, now: i64) -> Result<usize, SqlError> {
        let mut result = Ok(());
        let mut refreshed = 0;
        for index in 0..self.due.len() {
            let (refresh, due) = &mut self.due[index];
            if now < *due {
                continue;
            }
            *due = refresh.next_after(now);
            let mut done = sql.run(&format!(
                "REFRESH MATERIALIZED VIEW {} INCREMENTAL",
                refresh.view.name()
            ));
            if done.is_err() && self.repair(sql, index, now) {
                done = Ok(());
            }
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
        /// The view whose incremental refresh fails and whose status says `invalid`, until a full refresh ran.
        invalid: RefCell<Option<&'static str>>,
    }

    impl Sql for Fake {
        fn exec(&self, sql: &str) -> Result<Answer, SqlError> {
            self.seen.borrow_mut().push(sql.to_string());
            if self.fail {
                return Err(SqlError::Transport("down".into()));
            }
            let bad = *self.invalid.borrow();
            if let Some(view) = bad {
                if sql.starts_with("SELECT view_status") {
                    let status = if sql.contains(view) {
                        "invalid"
                    } else {
                        "valid"
                    };
                    return Ok(Answer::Rows(crate::sql::Rows(vec![vec![status.into()]])));
                }
                if sql.ends_with(&format!("{view} INCREMENTAL")) {
                    return Err(SqlError::Server("view is invalid".into()));
                }
                if sql.ends_with(&format!("{view} FULL")) {
                    *self.invalid.borrow_mut() = None;
                }
            }
            Ok(Answer::Ok)
        }
    }

    fn fake(fail: bool) -> Fake {
        Fake {
            seen: RefCell::new(Vec::new()),
            fail,
            invalid: RefCell::new(None),
        }
    }

    fn refreshed(sql: &Fake) -> Vec<String> {
        sql.seen
            .borrow_mut()
            .drain(..)
            .filter(|s| s.starts_with("REFRESH"))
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

    #[test]
    fn an_invalid_view_is_rebuilt_in_full_at_most_every_few_minutes() {
        let sql = fake(false);
        *sql.invalid.borrow_mut() = Some("orderbooks_1s");
        let mut s = Schedule::new(100 * NS);
        // all three due: the invalid one fails incrementally, is repaired, the others refresh as usual
        assert_eq!(s.run_due(&sql, 100 * NS).unwrap(), 3);
        let seen = sql.seen.borrow().clone();
        assert!(seen.contains(&"REFRESH MATERIALIZED VIEW orderbooks_1s FULL".to_string()));
        assert!(
            seen.iter()
                .all(|q| !q.starts_with("DROP") && !q.starts_with("ALTER")),
            "{seen:?}"
        );
        // invalid again right away: not repaired again within five minutes, the error is reported
        sql.seen.borrow_mut().clear();
        *sql.invalid.borrow_mut() = Some("orderbooks_1s");
        assert!(s.run_due(&sql, 101 * NS).is_err());
        assert!(
            !sql.seen.borrow().iter().any(|q| q.ends_with("FULL")),
            "{:?}",
            sql.seen.borrow()
        );
        // after five minutes it is
        sql.seen.borrow_mut().clear();
        assert!(s.run_due(&sql, 405 * NS).is_ok());
        assert!(
            sql.seen
                .borrow()
                .iter()
                .any(|q| q.ends_with("orderbooks_1s FULL"))
        );
    }
}

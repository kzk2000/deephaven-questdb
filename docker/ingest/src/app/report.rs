//! `ingest_stats` rows (one per exchange and channel, one for the writer) and the health file.

use crate::rows::Nanos;
use crate::sql::Sql;
use crate::stats::{StatsRow, rates, write};
use crate::transport::{ConnStats, LinkState};
use crate::writer::{Channel as TableChannel, Metrics, State as WriterState};
use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::Ordering::Relaxed;

/// What one exchange row of one channel is made of.
pub struct Feed {
    pub exchange: String,
    /// `trades`, `bbo`, `books` or `liquidity`.
    pub channel: &'static str,
    pub symbols: i32,
    pub connections: Vec<Arc<ConnStats>>,
}

/// Symbols that do not run, per exchange: shown in `detail`.
pub type Disabled = Vec<(String, String, String)>;

fn table_channel(channel: &str) -> Option<(TableChannel, usize, usize)> {
    // (writer channel, index into ConnStats::rows, index into ConnStats::events)
    match channel {
        "trades" => Some((TableChannel::Trades, 0, 0)),
        "books" => Some((TableChannel::Orderbooks, 1, 2)),
        "bbo" => Some((TableChannel::Bbo, 2, 1)),
        "liquidity" => Some((TableChannel::Liquidity, 3, 2)),
        _ => None,
    }
}

fn percentile(sorted: &[f64], q: f64) -> Option<f64> {
    (!sorted.is_empty()).then(|| sorted[((sorted.len() - 1) as f64 * q).round() as usize])
}

pub struct Reporter {
    feeds: Vec<Feed>,
    disabled: Disabled,
    metrics: Arc<Metrics>,
    instruments: i32,
    prev: HashMap<String, (i64, i64)>,
    last: Option<Nanos>,
}

impl Reporter {
    pub fn new(
        feeds: Vec<Feed>,
        disabled: Disabled,
        metrics: Arc<Metrics>,
        instruments: i32,
    ) -> Self {
        Self {
            feeds,
            disabled,
            metrics,
            instruments,
            prev: HashMap::new(),
            last: None,
        }
    }

    fn state_of(conns: &[Arc<ConnStats>]) -> String {
        let live = conns
            .iter()
            .filter(|c| c.state() == LinkState::Live)
            .count();
        match (live, conns.len()) {
            (n, m) if n == m && m > 0 => "live".into(),
            (0, _) => conns.first().map_or("none", |c| c.state().name()).into(),
            _ => "degraded".into(),
        }
    }

    fn detail(&self, feed: &Feed) -> Option<String> {
        let mut parts = Vec::new();
        let off: Vec<_> = self
            .disabled
            .iter()
            .filter(|(e, _, _)| *e == feed.exchange)
            .map(|(_, s, why)| format!("{s} ({why})"))
            .collect();
        if !off.is_empty() {
            parts.push(format!("disabled: {}", off.join("; ")));
        }
        let mut silent = Vec::new();
        for c in &feed.connections {
            for (id, s) in &c.symbols {
                if s.refused.load(Relaxed) {
                    silent.push(format!("#{} refused", id.index()));
                } else if s.subscribed.load(Relaxed) != 0 && s.events.load(Relaxed) == 0 {
                    silent.push(format!("#{} subscribed, no data yet", id.index()));
                }
            }
            if let Ok(e) = c.last_error.lock()
                && !e.is_empty()
                && c.state() != LinkState::Live
            {
                parts.push(format!("last error: {e}"));
            }
        }
        if !silent.is_empty() {
            parts.push(silent.join("; "));
        }
        (!parts.is_empty()).then(|| parts.join(" | ").chars().take(400).collect())
    }

    /// The rows for `now`. Rates cover the time since the previous call; delay and lag samples are emptied.
    pub fn rows(&mut self, now: Nanos) -> Vec<StatsRow> {
        let seconds = self.last.map_or(0.0, |t| (now - t) as f64 / 1e9);
        self.last = Some(now);
        let snap = self.metrics.snapshot();
        let mut out = Vec::new();
        let mut by_exchange: HashMap<&str, (Vec<f64>, Vec<f64>)> = HashMap::new();
        for feed in &self.feeds {
            let entry = by_exchange.entry(feed.exchange.as_str()).or_default();
            if entry.0.is_empty() && entry.1.is_empty() {
                for c in &feed.connections {
                    if let Ok(mut r) = c.delay_ms.lock() {
                        entry.0.extend(r.take_values());
                    }
                    if let Ok(mut r) = c.lag_ms.lock() {
                        entry.1.extend(r.take_values());
                    }
                }
                entry.0.sort_by(f64::total_cmp);
                entry.1.sort_by(f64::total_cmp);
            }
        }
        for feed in &self.feeds {
            let Some((writer_channel, row_ix, event_ix)) = table_channel(feed.channel) else {
                continue;
            };
            let sum =
                |f: &dyn Fn(&ConnStats) -> i64| feed.connections.iter().map(|c| f(c)).sum::<i64>();
            let msgs = sum(&|c| c.events[event_ix].load(Relaxed) as i64);
            let rows = sum(&|c| c.rows[row_ix].load(Relaxed) as i64);
            let key = format!("{}/{}", feed.exchange, feed.channel);
            let before = self.prev.insert(key, (msgs, rows)).unwrap_or((msgs, rows));
            let (msgs_per_s, rows_per_s) = rates(before, (msgs, rows), seconds);
            let ch = snap.channel(writer_channel);
            let (delays, lags) = by_exchange
                .get(feed.exchange.as_str())
                .map_or((&[][..], &[][..]), |(d, l)| (d, l));
            let age = feed
                .connections
                .iter()
                .filter_map(|c| c.live_age_s(now))
                .min_by(f64::total_cmp);
            out.push(StatsRow {
                worker: feed.exchange.to_lowercase(),
                channel: feed.channel.into(),
                venues: feed.exchange.clone(),
                symbols: feed.symbols,
                msgs,
                rows,
                skipped: ch.skipped as i64
                    + (msgs - rows).max(0) * i64::from(feed.channel != "trades"),
                msgs_per_s,
                rows_per_s,
                delay_p50_ms: percentile(delays, 0.5),
                delay_p99_ms: percentile(delays, 0.99),
                loop_lag_p99_ms: percentile(lags, 0.99),
                loop_lag_max_ms: lags.last().copied(),
                discarded: 0,
                state: Some(Self::state_of(&feed.connections)),
                last_live_age_s: age,
                reconnects: sum(&|c| c.reconnects.load(Relaxed) as i64),
                book_errors: sum(&|c| c.book_errors.load(Relaxed) as i64),
                detail: self.detail(feed),
                ..StatsRow::default()
            });
        }
        let published = snap.published as i64;
        out.push(StatsRow {
            worker: "ingest".into(),
            channel: "writer".into(),
            venues: String::new(),
            symbols: self.instruments,
            msgs: snap.frames as i64,
            rows: published,
            skipped: 0,
            rejections: snap.rejections as i64,
            rss_mb: rss_mb(),
            discarded: snap.discarded() as i64,
            resent: snap.resent as i64,
            state: Some(snap.state.name().into()),
            reconnects: snap.reconnects as i64,
            detail: Some(format!(
                "queued {} pending {} unacked {} rebuilds {} stalls {} terminal {}",
                snap.queued, snap.pending, snap.unacked, snap.rebuilds, snap.stalls, snap.terminals
            )),
            ..StatsRow::default()
        });
        out
    }

    pub fn write(&mut self, sql: &dyn Sql, now: Nanos) -> Result<(), crate::sql::SqlError> {
        let rows = self.rows(now);
        write(sql, now, &rows)
    }

    /// `ok` unless the writer has been rejected for good for over five minutes (a wrong schema nobody fixed).
    /// A QuestDB outage alone is `ok`: the spool holds the rows.
    pub fn health(&self, rejected_since: &mut Option<Nanos>, now: Nanos) -> String {
        match self.metrics.state() {
            WriterState::Rejected => {
                let since = *rejected_since.get_or_insert(now);
                if now - since > 300_000_000_000 {
                    return "bad writer rejected for over 5 minutes".into();
                }
            }
            _ => *rejected_since = None,
        }
        format!("ok {now}")
    }
}

fn rss_mb() -> Option<f64> {
    let statm = std::fs::read_to_string("/proc/self/statm").ok()?;
    let pages: f64 = statm.split_whitespace().nth(1)?.parse().ok()?;
    Some(pages * 4096.0 / 1_048_576.0)
}

/// What `ingest healthcheck` does: the file is fresh and says `ok`.
pub fn check_health_file(path: &Path, now: Nanos, max_age_s: i64) -> Result<(), String> {
    let text = std::fs::read_to_string(path).map_err(|e| format!("{}: {e}", path.display()))?;
    let mut words = text.trim().splitn(2, ' ');
    match (words.next(), words.next()) {
        (Some("ok"), Some(ts)) => {
            let at: i64 = ts
                .parse()
                .map_err(|_| format!("unreadable health file: {text:?}"))?;
            let age = (now - at) / 1_000_000_000;
            if age > max_age_s {
                Err(format!("the service loop is stale: last beat {age} s ago"))
            } else {
                Ok(())
            }
        }
        _ => Err(text.trim().to_owned()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::instrument::InstrumentId;
    use crate::venues::{Stream, Streams};

    #[test]
    fn health_file_must_be_fresh_and_ok() {
        let dir = std::env::temp_dir().join(format!("ingest-health-{}", std::process::id()));
        std::fs::write(&dir, "ok 1000000000000").expect("write");
        assert!(check_health_file(&dir, 1_010_000_000_000, 30).is_ok());
        assert!(check_health_file(&dir, 1_100_000_000_000, 30).is_err_and(|e| e.contains("stale")));
        std::fs::write(&dir, "bad writer rejected").expect("write");
        assert!(
            check_health_file(&dir, 1_000_000_000_000, 30).is_err_and(|e| e.contains("rejected"))
        );
        let _ = std::fs::remove_file(&dir);
        assert!(check_health_file(&dir, 0, 30).is_err());
    }

    #[test]
    fn rows_cover_feeds_and_the_writer() {
        let stats = Arc::new(ConnStats::new(
            "EXA",
            "public",
            Streams::of(&[Stream::Trades]),
            &[],
        ));
        stats.events[0].store(10, Relaxed);
        stats.rows[0].store(8, Relaxed);
        let feed = Feed {
            exchange: "EXA".into(),
            channel: "trades",
            symbols: 2,
            connections: vec![stats],
        };
        let mut r = Reporter::new(
            vec![feed],
            vec![("EXA".into(), "X-USD".into(), "gone".into())],
            Arc::new(Metrics::default()),
            2,
        );
        let rows = r.rows(1_000_000_000);
        assert_eq!(rows.len(), 2);
        assert_eq!(
            (
                rows[0].worker.as_str(),
                rows[0].channel.as_str(),
                rows[0].msgs,
                rows[0].rows
            ),
            ("exa", "trades", 10, 8)
        );
        assert!(
            rows[0]
                .detail
                .as_deref()
                .is_some_and(|d| d.contains("X-USD"))
        );
        assert_eq!(
            (rows[1].worker.as_str(), rows[1].channel.as_str()),
            ("ingest", "writer")
        );
        let _ = InstrumentId::index;
    }
}

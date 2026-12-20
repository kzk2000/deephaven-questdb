//! `ingest_stats` rows (one per exchange and channel, one for the writer) and the health file.

use crate::instrument::{InstrumentId, Instruments};
use crate::rows::Nanos;
use crate::sql::Sql;
use crate::stats::{StatsRow, rates, write};
use crate::transport::{ConnStats, LinkState};
use crate::writer::{Channel as TableChannel, Metrics, State as WriterState};
use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::Ordering::Relaxed;
use std::time::Duration;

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

/// `(index into ConnStats::rows, index into ConnStats::events)` of a channel.
fn counters_of(channel: &str) -> Option<(usize, usize)> {
    match channel {
        "trades" => Some((0, 0)),
        "books" => Some((1, 2)),
        "bbo" => Some((2, 1)),
        "liquidity" => Some((3, 2)),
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
    instruments: Arc<Instruments>,
    prev: HashMap<String, (i64, i64)>,
    last: Option<Nanos>,
}

impl Reporter {
    pub fn new(
        feeds: Vec<Feed>,
        disabled: Disabled,
        metrics: Arc<Metrics>,
        instruments: Arc<Instruments>,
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

    fn symbol(&self, id: InstrumentId) -> &str {
        self.instruments.get(id).map_or("?", |i| &i.symbol)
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
                    silent.push(format!("{} refused", self.symbol(*id)));
                } else if s.subscribed.load(Relaxed) != 0 && s.events.load(Relaxed) == 0 {
                    silent.push(format!("{} subscribed, no data yet", self.symbol(*id)));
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
        // delay and lag samples of an exchange come from every distinct connection of it (Binance has trades on one
        // and books on another), each read and emptied once
        let mut by_exchange: HashMap<&str, (Vec<f64>, Vec<f64>)> = HashMap::new();
        let mut taken: Vec<*const ConnStats> = Vec::new();
        for feed in &self.feeds {
            let entry = by_exchange.entry(feed.exchange.as_str()).or_default();
            for c in &feed.connections {
                if taken.contains(&Arc::as_ptr(c)) {
                    continue;
                }
                taken.push(Arc::as_ptr(c));
                if let Ok(mut r) = c.delay_ms.lock() {
                    entry.0.extend(r.take_values());
                }
                if let Ok(mut r) = c.lag_ms.lock() {
                    entry.1.extend(r.take_values());
                }
            }
        }
        for (delays, lags) in by_exchange.values_mut() {
            delays.sort_by(f64::total_cmp);
            lags.sort_by(f64::total_cmp);
        }
        for feed in &self.feeds {
            let Some((row_ix, event_ix)) = counters_of(feed.channel) else {
                continue;
            };
            let sum =
                |f: &dyn Fn(&ConnStats) -> i64| feed.connections.iter().map(|c| f(c)).sum::<i64>();
            let msgs = sum(&|c| c.events[event_ix].load(Relaxed) as i64);
            let rows = sum(&|c| c.rows[row_ix].load(Relaxed) as i64);
            let key = format!("{}/{}", feed.exchange, feed.channel);
            let before = self.prev.insert(key, (msgs, rows)).unwrap_or((msgs, rows));
            let (msgs_per_s, rows_per_s) = rates(before, (msgs, rows), seconds);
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
                // trades: the replay guard's drops are counted by the writer, for all exchanges together
                skipped: (msgs - rows).max(0) * i64::from(feed.channel != "trades"),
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
            symbols: i32::try_from(self.instruments.len()).unwrap_or(i32::MAX),
            msgs: snap.frames as i64,
            rows: published,
            skipped: snap.channel(TableChannel::Trades).skipped as i64,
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
}

/// Judges the writer over time. A QuestDB outage alone is `ok`: the rows go to the spool. Not `ok`: rejected for good
/// for over five minutes (a wrong schema nobody fixed), or rows waiting in memory for over a minute without one
/// reaching the spool (its disk is full or not writable): a restart now would lose them.
#[derive(Default)]
pub struct WriterHealth {
    rejected_since: Option<Nanos>,
    /// Since when rows wait, and the published count then.
    stuck_since: Option<(Nanos, u64)>,
}

/// How long the health file says `ok ... starting` while the service waits for QuestDB (schema, writer): a slow start
/// is not a failure, a QuestDB that does not come in ten minutes is. The image's `start-period` is shorter, which only
/// means failures in its first 120 s are not counted.
pub const START_LIMIT: Duration = Duration::from_secs(600);

impl WriterHealth {
    /// The health file text: `starting` until the writer exists, then the verdict of its counters. Reads the writer's
    /// metrics only, never the reporter.
    pub fn beat(&mut self, metrics: Option<&Metrics>, since_start: Duration, now: Nanos) -> String {
        match metrics {
            Some(m) => self.judge(&m.snapshot(), now),
            None if since_start > START_LIMIT => format!(
                "bad not started after {} minutes: waiting for QuestDB",
                START_LIMIT.as_secs() / 60
            ),
            None => format!("ok {now} starting"),
        }
    }

    fn judge(&mut self, snap: &crate::writer::Snapshot, now: Nanos) -> String {
        const SECOND: Nanos = 1_000_000_000;
        if snap.state == WriterState::Rejected {
            let since = *self.rejected_since.get_or_insert(now);
            self.stuck_since = None;
            if now - since > 300 * SECOND {
                return "bad writer rejected for over 5 minutes".into();
            }
            return format!("ok {now}");
        }
        self.rejected_since = None;
        match self.stuck_since {
            Some((since, published)) if snap.pending > 0 && snap.published == published => {
                if now - since > 60 * SECOND {
                    return format!(
                        "bad {} rows wait in memory, none reached the spool for over a minute",
                        snap.pending
                    );
                }
            }
            _ => self.stuck_since = (snap.pending > 0).then_some((now, snap.published)),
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
        (Some("ok"), Some(rest)) => {
            // `ok <ns>` or `ok <ns> starting`
            let ts = rest.split_whitespace().next().unwrap_or("");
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
    use crate::instrument::{ContractType, Instrument, SizeUnit};
    use crate::venues::{Stream, Streams};

    #[test]
    fn rows_that_never_reach_the_spool_are_unhealthy_and_an_outage_is_not() {
        const S: Nanos = 1_000_000_000;
        let snap = |pending, published| {
            let mut s = crate::writer::Snapshot::default();
            (s.state, s.pending, s.published) = (WriterState::Reconnecting, pending, published);
            s
        };
        let mut w = WriterHealth::default();
        // QuestDB away, the spool takes the rows
        for t in 0..40 {
            assert!(w.judge(&snap(3, t as u64), t * 5 * S).starts_with("ok"));
        }
        // the spool takes nothing any more
        let mut w = WriterHealth::default();
        assert!(w.judge(&snap(10, 7), 0).starts_with("ok"));
        assert!(w.judge(&snap(500, 7), 60 * S).starts_with("ok"));
        assert!(w.judge(&snap(900, 7), 65 * S).starts_with("bad 900 rows"));
        assert!(w.judge(&snap(2, 950), 70 * S).starts_with("ok"));
    }

    #[test]
    fn a_held_reporter_lock_does_not_turn_a_stuck_writer_into_ok() {
        const S: Nanos = 1_000_000_000;
        let metrics = Arc::new(Metrics::default());
        let reporter = std::sync::Mutex::new(Reporter::new(
            vec![],
            vec![],
            Arc::clone(&metrics),
            instruments(&[]).0,
        ));
        // the stats thread sits in a 30 s HTTP request with the reporter in its hands, again and again
        let _held = reporter.lock().expect("lock");
        metrics.set_state(WriterState::Reconnecting);
        metrics.set_pending(900);
        let mut watch = WriterHealth::default();
        let up = Duration::from_secs(1);
        assert!(watch.beat(Some(&metrics), up, 0).starts_with("ok"));
        assert!(
            watch
                .beat(Some(&metrics), up, 65 * S)
                .starts_with("bad 900 rows"),
            "judged from the writer's own counters"
        );
    }

    #[test]
    fn while_the_service_waits_for_questdb_the_file_says_so_until_the_limit() {
        let mut watch = WriterHealth::default();
        let early = watch.beat(None, Duration::from_secs(300), 5);
        assert_eq!(early, "ok 5 starting");
        let late = watch.beat(None, START_LIMIT + Duration::from_secs(1), 5);
        assert!(
            late.starts_with("bad not started after 10 minutes"),
            "{late}"
        );
        let path = std::env::temp_dir().join(format!("ingest-start-{}", std::process::id()));
        std::fs::write(&path, &early).expect("write");
        assert!(check_health_file(&path, 6_000_000_000, 30).is_ok());
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn delay_and_lag_come_from_every_connection_of_an_exchange() {
        let (all, ids) = instruments(&["A-USD"]);
        let mk = |endpoint: &str, streams: Streams| {
            Arc::new(ConnStats::new("EXA", endpoint, streams, &ids))
        };
        let market = mk("market", Streams::of(&[Stream::Trades]));
        let public = mk("public", Streams::of(&[Stream::Books]));
        public.lag(7.0);
        market.lag(1.0);
        let feeds = vec![
            Feed {
                exchange: "EXA".into(),
                channel: "trades",
                symbols: 1,
                connections: vec![Arc::clone(&market)],
            },
            Feed {
                exchange: "EXA".into(),
                channel: "books",
                symbols: 1,
                connections: vec![Arc::clone(&public)],
            },
        ];
        let mut r = Reporter::new(feeds, vec![], Arc::new(Metrics::default()), all);
        let rows = r.rows(1);
        // the `public` connection's lag reaches the exchange's rows although trades flow on `market`
        assert_eq!(rows[0].loop_lag_max_ms, Some(7.0));
        assert_eq!(rows[1].loop_lag_max_ms, Some(7.0));
        // and was emptied: the next period has none
        assert_eq!(r.rows(2)[1].loop_lag_max_ms, None);
    }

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

    fn instruments(symbols: &[&str]) -> (Arc<Instruments>, Vec<InstrumentId>) {
        let mut all = Instruments::default();
        let ids = symbols
            .iter()
            .map(|s| {
                all.add(Instrument {
                    exchange: "EXA".into(),
                    symbol: (*s).into(),
                    contract_type: ContractType::Spot,
                    size_unit: SizeUnit::Base,
                    contract_size: 1.0,
                })
            })
            .collect();
        (Arc::new(all), ids)
    }

    fn trades_feed(exchange: &str, ids: &[InstrumentId]) -> (Feed, Arc<ConnStats>) {
        let stats = Arc::new(ConnStats::new(
            exchange,
            "public",
            Streams::of(&[Stream::Trades]),
            ids,
        ));
        let feed = Feed {
            exchange: exchange.into(),
            channel: "trades",
            symbols: 2,
            connections: vec![Arc::clone(&stats)],
        };
        (feed, stats)
    }

    #[test]
    fn rows_cover_feeds_and_the_writer() {
        let (feed, stats) = trades_feed("EXA", &[]);
        stats.events[0].store(10, Relaxed);
        stats.rows[0].store(8, Relaxed);
        let mut r = Reporter::new(
            vec![feed],
            vec![("EXA".into(), "X-USD".into(), "gone".into())],
            Arc::new(Metrics::default()),
            instruments(&["A-USD", "B-USD"]).0,
        );
        let rows = r.rows(1_000_000_000);
        assert_eq!(rows.len(), 2);
        let of = |r: &StatsRow| (r.worker.clone(), r.channel.clone(), r.msgs, r.rows);
        assert_eq!(of(&rows[0]), ("exa".into(), "trades".into(), 10, 8));
        let detail = rows[0].detail.as_deref().unwrap_or("");
        assert!(detail.contains("X-USD"), "{detail}");
        assert_eq!(of(&rows[1]), ("ingest".into(), "writer".into(), 0, 0));
        assert_eq!(rows[1].symbols, 2);
    }

    #[test]
    fn replayed_trades_are_counted_once_on_the_writer_row() {
        let metrics = Arc::new(Metrics::default());
        metrics.skipped(TableChannel::Trades);
        let feeds = vec![trades_feed("EXA", &[]).0, trades_feed("EXB", &[]).0];
        let mut r = Reporter::new(feeds, vec![], metrics, instruments(&[]).0);
        let skipped: Vec<i64> = r.rows(1).iter().map(|r| r.skipped).collect();
        assert_eq!(skipped, [0, 0, 1]);
    }

    #[test]
    fn detail_names_the_symbols() {
        let (all, ids) = instruments(&["A-USD", "B-USD"]);
        let (feed, stats) = trades_feed("EXA", &ids);
        for (id, s) in &stats.symbols {
            if *id == ids[0] {
                s.refused.store(true, Relaxed);
            } else {
                s.subscribed.store(1, Relaxed);
            }
        }
        let mut r = Reporter::new(vec![feed], vec![], Arc::new(Metrics::default()), all);
        let detail = r.rows(1)[0].detail.clone().unwrap_or_default();
        assert!(detail.contains("A-USD refused"), "{detail}");
        assert!(detail.contains("B-USD subscribed, no data yet"), "{detail}");
    }
}

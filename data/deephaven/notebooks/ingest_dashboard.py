"""Ingest health: one row per worker and channel, live (pushed from QuestDB's ingest_stats).

    exec(open('/data/storage/notebooks/ingest_dashboard.py').read())

Tables
  ingest_health   newest numbers per worker/channel; `status` flags workers that fall behind
  ingest_rates    total messages and rows per second per channel (10 s buckets)
  ingest_lag      worst event-loop lag and receipt delay per worker (10 s buckets)
Figures
  ingest_rates_fig, ingest_lag_fig

Reading it: loop lag p99 above ~50 ms means a worker is saturated (it cannot keep up with its
websockets): add workers or lower max_symbols_per_connection in feeds.yaml. Receipt delay is
exchange timestamp -> our receipt (network + venue); it rises with venue load, not ours.
Rejections > 0: QuestDB refused rows (schema mismatch); see the cryptofeed logs.
"""

from deephaven import agg
from deephaven.plot.figure import Figure
from qdb_java import push_table

LAG_WARN_MS = 50
DELAY_WARN_MS = 1000

ingest_stats = push_table("ingest_stats", snapshot="2h", capacity=200_000)

ingest_health = (
    ingest_stats.last_by(["worker", "channel"])
    .update(
        [
            f"status = loop_lag_p99_ms > {LAG_WARN_MS} ? `SATURATED` : "
            f"(delay_p99_ms > {DELAY_WARN_MS} ? `SLOW FEED` : (rejections > 0 ? `REJECTIONS` : `ok`))",
        ]
    )
    # a view column is evaluated when read, so age_s keeps growing for a worker that stopped
    # writing (an `update` column would be fixed when the row arrived and never age)
    .update_view("age_s = (epochMillis(now()) - epochMillis(timestamp)) / 1000.0")
    .view(
        [
            "worker",
            "channel",
            "status",
            "msgs_per_s",
            "rows_per_s",
            "symbols",
            "loop_lag_p99_ms",
            "delay_p50_ms",
            "delay_p99_ms",
            "rejections",
            "rss_mb",
            "venues",
            "age_s",
            "timestamp",
        ]
    )
    .sort(["status", "worker", "channel"])
)

_bucketed = ingest_stats.update("t = lowerBin(timestamp, 10 * SECOND)")

ingest_rates = _bucketed.agg_by([agg.sum_(["msgs_per_s", "rows_per_s"])], by=["t", "channel"]).sort(
    ["t", "channel"]
)

ingest_lag = _bucketed.agg_by(
    [agg.max_(["loop_lag_p99_ms", "delay_p99_ms"])], by=["t", "worker"]
).sort(["t", "worker"])

ingest_rates_fig = (
    Figure()
    .plot_xy(series_name="msgs/s", t=ingest_rates, x="t", y="msgs_per_s", by=["channel"])
    .chart_title(title="Messages per second, by channel")
    .show()
)

ingest_lag_fig = (
    Figure()
    .plot_xy(
        series_name="loop lag p99 (ms)", t=ingest_lag, x="t", y="loop_lag_p99_ms", by=["worker"]
    )
    .chart_title(title="Event-loop lag p99 per worker (ms): above 50 = saturated")
    .show()
)

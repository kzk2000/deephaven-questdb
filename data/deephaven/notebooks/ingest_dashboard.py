"""Ingest health: one row per `worker` and channel, live (pushed from QuestDB's ingest_stats).

Column `worker`: `ingest` is the writer (channel `writer`: the one QWP sender, its rejections / discarded / resent
counters); every other value is an exchange in lower case (`coinbase`, `okx`, ...) with one row per channel
it runs: trades, bbo, books, liquidity. Nothing here names an exchange: a new one appears by itself.

    exec(open('/data/storage/notebooks/ingest_dashboard.py').read())

Tables
  ingest_health   newest numbers per `worker`/channel; `status` is the feed's state when it is not live,
                  else it flags sources that fall behind
  ingest_rates    total messages and rows per second per channel (10 s buckets)
  ingest_lag      worst event-loop lag and receipt delay per `worker` (10 s buckets)
  ingest_configured  what config/feeds.yaml asks for: exchange, table, symbols, freshness limit
Figures
  ingest_rates_fig, ingest_lag_fig

Reading it: loop lag p99 above ~50 ms means a feed is saturated (it cannot keep up with its
websockets): lower max_symbols_per_connection in config/exchanges/<exchange>.yaml. Receipt delay is
exchange timestamp -> our receipt (network + venue); it rises with venue load, not ours.
Rejections > 0: QuestDB refused rows (schema mismatch); see the ingest logs (`make logs-ingest`).
"""

import feeds_config
from deephaven import agg, new_table
from deephaven.column import double_col, int_col, string_col
from deephaven.plot.figure import Figure
from qdb_live import push_table

LAG_WARN_MS = 50
DELAY_WARN_MS = 1000

_cfg = feeds_config.load()
_limits = _cfg.freshness_limits()
_rows = [
    (v.name, _cfg.label(v.name), table, len(v.instruments), _limits[table, v.name])
    for v in _cfg.venues
    for table in _cfg.tables(v)
]
ingest_configured = new_table(
    [
        string_col("exchange", [r[0] for r in _rows]),
        string_col("name", [r[1] for r in _rows]),
        string_col("table", [r[2] for r in _rows]),
        int_col("symbols", [r[3] for r in _rows]),
        double_col("max_age_s", [float(r[4]) for r in _rows]),
    ]
)

ingest_stats = push_table("ingest_stats", snapshot="2h", capacity=200_000)

ingest_health = (
    ingest_stats.last_by(["worker", "channel"])
    .update(
        [
            "status = state != null && state != `live` ? state.toUpperCase() : "
            f"loop_lag_p99_ms > {LAG_WARN_MS} ? `SATURATED` : "
            f"(delay_p99_ms > {DELAY_WARN_MS} ? `SLOW FEED` : (rejections > 0 ? `REJECTIONS` : `ok`))",
        ]
    )
    # a view column is evaluated when read, so age_s keeps growing for a source that stopped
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
            "last_live_age_s",
            "reconnects",
            "book_errors",
            "rejections",
            "discarded",
            "resent",
            "detail",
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
    .chart_title(title="Event-loop lag p99 per source (ms): above 50 = saturated")
    .show()
)

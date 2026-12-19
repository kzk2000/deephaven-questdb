# Notebooks and the Python libraries

Directory: `data/deephaven/notebooks/` (in the base stack `/data/storage/notebooks`, on PYTHONPATH; in a personal
server `notebooks/shared`, read-only). Short list: [notebooks README](../data/deephaven/notebooks/README.txt).

## Which read path

| Need | Use |
|---|---|
| Recent rows, lowest latency | `qdb_live.push_table(table, snapshot="15m", capacity=200_000, symbols=None)`; `capacity=None` append-only, `0` blink |
| A whole table of any size, exact, paged from QuestDB, new rows pushed | `qdb_live.tds_table(table, history_seconds=600, ...)`: the Java TableDataService ([design](../docker/deephaven/plugin/README.md#java-tabledataservice-qdb-deephaven-tdsjar)) |
| A view, `LATEST ON`, aggregate | `qdb_feed.feed_query` (polled) |
| Raw rows, polled and bounded | `qdb_feed.feed_table` |
| One-off analysis | `qdb.run_query` / `get_trades` / `get_candles` / `get_orderbooks` (static, QWP) |

Push and TDS tables need the jars on `EXTRA_CLASSPATH` (the compose image has them) and the pub/sub port 9010; they
cannot read materialized views (views rewrite buckets).

## Libraries (`lib/`)

- `qdb.py`: static access over QWP only. `run_query(query)` returns a Deephaven table (Arrow via
  `qdb_qwp.QwpReader`: nanosecond timestamps, nested arrays typed `double[][]`); `to_table()` converts an Arrow table
  (timestamp[us] -> timestamp[ns, tz=UTC], large_list -> list); `get_trades`, `get_candles`, `get_orderbooks`.
  Stored timestamps are `TIMESTAMP_NS`; Deephaven rejects MICROSECOND units, so static loads go through
  `to_table()`.
- `qdb_qwp.py`: `QwpReader`, QuestDB's WebSocket protocol as Arrow (no per-row Python conversion). QWP cannot push,
  so readers poll. `DOUBLE[][]` columns arrive as real `double[][]` (usable in formulas, e.g. `bids[0][0]`):
  `qdb_qwp.schema()` reads the true dimensions from `table_columns()` and adds a `deephaven:type="double[][]"` field
  hint (a zero-row QWP result cannot tell `DOUBLE[]` from `DOUBLE[][]`). `QwpReader(flatten_arrays=True)` gives
  JSON strings.
- `qdb_live.py`: `push_table`, `push_close(table, symbols)`, `tds_table`, `tds_close(table)`, `stats()`, `close_all()`; a TDS table
  has `.stats()`. `tds_table(settle_ms=0)`: settle 0 for every table (the shared writer stamps them all); pass
  `settle_ms=` for a table stamped by another clock. A re-run with the same arguments returns the same table; any
  option that differs starts another instance (kept until `tds_close(table)`). A TDS table that cannot continue
  (table dropped or recreated, too many late rows, schema change) fails in Deephaven and the next call starts a new
  one; a short outage such as a QuestDB restart recovers by itself. `push_close(table, symbols=...)` closes only the
  subscriptions made with that filter.
- `qdb_feed.py`: polls QuestDB and publishes each row once through a table publisher.
  `feed_table(name, history_seconds=900, capacity=100_000, where=...)` for raw rows (a bounded `ring_table` by
  default; `capacity=None` opts into unbounded append-only; rows appear within ~0.25 s and late rows are appended,
  not left out); `feed_query(sql, key_columns, poll_seconds=1.0, ...)` for the current result of any SQL (a view,
  `LATEST ON`, a rolling aggregate), publishing only rows whose values changed and keeping one row per key.
  Materialized views can rewrite buckets (and the period views lag the open one), so they are read through
  `feed_query`. Compute belongs in QuestDB views (`perps_trades_10s`, `perps_liquidity`, `perps_liquidity_1m`, TTL
  2-3 days); Deephaven should only hold small state tables.
- `qdb_auth.py`: `conf(...)` (adds the bearer token when `QDB_TOKEN_FILE` / `QDB_TOKEN` is set) and `host()`
  (`QDB_HOST`, default `questdb`; the portal sets it in user and app containers).
- `qdb_apps.py`: `published(app, table)` consumes a published app's table after portal authorization.
- `feeds_config.py`: the one reader of `config/feeds.yaml` and `config/exchanges/*.yaml` (folder: env
  `FEEDS_CONFIG_DIR`, default `/config`; typed, cached per file mtime, errors name file and key; needs PyYAML only,
  Python >= 3.12). Selection rules: `spot_symbols()` / `spot_exchanges()` (spot chart), `perp_assets(dashboard,
  min_venues)`, `linear_perp_per_exchange(dashboard)` (arbitrage board: one linear contract per exchange and base
  coin, the quote of the exchange's first linear symbol rule). A symbol's `dashboards: [...]` tag limits it.
  Display names, colours, fees, coverage notes and freshness limits live in the exchange files. A notebook started
  without a configured ticker shows an empty table; preferences (`PD_REF_DEFAULT`, `PREFERRED_SYMBOL`) fall back to
  the first configured one. `tests/unit/test_no_hardcoded_venues.py` fails when an exchange name or ticker literal
  comes back into the notebooks, libs or `scripts/health_check.py`.
- `crossarb_lib.py`, `perps_dash_lib.py`: dashboard logic (unit tested in `docker/cryptofeed/tests/unit/`).

## Notebooks

Top level: `trades_live_push.py` (Java push), `orderbooks_live.py` (Java TDS: binds `orderbooks`,
`history_seconds=900`, adds `latency_seconds` from `receipt_timestamp`), `ingest_dashboard.py` (worker health from
`ingest_health`), `trades_chart_live.py` (TradingView candles + volume, tick lines; `tds_table("trades",
history_seconds=600)`; the `tvl` plugin (0.1.0 pinned; 0.0.1 had no `tvl.legend`); candles are binned with `agg_by` because the
plugin's `auto_bin` produced a 0-based price axis), `perps_dashboard.py`, `crossarb_dashboard.py`.
`examples/`: `trades_static.py` binds `trades_static`, `orderbooks_static.py` binds `orderbooks_static`,
`trades_chart_simple.py`, `trades_live_paged_history.py` (Java TDS), `portal_publish_demo.py`. Live notebooks bind
`trades` / `orderbooks`.

Notebooks that need the config run with `/config` mounted (base compose, tenants, portal servers and published
apps: `PORTAL_CONFIG_DIR`); outside a container set `FEEDS_CONFIG_DIR=<repo>/config`.

### Perps dashboard

`perps_dashboard.py` (+ `lib/perps_dash_lib.py`), widget `perps_dashboard`, run with
`exec(open('/data/storage/notebooks/perps_dashboard.py').read())` (~12 s, re-runnable; derived tables live in
`pd_scope`). Deribit vs other venues: depth/slippage matrices, prices & basis, volume & flow. All compute is in
QuestDB views, polled by `qdb_feed.feed_query` (~2k rows in Deephaven, no raw ticks).

deephaven.ui quirks: memoized components with event handlers stop responding to clicks; `use_table_data` keeps its
first table, so key components by selection. That keying has a cosmetic cost: when a keyed component unmounts (coin
switch, fee preset on the crossarb dashboard; any `use_table_data` component), a table update already handed to the
thread pool still calls the dead context's `use_state` setter, so deephaven-plugin-ui 0.44.1 logs
`KeyError: 'Key 0 not initialized'` / `'Key 1 ...'` (the two `use_state`s inside `use_table_data`;
`RenderContext.set_state` via `ElementMessageStream._process_callable_queue`). Measured 4 tracebacks for one coin
switch + one preset click, 0 per minute while idle; nothing breaks. It is upstream (no issue found in
deephaven/deephaven-plugins); the only code-side fix would be not re-keying, which `use_table_data` does not allow.

### Cross-exchange arbitrage board

`crossarb_dashboard.py` (+ `lib/crossarb_lib.py`, tests `docker/cryptofeed/tests/unit/test_crossarb_lib.py`): gross
and net edge per ordered venue pair for linear perps on the 5 venues for BTC/ETH/SOL, on the `orderbooks` + `bbo`
push feeds (`qdb_live.push_table`, ms latency, not polled). STALE pairs are never counted; USDC venues (Deribit,
Hyperliquid) vs USDT venues include the USDT/USDC basis (not FX-adjusted). Quote time = `receipt_timestamp`; the
per-venue latest quote is `agg sorted_last` on it (merging the `orderbooks` and `bbo` subscriptions: newest
`receipt_timestamp` per venue wins).

- Starts with the server: Application Mode (`docker/deephaven/app.d/crossarb.app` + `crossarb_startup.py`, mounted
  at `/app.d`, `-Ddeephaven.application.dir=/app.d` in `START_OPTS`) exec()s the notebook in the console's global
  scope with 5 retries, so `http://localhost:10000/iframe/widget/?name=crossarb_dashboard` works right after
  `make up`. Re-running `exec(open('/data/storage/notebooks/crossarb_dashboard.py').read())` from the IDE reuses
  the same push subscription / tracker / log. Widget `crossarb_dashboard`; it opens no default IDE layout.
- Tables and chart of each underlying are built once per run; fees / stale-after / threshold are rows of two tiny
  `DynamicTableWriter` tables the pair formulas join against, so a switch or parameter edit rebuilds nothing.
- Episode state is bounded: the tracker keeps closed episodes 24 h / 5,000 (`KEEP_HOURS` / `KEEP_EPISODES` in
  `crossarb_lib`); episode changes go through a table publisher into a `ring_table` of 20,000 rows; the log and
  stats read the newest 5,000 episodes snapshotted on the 0.2 s pair-sample trigger (same cycle as the samples),
  cut to the same window; the `time_table` triggers are blink tables; both push subscriptions carry `symbols=`.
- Browser path of the KPI tiles and the matrix: one "board" table per underlying (its pairs + the 6-minute max +
  the episode statistics joined on as columns) and one table listener per underlying (`CaLive`, shared by every
  browser tab) that runs in the update cycle, builds the displayed text (`crossarb_lib.live_model`) and sets the
  components' state only when that text changed: one render and one document patch per visible change. They used
  `ui.use_table_data` on four tables: each update copied its table to pandas on deephaven.ui's single executor
  thread (`deephaven.server.executors`: "serial" and "concurrent" share ONE server thread for every widget and
  tab), after waiting for the update graph's shared lock, and re-rendered once per table, so a sample cost several
  renders and whole-document patches per tab (the browser rebuilds the whole element tree per patch). Measured
  before (e2e, loaded host): KPI sample -> tile in the browser p50 1061 / p90 1742 ms. Measure with
  `docker/e2e/crossarb_tile_latency.py --url <deephaven>` (read-only, Playwright + Chrome). The history chart
  then dominated: at 2 Hz with plotly's WebGL lines (the default above a row count) the browser's main thread was
  busy (long tasks p90 250-320 ms) and each patch waited for it. Now 1 Hz (`CA_HIST_SAMPLE`, ring 18,000 rows =
  6 min) and `render_mode="svg"`: receipt -> tile p50 / p90 0.78-1.15 / 1.04-1.65 s -> 0.34 / 0.50 s, long tasks
  p90 86 ms (e2e, Deephaven capped at 2 CPUs, 120 s each, final release check 2026-12-14).
- `ca_hist_raw` is `ring_table(blink tick view .join(pairs, on=[]))`: `snapshot_when(blink_trigger, history=True)`
  throws `AssertionFailure updateToSend.removed.empty()` (removals reach the append-only result), and a
  `ring_table` of an append-only parent never frees it.
- Names other than `ca_*` (e.g. classes) are shared globals: never exec a renamed copy of the notebook in the live
  server.

## Java TDS in notebooks

`history_seconds` bounds how far back a table starts; keep it below the table's TTL (`orderbooks` keeps 1-2 h, the
notebook uses 900 s). A table keeps every row since it started, so once QuestDB's TTL drops a partition under
published rows (orderbooks: about an hour after start) those rows read as null rows (`missing_rows`, one WARN):
keep formulas over array / object columns null-safe (`orderbooks_live.py`: `bids == null ? NULL_DOUBLE : bids[0][0]`). Counters: `table.stats()` (late_rows, missing_rows, settle_ms, lag_ms, ...). A refused
`SUBSCRIBE ... PROGRESS` or `HISTOGRAM ... WHERE` fails `tds_table` at start ("the QuestDB pub/sub plugin (qdb.pubsub) is too old"): the QuestDB image
must carry the current plugin. A DH editor closing a notebook writes its buffer back to the file (see CLAUDE.md).

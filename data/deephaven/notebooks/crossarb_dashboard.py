"""
Cross-exchange arbitrage board for LINEAR perpetuals: buy at the best ask on venue A, sell at
the best bid on venue B, same underlying, live from QuestDB.

Venues and underlyings come from config/ (feeds.yaml, exchanges/*.yaml): one linear perp per
exchange and base coin, the quote being that of the exchange's first linear symbol rule
(crossarb_lib.perp_membership). Inverse -USD-PERP and other quote currencies are not compared.
Venues quoted in different stablecoins include their basis in the edge (not FX-adjusted). A slow
venue shows STALE cells with the quote age.

For every underlying and every ordered venue pair it shows the gross edge (bps), the net edge
after taker fees, the executable size (the smaller of the two top-of-book sizes, base coin) and
the USD profit at that size. A pair whose either leg is older than the staleness threshold is
marked STALE and is never counted as an opportunity (venues update at very different rates, a
stale "arb" is fake).

Usage:
    exec(open('/data/storage/notebooks/crossarb_dashboard.py').read())

Widget created:
    - crossarb_dashboard (http://localhost:10000/iframe/widget/?name=crossarb_dashboard)

Other top-level names are prefixed `ca_` so they do not collide with other notebooks.

Data flow (why the push path): an arbitrage window can last tens of milliseconds, so the board
reads the `orderbooks` and `bbo` tables (bbo = Hyperliquid's 1-level top of book, whose full
book channel updates only every ~10 s) through QuestDB push subscriptions (qdb_live.push_table, rows
reach Deephaven ~ms after the commit) instead of a polled feed (0.25 s+) or the position
addressed TableDataService table (~0.4 s). Only the best level is needed, so the book arrays
are reduced to scalars at once and Deephaven keeps small state:
    push (blink, snapshot 2 m)  ->  best bid/ask view  ->  last_by(exchange, symbol)   ~20 rows
    (orderbooks and bbo merged; per key the row with the newest receipt time wins)
    latest x latest on symbol   ->  every ordered pair                                  ~50 rows
    pairs sampled every 0.2 s   ->  the live matrix / ladder / pairs tables (fees, staleness
                                     and threshold are applied per sample, so editing them is
                                     instant and needs no history rewrite); the KPI tiles and
                                     the matrix read one "board" table per underlying through
                                     one in-cycle listener (CaLive) that builds their text and
                                     pushes it to the browser only when it changed
    pairs sampled every 0.5 s   ->  ring of ~6 min for the chart and the "max edge" KPI
    a table listener            ->  opportunity episodes (crossarb_lib.EpisodeTracker, exact
                                     per quote update, not per sample) -> log table
The subscription, tracker and log survive re-runs of this notebook (stored on the qdb_feed
module, which exec does not reload); everything derived is rebuilt in `ca_scope`, released on
re-run. Fees / staleness / threshold edited in the UI also drive the episode tracker (one shared
tracker: the last edit by any browser tab wins).
"""

import hashlib
import importlib
import threading
import time
from pathlib import Path

import crossarb_lib
import deephaven.plot.express as dx
import deephaven.ui as ui
import qdb_feed
import qdb_live
from deephaven import DynamicTableWriter, agg, dtypes, merge, new_table, time_table
from deephaven.column import double_col, int_col, long_col, string_col
from deephaven.execution_context import get_exec_ctx
from deephaven.liveness_scope import LivenessScope
from deephaven.stream.table_publisher import table_publisher
from deephaven.table import TableDefinition
from deephaven.table_factory import ring_table
from deephaven.table_listener import listen

ca_lib = importlib.reload(crossarb_lib)

try:
    for _ca_l in ca_live.values():  # noqa: F821 (the previous run's view-model listeners)
        _ca_l.stop()
except NameError:
    pass
try:
    ca_scope.release()  # noqa: F821 (defined by the previous run)
except NameError:
    pass
ca_scope = LivenessScope()

# =============================================================================
# Configuration
# =============================================================================

CA_SAMPLE = "PT0.2S"  # live tables tick at 5 Hz (the push itself is faster)
# chart / KPI history: 1 Hz and an SVG chart (render_mode="svg" in ca_chart) keep the browser's main thread free
# for the tiles: measured on the e2e stack, receipt -> tile p50 / p90 0.8-1.2 s / 1.0-1.7 s with 2 Hz WebGL,
# 0.34 s / 0.50 s with this (browser long tasks p90 250-320 -> 86 ms)
CA_HIST_SAMPLE = "PT1S"
CA_HIST_ROWS = 18_000  # ~6 min at ~50 pairs x 1 Hz
CA_SNAPSHOT = "2m"  # initial rows of the subscription (a quiet venue still shows a quote)
CA_DEFAULT_STALE_S = 2.0
CA_DEFAULT_THRESHOLD_BPS = 0.5  # 0 shows every sub-bp flicker (hundreds of episodes a minute)
CA_LOG_ROWS = 200
# Bounded episode state: the tracker keeps closed episodes for CA_KEEP_HOURS and at most
# CA_KEEP_EPISODES of them; the table of episode changes is a ring of CA_EPISODE_EVENTS rows
# (an episode emits ~2-10 change rows), so neither the tracker nor Deephaven grows with uptime.
CA_KEEP_EPISODES = crossarb_lib.KEEP_EPISODES
CA_KEEP_HOURS = crossarb_lib.KEEP_HOURS
CA_EPISODE_EVENTS = 4 * CA_KEEP_EPISODES

CA_UP, CA_DOWN, CA_WARN, CA_MUTED = (
    crossarb_lib.UP,
    crossarb_lib.DOWN,
    crossarb_lib.WARN,
    crossarb_lib.MUTED,
)
CA_FMT = {"minimumFractionDigits": 1, "maximumFractionDigits": 2}
CA_NUM = {"fontVariantNumeric": "tabular-nums"}

# =============================================================================
# Persistent state: subscription, tracker, episode log (reused across re-runs)
# =============================================================================

_ca_registry = qdb_feed.__dict__.setdefault("_ca_state", {})
_ca_persist = qdb_feed.__dict__.setdefault("_ca_persist_scope", LivenessScope())
# the sources of the latest-quote table are part of the version: a change rebuilds the engine too
CA_SOURCES = b"orderbooks+bbo(symbol filter),receipt_timestamp,sorted_last,bounded episodes"
# the hash also covers the configured universe: a changed config/ rebuilds the registry
_ca_lib_hash = hashlib.md5(
    Path(ca_lib.__file__).read_bytes() + CA_SOURCES + repr(ca_lib.membership_rows()).encode()
).hexdigest()


def _ca_quote_view(push, bid, bid_sz, ask, ask_sz):
    """Best bid / ask rows (Symbol, Venue, Ts, TsNs, Bid, BidSz, Ask, AskSz) of a pushed table."""
    return (
        push.view(
            [
                # receipt_timestamp (the ingest's clock) is the quote time: `timestamp` is the server's
                # arrival time, shared by every row of a frame and fresh even for a spool replay
                "Ts = isNull(receipt_timestamp) ? timestamp : receipt_timestamp",
                "Exchange = exchange",
                "Symbol = symbol",
                f"Bid = {bid}",
                f"BidSz = {bid_sz}",
                f"Ask = {ask}",
                f"AskSz = {ask_sz}",
            ]
        )
        .where("Bid > 0 && Ask >= Bid && BidSz > 0 && AskSz > 0")
        .update_view(["Venue = " + ca_lib.label_expr("Exchange"), "TsNs = epochNanos(Ts)"])
        .view(["Symbol", "Venue", "Ts", "TsNs", "Bid", "BidSz", "Ask", "AskSz"])
    )


with _ca_persist.open():
    # blink tables: only rows of the current cycle are held; the aggregation below keeps one row
    # per key. Each is subscribed once for the life of the server (a re-run reuses it).
    # orderbooks also holds every spot book and the other perps: QuestDB sends only the compared
    # perp symbols. A subscription made without that filter is closed and replaced.
    # a subscription that stopped for good (its table's schema changed) is replaced by a re-run,
    # together with the merged quote tables built on it
    for _ca_k, _ca_t in (("books_q", "orderbooks"), ("bbo_q", "bbo")):
        if _ca_k in _ca_registry and not qdb_live.push_live(_ca_t):
            del _ca_registry[_ca_k]
            _ca_registry.pop("latest_base", None)
            _ca_registry.pop("latest_ext", None)
    _ca_book_syms = ca_lib.book_symbols()
    if _ca_registry.get("book_syms") != _ca_book_syms:
        if "books_q" in _ca_registry:
            qdb_live.push_close(
                "orderbooks", symbols=_ca_registry.get("book_syms")
            )  # the old filter: only ours
            del _ca_registry["books_q"]
        _ca_registry["book_syms"] = _ca_book_syms
    if "books_q" not in _ca_registry:
        # a new subscription: one made before receipt_timestamp existed lacks that column
        _ca_push = qdb_live.push_table(
            "orderbooks", snapshot=CA_SNAPSHOT, capacity=0, symbols=_ca_book_syms
        )
        _ca_registry["books_q"] = (
            _ca_push,
            _ca_quote_view(
                _ca_push,
                ca_lib.best_level_expr("bids", 0),
                ca_lib.best_level_expr("bids", 1),
                ca_lib.best_level_expr("asks", 0),
                ca_lib.best_level_expr("asks", 1),
            ),
        )
    # bbo also holds spot top of book (Coinbase / Kraken BTC-USD ...): QuestDB sends only the
    # compared perp symbols. A subscription made without that filter is closed and replaced.
    _ca_bbo_syms = ca_lib.bbo_symbols()
    if _ca_registry.get("bbo_syms") != _ca_bbo_syms:
        if "bbo_q" in _ca_registry:
            qdb_live.push_close(
                "bbo", symbols=_ca_registry.get("bbo_syms")
            )  # the old filter: only ours
            del _ca_registry["bbo_q"]
        _ca_registry["bbo_syms"] = _ca_bbo_syms
    if "bbo_q" not in _ca_registry:
        _ca_bbo_push = qdb_live.push_table(
            "bbo", snapshot=CA_SNAPSHOT, capacity=0, symbols=_ca_bbo_syms
        )
        _ca_registry["bbo_q"] = (
            _ca_bbo_push,
            _ca_quote_view(_ca_bbo_push, "bid", "bid_size", "ask", "ask_size"),
        )
ca_push, ca_books_q = _ca_registry["books_q"]
ca_bbo_push, ca_bbo_q = _ca_registry["bbo_q"]

# Per (symbol, venue) the quote with the newest receipt time of the 20-level book rows and the
# 1-level bbo rows. Not last_by: rows of one frame share a server timestamp and commit order is
# not receipt order, so the last row of a cycle can be an older book.
with _ca_persist.open():
    if "latest_base" not in _ca_registry or _ca_registry.get("base_hash") != _ca_lib_hash:
        # (the order-by column is not part of the result, so TsNs is carried under an alias)
        _ca_registry["latest_base"] = (
            merge([ca_books_q, ca_bbo_q])
            .agg_by(
                [agg.sorted_last("TsNs", ["Ts", "TsN = TsNs", "Bid", "BidSz", "Ask", "AskSz"])],
                by=["Symbol", "Venue"],
            )
            .view(["Symbol", "Venue", "Ts", "TsNs = TsN", "Bid", "BidSz", "Ask", "AskSz"])
        )
        _ca_registry["base_hash"] = _ca_lib_hash
ca_latest_base = _ca_registry["latest_base"]

# keep only the linear perps of the five venues and rename them to (underlying, venue label)
# (crossarb_lib.perp_membership is the definition; this join table is built from it)
with _ca_persist.open():
    if "latest_ext" not in _ca_registry or _ca_registry.get("ext_lib_hash") != _ca_lib_hash:
        _m = list(zip(*ca_lib.membership_rows()))
        _ca_map = new_table(
            [
                string_col("MapVenue", list(_m[0])),
                string_col("MapSymbol", list(_m[1])),
                string_col("Underlying", list(_m[2])),
                string_col("VenueLabel", list(_m[3])),
            ]
        )
        _ca_registry["latest_ext"] = ca_latest_base.join(
            _ca_map,
            on=["Venue = MapVenue", "Symbol = MapSymbol"],
            joins=["Underlying", "VenueLabel"],
        ).view(
            ["Symbol = Underlying", "Venue = VenueLabel", "Ts", "TsNs", "Bid", "BidSz"]
            + ["Ask", "AskSz"]
        )
        _ca_registry["ext_lib_hash"] = _ca_lib_hash
ca_latest = _ca_registry["latest_ext"]


def _ca_col(name, values):
    """A one-row column of the episode table's type."""
    t = CaEngine.COLUMNS[name]
    if t == dtypes.string:
        return string_col(name, values)
    return (long_col if t == dtypes.int64 else double_col)(name, values)


class CaEngine:
    """Episode tracker + log writer + listeners; one per version of crossarb_lib."""

    COLUMNS = {
        "Id": dtypes.int64,
        "Symbol": dtypes.string,
        "Buy": dtypes.string,
        "Sell": dtypes.string,
        "StartNs": dtypes.int64,
        "EndNs": dtypes.int64,  # -1 while open
        "LastNs": dtypes.int64,
        "PeakNetBps": dtypes.double,
        "PeakGrossBps": dtypes.double,
        "Size": dtypes.double,
        "ProfitUsd": dtypes.double,
        "Ticks": dtypes.int64,
    }

    DEFINITION = TableDefinition(COLUMNS)

    def __init__(self, lib, latest):
        # a blink table fed by a publisher; `episode_events` is a ring of the last rows, so the
        # episode state in Deephaven is bounded (an append-only writer table never shrinks)
        self.blink, self.publisher = table_publisher("ca_episode_events", self.DEFINITION)
        self.events = ring_table(self.blink, CA_EPISODE_EVENTS)
        self.exec_ctx = get_exec_ctx()
        self.tracker = lib.EpisodeTracker(
            emit=self._emit,
            keep_episodes=CA_KEEP_EPISODES,
            keep_hours=CA_KEEP_HOURS,
            fees=lib.preset_fees(lib.DEFAULT_PRESET, lib.perp_labels()),
            stale_s=CA_DEFAULT_STALE_S,
            threshold_bps=CA_DEFAULT_THRESHOLD_BPS,
        )
        self.errors = 0
        self.lock = threading.Lock()
        self.quote_listener = listen(latest, self._on_update, do_replay=True)
        self.ticker = time_table("PT1S", blink_table=True)  # only the tick is used
        self.sweep_listener = listen(self.ticker, self._on_tick)

    def _emit(self, ep):
        row = [
            ep.id,
            ep.symbol,
            ep.buy,
            ep.sell,
            ep.start_ns,
            -1 if ep.end_ns is None else ep.end_ns,
            ep.last_ns,
            ep.peak_net_bps,
            ep.peak_gross_bps,
            ep.best_size,
            ep.best_profit_usd,
            ep.ticks,
        ]
        with self.exec_ctx:
            self.publisher.add(
                new_table([_ca_col(c, [v]) for c, v in zip(self.COLUMNS, row, strict=True)])
            )

    def _on_update(self, update, is_replay):
        cols = ["Symbol", "Venue", "TsNs", "Bid", "BidSz", "Ask", "AskSz"]
        try:
            rows = []
            for part in (update.added(cols), update.modified(cols)):
                if part:
                    rows.extend(zip(*(part[c] for c in cols)))
            now_ns = time.time_ns()
            with self.lock:
                for sym, ven, ts, bid, bsz, ask, asz in rows:
                    self.tracker.on_quote(
                        str(sym), str(ven), float(bid), float(bsz), float(ask), float(asz),
                        int(ts), now_ns,
                    )  # fmt: skip
        except Exception as e:  # never let the listener die silently
            self.errors += 1
            print(f"[crossarb] tracker error: {type(e).__name__}: {e}")

    def _on_tick(self, update, is_replay):
        try:
            with self.lock:
                self.tracker.sweep(time.time_ns())
        except Exception as e:
            self.errors += 1
            print(f"[crossarb] sweep error: {type(e).__name__}: {e}")

    def set_params(self, fees, stale_s, threshold_bps):
        with self.lock:
            self.tracker.set_params(fees=fees, stale_s=stale_s, threshold_bps=threshold_bps)

    def stop(self):
        for h in (self.quote_listener, self.sweep_listener):
            try:
                h.stop()
            except Exception:
                pass


_ca_old = _ca_registry.get("engine")
if _ca_old is not None and _ca_old[0] != _ca_lib_hash:
    _ca_old[1].stop()
    _ca_old = None
with _ca_persist.open():
    if _ca_old is None:
        _ca_registry["engine"] = (_ca_lib_hash, CaEngine(ca_lib, ca_latest))
ca_engine = _ca_registry["engine"][1]

# Live parameters (fees per venue, stale-after, threshold) are rows of two tiny tables that the
# pair formulas join against, so editing a parameter updates ~6 rows and recomputes the sampled
# edge columns in place: no derived table, sampler or chart figure is rebuilt. The writers persist
# across re-runs (the last edit by any browser tab wins, like the episode tracker).
with _ca_persist.open():
    if "params" not in _ca_registry:
        _fw = DynamicTableWriter({"Venue": dtypes.string, "Fee": dtypes.double})
        _ow = DynamicTableWriter(
            {"K": dtypes.int32, "StaleS": dtypes.double, "ThrBps": dtypes.double}
        )
        for _v, _f in ca_lib.preset_fees(ca_lib.DEFAULT_PRESET, list(ca_lib.perp_labels())).items():
            _fw.write_row(_v, float(_f))
        _ow.write_row(1, CA_DEFAULT_STALE_S, CA_DEFAULT_THRESHOLD_BPS)
        _ca_registry["params"] = (_fw, _ow)
ca_fee_writer, ca_opt_writer = _ca_registry["params"]


def ca_write_params(fees, stale_s, threshold_bps):
    """Publish the parameters to the formulas (visible within one update cycle, ~0.25 s)."""
    for venue, fee in fees.items():
        ca_fee_writer.write_row(str(venue), float(fee))
    ca_opt_writer.write_row(1, float(stale_s), float(threshold_bps))


# =============================================================================
# Derived tables (rebuilt on every run, released with ca_scope)
# =============================================================================

with ca_scope.open():
    # blink triggers: the snapshots only need the tick (and its Timestamp), not the history
    ca_trigger = time_table(CA_SAMPLE, blink_table=True)
    ca_hist_trigger = time_table(CA_HIST_SAMPLE, blink_table=True)

    # every ordered pair of venues quoting the same symbol: buy the ask of A, sell the bid of B
    _ca_buy = ca_latest.view(["Symbol", "BuyEx = Venue", "AskTs = Ts", "Ask", "AskSz"])
    _ca_sell = ca_latest.view(["Symbol", "SellEx = Venue", "BidTs = Ts", "Bid", "BidSz"])
    ca_pairs_raw = _ca_buy.join(_ca_sell, on=["Symbol"]).where("BuyEx != SellEx")

    ca_samples = ca_pairs_raw.snapshot_when(ca_trigger, stamp_cols=["SampleTs = Timestamp"])
    # chart history: a blink trigger cross-joined (no key) with the pairs gives the pairs of every
    # tick as blink rows (`snapshot_when(history=True)` of a blink trigger passes the trigger's
    # removals into an append-only result: AssertionFailure `updateToSend.removed.empty()`, and an
    # append-only history is unbounded anyway); the ring keeps the last CA_HIST_ROWS of them
    ca_hist_raw = ring_table(
        ca_hist_trigger.view(["SampleTs = Timestamp"]).join(ca_pairs_raw, on=[]),
        CA_HIST_ROWS,
    )
    ca_lat_samples = ca_latest.snapshot_when(ca_trigger, stamp_cols=["SampleTs = Timestamp"])

    # episodes: one row per id of the ring of change rows (older episodes roll out with it); the
    # log and its statistics never see more than CA_KEEP_EPISODES of the last CA_KEEP_HOURS
    ca_episodes = ca_engine.events.last_by(["Id"])
    # the newest CA_KEEP_EPISODES (incremental), snapshotted with the pair samples (same trigger,
    # same cycle: the log, its statistics and the tiles move together, within ~0.2 s of an
    # episode change; the snapshot also gives open episodes a running duration), then cut to
    # the last CA_KEEP_HOURS
    ca_recent = (
        ca_episodes.sort_descending(["Id"])
        .head(CA_KEEP_EPISODES)
        .snapshot_when(ca_trigger, stamp_cols=["SampleTs = Timestamp"])
        .where(f"EndNs < 0 || EndNs > epochNanos(SampleTs) - {int(CA_KEEP_HOURS * 3600e9)}L")
    )
    ca_log = (
        ca_recent.head(CA_LOG_ROWS)
        .update_view(
            [
                "Start = epochNanosToInstant(StartNs)",
                "IsOpen = EndNs < 0",
                "DurationS = ((IsOpen ? epochNanos(SampleTs) : EndNs) - StartNs) / 1e9",
                "Status = IsOpen ? `OPEN` : `CLOSED`",
                "Pair = Buy + ` > ` + Sell",
                "Basis = ("
                + ca_lib.cross_quote_expr("Buy", "Sell")
                + ") ? `"
                + ca_lib.basis_label()
                + "` : `-`",
            ]
        )
        .view(
            ["Id", "Start", "Symbol", "Pair", "Basis", "Status", "DurationS", "PeakNetBps"]
            + ["PeakGrossBps", "Size", "ProfitUsd"]
        )
    )
    ca_log_stats = ca_recent.agg_by(
        [
            agg.count_("N"),
            agg.sum_("TotalProfit = ProfitUsd"),
            agg.max_("BestNet = PeakNetBps"),
        ]
    ).update_view(["K = 1"])


class CaLive:
    """View model of one underlying's KPI tiles and matrix, shared by every browser tab.

    A table listener on the board table runs in the update cycle of each sample (the rows are
    consistent there, so no snapshot / lock / pandas copy), builds the displayed text
    (`crossarb_lib.live_model`) and hands it to the subscribed components only when it changed.
    `use_table_data` instead copied each of four tables to pandas on the single deephaven.ui
    executor thread (after waiting for the update graph's shared lock) and re-rendered once per
    table update, i.e. several renders and document patches per sample per tab."""

    def __init__(self, board, symbol):
        self.symbol = symbol
        self.cache = ca_lib.RowCache()
        self.model = ca_lib.live_model([], CA_DEFAULT_THRESHOLD_BPS)
        self.subscribers = set()
        self.lock = threading.Lock()
        self.errors = 0
        self.handle = listen(board, self._on_update, do_replay=True)

    def _on_update(self, update, is_replay):
        cols = list(ca_lib.LIVE_COLUMNS)
        try:
            self.cache.apply(
                removed=update.removed(cols),
                added=update.added(cols),
                modified=update.modified(cols),
                modified_prev=update.modified_prev(cols),
            )
            model = ca_lib.live_model(self.cache.values(), CA_DEFAULT_THRESHOLD_BPS)
            with self.lock:
                if model == self.model:
                    return
                self.model = model
                subs = list(self.subscribers)
            for set_model in subs:
                set_model(model)  # thread-safe: queues a render of that component
        except Exception as e:  # never let the listener die silently
            self.errors += 1
            print(f"[crossarb] live view error ({self.symbol}): {type(e).__name__}: {e}")

    def subscribe(self, set_model):
        """Register a component's state setter; returns the unsubscribe function."""
        with self.lock:
            self.subscribers.add(set_model)
            model = self.model
        set_model(model)  # anything that changed between the render and the subscription

        def unsubscribe():
            with self.lock:
                self.subscribers.discard(set_model)

        return unsubscribe

    def stop(self):
        with self.lock:
            self.subscribers.clear()
        try:
            self.handle.stop()
        except Exception:
            pass


def ca_use_live(live):
    """The current view model of `live` (a CaLive); the component re-renders when it changes."""
    model, set_model = ui.use_state(live.model)
    ui.use_effect(lambda: live.subscribe(set_model), [live])
    return model


def ca_apply(table):
    """Edge columns for a pairs sample table. Fees, staleness and threshold come from the live
    parameter tables (joined, not baked into the formulas), so the result never needs a rebuild."""
    return (
        table.update("K = 1")
        .natural_join(ca_opts, on=["K"], joins=["StaleS", "ThrBps"])
        .natural_join(ca_fees, on=["BuyEx = Venue"], joins=["FeeBuyJ = Fee"])
        .natural_join(ca_fees, on=["SellEx = Venue"], joins=["FeeSellJ = Fee"])
        .update(ca_lib.pair_columns_dyn())
    )


def ca_build(symbol, all_pairs, hist_all):
    """Every table one underlying needs."""
    sel = f"Symbol == `{symbol}`"
    hist_sel = hist_all.where([sel]).view(["SampleTs", "Pair", "NetBps"])
    pairs_sel = all_pairs.where([sel]).update_view(
        [
            "Basis = ("
            + ca_lib.cross_quote_expr("BuyEx", "SellEx")
            + ") ? `"
            + ca_lib.basis_label()
            + "` : `-`"
        ]
    )
    pairs_view = pairs_sel.view(
        ["Pair", "Basis", "BuyEx", "SellEx", "Ask", "Bid", "GrossBps", "NetBps", "Size"]
        + ["SizeUsd", "ProfitUsd", "Age", "Status"]
    ).sort_descending(["NetBps"])
    kpi_max = hist_all.where([sel]).view(["Symbol", "Pair", "NetBps"]).sort_descending(["NetBps"])
    kpi_max = kpi_max.head(1).update_view(["K = 1"])
    # the tiles and the matrix: every pair of this underlying with the 6-minute max and the
    # episode statistics as columns (one row of extras joined on K), so a sample is ONE update
    # of ONE table (the statistics tick on the same trigger as the samples)
    extras = (
        new_table([int_col("K", [1])])
        .natural_join(kpi_max, on=["K"], joins=["MaxPair = Pair", "MaxNet = NetBps"])
        .natural_join(ca_log_stats, on=["K"], joins=["N", "TotalProfit"])
    )
    board = pairs_sel.natural_join(
        extras, on=["K"], joins=["MaxPair", "MaxNet", "N", "TotalProfit"]
    ).view(list(ca_lib.LIVE_COLUMNS))
    lat = ca_lat_samples.where([sel]).update(
        [
            # receipt stamps can be a few ms ahead of the server clock: never show a negative age
            "AgeS = max(0.0, diffNanos(Ts, SampleTs) / 1e9)",
            "SpreadBps = (Ask - Bid) / ((Ask + Bid) / 2) * 1e4",
        ]
    )
    best = lat.agg_by([agg.max_("MaxBid = Bid"), agg.min_("MinAsk = Ask")]).update("K = 1")
    ladder = (
        lat.update("K = 1")
        .natural_join(best, on=["K"], joins=["MaxBid", "MinAsk"])
        .view(["Venue", "Bid", "BidSz", "Ask", "AskSz", "SpreadBps", "AgeS", "MaxBid", "MinAsk"])
        .sort(["Venue"])
    )
    return {
        "live": CaLive(board, symbol),
        "pairs": pairs_view,
        "chart": ca_chart(hist_sel),  # built once per parameter set, not on every render
        "ladder": ladder,
    }


# =============================================================================
# Presentation helpers
# =============================================================================

CA_TITLE = {"fontSize": "15px", "fontWeight": 700, "whiteSpace": "nowrap"}
CA_SMALL = {"fontSize": "12px"}


@ui.component(memo=True)
def ca_cell(main, sub, color, bg, glow, basis=False):
    """One matrix tile (callback-free, so memo is safe). Sizing comes from the CSS grid track
    (`ca_matrix`): the tile fills its grid area (min-width 0), so the diagonal, the header row
    and the data cells are all exactly one track wide. `basis`: a USDC vs USDT pair (dashed
    border; its edge contains the USDT/USDC basis)."""
    border = "1px dashed rgba(245,158,11,0.55)" if basis else "1px solid rgba(128,128,128,0.25)"
    if main == "·":  # diagonal: a muted placeholder of the same size
        return ui.view(
            min_width=0,
            UNSAFE_style={
                "background": "rgba(128,128,128,0.05)",
                "border": "1px dashed rgba(128,128,128,0.2)",
                "borderRadius": "6px",
                "boxSizing": "border-box",
            },
        )
    return ui.flex(
        ui.text(
            main,
            color=color,
            UNSAFE_style={"fontSize": "21px", "fontWeight": 700, "lineHeight": 1.15, **CA_NUM},
        ),
        ui.text(
            sub or " ",
            color="gray-800" if color == CA_UP else CA_MUTED,  # legible on the green fill
            UNSAFE_style={
                "fontSize": "11px",
                "whiteSpace": "nowrap",
                "overflow": "hidden",
                "textOverflow": "ellipsis",
                "maxWidth": "100%",
                **CA_NUM,
            },
        ),
        direction="column",
        align_items="center",
        justify_content="center",
        gap="size-0",
        min_width=0,
        UNSAFE_style={
            "background": bg,
            "boxShadow": glow,
            "border": border,
            "borderRadius": "6px",
            "transition": "background 0.3s, box-shadow 0.3s",
            "boxSizing": "border-box",
            "overflow": "hidden",
            "padding": "0 4px",
        },
    )


@ui.component(memo=True)
def ca_tile(label, value, sub, color):
    """KPI tile: label, then the value with its context on one line."""
    return ui.view(
        ui.flex(
            ui.text(label, color=CA_MUTED, UNSAFE_style=CA_SMALL),
            ui.flex(
                ui.text(
                    value,
                    color=color,
                    UNSAFE_style={"fontSize": "21px", "fontWeight": 700, **CA_NUM},
                ),
                ui.text(sub or " ", color=CA_MUTED, UNSAFE_style={**CA_SMALL, **CA_NUM}),
                align_items="baseline",
                gap="size-100",
                wrap=True,
            ),
            direction="column",
            gap="size-0",
        ),
        padding_x="size-150",
        padding_y="size-50",
        border_start_width="thick",
        border_start_color=color or "gray-500",
        background_color="gray-75",
        border_radius="small",
        flex="1 1 0",  # equal widths; wraps to 2 x 2 below ~4 x min_width
        min_width="size-3400",
    )


@ui.component
def ca_segmented(label, options, value, on_change):
    """Labelled single-select segmented control (not memoized: it carries a handler)."""

    def handle(keys):
        keys = [keys] if isinstance(keys, str) else list(keys)
        if keys:
            on_change(keys[0])

    return ui.flex(
        ui.text(label, color=CA_MUTED, UNSAFE_style=CA_SMALL),
        ui.action_group(
            *[ui.item(o, key=o) for o in options],
            selection_mode="single",
            disallow_empty_selection=True,
            selected_keys=[value],
            on_selection_change=handle,
            density="compact",
            is_emphasized=True,
        ),
        direction="column",
        gap="size-50",
        flex="none",
    )


def ca_section(title, child, note=None, note2=None, **kw):
    """Titled panel; `note` is a muted legend, `note2` a highlighted caveat (own line)."""
    kw.setdefault("min_width", 0)
    return ui.flex(
        ui.flex(
            ui.text(title, UNSAFE_style=CA_TITLE),
            ui.text(note, color=CA_MUTED, UNSAFE_style=CA_SMALL) if note else None,
            align_items="baseline",
            gap="size-150",
            wrap=True,
            flex="none",
        ),
        ui.text(note2, color=CA_WARN, UNSAFE_style=CA_SMALL) if note2 else None,
        child,
        direction="column",
        gap="size-50",
        **kw,
    )


# =============================================================================
# Section components (each subscribes to its own small table; keyed by every parameter its
# table depends on, because use_table_data keeps the first table it was given)
# =============================================================================


@ui.component
def ca_kpis(live):
    tiles = ca_use_live(live)[0]
    keys = ("best", "open", "max", "episodes")
    return ui.flex(
        *[ca_tile(*t, key=k) for k, t in zip(keys, tiles, strict=True)],
        gap="size-100",
        wrap=True,
        flex="none",
    )


@ui.component
def ca_matrix(live):
    _, venues, cells = ca_use_live(live)
    if not venues:
        return ui.text("waiting for data (no quotes for this underlying yet)", color=CA_MUTED)
    style = {buy_sell: rest for buy_sell, rest in ((c[:2], c[2:]) for c in cells)}
    head = {"fontWeight": 700, "fontSize": "13px", "whiteSpace": "nowrap", "overflow": "hidden"}
    head = {**head, "textOverflow": "ellipsis", "maxWidth": "100%"}
    # one CSS grid: a header column (0.7 of a data track), then N equal tracks
    # (minmax(0, 1fr)); a header row, then N data rows that share the panel height
    out = [
        ui.flex(
            ui.text("buy ↓  sell →", color=CA_MUTED, UNSAFE_style={"fontSize": "11px"}),
            align_items="end",
            min_width=0,
            key="corner",
        )
    ]
    out += [
        ui.flex(
            ui.text(v, UNSAFE_style=head),
            justify_content="center",
            align_items="end",
            min_width=0,
            key=f"h-{v}",
        )
        for v in venues
    ]
    for buy in venues:
        out.append(
            ui.flex(
                ui.text(buy, UNSAFE_style=head),
                align_items="center",
                min_width=0,
                key=f"rh-{buy}",
            )
        )
        for sell in venues:
            if buy == sell:
                out.append(ca_cell("·", "", CA_MUTED, "transparent", "none", key=f"{buy}-{sell}"))
                continue
            main, sub, color, bg, glow, basis = style[(buy, sell)]
            out.append(ca_cell(main, sub, color, bg, glow, basis, key=f"{buy}-{sell}"))
    return ui.grid(
        *out,
        columns=f"minmax(0, 0.7fr) repeat({len(venues)}, minmax(0, 1fr))",
        rows=f"auto repeat({len(venues)}, minmax(54px, 1fr))",
        gap="size-75",
        min_width=0,
        flex="1 1 auto",
        UNSAFE_style={"alignItems": "stretch", "justifyItems": "stretch"},
    )


@ui.component
def ca_ladder(ladder, stale_s, n_rows):
    return ui.table(
        ladder,
        format_=[
            ui.TableFormat(cols=["Bid", "Ask"], value="#,##0.00####"),
            ui.TableFormat(cols=["BidSz", "AskSz"], value="#,##0.0000"),
            ui.TableFormat(cols=["SpreadBps"], value="0.00"),
            ui.TableFormat(cols=["AgeS"], value="0.00"),
            ui.TableFormat(cols=["Bid"], if_="Bid == MaxBid", color="positive"),
            ui.TableFormat(cols=["Ask"], if_="Ask == MinAsk", color="notice"),
            ui.TableFormat(cols=["AgeS"], if_=f"AgeS > {float(stale_s)!r}", color="gray-600"),
            ui.TableFormat(
                cols=["BidSz"], mode=ui.TableDatabar(color="positive", value_placement="overlap")
            ),
            ui.TableFormat(
                cols=["AskSz"], mode=ui.TableDatabar(color="notice", value_placement="overlap")
            ),
        ],
        hidden_columns=["MaxBid", "MinAsk"],
        column_display_names={
            "BidSz": "Bid size",
            "AskSz": "Ask size",
            "SpreadBps": "Spread (bp)",
            "AgeS": "Age (s)",
        },
        density="compact",
        frozen_columns=["Venue"],
        height=ca_lib.table_px(n_rows),
        flex="none",
    )


@ui.component
def ca_pairs_table(pairs, n_rows):
    return ui.table(
        pairs,
        format_=[
            ui.TableFormat(cols=["Ask", "Bid"], value="#,##0.00####"),
            ui.TableFormat(cols=["GrossBps"], value="+0.00;-0.00"),
            ui.TableFormat(cols=["NetBps"], value="+0.00;-0.00"),
            ui.TableFormat(cols=["Size"], value="#,##0.0000"),
            ui.TableFormat(cols=["SizeUsd"], value="$#,##0"),
            ui.TableFormat(cols=["ProfitUsd"], value="$#,##0.00;-$#,##0.00"),
            ui.TableFormat(cols=["Age"], value="0.00"),
            ui.TableFormat(cols=["NetBps", "ProfitUsd"], if_="Status == `OPEN`", color="positive"),
            ui.TableFormat(cols=["NetBps", "ProfitUsd"], if_="Status == `GROSS`", color="notice"),
            ui.TableFormat(if_="Status == `STALE`", color="gray-600"),
            ui.TableFormat(cols=["Status"], if_="Status == `OPEN`", color="positive"),
            ui.TableFormat(cols=["Basis"], if_="Basis != `-`", color="notice"),
            ui.TableFormat(
                cols=["NetBps"],
                mode=ui.TableDatabar(
                    axis="middle",
                    value_placement="beside",
                    color={"positive": "positive", "negative": "negative"},
                ),
            ),
        ],
        column_display_names={
            "BuyEx": "Buy at ask",
            "SellEx": "Sell at bid",
            "GrossBps": "Gross (bp)",
            "NetBps": "Net (bp)",
            "SizeUsd": "Size ($)",
            "ProfitUsd": "Profit ($)",
            "Age": "Age (s)",
        },
        hidden_columns=["BuyEx", "SellEx", "Ask", "Bid"],  # prices: see the ladder
        density="compact",
        frozen_columns=["Pair"],
        height=ca_lib.table_px(n_rows),
        flex="none",
    )


@ui.component
def ca_log_table(log):
    return ui.table(
        log,
        format_=[
            ui.TableFormat(cols=["Start"], value="HH:mm:ss.SSS"),
            ui.TableFormat(cols=["DurationS"], value="#,##0.00"),
            ui.TableFormat(cols=["PeakNetBps", "PeakGrossBps"], value="+0.00;-0.00"),
            ui.TableFormat(cols=["Size"], value="#,##0.0000"),
            ui.TableFormat(cols=["ProfitUsd"], value="$#,##0.00"),
            ui.TableFormat(cols=["Status"], if_="Status == `OPEN`", color="positive"),
            ui.TableFormat(cols=["Status"], if_="Status == `CLOSED`", color="gray-600"),
            ui.TableFormat(cols=["PeakNetBps"], color="positive"),
            ui.TableFormat(cols=["Basis"], if_="Basis != `-`", color="notice"),
            ui.TableFormat(
                cols=["ProfitUsd"], mode=ui.TableDatabar(color="positive", value_placement="beside")
            ),
        ],
        column_display_names={
            "DurationS": "Duration (s)",
            "PeakNetBps": "Peak net (bp)",
            "PeakGrossBps": "Peak gross (bp)",
            "Size": "Size at best",
            "ProfitUsd": "Est. profit ($)",
        },
        density="compact",
        flex="1 1 0",
        min_height=0,
    )


def ca_chart(hist):
    return dx.line(
        hist,
        x="SampleTs",
        y="NetBps",
        by="Pair",
        labels={"SampleTs": "time", "NetBps": "net edge (bp)", "Pair": "buy > sell"},
        render_mode="svg",
    )


with ca_scope.open():
    # parameter tables + every underlying's tables and chart: built once per run of the notebook,
    # never on a selection or parameter change
    ca_fees = ca_fee_writer.table.last_by(["Venue"])
    ca_opts = ca_opt_writer.table.last_by(["K"])
    _ca_all_pairs = ca_apply(ca_samples)
    _ca_hist_all = ca_apply(ca_hist_raw).where(["!Stale"])
    ca_views = {s: ca_build(s, _ca_all_pairs, _ca_hist_all) for s in ca_lib.underlyings()}
    ca_live = {s: v["live"] for s, v in ca_views.items()}  # stopped by the next run


# =============================================================================
# App
# =============================================================================

with ca_scope.open():
    ca_venue_pairs = ca_latest.select_distinct(["Symbol", "Venue"])  # ticks only on new keys


@ui.component
def ca_app():
    venue_rows = ca_lib.rows_of(ui.use_table_data(ca_venue_pairs))
    symbols = list(ca_lib.underlyings())  # always selectable; no rows yet shows a wait message
    sel, set_sel = ui.use_state(None)
    symbol = sel if sel in symbols else (symbols[0] if symbols else None)

    preset, set_preset = ui.use_state(ca_lib.DEFAULT_PRESET)
    all_labels = list(ca_lib.perp_labels())
    fees, set_fees = ui.use_state(ca_lib.preset_fees(ca_lib.DEFAULT_PRESET, all_labels))
    stale_s, set_stale = ui.use_state(CA_DEFAULT_STALE_S)
    threshold, set_threshold = ui.use_state(CA_DEFAULT_THRESHOLD_BPS)

    def pick_preset(name):
        set_preset(name)
        set_fees(ca_lib.preset_fees(name, all_labels))

    def set_fee(venue, value):
        if value is not None:
            set_fees({**fees, venue: float(value)})

    fee_key = tuple(sorted((k, round(float(v), 4)) for k, v in fees.items()))

    def push_params():
        ca_write_params(dict(fee_key), stale_s, threshold)  # tables the formulas join against
        ca_engine.set_params(dict(fee_key), stale_s, threshold)  # the episode tracker, at once

    ui.use_effect(push_params, [fee_key, stale_s, threshold])

    # the tables and figure of every underlying exist once (ca_views): selecting one only swaps
    # the references; fees / threshold / stale-after are table rows, not table definitions
    built = ca_views.get(symbol) if symbol else None
    if symbol is None or built is None:
        return ui.view(
            ui.text("Waiting for order book quotes from QuestDB ...", color=CA_MUTED),
            padding="size-300",
        )
    # every component (and the containers of the tables / chart, so the client remounts them
    # instead of briefly showing the previous underlying's data) is keyed by the underlying only
    key = symbol
    sym_venues = ca_lib.venue_order(r["Venue"] for r in venue_rows if r["Symbol"] == symbol)
    n_ven = max(len(sym_venues), 2)

    header = ui.flex(
        ui.text(
            "Cross-exchange arbitrage",
            UNSAFE_style={"fontSize": "20px", "fontWeight": 700, "whiteSpace": "nowrap"},
        ),
        ui.badge("LIVE", variant="positive"),
        ui.text(
            "linear perps: buy at the best ask on A, sell at the best bid on B; "
            "stale quotes never count",
            color=CA_MUTED,
            UNSAFE_style=CA_SMALL,
        ),
        align_items="center",
        gap="size-150",
        wrap=True,
        flex="none",
    )
    controls = ui.flex(
        ui.picker(
            *[ui.item(s, key=s) for s in symbols],
            label="Underlying (linear perps)",
            selected_key=symbol,
            on_selection_change=set_sel,
            width="size-1700",
            flex="none",
        ),
        ca_segmented(
            "Taker fee preset (bp per side)", list(ca_lib.fee_presets()), preset, pick_preset
        ),
        *[
            ui.number_field(
                label=v,
                value=fees.get(v, ca_lib.FALLBACK_FEE_BPS),
                on_change=lambda x, v=v: set_fee(v, x),
                step=0.1,
                format_options=CA_FMT,
                min_value=0,
                width="size-1600",  # one line for the longest label ("Hyperliquid (USDC)"), same for all
                flex="none",
                key=f"fee-{v}",
            )
            for v in sym_venues
        ],
        ui.number_field(
            label="Edge threshold (bp, net)",
            value=threshold,
            on_change=lambda v: set_threshold(float(v) if v is not None else 0.0),
            step=0.1,
            format_options=CA_FMT,
            width="size-1700",
            flex="none",
        ),
        ui.number_field(
            label="Stale after (s)",
            value=stale_s,
            on_change=lambda v: set_stale(max(float(v), 0.05) if v is not None else 2.0),
            step=0.1,  # Spectrum snaps typed values to the step: 0.5 turned 0.1 into 0.0
            format_options=CA_FMT,
            min_value=0,
            width="size-1250",
            flex="none",
        ),
        gap="size-150",
        align_items="end",
        wrap=True,
        flex="none",
    )

    # row 1: matrix | (ladder over all pairs); row 2: chart | log, filling the remaining height.
    # Widths are flex shares with a basis, so a narrow window stacks the panels instead of
    # overflowing; the matrix is capped so very wide windows do not stretch its tiles.
    board = ui.flex(
        ca_section(
            f"{symbol}: net edge, buy venue (rows) x sell venue (columns)",
            ca_matrix(built["live"], key=f"mx-{key}"),
            note="green = open, amber = crossed but eaten by fees, grey = stale",
            note2="Dashed tiles: " + ca_lib.perp_note() + ".",
            flex="1.25 1 720px",
            max_width="1700px",
            key=f"mxs-{symbol}",
        ),
        ui.flex(
            ca_section(
                f"{symbol}: best bid / ask per venue",
                ca_ladder(built["ladder"], float(stale_s), n_ven, key=f"ld-{key}"),
                note="green = best bid, amber = best ask",
                flex="1 1 600px",
                key=f"lds-{key}",
            ),
            ca_section(
                f"{symbol}: all pairs, best net edge first",
                ca_pairs_table(built["pairs"], n_ven * (n_ven - 1), key=f"pt-{key}"),
                flex="1 1 640px",
                key=f"pts-{key}",
            ),
            # stacked (wrapped) in a normal window, side by side when the window is very wide
            row_gap="size-100",
            column_gap="size-200",
            wrap=True,
            align_items="start",
            align_content="start",
            flex="1 1 640px",
            min_width=0,
        ),
        gap="size-200",
        wrap=True,
        flex="none",
    )
    history = ui.flex(
        ca_section(
            f"{symbol}: net edge per pair (bp), fresh quotes only, last ~6 min",
            ui.view(built["chart"], flex="1 1 0", min_height=0, key=f"ch-{key}"),
            flex="1 1 420px",
            min_width=0,
        ),
        ca_section(
            "Opportunity log (all underlyings)",
            ca_log_table(ca_log, key="log"),
            note="episode = a fresh pair's net edge above the threshold; profit at top-of-book size",
            flex="1.6 1 600px",  # 11 columns: at 1900 px the last (Est. profit) was clipped
            min_width=0,
        ),
        gap="size-200",
        wrap=True,
        flex="1 1 auto",
        min_height="300px",
        UNSAFE_style={"alignContent": "stretch"},
    )
    return ui.flex(
        header,
        controls,
        ca_kpis(built["live"], key=f"kpi-{key}"),
        board,
        history,
        direction="column",
        gap="size-125",
        min_width=0,
    )


crossarb_dashboard = ui.dashboard(
    ui.panel(ca_app(), title="Cross-exchange arbitrage", padding="size-150")
)

print("[OK] 'crossarb_dashboard' created")

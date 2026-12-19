"""
Simple interactive trades viewer with Deephaven's native ui components (no charts): symbol and
exchange filters, window size, summary statistics, over a static snapshot of the last 5000
trades (qdb.get_trades). For candles and live ticks see ../trades_chart_live.py.

Usage:
    exec(open('/data/storage/notebooks/examples/trades_chart_simple.py').read())
"""

import deephaven.ui as ui
import feeds_config
from deephaven import agg
from qdb import get_trades

# =============================================================================
# Configuration
# =============================================================================

_cfg = feeds_config.load()  # config/feeds.yaml: the spot tickers and exchanges
SYMBOLS = _cfg.spot_symbols()
EXCHANGES = _cfg.spot_exchanges()
PREFERRED_SYMBOL = "BTC-USD"  # default when configured, else the first symbol
DEFAULT_SYMBOL = PREFERRED_SYMBOL if PREFERRED_SYMBOL in SYMBOLS else (SYMBOLS or [""])[0]
DEFAULT_WINDOW_ROWS = 1000

# =============================================================================
# Interactive component
# =============================================================================


@ui.component
def live_trades_viewer():
    """
    Trades viewer (static snapshot) using Deephaven native components.

    Features:
    - Symbol selector
    - Exchange filters
    - Window size control
    - Filtered table
    - Summary statistics
    """

    # State management
    symbol, set_symbol = ui.use_state(DEFAULT_SYMBOL)
    window_rows, set_window_rows = ui.use_state(DEFAULT_WINDOW_ROWS)
    hidden, set_hidden = ui.use_state(())  # exchanges whose checkbox is off

    # Build exchange filter
    exchanges = [ex for ex in EXCHANGES if ex not in hidden]

    exchange_filter = (
        " || ".join([f"exchange == `{ex}`" for ex in exchanges]) if exchanges else "false"
    )

    # Get static data - memoize to prevent recreation on every render

    # Get last 5000 trades from QuestDB (static snapshot)
    trades = ui.use_memo(lambda: get_trades(last_nticks=5000), [])

    # Apply filters - memoize based on symbol, exchanges, and window_rows
    filtered = ui.use_memo(
        lambda: (
            trades.where(f"symbol == `{symbol}`").where(exchange_filter)
            if exchanges
            else trades.where(f"symbol == `{symbol}`")
        ).tail(window_rows),
        [symbol, exchange_filter, window_rows],
    )

    # Create summary statistics - memoize based on filtered table
    summary = ui.use_memo(
        lambda: filtered.agg_by(
            [
                agg.count_("TradeCount"),
                agg.avg("AvgPrice = price"),
                agg.min_("MinPrice = price"),
                agg.max_("MaxPrice = price"),
                agg.sum_("TotalVolume = size"),
            ],
            by=["exchange"],
        ),
        [filtered],
    )

    has_error = False
    error_msg = ""

    # Build UI
    return ui.flex(
        # Header
        ui.heading("Cryptocurrency Trades Viewer", level=1),
        ui.text("Static snapshot from QuestDB (last 5000 trades)"),
        ui.text(""),
        # Controls
        ui.view(
            ui.heading("Controls", level=3),
            # Symbol selector
            ui.flex(
                ui.text("Symbol:", min_width=80),
                *[
                    ui.button(
                        sym,
                        key=sym,
                        on_press=lambda sym=sym: set_symbol(sym),
                        variant="accent" if symbol == sym else "primary",
                    )
                    for sym in SYMBOLS
                ],
                direction="row",
                gap=10,
                margin_bottom=10,
            ),
            # Exchange toggles
            ui.flex(
                ui.text("Exchanges:", min_width=80),
                *[
                    ui.checkbox(
                        _cfg.label(ex),
                        key=ex,
                        is_selected=ex not in hidden,
                        on_change=lambda shown, ex=ex: set_hidden(
                            tuple(h for h in hidden if h != ex) + (() if shown else (ex,))
                        ),
                    )
                    for ex in EXCHANGES
                ],
                direction="row",
                gap=15,
                margin_bottom=10,
            ),
            # Window size
            ui.flex(
                ui.text("Window:", min_width=80),
                ui.button(
                    "100",
                    on_press=lambda: set_window_rows(100),
                    variant="accent" if window_rows == 100 else "primary",
                ),
                ui.button(
                    "500",
                    on_press=lambda: set_window_rows(500),
                    variant="accent" if window_rows == 500 else "primary",
                ),
                ui.button(
                    "1000",
                    on_press=lambda: set_window_rows(1000),
                    variant="accent" if window_rows == 1000 else "primary",
                ),
                ui.button(
                    "5000",
                    on_press=lambda: set_window_rows(5000),
                    variant="accent" if window_rows == 5000 else "primary",
                ),
                direction="row",
                gap=10,
                margin_bottom=10,
            ),
            margin_bottom=20,
        ),
        # Error display
        ui.view(
            ui.heading("Error", level=4),
            ui.text(error_msg),
        )
        if has_error
        else None,
        # Summary statistics
        ui.view(
            ui.heading("Summary Statistics", level=3),
            ui.table(summary) if summary is not None else ui.text("No data"),
            margin_bottom=20,
        )
        if not has_error
        else None,
        # Live trades table
        ui.view(
            ui.heading(f"Live Trades: {symbol}", level=3),
            ui.text(f"Showing last {window_rows} trades from {len(exchanges)} exchange(s)"),
            ui.table(filtered) if filtered is not None else ui.text("No data"),
        )
        if not has_error
        else None,
        direction="column",
        gap=15,
    )


# =============================================================================
# Create Component
# =============================================================================

# Create the viewer
viewer = live_trades_viewer()

print("[OK] Static trades viewer created: variable 'viewer' (last 5000 trades from QuestDB)")

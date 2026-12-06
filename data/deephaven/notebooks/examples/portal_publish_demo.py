"""Portal publishing demo: deterministic synthetic data, no QuestDB or market feeds.

Copy to your personal notebooks/portal_publish_demo.py, run it once, then publish
that path from the portal Apps catalog. All numbers are fabricated test data.
The dashboard layout is defined in Python, so publishing reproduces it.
"""

import math as _math

from deephaven import agg as _agg
from deephaven import new_table as _new_table
from deephaven import ui as _ui
from deephaven.column import double_col as _double_col
from deephaven.column import int_col as _int_col
from deephaven.column import string_col as _string_col
from deephaven.plot.figure import Figure as _Figure

_rows = []
for _minute in range(120):
    for _index, (_symbol, _base) in enumerate((("ALPHA", 100.0), ("BETA", 75.0), ("GAMMA", 125.0))):
        _price = round(_base + 3 * _math.sin(_minute / 10 + _index) + 0.035 * _minute, 2)
        _volume = 100 + ((_minute * 37 + _index * 113) % 700)
        _rows.append((_minute, _symbol, _price, _volume))

_demo_prices = _new_table(
    [
        _int_col("Minute", [r[0] for r in _rows]),
        _string_col("Symbol", [r[1] for r in _rows]),
        _double_col("Price", [r[2] for r in _rows]),
        _int_col("Volume", [r[3] for r in _rows]),
    ]
).update("Notional = Price * Volume")
_demo_summary = _demo_prices.agg_by(
    [
        _agg.count_("Observations"),
        _agg.first("Open = Price"),
        _agg.last("Last = Price"),
        _agg.min_("Low = Price"),
        _agg.max_("High = Price"),
        _agg.sum_("TotalVolume = Volume"),
    ],
    by=["Symbol"],
).update("ChangePct = 100.0 * (Last / Open - 1.0)")
_demo_price_chart = (
    _Figure()
    .plot_xy(series_name="Price", t=_demo_prices, x="Minute", y="Price", by=["Symbol"])
    .chart_title(title="Synthetic prices · 120 simulated minutes")
    .show()
)
_demo_volume_chart = (
    _Figure()
    .plot_xy(series_name="Volume", t=_demo_prices, x="Minute", y="Volume", by=["Symbol"])
    .chart_title(title="Synthetic volume · fabricated observations")
    .show()
)

# Define the dashboard before the other public outputs so it is the default app view.
demo_dashboard = _ui.dashboard(
    _ui.column(
        _ui.row(
            _ui.panel(_demo_price_chart, title="Synthetic price history"),
            _ui.panel(_demo_volume_chart, title="Synthetic volume"),
            height=55,
        ),
        _ui.row(
            _ui.panel(_demo_summary, title="Summary · synthetic data"),
            _ui.panel(_demo_prices, title="Observations · 360 fabricated rows"),
            height=45,
        ),
    )
)
demo_prices = _demo_prices
demo_summary = _demo_summary
demo_price_chart = _demo_price_chart
demo_volume_chart = _demo_volume_chart

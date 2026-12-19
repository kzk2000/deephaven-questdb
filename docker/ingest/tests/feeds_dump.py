"""Dump what the Python reader (feeds_config.py) makes of a configuration as JSON, for the
Rust loader's comparison test. usage: feeds_dump.py <notebooks lib dir> <config dir> <exchanges dir|->"""

import json
import sys

sys.path.insert(0, sys.argv[1])
import feeds_config  # noqa: E402


def dump(cfg):
    out = {"stats_seconds": cfg.stats_seconds, "max_age_s": cfg.max_age_s, "exchanges": []}
    for v in cfg.venues:
        ex = v.exchange
        out["exchanges"].append(
            {
                "name": ex.name,
                "display_name": ex.display_name,
                "color": ex.color,
                "color_alt": ex.color_alt,
                "docs": ex.docs,
                "channels": list(ex.channels),
                "endpoints": dict(ex.endpoints),
                "max_symbols_per_connection": v.max_symbols_per_connection,
                "levels": ex.levels,
                "whole_book": ex.whole_book,
                "stale_after_s": ex.stale_after_s,
                "fees_bps": ex.fees_bps,
                "overrides_max_age_s": ex.max_age_s,
                "trades": v.trades,
                "bbo_conflate_ms": v.bbo_conflate_ms,
                "books": None
                if v.books is None
                else {
                    "symbols": list(v.books.symbols),
                    "depth": v.books.depth,
                    "interval_ms": v.books.interval_ms,
                },
                "liquidity": v.liquidity,
                "instruments": [
                    {
                        "symbol": i.symbol,
                        "base": i.base,
                        "quote": i.quote,
                        "native": i.native,
                        "contract": i.contract,
                        "unit": i.unit,
                        "contract_size": i.contract_size,
                        "dashboards": list(i.dashboards),
                    }
                    for i in v.instruments
                ],
            }
        )
    return out


try:
    xdir = None if sys.argv[3] == "-" else sys.argv[3]
    print(json.dumps({"ok": dump(feeds_config.load(sys.argv[2], exchanges=xdir))}))
except feeds_config.ConfigError as exc:
    print(json.dumps({"errors": exc.errors}))

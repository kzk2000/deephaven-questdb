Shared notebooks

Run these from the Deephaven File Explorer:
  perps_dashboard.py                 Perpetuals liquidity dashboard
  ingest_dashboard.py                Feed health and ingestion dashboard
  trades_live_push.py                Recent live trades, using Java push
  orderbooks_live.py                 Live order books, using the Java TableDataService
  trades_chart_live.py               Interactive TradingView charts
  crossarb_dashboard.py              Cross-exchange arbitrage board (edge, size, profit)

examples/ contains static snapshots and alternative trade-table demos:
  trades_static.py, orderbooks_static.py, trades_chart_simple.py,
  trades_live_tds.py (Java TableDataService), portal_publish_demo.py (portal publishing demo).

lib/ contains support modules, not runnable notebooks. Existing Python imports
stay the same: import qdb; from qdb_live import push_table, tds_table; etc.
Details: docs/notebooks.md in the repository.

In the base stack this directory is /data/storage/notebooks.
In a personal server it is /data/storage/notebooks/shared (read-only).
Save your own work outside shared/.

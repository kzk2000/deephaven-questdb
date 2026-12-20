Notebooks: Deephaven views of the crypto data in QuestDB

Open first: trades_live_push.py (live trades, ms latency), then perps_dashboard.py.
Run a notebook by opening it in the File Explorer and pressing Run, or from the console:
  exec(open('/data/storage/notebooks/<path>').read())
Every notebook is re-runnable; the table names it creates are listed in its header.

Notebooks
  trades_live_push.py        live trades pushed from QuestDB (last 500k rows), latency_seconds
  orderbooks_live.py         live order books (15 min history, new rows pushed), best bid/ask
  trades_chart_live.py       live TradingView candles + volume and tick lines (chart_interactive)
  perps_dashboard.py         perps liquidity: Deribit vs other venues, depth, slippage, basis, flow
  crossarb_dashboard.py      arbitrage board for linear perps across venues; built at server
                             start (widget crossarb_dashboard), re-running it reuses the same state
  ingest_dashboard.py        ingest health per source and channel (rates, lag, rejections)

examples/
  trades_static.py           static snapshot of recent trades: BTC filter, summary, 1-min candles
  orderbooks_static.py       one static snapshot of the 1-second order book view (orderbooks_1s)
  trades_chart_simple.py     trades viewer with ui filters and statistics over a static snapshot
  trades_live_paged_history.py  live trades with a long history paged from QuestDB (larger than RAM)
  portal_publish_demo.py     synthetic-data dashboard to try publishing an app from the portal

lib/ (imported by the notebooks, not run directly; on PYTHONPATH, e.g. `import qdb`)
  qdb.py                     static reads: run_query, get_trades, get_candles, get_orderbooks
  qdb_live.py                live tables in Java: push_table (pushed), tds_table (paged + pushed)
  qdb_feed.py                polled tables: feed_query (any SQL / view), feed_table (raw rows)
  qdb_qwp.py                 QuestDB WebSocket (QWP) reader to Arrow; used by qdb and qdb_feed
  feeds_config.py            config/feeds.yaml + config/exchanges/*.yaml as Python objects (tickers, venues, labels)
  qdb_auth.py                adds the user's QuestDB token to connection strings (per-user servers)
  qdb_apps.py                published(app, table): tables of an app published in the portal
  crossarb_lib.py            pure math of the arbitrage dashboard (unit-tested)
  perps_dash_lib.py          pure math and venue data of the perps dashboard (unit-tested)

Details: docs/notebooks.md in the repository.
In the base stack this directory is /data/storage/notebooks; in a personal server it is
/data/storage/notebooks/shared (read-only), so save your own work outside shared/.

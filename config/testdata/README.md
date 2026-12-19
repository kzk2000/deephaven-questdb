# Configuration test data

Shared by the Python reader (`data/deephaven/notebooks/lib/feeds_config.py`, tests in
`docker/cryptofeed/tests/unit/test_feeds_config.py`) and the Rust loader, so the two cannot drift.

Every case is a directory with a `feeds.yaml`. Its exchange files are the directory's own
`exchanges/*.yaml` when it has that folder, else the shipped `config/exchanges/`.

- `valid/<case>/`: must load. `valid/extra_ticker` adds DOGE; `valid/fewer_exchanges` drops
  KRAKEN and OKX (what the dashboard checks start the notebooks on).
- `invalid/<case>/`: must be rejected. `expected_error.txt` has one line per fragment that the
  error message must contain (`file: key.path: message`, all errors of a load are reported).

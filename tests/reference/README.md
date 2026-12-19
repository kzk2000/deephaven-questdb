# Reference implementation

Python code the Rust ingest (`docker/ingest`) is checked against. Nothing in the running stack
imports it.

| File | What it defines | Compared with |
|---|---|---|
| `init_questdb_tables.py`, `rest_sql.py` | every table and view: columns, partitions, TTL, DEDUP keys | the Rust service's table definitions |
| `liquidity.py` | spread, depth within N bps, slippage of a market order | the golden values of the Rust liquidity tests |
| `perps.py` | size conversion per venue (contracts, inverse, base coin), stored symbol names | the Rust size conversion |

`test_*.py` here test this reference (`make pytest`). Delete a file once the Rust tests hold frozen
golden values for what it defines and no test runs it any more.

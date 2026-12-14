# Change history (retired)

Older change logs and reports were removed from the tree; git keeps them. Read one with
`git show <commit>:<path>`. Their versions, paths and figures no longer apply.

| Path (at the commit) | Commit | What it recorded |
|---|---|---|
| `docs/history/2024-12-sdk-migration/` (4 files) | `da19408` | Migration of trades and orderbooks ingest to the official QuestDB Python SDK (2D numpy arrays for `DOUBLE[][]`), code simplification |
| `docs/history/2024-12-refactoring/` (6 files) | `da19408` | Writer unification, `orderbooks_compact` -> `orderbooks` rename, test suite reorganisation (unit/integration/simulation) |
| `docs/history/2025-12-end-to-end-verification.md` | `da19408` | End-to-end verification of the 2025-12 stack |
| `docs/review-2026-10-26/` (`report.txt`, `consolidation.txt`) | `fbe544c` (last change `5766dce`) | October 2026 review (QuestDB 10.1.0, Deephaven 42.7): image builds, read paths, dashboards, SSO, ACL / data-loss regressions, cold-storage recovery and stress tests, shared-script consolidation |

## Retired code

| What | Commit to `git show` | Notes |
|---|---|---|
| Python TableDataService live tables (`qdb_backend.py`, `qdb_prefix.py`, `qdb_pagecache.py`, `create_live_table`), the hybrid path (`qdb_hybrid.py`, `qdb_hybrid_core.py`) and the Postgres-wire client path (`transport="pg"`, ConnectorX, SQLAlchemy, psycopg2, `get_engine()` / `get_connection()`) | `fbe544c` | Replaced by the Java TableDataService (`qdb_java.tds_table`, see [the Deephaven plugin](../../docker/deephaven/plugin/README.md)); static reads are QWP only. The settled-prefix design and its measurements live in that commit's `CLAUDE.md` (gotcha "TableDataService live tables are exact and sub-second"). |

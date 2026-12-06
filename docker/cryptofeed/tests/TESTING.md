# Testing guide

The layout, fixtures and commands are in [README.md](README.md). Notes beyond that:

| Suite | Needs QuestDB | Purpose |
|-------|---------------|---------|
| `unit/` | no | component logic (SDK sender mocked) |
| `integration/` | yes | writer to table to SQL |
| `simulation/` | yes (10-30 s) | multi-exchange order book feed |

## Useful pytest flags

```bash
uvx ... pytest -x               # stop at the first failure
uvx ... pytest --lf             # rerun the failures
uvx ... pytest -vv -s unit/test_writer.py::test_name
uvx ... pytest simulation/ --durations=10
```

(`...` = the `--with` flags of the Makefile's `pytest` target.)

## Troubleshooting

- `ConnectionRefusedError` / "QuestDB is not running": start it (`docker compose up -d questdb`)
  and wait for its healthcheck.
- `ModuleNotFoundError: questdb_writer`: the test module is missing the `sys.path.insert` of
  `docker/cryptofeed/src` (copy it from an existing test).
- A test leaves `test_*` tables behind when it is killed: `DROP TABLE test_...` by hand.

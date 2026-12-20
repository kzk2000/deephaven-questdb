"""The tables and views are named in several places; the ingest's golden schema says which exist."""

import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "docker/ingest/tests/golden/schema.json").read_text())
VIEWS = {v[0] for v in SCHEMA["views"]}
TABLES = {t[0] for t in SCHEMA["tables"]} - VIEWS - {"ingest_stats", "ingest_health"}


def constant(path, name):
    """A module-level literal of a Python file, read without importing it."""
    for node in ast.parse((ROOT / path).read_text()).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == name:
            return set(ast.literal_eval(node.value))
    raise AssertionError(f"{path} has no {name}")


def test_market_data_tables():
    assert constant("data/deephaven/notebooks/lib/feeds_config.py", "TABLES") == TABLES


def test_health_check():
    assert constant("scripts/health_check.py", "VIEW_AGES") == VIEWS
    assert constant("scripts/health_check.py", "WRITE_AMP_TABLES") <= TABLES | VIEWS


def test_portal_knows_every_table():
    known = constant("docker/portal/grants.py", "KNOWN_TABLES")
    assert known == {t[0] for t in SCHEMA["tables"]}


def test_build_with_drop_drops_all_market_data():
    text = (ROOT / "Makefile").read_text()
    views, tables = (
        set(m.split()) for m in re.findall(r"for [vt] in ([a-z0-9_ ]+); do drop", text)
    )
    assert (views, tables) == (VIEWS, TABLES)

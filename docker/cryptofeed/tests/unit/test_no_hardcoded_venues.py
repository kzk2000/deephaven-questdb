"""Exchange names and tickers come from config/, never from code. This fails when a literal comes
back in the notebooks, the notebook libs, the examples or scripts/health_check.py.

Allowed: comments and docstrings (prose), and the value of a module-level constant whose name
contains DEFAULT, PREFERRED or FALLBACK (a preference that falls back to the first configured
exchange or ticker when it is not configured)."""

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
NOTEBOOKS = REPO / "data" / "deephaven" / "notebooks"
FILES = sorted(
    [
        *NOTEBOOKS.glob("*.py"),
        *(NOTEBOOKS / "lib").glob("*.py"),
        *(NOTEBOOKS / "examples").glob("*.py"),
    ]
    + [REPO / "scripts" / "health_check.py"]
)
# exchange ids and display names, and the base coins of today's config
FORBIDDEN = re.compile(
    r"coinbase|kraken|bitstamp|deribit|\bokx\b|binance|bybit|hyperliquid|"
    r"\b(BTC|ETH|SOL|AVAX|DOGE|XRP)\b",
    re.IGNORECASE,
)
ALLOWED_NAME = re.compile(r"DEFAULT|PREFERRED|FALLBACK")


def _literals(path):
    tree = ast.parse(path.read_text())
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    allowed = set()
    for node in ast.walk(tree):
        targets = []
        if isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
        if any(ALLOWED_NAME.search(t.id) for t in targets):
            allowed.update(id(n) for n in ast.walk(node))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and id(node) not in allowed
        ):
            yield node.lineno, node.value


def test_no_exchange_or_ticker_literals_in_code():
    found = [
        f"{path.relative_to(REPO)}:{line}: {value[:60]!r}"
        for path in FILES
        for line, value in _literals(path)
        if FORBIDDEN.search(value)
    ]
    assert not found, "move these to config/ (or a DEFAULT_/PREFERRED_ constant):\n" + "\n".join(
        found
    )


def test_the_check_sees_literals(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text(
        '"""doc BTC"""\nX = "COINBASE"\nDEFAULT_Y = "BTC-USD"\n# KRAKEN\nZ = f"{1} ETH-USD"\n'
    )
    assert [v for _, v in _literals(bad)] == ["COINBASE", " ETH-USD"]

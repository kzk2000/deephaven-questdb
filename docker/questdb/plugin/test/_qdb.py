"""Shared REST helpers of the plugin test scripts (stdlib only; each script imports it from its
own directory, so `python path/to/script.py` keeps working from anywhere).

Target: QDB_HTTP (full base URL) or http://$QDB_HOST:$QDB_HTTP_PORT (defaults localhost:9000).
The ILP/TCP and pub/sub ports default to the HTTP port + 9 / + 10 (19000 -> 19009 / 19010, the
layout of every disposable container in these docs), so a script never writes to one QuestDB
through REST and to another through ILP.

These scripts create, write, ALTER and drop throwaway tables: they refuse to run against the stack's
default ports (8812, 9000, 9009, 9010, Deephaven 10000), i.e. the live stack, unless
QDB_TEST_ALLOW_DEFAULT_PORTS=1 says the server there is disposable (CI's throwaway QuestDB).
"""

import json
import os
import sys
import urllib.parse
import urllib.request

HTTP = os.environ.get("QDB_HTTP") or "http://{}:{}".format(
    os.environ.get("QDB_HOST", "localhost"), os.environ.get("QDB_HTTP_PORT", "9000")
)
_URL = urllib.parse.urlparse(HTTP)
HOST = _URL.hostname or "localhost"
HTTP_PORT = _URL.port or 80
ILP_PORT = int(os.environ.get("QDB_ILP_PORT") or HTTP_PORT + 9)
PUBSUB = os.environ.get("QDB_PUBSUB") or f"{HOST}:{HTTP_PORT + 10}"
DEFAULT_PORTS = {8812, 9000, 9009, 9010, 10000}


def _port_of(target):
    if isinstance(target, int):
        return target
    text = str(target)
    if "://" in text:
        return urllib.parse.urlparse(text).port
    return int(text.rsplit(":", 1)[1]) if ":" in text else int(text)


def require_disposable(*targets):
    """Exit (code 2) when any target (a port, "host:port" or URL) is one of the stack's default
    ports, unless QDB_TEST_ALLOW_DEFAULT_PORTS=1."""
    if os.environ.get("QDB_TEST_ALLOW_DEFAULT_PORTS") == "1":
        return
    hits = sorted({p for p in (_port_of(t) for t in targets) if p in DEFAULT_PORTS})
    if hits:
        sys.exit(
            f"refusing to run: port(s) {hits} are the stack's default (live) ports and this test "
            "writes throwaway tables there. Point QDB_HTTP / QDB_PUBSUB / QDB_ILP_PORT / DH_PORT at a "
            "disposable container, or set QDB_TEST_ALLOW_DEFAULT_PORTS=1 if that server is disposable."
        )


require_disposable(HTTP, ILP_PORT, PUBSUB)


def sql(q, timeout=30):
    """Run `q` through /exec; the dataset rows (a list), RuntimeError when QuestDB reports an error."""
    with urllib.request.urlopen(
        HTTP + "/exec?query=" + urllib.parse.quote(q), timeout=timeout
    ) as r:
        d = json.loads(r.read() or b"{}")
    if "error" in d:
        raise RuntimeError(f"{q}: {d['error']}")
    return d.get("dataset", [])


def ilp(lines, timeout=30):
    """POST ILP lines to /write."""
    req = urllib.request.Request(HTTP + "/write", data="".join(lines).encode(), method="POST")
    urllib.request.urlopen(req, timeout=timeout).read()

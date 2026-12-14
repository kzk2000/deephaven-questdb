"""Shared REST helpers of the plugin test scripts (stdlib only; each script imports it from its
own directory, so `python path/to/script.py` keeps working from anywhere).

Target: QDB_HTTP (full base URL) or http://$QDB_HOST:$QDB_HTTP_PORT (defaults localhost:9000).
"""

import json
import os
import urllib.parse
import urllib.request

HTTP = os.environ.get("QDB_HTTP") or "http://{}:{}".format(
    os.environ.get("QDB_HOST", "localhost"), os.environ.get("QDB_HTTP_PORT", "9000")
)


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

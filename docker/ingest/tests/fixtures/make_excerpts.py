"""Cuts tests/fixtures/<venue>/book.jsonl from full recordings (<venue>/frames.jsonl, one JSON object
per frame with recv_ns, conn and text).

Keeps the book channel frames of two phases, about 90 KB each: from the start of the recording, and from
the first snapshot that repeats an earlier one (a resubscribe). A line {"reconnect": true} separates them.

  python3 make_excerpts.py <dir with <venue>/frames.jsonl> <output dir>
"""

import json
import os
import sys

src, dst = sys.argv[1], sys.argv[2]
LIMIT = 90_000


def book_kind(venue, text):
    """snapshot / update for a frame of the book channel, else None."""
    try:
        t = json.loads(text)
    except ValueError:
        return None, None
    if not isinstance(t, dict):
        return None, None
    if venue == "kraken" and t.get("channel") == "book" and "data" in t:
        return t["type"], t["data"][0]["symbol"]
    if venue == "okx" and (t.get("arg") or {}).get("channel") == "books" and "data" in t:
        return t["action"], t["arg"]["instId"]
    if venue == "bybit" and t.get("topic", "").startswith("orderbook.1000"):
        return t["type"], t["topic"]
    if venue == "deribit" and ((t.get("params") or {}).get("channel", "")).startswith("book."):
        return t["params"]["data"]["type"].replace("change", "update"), t["params"]["channel"]
    return None, None


for venue in ("kraken", "okx", "bybit", "deribit"):
    path = os.path.join(src, venue, "frames.jsonl")
    if not os.path.exists(path):
        continue
    frames = []
    for line in open(path):
        kind, key = book_kind(venue, json.loads(line)["text"])
        if kind:
            frames.append((kind, key, line))
    seen, second_start = set(), None
    for i, (kind, key, _) in enumerate(frames):
        if kind == "snapshot":
            if key in seen:
                second_start = i
                break
            seen.add(key)
    chosen, size = [], 0
    for line in (f[2] for f in frames[: second_start or len(frames)]):
        if size + len(line) > LIMIT:
            break
        chosen.append(line)
        size += len(line)
    if second_start is not None:
        chosen.append('{"reconnect": true}\n')
        size = 0
        for line in (f[2] for f in frames[second_start:]):
            if size + len(line) > LIMIT:
                break
            chosen.append(line)
            size += len(line)
    os.makedirs(os.path.join(dst, venue), exist_ok=True)
    with open(os.path.join(dst, venue, "book.jsonl"), "w") as f:
        f.writelines(chosen)
    print(venue, len(chosen), "lines")

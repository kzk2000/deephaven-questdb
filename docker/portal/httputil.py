"""Request-size guard shared by the portal and MCP handlers."""

import json
import os
import shutil
import time

MAX_BODY = 8 << 20  # bytes


def load_json(path, default):
    """The JSON file at `path`, or `default` when it is missing. A corrupt file is kept as
    `<path>.corrupt-<time>` and reported (state would otherwise reset to empty without a trace)."""
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        keep = f"{path}.corrupt-{int(time.time())}"
        try:
            shutil.copyfile(path, keep)
        except OSError:
            keep = "(copy failed)"
        print(f"{path}: unreadable ({e}); starting empty, original kept as {keep}", flush=True)
        return default


def save_json(path, obj, *, mode=None, indent=None):
    """Write `obj` as JSON to `path` atomically (a .tmp file, then os.replace). With `mode` the
    temp file is created with exactly that mode, so it is never readable more widely."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    if mode is None:
        f = open(tmp, "w")
    else:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        os.fchmod(fd, mode)  # a stale temp file keeps its old mode otherwise
        f = os.fdopen(fd, "w")
    with f:
        json.dump(obj, f, indent=indent)
    os.replace(tmp, path)


class BodyError(ValueError):
    """A Content-Length that is negative, not a number or above the limit."""


def content_length(headers, limit=MAX_BODY):
    """The request's Content-Length as 0..limit, else BodyError (read nothing before this check)."""
    try:
        n = int(headers.get("Content-Length") or 0)
    except ValueError:
        raise BodyError("bad Content-Length") from None
    if n < 0:
        raise BodyError("bad Content-Length")
    if n > limit:
        raise BodyError("request too large")
    return n

"""Request-size guard shared by the portal and MCP handlers."""

import json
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

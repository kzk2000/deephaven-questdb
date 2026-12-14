"""Request-size guard shared by the portal and MCP handlers."""

MAX_BODY = 8 << 20  # bytes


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

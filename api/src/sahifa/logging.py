"""Structured JSON logs (structlog); every scan line carries `scan_id`."""

from __future__ import annotations

import logging
import re
import sys
from urllib.parse import unquote

import structlog

# The query parameter of the score badge (spec 046): its value is an API token. The name is
# matched after percent-decoding, because FastAPI reads `?%74oken=…` as `token` as well.
QUERY_PAIR = re.compile(r"([?&])([^=&\s\"']*)=([^&\s\"']*)")


def redact_token_query(text: str) -> str:
    """Replace the value of every `token` query parameter in `text` with `<redacted>`."""

    def replace(match: re.Match[str]) -> str:
        sep, raw_name, _ = match.groups()
        if unquote(raw_name).lower() != "token":
            return match.group(0)
        return f"{sep}{raw_name}=<redacted>"

    return QUERY_PAIR.sub(replace, text)


class TokenQueryFilter(logging.Filter):
    """Hide an API token in the request line uvicorn's access log writes (spec 046).

    The badge takes its token in the query string because an `<img>` sends no header; the
    access log would otherwise print it to stdout. The app's own request log names the path
    only. A record's args are the request line parts (uvicorn's `AccessFormatter`); every
    string carrying a `token=` parameter (also percent-encoded) gets its value replaced.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any(isinstance(a, str) and "=" in a for a in args):
            record.args = tuple(redact_token_query(a) if isinstance(a, str) else a for a in args)
        return True


def redact_access_tokens() -> None:
    """Install `TokenQueryFilter` on `uvicorn.access`, once."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, TokenQueryFilter) for f in access.filters):
        access.addFilter(TokenQueryFilter())


def configure(level: str = "info") -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level.upper())
    redact_access_tokens()
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level.upper())),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str = "sahifa") -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)  # type: ignore[no-any-return]

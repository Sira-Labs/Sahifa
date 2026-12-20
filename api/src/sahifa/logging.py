"""Structured JSON logs (structlog); every scan line carries `scan_id`."""

from __future__ import annotations

import logging
import re
import sys

import structlog

# The query parameter of the score badge (spec 044): its value is an API token.
TOKEN_QUERY = re.compile(r"([?&]token=)[^&\s\"']*", re.IGNORECASE)


class TokenQueryFilter(logging.Filter):
    """Hide an API token in the request line uvicorn's access log writes (spec 044).

    The badge takes its token in the query string because an `<img>` sends no header; the
    access log would otherwise print it to stdout. The app's own request log names the path
    only. A record's args are the request line parts (uvicorn's `AccessFormatter`); every
    string carrying `token=` gets its value replaced.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any(isinstance(a, str) and "token=" in a for a in args):
            record.args = tuple(
                TOKEN_QUERY.sub(r"\1<redacted>", a) if isinstance(a, str) else a for a in args
            )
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

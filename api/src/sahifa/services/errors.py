"""Error tracking (spec 052): the API's unexpected errors and failed job tasks, grouped by cause.

One `error_events` row per fingerprint — source, exception class, location and task — with a
count and the last time it was seen. What is stored is safe to keep: the exception class, the
first line of the message (redacted for token/key/secret/password values), the file and line
of up to 20 frames, the method and the normalised path, the request reference and the commit.
Never a body, a header, a cookie, a query string, the SQL or a value from scanned data.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db.models import ErrorEvent
from ..logging import get_logger
from ..settings import Settings

log = get_logger("sahifa.errors")

MESSAGE_CHARS = 300
FRAMES_MAX = 20
FRAME_CHARS = 200
# Query-like pairs (`name=value`, also after `?` or `&`) whose value is replaced when the name
# says it is a secret. The name is percent-decoded before it is judged (spec 046).
_PAIR = re.compile(r"""([?&]?)([A-Za-z0-9_.%\[\]\-]+)=("[^"]*"?|'[^']*'?|[^\s&;,]+)""")
_SECRET_WORDS = ("token", "secret", "password", "passwd", "key")
_ID_SEGMENT = re.compile(
    r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{8,})$"
)


def redact(text: str) -> str:
    """Replace the value of every secret-looking `name=value` pair in `text` with `<redacted>`."""

    def replace(match: re.Match[str]) -> str:
        sep, raw_name, _ = match.groups()
        name = unquote(raw_name).lower()
        if not any(word in name for word in _SECRET_WORDS):
            return match.group(0)
        return f"{sep}{raw_name}=<redacted>"

    return _PAIR.sub(replace, text)


def normalise_path(path: str) -> str:
    """The request path without its query or fragment, with UUID and long hex ids as `{id}`."""
    bare = path.split("?", 1)[0].split("#", 1)[0]
    parts = ["{id}" if _ID_SEGMENT.fullmatch(segment) else segment for segment in bare.split("/")]
    return "/".join(parts) or "/"


def _app_relative(filename: str) -> str | None:
    """`<file>` relative to Sahifa's package (`services/x.py`) or to the core (`core/x.py`),
    or None for other code."""
    if not filename or filename.startswith("<"):
        return None
    normal = filename.replace("\\", "/")
    found: tuple[int, str] | None = None
    for marker, prefix in (("/sahifa/", ""), ("/sahifa_core/", "core/")):
        at = normal.rfind(marker)
        if at >= 0 and (found is None or at > found[0]):
            found = (at, prefix + normal[at + len(marker) :])
    if found is not None:
        return found[1]
    if normal.startswith("sahifa/"):
        return normal[len("sahifa/") :]
    if normal.startswith("sahifa_core/"):
        return "core/" + normal[len("sahifa_core/") :]
    return None


def frames_of(exc: BaseException) -> list[str]:
    """The innermost `FRAMES_MAX` frames, innermost first, as `<file>:<line>` (no source line)."""
    frames: list[str] = []
    tb = exc.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        relative = _app_relative(frame.f_code.co_filename) or os.path.basename(frame.f_code.co_filename)
        frames.append(f"{relative}:{tb.tb_lineno}"[:FRAME_CHARS])
        tb = tb.tb_next
    frames = frames[-FRAMES_MAX:]
    frames.reverse()
    return frames


def location_of(exc: BaseException) -> str:
    """The innermost frame in Sahifa's own code, as `services/x.py:123`; `unknown` if none."""
    tb = exc.__traceback__
    found = "unknown"
    while tb is not None:
        relative = _app_relative(tb.tb_frame.f_code.co_filename)
        if relative is not None:
            found = f"{relative}:{tb.tb_lineno}"[:FRAME_CHARS]
        tb = tb.tb_next
    return found


def fingerprint(source: str, error_type: str, location: str, task: str | None = None) -> str:
    """One cause: the source, the exception class, where it happened and which task raised."""
    raw = "\0".join((source, error_type, location, task or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def describe(exc: BaseException) -> dict[str, str]:
    """The safe fields of an exception: its class, its redacted first line and its frames."""
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    message = redact(text)[:MESSAGE_CHARS] or exc.__class__.__name__
    return {
        "error_type": exc.__class__.__name__,
        "message": message,
        "location": location_of(exc),
        "frames": "\n".join(frames_of(exc)),
    }


async def record_error(
    sessions: async_sessionmaker[AsyncSession],
    *,
    source: str,
    error_type: str,
    message: str,
    location: str,
    frames: str,
    task: str | None = None,
    method: str | None = None,
    path: str | None = None,
    request_id: str | None = None,
    commit: str | None = None,
    keep: int = 200,
    now: datetime | None = None,
) -> uuid.UUID | None:
    """Upsert one event by its fingerprint and prune beyond the newest `keep` rows."""
    now = now or datetime.now(UTC)
    key = fingerprint(source, error_type, location, task)
    values = {
        "id": uuid.uuid4(),
        "source": source,
        "error_type": error_type[:200],
        "task": task,
        "location": location,
        "message": message[:MESSAGE_CHARS],
        "frames": frames,
        "method": method,
        "path": path,
        "request_id": request_id,
        "commit": commit,
        "fingerprint": key,
        "count": 1,
        "first_seen_at": now,
        "last_seen_at": now,
        "created_at": now,
    }
    async with sessions() as db:
        stmt = (
            insert(ErrorEvent)
            .values(values)
            .on_conflict_do_update(
                index_elements=[ErrorEvent.fingerprint],
                set_={
                    "count": ErrorEvent.count + 1,
                    "last_seen_at": now,
                    "message": values["message"],
                    "request_id": request_id,
                    "commit": commit,
                    "method": method,
                    "path": path,
                },
            )
            .returning(ErrorEvent.id)
        )
        event_id = (await db.execute(stmt)).scalar()
        stale = (
            select(ErrorEvent.id).order_by(ErrorEvent.last_seen_at.desc(), ErrorEvent.id.desc()).offset(keep)
        )
        await db.execute(delete(ErrorEvent).where(ErrorEvent.id.in_(stale)))
        await db.commit()
    return event_id


async def record_api_error(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    method: str,
    path: str,
    request_id: str,
    exc: BaseException,
    now: datetime | None = None,
) -> None:
    """Record an unexpected API error; a failure to record never changes the answer."""
    try:
        fields = describe(exc)
        await record_error(
            sessions,
            source="api",
            task=None,
            method=method,
            path=normalise_path(path),
            request_id=request_id,
            commit=settings.commit,
            keep=settings.error_keep,
            now=now,
            **fields,
        )
    except Exception as e:  # the caller's 500 is already on its way
        log.warning("error.track_failed", error=e.__class__.__name__, detail=str(e)[:200])


async def record_job_error(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    task: str,
    exc: BaseException,
    *,
    now: datetime | None = None,
) -> None:
    """Record a failed job task; a failure to record never hides the task's own failure."""
    try:
        fields = describe(exc)
        await record_error(
            sessions,
            source="job",
            task=task,
            commit=settings.commit,
            keep=settings.error_keep,
            now=now,
            **fields,
        )
    except Exception as e:
        log.warning("error.track_failed", task=task, error=e.__class__.__name__, detail=str(e)[:200])


def event_fields(event: ErrorEvent) -> dict[str, Any]:
    """The stored fields of an event, for the route's output."""
    return {
        "id": event.id,
        "source": event.source,
        "error_type": event.error_type,
        "task": event.task,
        "location": event.location,
        "message": event.message,
        "frames": event.frames,
        "method": event.method,
        "path": event.path,
        "request_id": event.request_id,
        "commit": event.commit,
        "count": event.count,
        "first_seen_at": event.first_seen_at,
        "last_seen_at": event.last_seen_at,
        "created_at": event.created_at,
    }

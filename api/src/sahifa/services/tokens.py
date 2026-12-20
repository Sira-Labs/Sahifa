"""API tokens and score badges (spec 044).

A token is `sfh_` followed by 32 random bytes in base64url; the database keeps only its
SHA-256 digest and the first 12 characters (the prefix a list shows). A request authenticates
with `Authorization: Bearer <token>` and acts as a viewer of the token's one workspace; the
badge route takes the same token in its query, because an `<img>` cannot send a header.
"""

from __future__ import annotations

import hashlib
import math
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from xml.sax.saxutils import escape

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import ApiToken

PREFIX = "sfh_"
SHOWN_PREFIX = 12

BADGE_GREEN = "#1a7f37"
BADGE_AMBER = "#bf8700"
BADGE_RED = "#cf222e"
BADGE_GREY = "#6e7781"
GREEN_FROM = 80.0
AMBER_FROM = 60.0
# How stale `last_used_at` may be before a request writes it again.
TOUCH_EVERY = timedelta(seconds=60)


def new_api_token() -> tuple[str, str]:
    """(the token, the prefix shown in lists) of a freshly minted API token."""
    token = PREFIX + secrets.token_urlsafe(32)
    return token, token[:SHOWN_PREFIX]


def hash_token(token: str) -> bytes:
    """SHA-256 of the token: what `api_tokens.token_hash` stores."""
    return hashlib.sha256(token.encode("utf-8")).digest()


def token_of(authorization: str | None) -> str | None:
    """The token of an `Authorization: Bearer <token>` header, or None for anything else."""
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    value = value.strip()
    return value or None


async def find_token(db: AsyncSession, token: str) -> ApiToken | None:
    """The live (not revoked) token whose digest is `token`'s. Meant for a system session."""
    return await db.scalar(
        select(ApiToken).where(ApiToken.token_hash == hash_token(token), ApiToken.revoked_at.is_(None))
    )


async def touch_token(db: AsyncSession, token_id: uuid.UUID) -> None:
    """Record a use: sets `last_used_at`, at most once per `TOUCH_EVERY`. Commits."""
    stale = datetime.now(UTC) - TOUCH_EVERY
    await db.execute(
        update(ApiToken)
        .where(ApiToken.id == token_id, or_(ApiToken.last_used_at.is_(None), ApiToken.last_used_at < stale))
        .values(last_used_at=func.now())
    )
    await db.commit()


def badge_text(overall: float | None, *, scanned: bool) -> str:
    """The badge's value: the score with one decimal, or why there is none."""
    if not scanned:
        return "no scan"
    if overall is None or not math.isfinite(overall):
        return "no score"
    return f"{overall:.1f}"


def badge_colour(overall: float | None) -> str:
    """Green at 80 and above, amber at 60 and above, red below, grey without a score."""
    if overall is None or not math.isfinite(overall):
        return BADGE_GREY
    if overall >= GREEN_FROM:
        return BADGE_GREEN
    if overall >= AMBER_FROM:
        return BADGE_AMBER
    return BADGE_RED


def badge_svg(value: str, colour: str) -> str:
    """A 130x20 badge with the fixed label `sahifa` and `value` on `colour`."""
    text = escape(value)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="130" height="20" role="img"'
        f' aria-label="Sahifa score: {text}">'
        f"<title>Sahifa score: {text}</title>"
        f'<rect width="130" height="20" rx="3" fill="{colour}"/>'
        '<path d="M3 0h58v20H3a3 3 0 0 1-3-3V3a3 3 0 0 1 3-3z" fill="#555"/>'
        '<g fill="#fff" font-family="Verdana,Geneva,DejaVu Sans,sans-serif" font-size="11"'
        ' text-anchor="middle">'
        '<text x="30" y="14">sahifa</text>'
        f'<text x="94" y="14">{text}</text>'
        "</g></svg>"
    )

"""Embeddable score badges (spec 046).

`GET /api/badges/{connection_id}.svg?token=<token>` is public: an `<img>` sends no cookie and
no header, so the token is in the query. It names a connection of the token's own workspace and
shows the overall of that connection's newest succeeded scan; a revoked or unknown token is
401, a connection outside the token's workspace 404.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import WORKSPACES, Database
from ..db.models import ApiToken, Connection, Scan
from ..services.tokens import badge_colour, badge_svg, badge_text, find_token, touch_token

router = APIRouter(prefix="/api/badges", tags=["badges"])

NO_STORE = {"Cache-Control": "no-store"}
# A badge is embedded from another origin (a README, a status page): a browser refuses an <img>
# whose resource carries `same-origin`. The web image's edge sends its baseline
# `Cross-Origin-Resource-Policy: same-origin` as a default only (`?`), so this value survives.
EMBEDDABLE = {**NO_STORE, "Cross-Origin-Resource-Policy": "cross-origin"}


@router.get("/{connection_id}.svg", response_class=Response)
async def connection_badge(
    connection_id: uuid.UUID,
    request: Request,
    token: str | None = None,
) -> Response:
    if not token:
        raise HTTPException(401, "token_required")
    db: Database = request.app.state.db
    async with db.system() as s:
        row: ApiToken | None = await find_token(s, token)
        if row is not None:
            await touch_token(s, row.id)
    if row is None:
        raise HTTPException(401, "invalid_token")
    async with db.sessions() as s:
        s.info[WORKSPACES] = (row.workspace_id,)
        connection = await s.get(Connection, connection_id)
        if connection is None or connection.workspace_id != row.workspace_id:
            raise HTTPException(404, "connection not found")
        scan = await _newest_succeeded(s, connection_id)
    score = scan.score if scan is not None else None
    overall = score.get("overall") if isinstance(score, dict) else None
    value = badge_text(overall, scanned=scan is not None)
    colour = badge_colour(overall if scan is not None else None)
    return Response(
        content=badge_svg(value, colour),
        media_type="image/svg+xml; charset=utf-8",
        headers=EMBEDDABLE,
    )


async def _newest_succeeded(db: AsyncSession, connection_id: uuid.UUID) -> Scan | None:
    """The connection's newest succeeded scan (`finished_at` desc, nulls last)."""
    return await db.scalar(
        select(Scan)
        .where(Scan.connection_id == connection_id, Scan.status == "succeeded")
        .order_by(Scan.finished_at.desc().nullslast(), Scan.created_at.desc(), Scan.id)
        .limit(1)
    )

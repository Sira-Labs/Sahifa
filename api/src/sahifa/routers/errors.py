"""Error events, read-only (spec 052): the instance's recurring errors for a workspace admin.

The events are the install's own (`error_events`, no workspace, no row-level security): each
carries its source, exception class, location, redacted message, frames and count. An admin
of any workspace reads them; a viewer or an editor gets 403 `forbidden_role`.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..db.models import ERROR_SOURCES, ErrorEvent
from ..deps import access, unscoped_session
from ..schemas import ErrorEventOut, Items
from ..services.errors import event_fields

router = APIRouter(prefix="/api/errors", tags=["errors"])


@router.get("", response_model=Items[ErrorEventOut])
async def list_errors(
    source: str | None = Query(default=None, max_length=10),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(unscoped_session),
    caller: Access = Depends(access),
) -> Items[ErrorEventOut]:
    caller.require_any("admin", action="errors.read")
    stmt = select(ErrorEvent).order_by(ErrorEvent.last_seen_at.desc(), ErrorEvent.id.desc()).limit(limit)
    if source is not None:
        if source not in ERROR_SOURCES:
            raise HTTPException(422, "source must be one of api, job")
        stmt = stmt.where(ErrorEvent.source == source)
    rows = await db.scalars(stmt)
    return Items[ErrorEventOut](items=[ErrorEventOut(**event_fields(e)) for e in rows])

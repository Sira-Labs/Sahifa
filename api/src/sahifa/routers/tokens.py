"""API tokens for reading a workspace without a browser session (spec 044).

An admin of a workspace creates a token, sees it once and revokes it when it is no longer
needed. A token is a viewer of its one workspace: every read route works with it, nothing that
changes something does. Lists show the name and the prefix, never the token or its hash.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..auth.deps import actor_of
from ..db.models import ApiToken
from ..deps import access, session
from ..schemas import ApiTokenCreated, ApiTokenIn, ApiTokenOut, Items
from ..services import audit
from ..services.tokens import hash_token, new_api_token

router = APIRouter(prefix="/api/tokens", tags=["tokens"])


def to_out(token: ApiToken) -> ApiTokenOut:
    return ApiTokenOut(
        id=token.id,
        name=token.name,
        prefix=token.prefix,
        created_at=token.created_at,
        created_by=token.created_by,
        last_used_at=token.last_used_at,
        revoked_at=token.revoked_at,
    )


@router.get("", response_model=Items[ApiTokenOut])
async def list_tokens(
    workspace_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> Items[ApiTokenOut]:
    if workspace_id is not None:
        if workspace_id not in caller.workspaces:
            raise HTTPException(404, "workspace not found")
        caller.require(workspace_id, "admin", action="token.list")
        stmt = select(ApiToken).where(ApiToken.workspace_id == workspace_id)
    else:
        readable = [w for w in caller.workspaces if caller.allows(w, "admin")]
        if not readable:
            caller.require_any("admin", action="token.list")
        stmt = select(ApiToken).where(ApiToken.workspace_id.in_(readable))
    rows = await db.scalars(stmt.order_by(ApiToken.created_at.desc(), ApiToken.id))
    return Items[ApiTokenOut](items=[caller.stamp(to_out(t), t.workspace_id) for t in rows])


@router.post("", response_model=ApiTokenCreated, status_code=status.HTTP_201_CREATED)
async def create_token(
    body: ApiTokenIn,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> ApiTokenCreated:
    workspace_id = caller.pick(body.workspace_id, "admin", action="token.create")
    name = body.name.strip()
    token, prefix = new_api_token()
    row = ApiToken(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name=name,
        prefix=prefix,
        token_hash=hash_token(token),
        created_by=actor_of(caller.principal),
    )
    db.add(row)
    audit.record(
        db,
        caller,
        action="token.created",
        workspace_id=workspace_id,
        object_type="api_token",
        object_id=row.id,
        summary=f"Created the API token “{name}”",
        after={"name": name, "prefix": prefix},
    )
    await db.commit()
    await db.refresh(row)
    out = to_out(row)
    created = ApiTokenCreated(**out.model_dump(), token=token)
    return caller.stamp(created, workspace_id)


@router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_token(
    token_id: uuid.UUID,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> Response:
    row = await db.get(ApiToken, token_id, with_for_update=True)
    if row is None:
        raise HTTPException(404, "token not found")
    caller.require(row.workspace_id, "admin", action="token.revoke")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        audit.record(
            db,
            caller,
            action="token.revoked",
            workspace_id=row.workspace_id,
            object_type="api_token",
            object_id=row.id,
            summary=f"Revoked the API token “{row.name}”",
            before={"name": row.name, "prefix": row.prefix},
        )
        await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

"""The LLM gateway's routes (spec 039).

An admin sets a workspace's monthly token budget and can send a connection test; a viewer reads
the status and the ledger. `POST …/llm/describe` sends one table's sanitized profile (columns,
measures and masked examples — built only by `services.llm`) and returns the model's description
without storing it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..auth.deps import actor_of
from ..db.models import LlmBudget, LlmRequest
from ..deps import access, session, settings
from ..schemas import (
    Items,
    LlmBudgetIn,
    LlmDescribeIn,
    LlmDescribeOut,
    LlmRequestOut,
    LlmStatusOut,
    LlmTestOut,
)
from ..services import audit, llm
from ..settings import Settings

router = APIRouter(prefix="/api/workspaces/{workspace_id}/llm", tags=["llm"])
REQUESTS_LIMIT = 100

NOT_CONFIGURED = {
    "detail": "llm_not_configured",
    "message": "No language-model endpoint is set on this install (SAHIFA_LLM_BASE_URL, SAHIFA_LLM_MODEL).",
}
BUDGET_EXHAUSTED = {
    "detail": "llm_budget_exhausted",
    "message": "The workspace's monthly token budget is used up.",
}
UNAVAILABLE = {
    "detail": "llm_unavailable",
    "message": "The language-model endpoint did not answer correctly; the attempt is in the ledger.",
}


def _visible(caller: Access, workspace_id: uuid.UUID) -> None:
    """404 for a workspace the caller does not see (spec 016)."""
    if workspace_id not in caller.workspaces:
        raise HTTPException(404, "workspace not found")


def status_out(caller: Access, workspace_id: uuid.UUID, found: llm.Status) -> LlmStatusOut:
    return caller.stamp(
        LlmStatusOut(
            configured=found.configured,
            model=found.model,
            monthly_tokens=found.monthly_tokens,
            tokens_used=found.tokens_used,
            tokens_remaining=found.tokens_remaining,
            resets_at=found.resets_at,
        ),
        workspace_id,
    )


def request_out(row: LlmRequest) -> LlmRequestOut:
    return LlmRequestOut(
        id=row.id,
        actor=row.actor,
        purpose=row.purpose,
        model=row.model,
        tokens_in=row.tokens_in,
        tokens_out=row.tokens_out,
        status=row.status,
        error=row.error,
        created_at=row.created_at,
    )


@router.get("", response_model=LlmStatusOut)
async def get_status(
    workspace_id: uuid.UUID,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
    cfg: Settings = Depends(settings),
) -> LlmStatusOut:
    """The gateway's configuration and the workspace's budget this month (viewer)."""
    _visible(caller, workspace_id)
    caller.require(workspace_id, "viewer", action="llm.status")
    return status_out(caller, workspace_id, await llm.status_of(db, cfg, workspace_id))


@router.put("/budget", response_model=LlmStatusOut)
async def set_budget(
    workspace_id: uuid.UUID,
    body: LlmBudgetIn,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
    cfg: Settings = Depends(settings),
) -> LlmStatusOut:
    """Set the workspace's monthly token budget (admin) and record it in the audit log."""
    _visible(caller, workspace_id)
    caller.require(workspace_id, "admin", action="llm_budget.update")
    before = await llm.budget_of(db, workspace_id)
    actor = actor_of(caller.principal)
    await db.execute(
        insert(LlmBudget)
        .values(
            workspace_id=workspace_id,
            monthly_tokens=body.monthly_tokens,
            updated_by=actor,
            updated_at=datetime.now(UTC),
        )
        .on_conflict_do_update(
            index_elements=[LlmBudget.workspace_id],
            set_={
                "monthly_tokens": body.monthly_tokens,
                "updated_by": actor,
                "updated_at": datetime.now(UTC),
            },
        )
    )
    audit.record(
        db,
        caller,
        action="llm_budget.updated",
        workspace_id=workspace_id,
        object_type="llm_budget",
        object_id=workspace_id,
        summary=f"Set the LLM token budget to {body.monthly_tokens} tokens a month",
        before={"monthly_tokens": before},
        after={"monthly_tokens": body.monthly_tokens},
    )
    await db.commit()
    return status_out(caller, workspace_id, await llm.status_of(db, cfg, workspace_id))


@router.get("/requests", response_model=Items[LlmRequestOut])
async def list_requests(
    workspace_id: uuid.UUID,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> Items[LlmRequestOut]:
    """The workspace's last 100 requests: tokens, purpose and, for a failure, its sentence (viewer)."""
    _visible(caller, workspace_id)
    caller.require(workspace_id, "viewer", action="llm.request.list")
    rows = await db.scalars(
        select(LlmRequest)
        .where(LlmRequest.workspace_id == workspace_id)
        .order_by(LlmRequest.created_at.desc(), LlmRequest.id)
        .limit(REQUESTS_LIMIT)
    )
    return Items[LlmRequestOut](items=[caller.stamp(request_out(r), r.workspace_id) for r in rows])


@router.post("/test", response_model=LlmTestOut)
async def test_gateway(
    workspace_id: uuid.UUID,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
    cfg: Settings = Depends(settings),
) -> LlmTestOut | JSONResponse:
    """Send the fixed connection test (admin): Sahifa's own words, no value from any table."""
    _visible(caller, workspace_id)
    caller.require(workspace_id, "admin", action="llm.test")
    try:
        done = await llm.complete(
            db,
            cfg,
            workspace_id=workspace_id,
            actor=actor_of(caller.principal),
            purpose="connection_test",
            messages=llm.test_messages(),
            max_tokens=min(llm.TEST_MAX_TOKENS, cfg.llm_max_output_tokens),
        )
    except llm.LlmNotConfiguredError:
        return JSONResponse(status_code=503, content=NOT_CONFIGURED)
    except llm.LlmBudgetExceededError:
        return JSONResponse(status_code=429, content=BUDGET_EXHAUSTED)
    except llm.LlmCallError:
        return JSONResponse(status_code=502, content=UNAVAILABLE)
    status_after = await llm.status_of(db, cfg, workspace_id)
    return caller.stamp(
        LlmTestOut(
            ok=True,
            model=cfg.llm_model or "",
            reply=done.text[: llm.TEST_REPLY_MAX],
            tokens_in=done.tokens_in,
            tokens_out=done.tokens_out,
            tokens_used=status_after.tokens_used,
            tokens_remaining=status_after.tokens_remaining,
        ),
        workspace_id,
    )


@router.post("/describe", response_model=LlmDescribeOut)
async def describe_asset(
    workspace_id: uuid.UUID,
    body: LlmDescribeIn,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
    cfg: Settings = Depends(settings),
) -> LlmDescribeOut | JSONResponse:
    """Ask the model to describe one table from its sanitized profile (admin)."""
    _visible(caller, workspace_id)
    caller.require(workspace_id, "admin", action="llm.describe")
    try:
        messages = await llm.asset_messages(
            db, body.asset_id, workspace_id=workspace_id, task=llm.DESCRIBE_PROMPT
        )
    except LookupError as e:
        raise HTTPException(404, "asset not found") from e
    try:
        done = await llm.complete(
            db,
            cfg,
            workspace_id=workspace_id,
            actor=actor_of(caller.principal),
            purpose="asset_description",
            messages=messages,
        )
    except llm.LlmNotConfiguredError:
        return JSONResponse(status_code=503, content=NOT_CONFIGURED)
    except llm.LlmBudgetExceededError:
        return JSONResponse(status_code=429, content=BUDGET_EXHAUSTED)
    except llm.LlmCallError:
        return JSONResponse(status_code=502, content=UNAVAILABLE)
    status_after = await llm.status_of(db, cfg, workspace_id)
    return caller.stamp(
        LlmDescribeOut(
            ok=True,
            model=cfg.llm_model or "",
            asset_id=body.asset_id,
            reply=done.text[: llm.TEXT_MAX],
            tokens_in=done.tokens_in,
            tokens_out=done.tokens_out,
            tokens_used=status_after.tokens_used,
            tokens_remaining=status_after.tokens_remaining,
        ),
        workspace_id,
    )

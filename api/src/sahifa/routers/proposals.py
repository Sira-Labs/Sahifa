"""Rule proposals from a table's profile (spec 040, S9-2).

An editor asks the model for rules on one table; the prompt is the sanitized profile of the
gateway (spec 039) built only by `services.llm.asset_messages`. The answer is validated by
`services.proposals` and each valid proposal becomes a `proposed` check of origin `suggested`
with its reasoning in `rule_proposals`. A person approves or rejects it through the lifecycle
route of spec 007; an approved check runs and scores on the next scan.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..auth.deps import actor_of
from ..db.models import Asset, AssetColumn, Check, CheckEvent, RuleProposal
from ..deps import access, session, settings
from ..logging import get_logger
from ..schemas import Items, ProposalOut, ProposalRunOut, ProposalSkip
from ..services import audit, llm, proposals
from ..settings import Settings
from .checks import title_of
from .llm import BUDGET_EXHAUSTED, NOT_CONFIGURED, UNAVAILABLE

router = APIRouter(prefix="/api/assets/{asset_id}/proposals", tags=["proposals"])
log = get_logger("sahifa.proposals")

UNREADABLE = {
    "detail": "unreadable_proposals",
    "message": "The model's answer was not JSON of proposed rules; no check was stored.",
}
LIST_LIMIT = 100
PURPOSE = "rule_proposal"


def _out(caller: Access, proposal: RuleProposal, check: Check) -> ProposalOut:
    return caller.stamp(
        ProposalOut(
            check_id=check.id,
            type=check.type,
            title=title_of(check.type, check.params),
            column=check.column_name or "",
            params=dict(check.params or {}),
            dimension=check.dimension,
            severity=check.severity,
            kind=check.kind,
            status=check.status,
            reasoning=proposal.reasoning,
            model=proposal.model,
            created_by=proposal.created_by,
            created_at=proposal.created_at,
        ),
        check.workspace_id,
    )


async def _asset(db: AsyncSession, asset_id: uuid.UUID) -> Asset:
    asset = await db.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(404, "asset not found")
    return asset


@router.get("", response_model=Items[ProposalOut])
async def list_proposals(
    asset_id: uuid.UUID,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> Items[ProposalOut]:
    """The table's stored proposals with their reasoning and their check's current status."""
    asset = await _asset(db, asset_id)
    caller.require(asset.workspace_id, "viewer", action="proposal.list")
    rows = (
        await db.execute(
            select(RuleProposal, Check)
            .join(Check, Check.id == RuleProposal.check_id)
            .where(RuleProposal.asset_id == asset_id)
            .order_by(RuleProposal.created_at.desc(), RuleProposal.id)
            .limit(LIST_LIMIT)
        )
    ).all()
    return Items[ProposalOut](items=[_out(caller, p, c) for p, c in rows])


@router.post("", response_model=ProposalRunOut)
async def propose_rules(
    asset_id: uuid.UUID,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
    cfg: Settings = Depends(settings),
) -> ProposalRunOut | JSONResponse:
    """Ask the model for rules on this table and store the valid ones as proposed checks."""
    from sahifa_core.checks import BY_TYPE

    asset = await _asset(db, asset_id)
    caller.require(asset.workspace_id, "editor", action="proposal.create")
    messages = await llm.asset_messages(
        db, asset_id, workspace_id=asset.workspace_id, task=proposals.PROPOSE_TASK
    )
    try:
        done = await llm.complete(
            db,
            cfg,
            workspace_id=asset.workspace_id,
            actor=actor_of(caller.principal),
            purpose=PURPOSE,
            messages=messages,
        )
    except llm.LlmNotConfiguredError:
        return JSONResponse(status_code=503, content=NOT_CONFIGURED)
    except llm.LlmBudgetExceededError:
        return JSONResponse(status_code=429, content=BUDGET_EXHAUSTED)
    except llm.LlmCallError:
        return JSONResponse(status_code=502, content=UNAVAILABLE)
    try:
        entries = proposals.parse_answer(done.text)
    except proposals.ProposalAnswerError:
        return JSONResponse(status_code=422, content=UNREADABLE)

    # The gateway call committed the session and took a while: an org admin could have moved
    # the table's connection meanwhile. Lock the asset so it cannot move afterwards, and check
    # the caller again on the workspace that will receive the proposal.
    locked = await db.scalar(
        select(Asset)
        .where(Asset.id == asset_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise HTTPException(404, "asset not found")
    asset = locked
    caller.require(asset.workspace_id, "editor", action="proposal.create")

    from sahifa_core import europe, semantics

    column_rows = (
        await db.execute(
            select(AssetColumn.name, AssetColumn.logical_type, AssetColumn.semantic_type).where(
                AssetColumn.asset_id == asset_id
            )
        )
    ).all()
    names = {name for name, _, _ in column_rows}
    personal = {
        name
        for name, logical_type, semantic_type in column_rows
        if semantic_type in semantics.PERSONAL
        or europe.personal_column_names(name, logical_type, semantic_type)
    }
    existing_rows = (
        await db.execute(select(Check.type, Check.column_name).where(Check.asset_id == asset_id))
    ).all()
    seen: set[tuple[str, str | None]] = {(t, c) for t, c in existing_rows}
    principal = caller.principal
    actor = actor_of(principal)
    stored: list[uuid.UUID] = []
    skipped: list[ProposalSkip] = []
    for index, entry in enumerate(entries):
        if index >= proposals.MAX_PROPOSALS:
            skipped.append(ProposalSkip(index=index, reason="too_many"))
            continue
        draft = proposals.validate(entry, columns=names, personal=personal)
        if isinstance(draft, str):
            skipped.append(ProposalSkip(index=index, reason=draft))
            continue
        pair = (draft.type, draft.column)
        if pair in seen:
            skipped.append(ProposalSkip(index=index, reason="already_exists"))
            continue
        klass = BY_TYPE[draft.type]
        key = f"{draft.type}:{asset.label}:{draft.column}"
        check_id = (
            await db.execute(
                insert(Check)
                .values(
                    asset_id=asset.id,
                    key=key,
                    type=draft.type,
                    column_name=draft.column,
                    columns=[],
                    params=draft.params,
                    dimension=klass.dimension.value,
                    severity=draft.severity,
                    kind=klass.kind,
                    origin="suggested",
                    status="proposed",
                    max_fail_ratio=0,
                )
                .on_conflict_do_nothing(constraint="uq_checks_asset_key")
                .returning(Check.id)
            )
        ).scalar_one_or_none()
        if check_id is None:  # a concurrent request inserted the same check first
            seen.add(pair)
            skipped.append(ProposalSkip(index=index, reason="already_exists"))
            continue
        seen.add(pair)
        db.add(
            CheckEvent(
                check_id=check_id,
                user_id=principal.user_id,
                actor=actor,
                action="created",
                from_status=None,
                to_status="proposed",
                params_after=draft.params,
            )
        )
        db.add(
            RuleProposal(
                id=uuid.uuid4(),
                asset_id=asset.id,
                check_id=check_id,
                reasoning=draft.reasoning,
                model=cfg.llm_model or "",
                created_by=actor,
            )
        )
        audit.record(
            db,
            caller,
            action="check.propose",
            workspace_id=asset.workspace_id,
            object_type="check",
            object_id=check_id,
            summary=f"Proposed “{klass.title}” on {audit.where(asset.label, draft.column)}",
            after={"status": "proposed", "version": 1},
        )
        stored.append(check_id)
    await db.commit()

    items: list[ProposalOut] = []
    if stored:
        rows = (
            await db.execute(
                select(RuleProposal, Check)
                .join(Check, Check.id == RuleProposal.check_id)
                .where(RuleProposal.check_id.in_(stored))
            )
        ).all()
        by_check = {c.id: (p, c) for p, c in rows}
        for check_id in stored:
            found: Any = by_check.get(check_id)
            if found is not None:
                items.append(_out(caller, *found))
    status_after = await llm.status_of(db, cfg, asset.workspace_id)
    log.info(
        "proposals.stored",
        asset_id=str(asset_id),
        stored=len(items),
        skipped=len(skipped),
        user_id=str(principal.user_id) if principal.user_id else None,
    )
    return caller.stamp(
        ProposalRunOut(
            ok=True,
            model=cfg.llm_model or "",
            asset_id=asset_id,
            proposals=items,
            skipped=skipped,
            tokens_in=done.tokens_in,
            tokens_out=done.tokens_out,
            tokens_used=status_after.tokens_used,
            tokens_remaining=status_after.tokens_remaining,
        ),
        asset.workspace_id,
    )

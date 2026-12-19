"""Custom checks: a rule a person writes for a table, created and edited here (spec 034).

The condition is checked by the core (`sahifa_core.custom_sql`, ADR-0018) against the columns
the last scan stored; the scan checks it again against the source. Nothing here opens a
source, and the condition's text is not logged.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..auth.deps import actor_of
from ..db.models import Asset, AssetColumn, Check, CheckEvent, Connection
from ..deps import access, session
from ..logging import get_logger
from ..schemas import CheckOut, CustomCheckEdit, CustomCheckIn
from ..services import audit
from ..services.checks import label_of
from .checks import CUSTOM, MAX_RULES, RULES_FULL, custom_rules, to_out

if TYPE_CHECKING:
    from sahifa_core.custom_sql import Compiled

router = APIRouter(tags=["checks"])
log = get_logger("sahifa.custom_checks")


async def _compiled(db: AsyncSession, asset: Asset, sql: str) -> Compiled:
    """The condition checked against the tables of the asset's connection as the last scan
    stored them. Raises 422 with the core's reason."""
    from sahifa_core.custom_sql import Table, compile_condition
    from sahifa_core.errors import UsageError
    from sahifa_core.europe import personal_column_names
    from sahifa_core.models import AssetRef
    from sahifa_core.sql import DIALECTS

    connection = await db.get(Connection, asset.connection_id)
    kind = connection.kind if connection is not None else "duckdb"
    dialect = DIALECTS["postgres" if kind == "postgres" else "duckdb"]
    rows = await db.execute(
        select(
            Asset.namespace,
            Asset.name,
            Asset.kind,
            AssetColumn.name,
            AssetColumn.logical_type,
            AssetColumn.semantic_type,
        )
        .outerjoin(AssetColumn, AssetColumn.asset_id == Asset.id)
        .where(Asset.connection_id == asset.connection_id)
    )
    columns: dict[str, dict[str, str | None]] = {}
    personal: dict[str, set[str]] = {}
    refs: dict[str, AssetRef] = {}
    for namespace, name, asset_kind, column, logical_type, semantic_type in rows:
        label = label_of(namespace, name)
        refs[label] = AssetRef(namespace=namespace, name=name, kind=asset_kind)  # type: ignore[arg-type]
        columns.setdefault(label, {})
        if column is not None:
            columns[label][column] = semantic_type
            if personal_column_names(column, logical_type, semantic_type):
                personal.setdefault(label, set()).add(column)
    tables = {
        label: Table(ref=ref, columns=columns[label], personal=frozenset(personal.get(label, ())))
        for label, ref in refs.items()
    }
    try:
        return compile_condition(sql, dialect, tables[asset.label], tables)
    except UsageError as e:
        raise HTTPException(422, str(e)) from e


async def _example_column(db: AsyncSession, asset: Asset, column: str | None) -> None:
    if column is None:
        return
    if "\x00" in column:
        raise HTTPException(422, f"{asset.label} has no such column")
    known = await db.scalar(
        select(AssetColumn.name).where(AssetColumn.asset_id == asset.id, AssetColumn.name == column)
    )
    if known is None:
        raise HTTPException(422, f"{asset.label} has no column {column[:80]}")


@router.post("/api/assets/{asset_id}/checks", response_model=CheckOut, status_code=201)
async def create_custom_check(
    asset_id: uuid.UUID,
    body: CustomCheckIn,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> CheckOut | JSONResponse:
    from sahifa_core.custom_sql import name_problem

    asset = await db.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(404, "asset not found")
    caller.require(asset.workspace_id, "editor", action="check.create")
    problem = name_problem(body.name)
    if problem is not None:
        raise HTTPException(422, problem)
    compiled = await _compiled(db, asset, body.sql)
    await _example_column(db, asset, body.column)
    if await custom_rules(db, asset.id) >= MAX_RULES:
        raise HTTPException(422, RULES_FULL)
    params = {"name": body.name, "sql": body.sql}
    check_id = (
        await db.execute(
            insert(Check)
            .values(
                asset_id=asset.id,
                key=f"{CUSTOM}:{asset.label}:{body.name}",
                type=CUSTOM,
                column_name=body.column,
                columns=compiled.columns,
                params=params,
                dimension=body.dimension,
                severity=body.severity,
                kind="rule",
                origin="manual",
                status="active",
                max_fail_ratio=body.max_fail_ratio,
            )
            .on_conflict_do_nothing(constraint="uq_checks_asset_key")
            .returning(Check.id)
        )
    ).scalar_one_or_none()
    if check_id is None:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "name_taken",
                "message": f"{asset.label} already has a custom rule of this name.",
            },
        )
    principal = caller.principal
    db.add(
        CheckEvent(
            check_id=check_id,
            user_id=principal.user_id,
            actor=actor_of(principal),
            action="created",
            from_status=None,
            to_status="active",
            params_after=params,
        )
    )
    audit.record(
        db,
        caller,
        action="check.create",
        workspace_id=asset.workspace_id,
        object_type="check",
        object_id=check_id,
        summary=f"Wrote the custom rule “{body.name}” on {asset.label}",
        after={"status": "active", "version": 1},
    )
    await db.commit()
    check = await db.get(Check, check_id)
    assert check is not None
    log.info(
        "check.created",
        check_id=str(check_id),
        asset_id=str(asset.id),
        user_id=str(principal.user_id) if principal.user_id else None,
    )
    return caller.stamp(to_out(check), check.workspace_id)


@router.patch("/api/checks/{check_id}", response_model=CheckOut)
async def edit_custom_check(
    check_id: uuid.UUID,
    body: CustomCheckEdit,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> CheckOut | JSONResponse:
    """Change a custom check in one transaction: lock the row, compare versions, check the
    new condition, store it and record the event."""
    seen = await db.get(Check, check_id)
    if seen is None:
        raise HTTPException(404, "check not found")
    caller.require(seen.workspace_id, "editor", action="check.edit")
    # Locked only once the caller may change it.
    check = await db.scalar(
        select(Check).where(Check.id == check_id).with_for_update().execution_options(populate_existing=True)
    )
    if check is None:
        raise HTTPException(404, "check not found")
    if check.type != CUSTOM:
        raise HTTPException(422, "only a custom rule can be edited; other checks are locked or retired")
    if check.version != body.version:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "stale_version",
                "version": check.version,
                "message": "Someone changed this check; reload it and try again.",
            },
        )
    if check.status == "retired":
        return JSONResponse(
            status_code=409,
            content={
                "detail": "invalid_transition",
                "status": check.status,
                "message": "A retired check cannot be edited; restore it first.",
            },
        )
    asset = await db.get(Asset, check.asset_id)
    assert asset is not None
    given = body.model_fields_set
    before: dict[str, Any] = dict(check.params or {})
    after = dict(before)
    was = {
        "column": check.column_name,
        "dimension": check.dimension,
        "severity": check.severity,
        "max_fail_ratio": check.max_fail_ratio,
    }
    if "sql" in given and body.sql is not None:
        after["sql"] = body.sql
        check.columns = (await _compiled(db, asset, body.sql)).columns
    if "column" in given:
        await _example_column(db, asset, body.column)
        check.column_name = body.column
    if body.dimension is not None:
        check.dimension = body.dimension
    if body.severity is not None:
        check.severity = body.severity
    if body.max_fail_ratio is not None:
        check.max_fail_ratio = body.max_fail_ratio
    now = {
        "column": check.column_name,
        "dimension": check.dimension,
        "severity": check.severity,
        "max_fail_ratio": check.max_fail_ratio,
    }
    if after == before and now == was:
        return caller.stamp(to_out(check), check.workspace_id)
    version = check.version
    check.params = after
    check.version += 1
    check.updated_at = func.now()
    principal = caller.principal
    db.add(
        CheckEvent(
            check_id=check.id,
            user_id=principal.user_id,
            actor=actor_of(principal),
            action="edited",
            from_status=check.status,
            to_status=check.status,
            params_before=before | was,
            params_after=after | now,
        )
    )
    audit.record(
        db,
        caller,
        action="check.edit",
        workspace_id=check.workspace_id,
        object_type="check",
        object_id=check.id,
        summary=f"Edited the custom rule “{after.get('name', '')}” on {asset.label}",
        before={"version": version},
        after={"version": version + 1},
    )
    await db.commit()
    await db.refresh(check)
    log.info(
        "check.edited",
        check_id=str(check.id),
        user_id=str(principal.user_id) if principal.user_id else None,
    )
    return caller.stamp(to_out(check), check.workspace_id)

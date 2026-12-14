"""An asset's data contract in ODCS v3: download and import (spec 033, ADR-0013)."""

from __future__ import annotations

import uuid

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..auth.deps import actor_of
from ..db.models import Asset, AssetColumn, Check, CheckEvent
from ..deps import access, session
from ..logging import get_logger
from ..schemas import ContractImportOut, ContractSkipped
from ..services import audit
from ..services.checks import label_of, to_spec

router = APIRouter(prefix="/api/assets", tags=["contracts"])
log = get_logger("sahifa.contracts")

EXPORTED = ("active", "locked")


async def _asset(db: AsyncSession, asset_id: uuid.UUID) -> Asset:
    asset = await db.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(404, "asset not found")
    return asset


@router.get("/{asset_id}/contract", response_class=Response)
async def export_contract(asset_id: uuid.UUID, db: AsyncSession = Depends(session)) -> Response:
    """The contract as YAML: the asset's columns and its active and locked checks."""
    from sahifa_core import contract
    from sahifa_core.models import AssetRef

    asset = await _asset(db, asset_id)
    columns = await db.scalars(
        select(AssetColumn)
        .where(AssetColumn.asset_id == asset.id)
        .order_by(AssetColumn.position, AssetColumn.name)
    )
    checks = await db.scalars(
        select(Check).where(Check.asset_id == asset.id, Check.status.in_(EXPORTED)).order_by(Check.key)
    )
    doc = contract.export_contract(
        AssetRef(namespace=asset.namespace, name=asset.name, kind=asset.kind),  # type: ignore[arg-type]
        [
            contract.ContractColumn(
                name=c.name,
                physical_type=c.physical_type,
                logical_type=c.logical_type,
                semantic_type=c.semantic_type,
                key=c.role == "key",
            )
            for c in columns
        ],
        [to_spec(c, asset) for c in checks],
        contract_id=f"sahifa-{asset.id}",
    )
    name = contract.file_name(asset.label)
    return Response(
        contract.dump_yaml(doc),
        media_type="application/yaml",
        headers={"Content-Disposition": f'attachment; filename="{name}.odcs.yaml"'},
    )


@router.post("/{asset_id}/contract", response_model=ContractImportOut)
async def import_contract(
    asset_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> ContractImportOut:
    """Turn the rules of the contract in the body into manual checks of the asset. A rule
    that cannot become a check is listed as skipped; the others are imported."""
    from sahifa_core import contract
    from sahifa_core.errors import UsageError
    from sahifa_core.models import AssetRef

    asset = await _asset(db, asset_id)
    caller.require(asset.workspace_id, "editor", action="contract.import")
    body = await request.body()
    if len(body) > contract.MAX_BYTES:
        raise HTTPException(413, "a contract is at most 1 MB")
    columns = [
        contract.ContractColumn(
            name=c.name,
            physical_type=c.physical_type,
            logical_type=c.logical_type,
            semantic_type=c.semantic_type,
            key=c.role == "key",
        )
        for c in await db.scalars(select(AssetColumn).where(AssetColumn.asset_id == asset.id))
    ]
    # The tables a foreign key may point at, with their columns.
    parents: dict[str, list[str]] = {}
    siblings = await db.execute(
        select(Asset.namespace, Asset.name, AssetColumn.name)
        .outerjoin(AssetColumn, AssetColumn.asset_id == Asset.id)
        .where(Asset.connection_id == asset.connection_id)
    )
    for namespace, name, column in siblings:
        parents.setdefault(label_of(namespace, name), [])
        if column is not None:
            parents[label_of(namespace, name)].append(column)
    ref = AssetRef(namespace=asset.namespace, name=asset.name, kind=asset.kind)  # type: ignore[arg-type]

    def read_contract() -> contract.Imported:
        return contract.import_contract(contract.load_yaml(body), ref, columns=columns, assets=parents)

    try:
        # Off the event loop: a megabyte of YAML takes seconds to read.
        read = await anyio.to_thread.run_sync(read_contract)
    except UsageError as e:
        raise HTTPException(422, str(e)) from e

    principal = caller.principal
    actor = actor_of(principal)
    existing = {
        c.key: c
        for c in await db.scalars(
            select(Check)
            .where(Check.asset_id == asset.id, Check.key.in_([s.id for s in read.specs]))
            .with_for_update()
        )
    }
    out = ContractImportOut(skipped=[ContractSkipped(where=s.where, reason=s.reason) for s in read.skipped])
    for spec in read.specs:
        named, severity = list(spec.columns), spec.severity.value
        check = existing.get(spec.id)
        if check is not None and spec.id not in read.severity_given:
            severity = check.severity  # the contract states none: the check keeps its own
        if check is None:
            check_id = (
                await db.execute(
                    insert(Check)
                    .values(
                        asset_id=asset.id,
                        key=spec.id,
                        type=spec.type,
                        column_name=spec.column,
                        dimension=spec.dimension.value,
                        kind=spec.kind,
                        origin="manual",
                        status="active",
                        params=spec.params,
                        columns=named,
                        severity=severity,
                        max_fail_ratio=spec.max_fail_ratio,
                    )
                    .on_conflict_do_nothing(constraint="uq_checks_asset_key")
                    .returning(Check.id)
                )
            ).scalar_one_or_none()
            if check_id is None:  # a scan created it in this very moment
                out.skipped.append(ContractSkipped(where=spec.id, reason="changed meanwhile; import again"))
                continue
            db.add(
                CheckEvent(
                    check_id=check_id,
                    user_id=principal.user_id,
                    actor=actor,
                    action="imported",
                    from_status=None,
                    to_status="active",
                    params_after=spec.params,
                )
            )
            out.created += 1
            continue
        # Column names are joined by commas in a key: a stored check on other columns that
        # comes to the same key is another check, and is not overwritten.
        if (check.column_name, list(check.columns or [])) != (spec.column, named):
            out.skipped.append(
                ContractSkipped(where=spec.id, reason="a stored check on other columns has the same key")
            )
            continue
        before = contract.clean_params(check.params or {})
        same = (
            before == spec.params
            and list(check.columns or []) == named
            and check.severity == severity
            and abs(check.max_fail_ratio - spec.max_fail_ratio) < 1e-12
            and check.origin == "manual"
            and check.status in EXPORTED
        )
        if same:
            out.unchanged += 1
            continue
        status = check.status
        check.params = spec.params
        check.columns = named
        check.severity = severity
        check.max_fail_ratio = spec.max_fail_ratio
        check.origin = "manual"
        check.status = "locked" if status == "locked" else "active"
        check.version += 1
        check.updated_at = func.now()
        db.add(
            CheckEvent(
                check_id=check.id,
                user_id=principal.user_id,
                actor=actor,
                action="imported",
                from_status=status,
                to_status=check.status,
                params_before=before,
                params_after=spec.params,
            )
        )
        out.updated += 1
    if out.created or out.updated:
        audit.record(
            db,
            caller,
            action="contract.import",
            workspace_id=asset.workspace_id,
            object_type="asset",
            object_id=asset.id,
            summary=f"Imported a contract for {asset.label}: {out.created} checks created, "
            f"{out.updated} updated",
            after={"created": out.created, "updated": out.updated, "unchanged": out.unchanged},
        )
    await db.commit()
    log.info(
        "contract.imported",
        asset_id=str(asset.id),
        created=out.created,
        updated=out.updated,
        unchanged=out.unchanged,
        skipped=len(out.skipped),
        user_id=str(principal.user_id) if principal.user_id else None,
    )
    return out

"""Column lineage of a connection, imports, and a finding's root cause upstream (spec 044)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

import anyio
from fastapi import APIRouter, Body, Depends, HTTPException
from sahifa_core.lineage import (
    LineageError,
    openlineage_datasets,
    openlineage_edges,
    parse_dbt,
    upstream_of,
)
from sahifa_core.models import ColumnRef
from sahifa_core.models import LineageEdge as CoreEdge
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..db.models import Asset, Check, Connection, Finding, LineageEdge
from ..deps import access, session
from ..logging import get_logger
from ..schemas import (
    DbtLineageIn,
    FindingLineageOut,
    LineageColumnOut,
    LineageEdgeOut,
    LineageIngestOut,
    LineageModelOut,
    LineageOut,
    UpstreamColumnOut,
)
from ..services import audit
from ..services import lineage as service
from ..services.checks import label_of

router = APIRouter(tags=["lineage"])
log = get_logger("sahifa.lineage")


def _column(ref: ColumnRef) -> LineageColumnOut:
    return LineageColumnOut(namespace=ref.namespace, asset=ref.asset, column=ref.column, label=ref.label)


def _edge_out(row: LineageEdge) -> LineageEdgeOut:
    return LineageEdgeOut(
        source=row.source,
        upstream=_column(
            ColumnRef(namespace=row.upstream_namespace, asset=row.upstream_asset, column=row.upstream_column)
        ),
        downstream=_column(
            ColumnRef(
                namespace=row.downstream_namespace, asset=row.downstream_asset, column=row.downstream_column
            )
        ),
        expression=row.expression,
        scan_id=row.scan_id,
    )


async def _connection(db: AsyncSession, connection_id: uuid.UUID, *, lock: bool = False) -> Connection:
    """The connection; `lock=True` holds its row `FOR UPDATE` until commit (imports)."""
    conn = (
        await service.lock_connection(db, connection_id) if lock else await db.get(Connection, connection_id)
    )
    if conn is None or conn.kind == "upload":
        raise HTTPException(404, "connection not found")
    return conn


async def _finding(db: AsyncSession, finding_id: uuid.UUID) -> tuple[Finding, Check, Asset]:
    row = (
        await db.execute(
            select(Finding, Check, Asset)
            .join(Check, Check.id == Finding.check_id)
            .join(Asset, Asset.id == Check.asset_id)
            .where(Finding.id == finding_id)
        )
    ).first()
    if row is None:
        raise HTTPException(404, "finding not found")
    return row[0], row[1], row[2]


@router.get("/api/connections/{connection_id}/lineage", response_model=LineageOut)
async def get_lineage(
    connection_id: uuid.UUID, db: AsyncSession = Depends(session), caller: Access = Depends(access)
) -> LineageOut:
    """Every stored column lineage edge of the connection; any member of its workspace may read."""
    conn = await _connection(db, connection_id)
    rows = await service.list_edges(db, conn.id)
    return caller.stamp(
        LineageOut(connection_id=conn.id, edges=[_edge_out(r) for r in rows]), conn.workspace_id
    )


def _parse_models(
    body: DbtLineageIn, known: Mapping[str, list[str]]
) -> tuple[list[LineageModelOut], list[CoreEdge], list[tuple[str, str]]]:
    """Parse every dbt model of an import (CPU-bound, run in a thread); a model that cannot be
    read is listed with its error and stores nothing."""
    models: list[LineageModelOut] = []
    edges: list[CoreEdge] = []
    downstream: list[tuple[str, str]] = []
    for model in body.models:
        try:
            entry = parse_dbt(
                model.name, model.sql, namespace=body.namespace, dialect=body.dialect, known=known
            )
        except LineageError as e:
            models.append(LineageModelOut(model=model.name, edges=0, error=str(e)[:300]))
            continue
        models.append(LineageModelOut(model=model.name, edges=len(entry.edges)))
        edges.extend(entry.edges)
        downstream.append((body.namespace, model.name))
    return models, edges, downstream


@router.post("/api/connections/{connection_id}/lineage/dbt", response_model=LineageIngestOut)
async def import_dbt_lineage(
    connection_id: uuid.UUID,
    body: DbtLineageIn,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> LineageIngestOut:
    """Parse dbt model SQL into edges (spec 044 behaviour 4); replaces those models' dbt edges."""
    # Access and the known columns are read first; then the connection is released and the SQL
    # is parsed in a worker thread without the row lock. Parsing is CPU-bound (a request may
    # carry a megabyte of SQL) and must not block the event loop or hold the connection row.
    conn = await _connection(db, connection_id)
    caller.require(conn.workspace_id, "editor", action="lineage.import")
    known = await service.known_columns(db, conn.id)
    await db.rollback()
    models, edges, downstream = await anyio.to_thread.run_sync(_parse_models, body, known)
    conn = await _connection(db, connection_id, lock=True)
    # Re-checked under the lock: a concurrent move may have put the connection elsewhere.
    caller.require(conn.workspace_id, "editor", action="lineage.import")
    stored = await service.replace_edges(
        db, connection_id=conn.id, source="dbt", downstream=downstream, edges=edges
    )
    audit.record(
        db,
        caller,
        action="lineage.imported",
        workspace_id=conn.workspace_id,
        object_type="connection",
        object_id=conn.id,
        summary=f"Imported dbt lineage for {len(downstream)} model(s) of {conn.name}",
        after={
            "source": "dbt",
            "models": len(downstream),
            "edges": stored,
            "errors": len(body.models) - len(downstream),
        },
    )
    await db.commit()
    log.info("lineage.imported", connection=conn.name, source="dbt", edges=stored, models=len(downstream))
    return caller.stamp(LineageIngestOut(edges=stored, models=models), conn.workspace_id)


@router.post("/api/connections/{connection_id}/lineage/openlineage", response_model=LineageIngestOut)
async def import_openlineage(
    connection_id: uuid.UUID,
    body: dict[str, Any] | list[dict[str, Any]] = Body(...),
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> LineageIngestOut:
    """Store the columnLineage facets of OpenLineage RunEvents (spec 044 behaviour 5)."""
    conn = await _connection(db, connection_id, lock=True)
    caller.require(conn.workspace_id, "editor", action="lineage.import")
    try:
        edges = openlineage_edges(body)
        # Every dataset with the facet is a target, also one whose fields are empty.
        downstream = openlineage_datasets(body)
    except LineageError as e:
        raise HTTPException(422, str(e)[:300]) from e
    stored = await service.replace_edges(
        db, connection_id=conn.id, source="openlineage", downstream=downstream, edges=edges
    )
    audit.record(
        db,
        caller,
        action="lineage.imported",
        workspace_id=conn.workspace_id,
        object_type="connection",
        object_id=conn.id,
        summary=f"Imported OpenLineage lineage for {len(downstream)} dataset(s) of {conn.name}",
        after={"source": "openlineage", "datasets": len(downstream), "edges": stored},
    )
    await db.commit()
    log.info(
        "lineage.imported",
        connection=conn.name,
        source="openlineage",
        edges=stored,
        datasets=len(downstream),
    )
    return caller.stamp(LineageIngestOut(edges=stored), conn.workspace_id)


@router.get("/api/findings/{finding_id}/lineage", response_model=FindingLineageOut)
async def finding_lineage(
    finding_id: uuid.UUID, db: AsyncSession = Depends(session), caller: Access = Depends(access)
) -> FindingLineageOut:
    """The upstream columns a finding's columns come from, and any open finding among them."""
    finding, check, asset = await _finding(db, finding_id)
    columns = [check.column_name] if check.column_name else list(check.columns or [])
    out = FindingLineageOut(
        finding_id=finding.id, connection_id=asset.connection_id, asset=asset.label, columns=columns
    )
    if not columns:
        out.message = "the check is on the whole table, not on a column"
        return caller.stamp(out, finding.workspace_id)
    edges = service.to_core(await service.list_edges(db, asset.connection_id, limit=None))
    starts = [ColumnRef(namespace=asset.namespace, asset=asset.name, column=c) for c in columns]
    unresolved = await service.unresolved_findings(db, asset.connection_id)
    for up in upstream_of(starts, edges):
        column = up.column
        found = unresolved.get((column.namespace.lower(), column.asset.lower(), column.column.lower()))
        out.upstream.append(
            UpstreamColumnOut(
                namespace=column.namespace,
                asset=column.asset,
                column=column.column,
                label=column.label,
                depth=up.depth,
                root=up.root,
                path=up.path,
                finding_id=found[0] if found else None,
                finding_severity=found[1] if found else None,
            )
        )
    if not out.upstream:
        names = ", ".join(columns)
        out.message = f"no column lineage recorded for {label_of(asset.namespace, asset.name)} ({names})"
    return caller.stamp(out, finding.workspace_id)

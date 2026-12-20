"""Column lineage of connections (spec 044): what a scan read, imports, and lookups.

Edges live per connection; `view` edges come from the SQL of the connection's views (a scan
replaces all of them in its own transaction), `dbt` and `openlineage` edges from an editor's
import (replaced per downstream model or dataset). Workspace ownership and row-level security
are the connection's (the `lineage_edges` trigger fills the workspace from it).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sahifa_core.models import AssetLineage, ColumnRef
from sahifa_core.models import LineageEdge as CoreEdge
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Asset, AssetColumn, Check, Connection, Finding, LineageEdge
from .checks import label_of
from .findings import SEVERITIES

# More edges than this are not returned by one GET (a very large warehouse); ordered, so what
# is shown is stable. Following a finding upstream reads every edge: the cap is the listing's.
MAX_EDGES_SHOWN = 20_000


async def lock_connection(db: AsyncSession, connection_id: uuid.UUID) -> Connection | None:
    """The connection with its row locked `FOR UPDATE` until the transaction ends.

    An import takes it again before its role re-check, then holds it through its delete, insert
    and commit: a concurrent `move_connection` (which also takes `FOR UPDATE`) waits, so the
    `sahifa_fill_workspace` trigger of every inserted edge sees the moved workspace, and two
    imports of one connection run one after the other (spec 044 behaviour 6). The SQL itself is
    parsed before the lock is taken (routers/lineage.py)."""
    return await db.scalar(select(Connection).where(Connection.id == connection_id).with_for_update())


def _row(
    connection_id: uuid.UUID, source: str, edge: CoreEdge, scan_id: uuid.UUID | None = None
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "connection_id": connection_id,
        "source": source,
        "downstream_namespace": edge.downstream.namespace,
        "downstream_asset": edge.downstream.asset,
        "downstream_column": edge.downstream.column,
        "upstream_namespace": edge.upstream.namespace,
        "upstream_asset": edge.upstream.asset,
        "upstream_column": edge.upstream.column,
        "expression": edge.expression,
        "scan_id": scan_id,
    }


def _unique_edges(edges: Sequence[CoreEdge]) -> list[CoreEdge]:
    seen: set[tuple[str, str, str, str, str, str]] = set()
    out: list[CoreEdge] = []
    for edge in edges:
        if edge.key not in seen:
            seen.add(edge.key)
            out.append(edge)
    return out


async def record_view_lineage(
    db: AsyncSession, *, scan_id: uuid.UUID, connection_id: uuid.UUID, report: Mapping[str, Any]
) -> int:
    """Store the lineage a scan read from views (spec 044 behaviour 6).

    Replaces every `view` edge of the connection: the view's SQL may have changed since the
    last scan. Runs in the scan's transaction, so the report and its edges commit together."""
    await db.execute(
        delete(LineageEdge).where(LineageEdge.connection_id == connection_id, LineageEdge.source == "view")
    )
    rows: list[dict[str, Any]] = []
    for raw in report.get("lineage") or []:
        entry = AssetLineage.model_validate(raw)
        if entry.error:
            continue
        for edge in entry.edges:
            rows.append(_row(connection_id, "view", edge, scan_id))
    if rows:
        await db.execute(insert(LineageEdge), rows)
    return len(rows)


async def replace_edges(
    db: AsyncSession,
    *,
    connection_id: uuid.UUID,
    source: str,
    downstream: Iterable[tuple[str, str]],
    edges: Sequence[CoreEdge],
) -> int:
    """Replace the `source` edges of each (namespace, asset) downstream and insert `edges`.

    The caller holds the connection's row lock (`lock_connection`) so concurrent imports of
    one connection do not interleave their delete and insert."""
    for namespace, asset in dict.fromkeys(downstream):
        await db.execute(
            delete(LineageEdge).where(
                LineageEdge.connection_id == connection_id,
                LineageEdge.source == source,
                LineageEdge.downstream_namespace == namespace,
                LineageEdge.downstream_asset == asset,
            )
        )
    rows = [_row(connection_id, source, edge) for edge in _unique_edges(edges)]
    if rows:
        await db.execute(insert(LineageEdge), rows)
    return len(rows)


async def list_edges(
    db: AsyncSession, connection_id: uuid.UUID, limit: int | None = MAX_EDGES_SHOWN
) -> list[LineageEdge]:
    """The connection's edges, ordered by downstream then upstream; at most `limit` when set."""
    rows = await db.scalars(
        select(LineageEdge)
        .where(LineageEdge.connection_id == connection_id)
        .order_by(
            LineageEdge.downstream_namespace,
            LineageEdge.downstream_asset,
            LineageEdge.downstream_column,
            LineageEdge.upstream_namespace,
            LineageEdge.upstream_asset,
            LineageEdge.upstream_column,
            LineageEdge.source,
        )
        .limit(limit)
    )
    return list(rows)


def to_core(rows: Iterable[LineageEdge]) -> list[CoreEdge]:
    """Stored rows as the core's edges, for following them upstream."""
    return [
        CoreEdge(
            upstream=ColumnRef(
                namespace=row.upstream_namespace, asset=row.upstream_asset, column=row.upstream_column
            ),
            downstream=ColumnRef(
                namespace=row.downstream_namespace,
                asset=row.downstream_asset,
                column=row.downstream_column,
            ),
            expression=row.expression,
            source=row.source,  # type: ignore[arg-type]
        )
        for row in rows
    ]


async def known_columns(db: AsyncSession, connection_id: uuid.UUID) -> dict[str, list[str]]:
    """Each asset of the connection with its columns (the last scan's), by label, for `*`."""
    assets = list(await db.scalars(select(Asset).where(Asset.connection_id == connection_id)))
    if not assets:
        return {}
    columns = await db.execute(
        select(AssetColumn.asset_id, AssetColumn.name)
        .join(Asset, Asset.id == AssetColumn.asset_id)
        .where(Asset.connection_id == connection_id)
        .order_by(AssetColumn.asset_id, AssetColumn.position, AssetColumn.name)
    )
    by_asset: dict[uuid.UUID, list[str]] = {}
    for asset_id, name in columns.all():
        by_asset.setdefault(asset_id, []).append(name)
    return {label_of(a.namespace, a.name): by_asset[a.id] for a in assets if a.id in by_asset}


async def unresolved_findings(
    db: AsyncSession, connection_id: uuid.UUID
) -> dict[tuple[str, str, str], tuple[uuid.UUID, str]]:
    """The connection's open, acknowledged and muted findings by (namespace, asset, column).

    Names are lower-case, as SQL compares them; the most severe finding wins when several
    name the same column (spec 044 behaviour 8)."""
    rows = (
        await db.execute(
            select(
                Finding.id, Finding.severity, Asset.namespace, Asset.name, Check.column_name, Check.columns
            )
            .join(Check, Check.id == Finding.check_id)
            .join(Asset, Asset.id == Check.asset_id)
            .where(Asset.connection_id == connection_id, Finding.status != "resolved")
        )
    ).all()
    out: dict[tuple[str, str, str], tuple[uuid.UUID, str]] = {}
    for finding_id, severity, namespace, name, column_name, columns in rows:
        names = [column_name] if column_name else list(columns or [])
        for column in names:
            key = (namespace.lower(), name.lower(), column.lower())
            current = out.get(key)
            if current is None or SEVERITIES.index(severity) < SEVERITIES.index(current[1]):
                out[key] = (finding_id, severity)
    return out

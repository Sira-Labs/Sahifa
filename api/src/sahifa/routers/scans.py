"""Scans (spec 004): create on a connection, on uploaded files or on the demo shop (spec 022),
list, read, report, findings."""

from __future__ import annotations

import base64
import json
import secrets
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import anyio
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from sahifa_core.synth import write_shop
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.access import Access
from ..db.models import Connection, Finding, FindingOccurrence, Scan
from ..deps import access, session, settings
from ..jobs import start_scan
from ..logging import get_logger
from ..schemas import DemoScanIn, Items, Page, ScanIn, ScanOut, ScanScore
from ..services import audit
from ..services.findings import explanation_of
from ..services.uploads import clean_file_name, content_matches
from ..settings import Settings

router = APIRouter(prefix="/api/scans", tags=["scans"])
log = get_logger("sahifa.scans")

UPLOAD_EXTENSIONS = frozenset({".csv", ".tsv", ".parquet", ".json", ".jsonl", ".ndjson"})
CHUNK = 1024 * 1024
SEVERITIES = ("critical", "high", "medium", "low")
DIMENSIONS = ("completeness", "validity", "accuracy", "consistency", "uniqueness", "currentness")
# The demo shop (spec 022): the size at which every rule check fires and a scan takes seconds.
DEMO_ROWS = 5_000


def to_out(scan: Scan, conn: Connection) -> ScanOut:
    score = ScanScore(**scan.score) if scan.score else None
    counts = {s: 0 for s in SEVERITIES} | (scan.finding_counts or {})
    files = conn.config.get("files") if conn.kind == "upload" else None
    return ScanOut(
        id=scan.id,
        connection_id=conn.id,
        connection_name=conn.name,
        connection_kind=conn.kind,
        status=scan.status,
        trigger=scan.trigger,
        created_at=scan.created_at,
        started_at=scan.started_at,
        finished_at=scan.finished_at,
        error=scan.error,
        sample_rows=scan.sample_rows,
        score=score,
        findings=counts,
        assets_count=scan.assets_count,
        files=files,
        demo=conn.kind == "upload" and bool(conn.config.get("demo")),
        worker=scan.worker,
    )


async def _enqueue(
    request: Request,
    db: AsyncSession,
    caller: Access,
    conn: Connection,
    sample_rows: int,
    options: dict[str, Any],
) -> ScanOut:
    """Commit the scan as `queued`, then start it in the inline runner or the queue (spec 008)."""
    scan = Scan(
        id=uuid.uuid4(), connection_id=conn.id, sample_rows=sample_rows, options=options, status="queued"
    )
    db.add(scan)
    upload = conn.kind == "upload"
    demo = upload and bool(conn.config.get("demo"))
    files = options.get("files") or []
    if demo:
        action, summary = "scan.demo", "Started a scan of the demo data"
    elif upload:
        action = "scan.uploaded"
        summary = f"Uploaded {len(files)} file{'s' if len(files) != 1 else ''} for a scan"
    else:
        action, summary = "scan.started", f"Started a scan of {conn.name}"
    audit.record(
        db,
        caller,
        action=action,
        workspace_id=conn.workspace_id,
        object_type="scan",
        object_id=scan.id,
        summary=summary,
        after={"connection": conn.name, "sample_rows": sample_rows}
        | ({"files": files} if upload else {"assets": options.get("assets")}),
    )
    await db.commit()
    await db.refresh(scan)
    await start_scan(db, scan, request.app.state.settings, request.app.state.runner, connection=conn.name)
    return caller.stamp(to_out(scan, conn), conn.workspace_id)


@router.post("", response_model=ScanOut, status_code=status.HTTP_202_ACCEPTED)
async def create_scan(
    body: ScanIn,
    request: Request,
    db: AsyncSession = Depends(session),
    cfg: Settings = Depends(settings),
    caller: Access = Depends(access),
) -> ScanOut:
    conn = await db.get(Connection, body.connection_id)
    if conn is None or conn.kind == "upload":
        raise HTTPException(404, "connection not found")
    caller.require(conn.workspace_id, "editor", action="scan.create")
    sample = cfg.sample_rows if body.sample_rows is None else body.sample_rows
    return await _enqueue(request, db, caller, conn, sample, {"assets": body.assets})


@router.post("/upload", response_model=ScanOut, status_code=status.HTTP_202_ACCEPTED)
async def upload_scan(
    request: Request,
    files: list[UploadFile] = File(default=[]),
    sample_rows: int | None = Form(default=None, ge=0),
    workspace_id: uuid.UUID | None = Form(default=None),
    db: AsyncSession = Depends(session),
    cfg: Settings = Depends(settings),
    caller: Access = Depends(access),
) -> ScanOut:
    # Before any file is written: the workspace the upload goes to (spec 016).
    target_workspace = caller.pick(workspace_id, "editor", action="scan.upload")
    if not files:
        raise HTTPException(422, "choose at least one file")
    if len(files) > cfg.max_upload_files:
        raise HTTPException(422, f"at most {cfg.max_upload_files} files per scan")
    originals = [clean_file_name(f.filename) for f in files]
    for original in originals:
        if Path(original).suffix.lower() not in UPLOAD_EXTENSIONS:
            raise HTTPException(415, f"{original}: only CSV, TSV, Parquet and JSON files are accepted")
    batch = uuid.uuid4().hex
    folder = cfg.uploads_dir / batch
    folder.mkdir(parents=True, exist_ok=True)
    limit = cfg.max_upload_mb * 1024 * 1024
    paths: list[str] = []
    names: dict[str, str] = {}
    try:
        for f, original in zip(files, originals, strict=True):
            suffix = Path(original).suffix.lower()
            target = folder / f"{secrets.token_hex(8)}{suffix}"
            size = 0
            with target.open("wb") as out:
                while chunk := await f.read(CHUNK):
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, f"{original} is larger than {cfg.max_upload_mb} MB")
                    out.write(chunk)
            if not content_matches(target, suffix):
                raise HTTPException(
                    415,
                    {
                        "code": "content_mismatch",
                        "file": original,
                        "message": f"{original} does not look like a {suffix[1:].upper()} file. "
                        "Text files must be UTF-8.",
                    },
                )
            paths.append(str(target))
            names[str(target)] = Path(original).stem
    except HTTPException:
        for p in folder.iterdir():
            p.unlink(missing_ok=True)
        folder.rmdir()
        raise
    conn = Connection(
        name=f"upload-{batch}",
        kind="upload",
        config={"paths": paths, "names": names, "files": originals},
        workspace_id=target_workspace,
    )
    db.add(conn)
    await db.flush()
    sample = cfg.sample_rows if sample_rows is None else sample_rows
    return await _enqueue(request, db, caller, conn, sample, {"files": originals})


@router.post("/demo", response_model=ScanOut, status_code=status.HTTP_202_ACCEPTED)
async def demo_scan(
    request: Request,
    body: DemoScanIn | None = None,
    db: AsyncSession = Depends(session),
    cfg: Settings = Depends(settings),
    caller: Access = Depends(access),
) -> ScanOut:
    """Scan the demo shop (spec 022): the synthetic web shop with its faults, written into an
    upload folder of its own, read in full. The upload clean-up deletes the folder later."""
    # Before anything is written: the workspace the demo goes to, as for an upload.
    target_workspace = caller.pick(body.workspace_id if body else None, "editor", action="scan.demo")
    batch = uuid.uuid4().hex
    folder = cfg.uploads_dir / batch
    try:
        written = await anyio.to_thread.run_sync(lambda: write_shop(folder, rows=DEMO_ROWS))
        files = [p.name for p in written]
        conn = Connection(
            name=f"upload-{batch}",
            kind="upload",
            config={
                "paths": [str(p) for p in written],
                "names": {str(p): p.stem for p in written},
                "files": files,
                "demo": True,
            },
            workspace_id=target_workspace,
        )
        db.add(conn)
        await db.flush()
    except Exception:
        # Nothing refers to the folder yet. Later failures leave it to the upload clean-up,
        # which removes a folder without a scan once it is old enough.
        await anyio.to_thread.run_sync(lambda: shutil.rmtree(folder, ignore_errors=True))
        raise
    return await _enqueue(request, db, caller, conn, 0, {"files": files})


def _cursor(scan: Scan) -> str:
    raw = json.dumps([scan.created_at.isoformat(), str(scan.id)]).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _after(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        created, sid = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return datetime.fromisoformat(created), uuid.UUID(sid)
    except (ValueError, TypeError) as e:
        raise HTTPException(422, "invalid cursor") from e


@router.get("", response_model=Page[ScanOut])
async def list_scans(
    limit: int = Query(default=25, ge=1, le=100),
    cursor: str | None = None,
    workspace_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(session),
    caller: Access = Depends(access),
) -> Page[ScanOut]:
    stmt = (
        select(Scan, Connection)
        .join(Connection, Connection.id == Scan.connection_id)
        .order_by(Scan.created_at.desc(), Scan.id.desc())
        .limit(limit + 1)
    )
    if workspace_id is not None:
        stmt = stmt.where(Scan.workspace_id == workspace_id)
    if cursor:
        created, sid = _after(cursor)
        stmt = stmt.where(or_(Scan.created_at < created, and_(Scan.created_at == created, Scan.id < sid)))
    rows = [(r[0], r[1]) for r in (await db.execute(stmt)).all()]
    items = [caller.stamp(to_out(s, c), c.workspace_id) for s, c in rows[:limit]]
    nxt = _cursor(rows[limit - 1][0]) if len(rows) > limit else None
    return Page[ScanOut](items=items, next_cursor=nxt)


async def _scan(db: AsyncSession, scan_id: uuid.UUID) -> tuple[Scan, Connection]:
    row = (
        await db.execute(
            select(Scan, Connection)
            .join(Connection, Connection.id == Scan.connection_id)
            .where(Scan.id == scan_id)
        )
    ).first()
    if row is None:
        raise HTTPException(404, "scan not found")
    return row[0], row[1]


@router.get("/{scan_id}", response_model=ScanOut)
async def get_scan(
    scan_id: uuid.UUID, db: AsyncSession = Depends(session), caller: Access = Depends(access)
) -> ScanOut:
    scan, conn = await _scan(db, scan_id)
    return caller.stamp(to_out(scan, conn), conn.workspace_id)


@router.get("/{scan_id}/report")
async def get_report(scan_id: uuid.UUID, db: AsyncSession = Depends(session)) -> dict[str, Any]:
    scan, _ = await _scan(db, scan_id)
    if scan.status != "succeeded" or scan.report is None:
        raise HTTPException(409, f"the scan is {scan.status}; the report exists once it has succeeded")
    return scan.report


@router.get("/{scan_id}/findings", response_model=Items[dict[str, Any]])
async def list_findings(
    scan_id: uuid.UUID,
    severity: str | None = None,
    dimension: str | None = None,
    asset: str | None = None,
    db: AsyncSession = Depends(session),
) -> Items[dict[str, Any]]:
    await _scan(db, scan_id)
    # Each occurrence with its finding's status (spec 009); null before migration 0005.
    stmt = (
        select(FindingOccurrence, Finding.status)
        .outerjoin(Finding, Finding.id == FindingOccurrence.finding_id)
        .where(FindingOccurrence.scan_id == scan_id)
    )
    if severity:
        if severity not in SEVERITIES:
            raise HTTPException(422, f"severity must be one of {', '.join(SEVERITIES)}")
        stmt = stmt.where(FindingOccurrence.severity == severity)
    if dimension:
        if dimension not in DIMENSIONS:
            raise HTTPException(422, f"dimension must be one of {', '.join(DIMENSIONS)}")
        stmt = stmt.where(FindingOccurrence.dimension == dimension)
    if asset:
        stmt = stmt.where(FindingOccurrence.asset == asset)
    rank = {s: i for i, s in enumerate(SEVERITIES)}
    rows = sorted((await db.execute(stmt)).all(), key=lambda r: (rank.get(r[0].severity, 9), r[0].ratio))
    return Items[dict[str, Any]](
        items=[
            {
                "id": str(f.id),
                "finding_id": str(f.finding_id) if f.finding_id else None,
                "finding_status": finding_status,
                "check_id": f.evidence.get("check_id"),
                "check_type": f.check_type,
                "title": f.evidence.get("title"),
                "asset": f.asset,
                "column": f.column_name,
                "dimension": f.dimension,
                "severity": f.severity,
                "evaluated": f.evaluated,
                "failed": f.failed,
                "ratio": f.ratio,
                "low": f.low,
                "high": f.high,
                "summary": f.summary,
                "next_step": f.next_step,
                "examples": f.evidence.get("examples", []),
                "sql": f.evidence.get("sql"),
                "examples_skipped": bool(f.evidence.get("examples_skipped")),
                "explanation": explanation_of(f.evidence),
            }
            for f, finding_status in rows
        ]
    )

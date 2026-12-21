"""Running scans and persisting their reports (spec 004, spec 008, ADR-0009).

`execute_scan` runs one scan end to end: claim it, load the saved checks, run the core engine
in a thread, persist the report and checks, mark it succeeded or failed. In inline mode the
`ScanRunner` calls it in the API process, one task per scan and at most
`max_concurrent_scans` at once; a restart leaves running scans behind and the start-up step
marks them failed. In queue mode the worker's `run_scan` job (`sahifa.jobs`) calls the same
function and the reaper owns interrupted scans.
"""

from __future__ import annotations

import asyncio
import socket
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import anyio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db.models import Connection, Scan
from ..logging import get_logger
from ..settings import Settings
from .alerts import queue_alerts
from .checks import Saved, load_saved, persist_checks
from .connections import resolve
from .findings import record_findings
from .history import score_records
from .lineage import record_view_lineage
from .measures import measure_rows, record_measures, scan_history, trim_measures

if TYPE_CHECKING:
    from sahifa_core.models import CheckSpec

log = get_logger("sahifa.scans")
INTERRUPTED = "interrupted by a restart"
# How long shutdown waits for cancelled scans to stop (see `ScanRunner.drain`).
DRAIN_TIMEOUT_S = 10.0


def node_name() -> str:
    """The node a scan runs on: the pod name in Kubernetes, the host name elsewhere (spec 050)."""
    return socket.gethostname() or "unknown"


def worker_identity(commit: str) -> str:
    """`<commit>@<node>`: the worker that ran a scan, as `scans.worker` records it (spec 050)."""
    return f"{commit or 'unknown'}@{node_name()}"


class ScanRunner:
    """Owns the concurrency limit and the background tasks of running scans."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        self.sessions = sessions
        self.settings = settings
        self.limit = asyncio.Semaphore(settings.max_concurrent_scans)
        self.tasks: set[asyncio.Task[None]] = set()
        self.closing = False

    def submit(self, scan_id: uuid.UUID) -> None:
        """Run a `queued` scan in the background. Once the runner is draining nothing new
        starts (a schedule may come due during shutdown): the scan stays `queued`, and the next
        start marks it interrupted like any scan a restart cut off."""
        if self.closing:
            log.warning("scan.not_started", scan_id=str(scan_id), reason="the API is shutting down")
            return
        task = asyncio.create_task(self._run(scan_id))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def drain(self) -> None:
        """Cancel the running scans and wait until they have stopped, so that none of them still
        holds a database session, and with it locks, when the API has shut down. A scan in its
        engine thread cannot be cancelled before the thread returns; it holds no session there,
        so after `DRAIN_TIMEOUT_S` it is left behind."""
        self.closing = True
        tasks = list(self.tasks)
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        _, running = await asyncio.wait(tasks, timeout=DRAIN_TIMEOUT_S)
        if running:
            log.warning("scan.drain_timeout", scans=len(running), waited_s=DRAIN_TIMEOUT_S)

    async def _run(self, scan_id: uuid.UUID) -> None:
        async with self.limit:
            await execute_scan(self.sessions, self.settings, scan_id)


async def execute_scan(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    scan_id: uuid.UUID,
    *,
    worker: str | None = None,
) -> None:
    """Run a `queued` scan and record its outcome; any other scan is left as it is, so running
    a job twice is harmless. `worker` (the worker's identity, `<commit>@<node>`) is recorded on
    the scan and added to the log lines; without it the API itself runs the scan (inline,
    `api@<node>`)."""
    where = {"worker": worker} if worker else {}
    try:
        # Inside the failure boundary: a database error while loading the saved checks
        # marks the scan failed instead of leaving it queued.
        async with sessions() as db:
            scan = await db.get(Scan, scan_id, with_for_update=True)
            if scan is None or scan.status != "queued":
                if scan is not None:
                    log.info("scan.skipped", scan_id=str(scan_id), status=scan.status, **where)
                return
            conn = await db.get(Connection, scan.connection_id)
            if conn is None:
                return
            source = resolve(conn)
            names = conn.config.get("names") if conn.kind == "upload" else None
            saved = await load_saved(db, conn.id)
            history = await scan_history(
                db, specs=saved.specs, asset_ids=saved.asset_ids, now=datetime.now(UTC)
            )
            scan.status, scan.started_at = "running", datetime.now(UTC)
            scan.worker = worker or f"api@{node_name()}"
            await db.commit()
        log.info("scan.started", scan_id=str(scan_id), connection=conn.name, **where)
        if source is None:
            raise RuntimeError(f"connection {conn.name} has no source: set {conn.secret_ref or 'its files'}")
        report = await anyio.to_thread.run_sync(
            lambda: _execute(source, names, scan_id, scan.sample_rows, settings, saved.specs, history)
        )
        await _succeed(sessions, settings, scan_id, report, saved)
        log.info("scan.succeeded", scan_id=str(scan_id), **where)
    except Exception as e:
        message = str(e)[:1000] or e.__class__.__name__
        log.error("scan.failed", scan_id=str(scan_id), error=message, **where)
        async with sessions() as db:
            await db.execute(
                update(Scan)
                .where(Scan.id == scan_id)
                .values(status="failed", error=message, finished_at=datetime.now(UTC))
            )
            await db.commit()


async def _succeed(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    scan_id: uuid.UUID,
    report: dict[str, Any],
    saved: Saved | None = None,
) -> None:
    """Store the report, its assets, columns and checks (spec 007), its findings with their
    occurrences (spec 009), its scores (spec 011), its columns' measures (spec 024) and its
    alerts (spec 035) in one transaction."""
    async with sessions() as db:
        scan = await db.get(Scan, scan_id)
        if scan is None:
            return
        score = report.get("score") or {}
        finished = datetime.now(UTC)
        scan.status = "succeeded"
        scan.finished_at = finished
        scan.report = report
        scan.report_version = report.get("report_version")
        scan.score = {k: score.get(k) for k in ("overall", "low", "high")}
        counts = {s: 0 for s in ("critical", "high", "medium", "low")}
        for f in report.get("findings", []):
            counts[f["severity"]] = counts.get(f["severity"], 0) + 1
        scan.finding_counts = counts
        scan.assets_count = len(report.get("assets", []))
        persisted = await persist_checks(
            db,
            scan_id=scan_id,
            connection_id=scan.connection_id,
            report=report,
            versions=saved.versions if saved else {},
        )
        linked = await record_findings(
            db, scan_id=scan_id, seen_at=finished, report=report, asset_ids=persisted.asset_ids
        )
        db.add_all(
            score_records(
                report,
                scan_id=scan_id,
                connection_id=scan.connection_id,
                finished_at=finished,
                asset_ids=persisted.asset_ids,
            )
        )
        # The scan row carries the new state; the measures are a bulk insert and need it and
        # the assets flushed first.
        await db.flush()
        measured = await record_measures(
            db,
            measure_rows(
                report,
                scan_id=scan_id,
                connection_id=scan.connection_id,
                finished_at=finished,
                asset_ids=persisted.asset_ids,
            ),
        )
        trimmed = await trim_measures(db, scan.connection_id)
        # Spec 044: the lineage the scan read from the views of the source, replacing the
        # connection's view edges (the view SQL may have changed).
        lineage_edges = await record_view_lineage(
            db, scan_id=scan_id, connection_id=scan.connection_id, report=report
        )
        # Spec 035: one alert per change (finding opened or reopened, score drop beyond the
        # interval), written with the scan and delivered by the periodic job.
        previous = await db.scalar(
            select(Scan.score)
            .where(
                Scan.connection_id == scan.connection_id,
                Scan.id != scan_id,
                Scan.status == "succeeded",
                Scan.score.is_not(None),
                Scan.finished_at < finished,
            )
            .order_by(Scan.finished_at.desc())
            .limit(1)
        )
        conn = await db.get(Connection, scan.connection_id)
        queued = (
            await queue_alerts(
                db,
                scan=scan,
                connection=conn,
                changes=linked.changes,
                score=score,
                previous_score=previous,
                public_url=settings.public_url,
            )
            if conn is not None
            else 0
        )
        await db.commit()
    log.info(
        "scan.checks_persisted",
        scan_id=str(scan_id),
        inserted=persisted.inserted,
        regenerated=persisted.regenerated,
        skipped=persisted.skipped,
    )
    log.info("scan.measures_stored", scan_id=str(scan_id), columns=measured, trimmed=trimmed)
    log.info(
        "scan.findings_linked",
        scan_id=str(scan_id),
        opened=linked.opened,
        recurred=linked.recurred,
        reopened=linked.reopened,
        unmuted=linked.unmuted,
        auto_resolved=linked.auto_resolved,
        unlinked=linked.unlinked,
    )
    log.info("scan.alerts_queued", scan_id=str(scan_id), queued=queued)
    log.info("scan.lineage_stored", scan_id=str(scan_id), edges=lineage_edges)


def _execute(
    source: str | list[str],
    names: dict[str, str] | None,
    scan_id: uuid.UUID,
    sample_rows: int,
    settings: Settings,
    saved: dict[str, list[CheckSpec]] | None = None,
    history: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run the core engine synchronously (in a thread) and return the report as JSON."""
    from sahifa_core.scan import ScanOptions, run_scan

    options = ScanOptions(
        sample_rows=sample_rows,
        seed=uuid.UUID(str(scan_id)).int % 2_147_483_647,
        memory_limit=settings.duckdb_memory,
        statement_timeout_s=settings.statement_timeout_s,
        workers=settings.scan_workers,
        # Uploads are Sahifa's own copies: what their files allow says nothing (spec 021).
        access=isinstance(source, str),
    )
    report = run_scan(source, options, scan_id=str(scan_id), names=names, saved=saved, history=history)
    data: dict[str, Any] = report.model_dump(mode="json")
    return data


async def mark_interrupted(db: AsyncSession) -> int:
    result = await db.execute(
        update(Scan)
        .where(Scan.status.in_(("queued", "running")))
        .values(status="failed", error=INTERRUPTED, finished_at=datetime.now(UTC))
    )
    await db.commit()
    return int(getattr(result, "rowcount", 0) or 0)

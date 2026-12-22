"""Uploaded files: checking what arrives (spec 012), deleting old upload folders (spec 008),
the same with the files in an S3 bucket (spec 049), and moving the existing local batches
into the bucket (spec 056).

An upload lives in `uploads_dir/<batch>/` and belongs to the connection `upload-<batch>`
(`routers/scans.py`); with `SAHIFA_UPLOADS_S3` set, in `<bucket>/<prefix>/<batch>/` instead.
A batch goes once every scan of its connection has finished more than `upload_ttl_days` ago,
or, without a connection or scan, once the folder (or the batch's newest object) is that old.
A batch whose scan is `queued` or `running` is never touched. The reports, findings and
checks stay in the database.

Only plain folders directly inside the resolved `uploads_dir` are deleted. A symlink is never
followed: a symlinked folder is refused, and a symlink inside a folder is removed as a link.
In the bucket only objects under a batch folder are deleted; an object directly under the
prefix is left alone.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import anyio
from sahifa_core.errors import UsageError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db.models import Connection, Scan
from ..logging import get_logger
from ..settings import Settings
from .s3 import S3Object, S3Uploads, StorageError

log = get_logger("sahifa.uploads")

NAME_MAX = 200
SNIFF_BYTES = 8192
PARQUET_MAGIC = b"PAR1"
# Bidirectional controls can make "csv.exe" display as "exe.csv"; they go with the C0/C1 ones.
BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def clean_file_name(raw: str | None) -> str:
    """A browser-sent file name made safe to store and show: the base name only, without
    non-printable (control, format) or bidirectional characters, at most `NAME_MAX` characters
    with its extension kept; `file` when nothing is left."""
    base = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = "".join(ch for ch in base if ch.isprintable() and ch not in BIDI_CONTROLS).strip()
    if len(text) > NAME_MAX:
        suffix = Path(text).suffix[:16]
        text = text[: NAME_MAX - len(suffix)] + suffix
    return text or "file"


def content_matches(path: Path, suffix: str) -> bool:
    """Whether a stored upload looks like its extension: Parquet starts and ends with `PAR1`;
    the text formats (CSV, TSV, JSON lines) have no NUL byte in their first `SNIFF_BYTES`,
    which also refuses UTF-16 text, which the reader does not take."""
    with path.open("rb") as f:
        head = f.read(SNIFF_BYTES)
        if suffix == ".parquet":
            if len(head) < 2 * len(PARQUET_MAGIC) or not head.startswith(PARQUET_MAGIC):
                return False
            f.seek(-len(PARQUET_MAGIC), os.SEEK_END)
            return f.read(len(PARQUET_MAGIC)) == PARQUET_MAGIC
    return b"\x00" not in head


UPLOAD_PREFIX = "upload-"
STAGING = ".staging"
ACTIVE = ("queued", "running")


@dataclass(frozen=True)
class Folder:
    """What the database says about an upload folder's scans."""

    active: bool
    finished_at: datetime | None


@dataclass(frozen=True)
class Cleaned:
    folders: int
    bytes: int


@dataclass(frozen=True)
class MovedBatch:
    """One local batch `move_local_uploads` moved (or, with `dry_run`, would move)."""

    connection: str
    files: int
    size: int


@dataclass(frozen=True)
class Moved:
    """What `move_local_uploads` did (spec 056)."""

    batches: int
    files: int
    size: int
    skipped: int = 0
    waiting: int = 0
    problems: tuple[str, ...] = ()
    moved: tuple[MovedBatch, ...] = ()


def folder_size(path: Path) -> int:
    """Bytes of the regular files under `path`, without following symlinks."""
    total = 0
    for top, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            info = os.lstat(os.path.join(top, name))
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def delete_folder(root: Path, folder: Path) -> int | None:
    """Delete `folder` if it is a real directory directly inside `root`; returns the bytes
    freed, or None when the path is refused (a symlink, outside `root`, not a directory)."""
    root = root.resolve()
    target = folder if folder.is_absolute() else root / folder
    if target.is_symlink():
        log.warning("uploads.refused", folder=target.name, reason="symlink")
        return None
    real = target.resolve()
    if real.parent != root or not real.is_dir():
        log.warning("uploads.refused", folder=target.name, reason="not a folder inside the uploads folder")
        return None
    try:
        size = folder_size(real)
    except OSError as e:
        # A file vanished or became unreadable while measuring: remove the folder anyway.
        log.warning("uploads.size_unknown", folder=real.name, reason=str(e)[:200])
        size = 0
    try:
        # rmtree removes symlinks inside the tree as links and refuses a symlinked top.
        shutil.rmtree(real)
    except OSError as e:
        log.warning("uploads.refused", folder=real.name, reason=str(e)[:200])
        return None
    return size


async def _folders(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Folder]:
    """Upload folder name -> whether a scan is active and when the last one finished."""
    async with sessions() as db:
        rows = (
            await db.execute(
                select(
                    Connection.name,
                    func.bool_or(Scan.status.in_(ACTIVE)),
                    func.max(func.coalesce(Scan.finished_at, Scan.created_at)),
                )
                .join(Scan, Scan.connection_id == Connection.id)
                .where(Connection.kind == "upload")
                .group_by(Connection.name)
            )
        ).all()
    return {
        name.removeprefix(UPLOAD_PREFIX): Folder(active=bool(active), finished_at=finished)
        for name, active, finished in rows
        if name.startswith(UPLOAD_PREFIX)
    }


def _sweep(root: Path, known: dict[str, Folder], cutoff: datetime) -> Cleaned:
    folders = freed = 0
    if not root.is_dir():
        return Cleaned(0, 0)
    for entry in os.scandir(root):
        path = Path(entry.path)
        if entry.name == STAGING:
            # Staging folders of uploads in flight have no connection yet; never sweep them.
            continue
        if entry.is_symlink():
            log.warning("uploads.refused", folder=entry.name, reason="symlink")
            continue
        if not entry.is_dir(follow_symlinks=False):
            continue
        state = known.get(entry.name)
        if state is not None:
            if state.active or state.finished_at is None or state.finished_at >= cutoff:
                continue
        else:
            # An orphan: no scan refers to it (for instance an upload whose request failed).
            modified = datetime.fromtimestamp(entry.stat(follow_symlinks=False).st_mtime, UTC)
            if modified >= cutoff:
                continue
        size = delete_folder(root, path)
        if size is not None:
            folders += 1
            freed += size
    return Cleaned(folders, freed)


async def clean_uploads(sessions: async_sessionmaker[AsyncSession], settings: Settings) -> Cleaned:
    """Delete the upload folders and bucket batches older than `upload_ttl_days`.

    Both stores are swept, whichever `SAHIFA_UPLOADS_S3` names now: a bucket setting must not
    leave older local folders behind (spec 049), and the local sweep skips `.staging`.
    """
    cutoff = datetime.now(UTC) - timedelta(days=settings.upload_ttl_days)
    known = await _folders(sessions)
    root = settings.uploads_dir.resolve()
    local = await anyio.to_thread.run_sync(lambda: _sweep(root, known, cutoff))
    store = s3_store(settings)
    if store is not None:
        remote = await _clean_s3(store, known, cutoff)
        cleaned = Cleaned(folders=local.folders + remote.folders, bytes=local.bytes + remote.bytes)
    else:
        cleaned = local
    log.info("uploads.cleaned", folders=cleaned.folders, bytes=cleaned.bytes)
    return cleaned


# -- uploads in an S3 bucket (spec 049) ---------------------------------------------------------


def s3_store(settings: Settings) -> S3Uploads | None:
    """The upload bucket `SAHIFA_UPLOADS_S3` names, or None for the local uploads folder."""
    return S3Uploads.from_url(settings.uploads_s3) if settings.uploads_s3 else None


def upload_staging(settings: Settings, batch: str) -> Path:
    """Where an upload is staged locally before it is stored (and removed right after)."""
    return settings.uploads_dir / STAGING / batch


def stored_batch(path: str) -> str:
    """The batch one stored upload path belongs to: its parent folder (spec 049).

    A local path's folder, or an `s3://` location's parent with its options kept, so the
    batch of an upload written to the bucket can still be deleted after the setting changes.
    """
    if path.startswith("s3://"):
        location, _sep, query = path.partition("?")
        return location.rsplit("/", 1)[0] + (f"?{query}" if query else "")
    return str(Path(path).parent)


def _batch_store(settings: Settings, batch: str) -> tuple[S3Uploads, str] | None:
    """The bucket client and folder of one stored S3 batch, or None when it cannot be deleted.

    The configured `SAHIFA_UPLOADS_S3` store wins; otherwise the batch carries the options of
    the upload's own setting (its credentials, region and endpoint, resolved from the same
    environment), so a batch stays deletable when the operator switches the upload store back
    to the local folder. The path comes from a connection's config, written by the api.
    """
    location, _sep, query = batch.partition("?")
    store = s3_store(settings)
    if store is not None and location.startswith(store.base + "/"):
        return store, location[len(store.base) + 1 :]
    if not query:
        return None
    try:
        own = S3Uploads.from_url(batch)
    except UsageError:
        return None
    if own.base != location:
        return None
    return own, ""


async def delete_batch(settings: Settings, batch: str) -> int | None:
    """Delete one upload batch, in the local folder or the bucket; returns the bytes freed,
    or None when the batch is refused or the bucket cannot be reached (logged, not raised)."""
    if batch.startswith("s3://"):
        resolved = _batch_store(settings, batch)
        if resolved is None:
            log.warning(
                "uploads.refused",
                folder=batch.partition("?")[0],
                reason="not inside the uploads bucket",
            )
            return None
        store, folder = resolved
        try:
            objects = await store.list_objects(folder)
            freed = sum(obj.size for obj in objects)
            if objects:
                await store.delete_objects([obj.key for obj in objects])
        except StorageError as e:
            log.warning("uploads.refused", folder=folder, reason=str(e)[:200])
            return None
        return freed
    return await anyio.to_thread.run_sync(lambda: delete_folder(settings.uploads_dir, Path(batch)))


async def _clean_s3(store: S3Uploads, known: dict[str, Folder], cutoff: datetime) -> Cleaned:
    """The sweep of spec 008 over the bucket: batches grouped by folder, the same rule."""
    objects = await store.list_objects()
    batches: dict[str, list[S3Object]] = {}
    for obj in objects:
        batch, sep, _leaf = obj.key.partition("/")
        if sep and batch:
            batches.setdefault(batch, []).append(obj)
    folders = freed = 0
    for batch, items in sorted(batches.items()):
        state = known.get(batch)
        if state is not None:
            if state.active or state.finished_at is None or state.finished_at >= cutoff:
                continue
        else:
            stamps = [obj.modified for obj in items if obj.modified is not None]
            if not stamps or max(stamps) >= cutoff:
                continue
        try:
            await store.delete_objects([obj.key for obj in items])
        except StorageError as e:
            log.warning("uploads.refused", folder=batch, reason=str(e)[:200])
            continue
        folders += 1
        freed += sum(obj.size for obj in items)
    return Cleaned(folders, freed)


# -- moving local uploads into the bucket (spec 056) --------------------------------------------


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _local_upload_file(root: Path, batch: str, raw: str) -> tuple[Path | None, str]:
    """The plain local file a connection's path names under `uploads/<batch>/`, or None and
    the reason it is refused (spec 056): a symlink, a path outside its batch folder, or a
    file that is not there."""
    if not batch or "/" in batch or batch in (".", "..") or batch == STAGING:
        return None, f"the batch name {batch!r} is not a folder name"
    folder = root / batch
    if folder.is_symlink():
        return None, f"uploads/{batch} is a symlink"
    path = Path(raw)
    if path.is_symlink():
        return None, f"{raw} is a symlink"
    real = path.resolve()
    if real.parent != folder.resolve():
        return None, f"{raw} is not inside uploads/{batch}/"
    if not real.is_file():
        return None, f"{raw} is missing"
    return real, ""


async def move_local_uploads(
    sessions: async_sessionmaker[AsyncSession], settings: Settings, *, dry_run: bool = False
) -> Moved:
    """PUT every local upload batch of `connections` to `SAHIFA_UPLOADS_S3`, rewrite its
    connection to the bucket's paths and delete the local folder (spec 056).

    A batch the bucket does not take leaves its connection and its folder as they were and
    removes the objects it already PUT; a batch with a queued or running scan waits. Every
    refusal is reported in `Moved.problems` and the other batches still move.
    """
    store = s3_store(settings)
    if store is None:
        raise UsageError("SAHIFA_UPLOADS_S3 is not set")
    root = settings.uploads_dir.resolve()
    batches = files = size = skipped = waiting = 0
    problems: list[str] = []
    moved: list[MovedBatch] = []
    async with sessions() as db:
        rows = (
            (
                await db.execute(
                    select(Connection)
                    .where(Connection.kind == "upload", Connection.name.startswith(UPLOAD_PREFIX))
                    .order_by(Connection.name)
                )
            )
            .scalars()
            .all()
        )
        active = set(
            (
                await db.execute(
                    select(Scan.connection_id).where(
                        Scan.connection_id.in_([row.id for row in rows]), Scan.status.in_(ACTIVE)
                    )
                )
            )
            .scalars()
            .all()
        )
        for conn in rows:
            config = dict(conn.config or {})
            paths = [str(path) for path in config.get("paths") or []]
            names = dict(config.get("names") or {})
            local = [path for path in paths if not path.startswith("s3://")]
            if not local:
                skipped += 1
                continue
            if conn.id in active:
                waiting += 1
                continue
            batch = conn.name.removeprefix(UPLOAD_PREFIX)
            resolved: list[tuple[str, Path]] = []
            reason = ""
            for raw in local:
                try:
                    real, reason = _local_upload_file(root, batch, raw)
                except OSError as e:
                    # A batch folder the process cannot search refuses only its own batch.
                    real, reason = None, f"{raw}: {str(e)[:200]}"
                if real is None:
                    break
                resolved.append((raw, real))
            if reason or len(resolved) != len(local):
                problems.append(f"{conn.name}: {reason}")
                continue
            try:
                total = sum(real.stat().st_size for _raw, real in resolved)
            except OSError as e:
                problems.append(f"{conn.name}: {str(e)[:200]}")
                continue
            if dry_run:
                batches += 1
                files += len(resolved)
                size += total
                moved.append(MovedBatch(conn.name, len(resolved), total))
                continue
            done: list[tuple[str, str, str]] = []  # (local path, bucket key, stored path)
            attempted: list[str] = []  # every key PUT, including one whose answer was lost
            failure = ""
            for raw, real in resolved:
                key = f"{batch}/{real.name}"
                attempted.append(key)
                try:
                    digest = await anyio.to_thread.run_sync(_file_sha256, real)
                    stored = await store.put_file(real, key, digest)
                except (StorageError, OSError) as e:
                    failure = str(e)[:200]
                    break
                done.append((raw, key, stored))
            if failure:
                if attempted:
                    try:
                        await store.delete_objects(attempted)
                    except StorageError as e:
                        log.warning("uploads.move_cleanup_failed", batch=batch, error=str(e)[:200])
                problems.append(f"{conn.name}: {failure}")
                continue
            moved_to = {raw: stored for raw, _key, stored in done}
            new_names = {key: stem for key, stem in names.items() if key.startswith("s3://")}
            for raw, key, _stored in done:
                new_names[store.location(key)] = names.get(raw, Path(raw).stem)
            conn.config = {
                **config,
                "paths": [moved_to.get(path, path) for path in paths],
                "names": new_names,
            }
            await db.commit()
            freed = await anyio.to_thread.run_sync(partial(delete_folder, root, root / batch))
            if freed is None:
                problems.append(f"{conn.name}: the local folder uploads/{batch} was not removed")
            batches += 1
            files += len(done)
            size += total
            moved.append(MovedBatch(conn.name, len(done), total))
    log.info(
        "uploads.moved",
        batches=batches,
        files=files,
        size=size,
        skipped=skipped,
        waiting=waiting,
        problems=len(problems),
    )
    return Moved(
        batches=batches,
        files=files,
        size=size,
        skipped=skipped,
        waiting=waiting,
        problems=tuple(problems),
        moved=tuple(moved),
    )

"""Uploaded files: checking what arrives (spec 012), deleting old upload folders (spec 008),
and the same with the files in an S3 bucket (spec 049).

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

import os
import shutil
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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

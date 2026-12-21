"""`python -m sahifa.backup`: encrypted backups and the restore drill (spec 051).

    python -m sahifa.backup dump
    python -m sahifa.backup list
    python -m sahifa.backup restore --into <database url> [--name <name>] [--force]

The dump is `pg_dump --format=custom --no-owner`, encrypted with AES-256-GCM under a key
derived from `SAHIFA_BACKUP_KEY` (scrypt, a salt per backup) and stored in
`SAHIFA_BACKUP_DIR` or the `SAHIFA_BACKUP_S3` bucket; the older backups beyond
`SAHIFA_BACKUP_KEEP` are deleted after a successful new one. `restore` decrypts the newest
backup (or `--name`), checks the archive with `pg_restore --list`, restores it into an
empty database that is not the application's own, and prints the seconds, the schema
revision and the row counts: the timed drill of gate G4.

Exit codes: 0 done, 2 usage or a safety refusal, 3 a step failed. No key, password or
signature is ever printed, and the database password is passed to the child in `PGPASSWORD`
only, never on a command line.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from pydantic import ValidationError
from sahifa_core.errors import UsageError
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from .services.s3 import S3Uploads, StorageError
from .settings import Settings, get_settings

MAGIC = b"SAHIFA-BACKUP-1\n"
SALT_BYTES = 16
NONCE_BYTES = 12
TAG_BYTES = 16
CHUNK_BYTES = 1024 * 1024
KEY_BYTES = 32
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
STAMP = "%Y-%m-%dT%H%M%SZ"
NAME = re.compile(r"^sahifa-(\d{4}-\d{2}-\d{2}T\d{6}Z)(?:-(\d+))?\.dump\.enc$")
EXIT_USAGE = 2
EXIT_FAILED = 3
COUNTS = ("workspaces", "connections", "scans", "findings")


class BackupError(Exception):
    """A backup step failed; the message names the step and holds no key or password."""


# -- encryption -------------------------------------------------------------------------------


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=KEY_BYTES, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P).derive(passphrase.encode())


def _aad(salt: bytes, size: int, index: int, last: bool) -> bytes:
    """What a chunk's tag authenticates: the header, the chunk number and the last flag."""
    return MAGIC + salt + struct.pack(">QQ", size, index) + (b"\x01" if last else b"\x00")


def _chunks(size: int) -> int:
    return max(1, (size + CHUNK_BYTES - 1) // CHUNK_BYTES)


def encrypt_file(source: Path, dest: Path, passphrase: str) -> int:
    """Encrypt `source` into `dest` (spec 051's file format); returns the plain size."""
    size = source.stat().st_size
    salt = secrets.token_bytes(SALT_BYTES)
    aes = AESGCM(_derive_key(passphrase, salt))
    total = _chunks(size)
    remaining = size
    with source.open("rb") as src, dest.open("wb") as out:
        out.write(MAGIC + salt + struct.pack(">Q", size))
        for index in range(total):
            want = min(CHUNK_BYTES, remaining)
            data = src.read(want)
            if len(data) != want:
                raise BackupError("the dump changed while it was encrypted")
            nonce = secrets.token_bytes(NONCE_BYTES)
            last = index == total - 1
            out.write(nonce + aes.encrypt(nonce, data, _aad(salt, size, index, last)))
            remaining -= want
    return size


def decrypt_file(source: Path, dest: Path, passphrase: str) -> int:
    """Decrypt `source` into `dest`, authenticating every chunk; returns the plain size."""
    with source.open("rb") as src:
        head = src.read(len(MAGIC) + SALT_BYTES + 8)
        if len(head) != len(MAGIC) + SALT_BYTES + 8 or not head.startswith(MAGIC):
            raise BackupError("not a Sahifa backup file")
        salt = head[len(MAGIC) : len(MAGIC) + SALT_BYTES]
        size: int = struct.unpack(">Q", head[-8:])[0]
        aes = AESGCM(_derive_key(passphrase, salt))
        total = _chunks(size)
        remaining = size
        with dest.open("wb") as out:
            for index in range(total):
                want = min(CHUNK_BYTES, remaining)
                blob = src.read(NONCE_BYTES + want + TAG_BYTES)
                if len(blob) != NONCE_BYTES + want + TAG_BYTES:
                    raise BackupError("the backup file is short")
                nonce, body = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
                try:
                    data = aes.decrypt(nonce, body, _aad(salt, size, index, index == total - 1))
                except InvalidTag as e:
                    raise BackupError("the backup key is wrong or the file is damaged") from e
                out.write(data)
                remaining -= want
            if src.read(1):
                raise BackupError("the backup file has trailing bytes")
    return size


# -- the backup targets -----------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """One backup in the target."""

    name: str
    size: int | None
    modified: datetime | None = None


def _order(name: str) -> tuple[str, int]:
    """Chronological order of backup names: `-2` after its base name in the same second."""
    match = NAME.match(name)
    if match is None:
        raise BackupError(f"not a backup name: {name}")
    return match.group(1), int(match.group(2) or 1)


class Target(Protocol):
    @property
    def description(self) -> str: ...

    async def names(self) -> list[Entry]: ...

    async def put(self, path: Path, name: str, digest: str) -> None: ...

    async def get(self, name: str, dest: Path) -> None: ...

    async def delete(self, name: str) -> None: ...


@dataclass(frozen=True)
class DirTarget:
    """A directory on another disk or a mounted volume (`SAHIFA_BACKUP_DIR`)."""

    folder: Path

    @property
    def description(self) -> str:
        return f"dir:{self.folder}"

    async def names(self) -> list[Entry]:
        if not self.folder.is_dir():
            return []
        found = []
        for path in self.folder.iterdir():
            if path.is_file() and NAME.match(path.name):
                stat = path.stat()
                found.append(Entry(path.name, stat.st_size, datetime.fromtimestamp(stat.st_mtime, UTC)))
        return found

    async def put(self, path: Path, name: str, digest: str) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        part = self.folder / f"{name}.part"
        try:
            shutil.copyfile(path, part)
            os.replace(part, self.folder / name)
        except OSError:
            part.unlink(missing_ok=True)
            raise

    async def get(self, name: str, dest: Path) -> None:
        source = self.folder / name
        if not source.is_file():
            raise BackupError(f"no backup named {name}")
        shutil.copyfile(source, dest)

    async def delete(self, name: str) -> None:
        (self.folder / name).unlink(missing_ok=True)


@dataclass(frozen=True)
class S3Target:
    """The bucket prefix of `SAHIFA_BACKUP_S3` (spec 032 options, spec 049 signer)."""

    store: S3Uploads

    @property
    def description(self) -> str:
        return self.store.base

    async def names(self) -> list[Entry]:
        return [
            Entry(obj.key, obj.size, obj.modified)
            for obj in await self.store.list_objects("")
            if NAME.match(obj.key)
        ]

    async def put(self, path: Path, name: str, digest: str) -> None:
        await self.store.put_file(path, name, digest)

    async def get(self, name: str, dest: Path) -> None:
        await self.store.get_to_file(name, dest)

    async def delete(self, name: str) -> None:
        await self.store.delete_objects([name])


def resolve_target(settings: Settings) -> Target:
    """The configured target, or `UsageError` when none is set (spec 051: at most one)."""
    if settings.backup_s3:
        return S3Target(S3Uploads.from_url(settings.backup_s3, what="backups"))
    if settings.backup_dir:
        return DirTarget(Path(os.path.expanduser(settings.backup_dir)))
    raise UsageError("no backup target: set SAHIFA_BACKUP_S3 or SAHIFA_BACKUP_DIR")


def _passphrase(settings: Settings) -> str:
    if settings.backup_key is None:
        raise UsageError("no backup key: set SAHIFA_BACKUP_KEY (at least 16 characters)")
    return settings.backup_key.get_secret_value()


# -- pg_dump and pg_restore ------------------------------------------------------------------


def _query_value(url: URL, key: str) -> str | None:
    value = url.query.get(key)
    if isinstance(value, tuple):
        return value[0] if value else None
    return value


def _libpq(database_url: str, *, what: str) -> tuple[list[str], dict[str, str]]:
    """Connection arguments for pg_dump/pg_restore and the child's `PGPASSWORD`.

    The URL goes over as a libpq URI in `--dbname` with every query option kept (`sslmode`,
    `sslrootcert`, `connect_timeout`, `options`, a `host` socket, …), so TLS requirements are
    not silently dropped; the password travels in `PGPASSWORD` only, never on the command line
    (a `?password=` goes there too and is removed from the URI).
    """
    try:
        url = make_url(database_url)
    except ArgumentError as e:
        raise UsageError(f"{what}: not a database URL") from e
    if url.get_backend_name() not in ("postgresql", "postgres"):
        raise UsageError(f"{what}: a postgresql:// database URL is needed")
    password = url.password or _query_value(url, "password")
    if "password" in url.query:
        url = url.difference_update_query(["password"])
    uri = URL.create(
        drivername="postgresql",
        username=url.username,
        host=url.host,
        port=url.port,
        database=url.database,
        query=url.query,
    ).render_as_string(hide_password=False)
    env = {"PGPASSWORD": str(password)} if password else {}
    return ["--dbname", uri], env


def _tail(stderr: bytes) -> str:
    return " ".join(stderr.decode(errors="replace").split())[-300:]


def _child_env(password_env: dict[str, str]) -> dict[str, str]:
    return {**os.environ, **password_env}


def _dump_database(settings: Settings, dest: Path) -> None:
    args, password_env = _libpq(settings.database_url, what="SAHIFA_DATABASE_URL")
    command = [settings.pg_dump, "--format=custom", "--no-owner", "--no-password", *args]
    try:
        with dest.open("wb") as out:
            done = subprocess.run(  # noqa: S603
                command,
                stdout=out,
                stderr=subprocess.PIPE,
                env=_child_env(password_env),
                check=False,
            )
    except OSError as e:
        raise BackupError(f"cannot run {settings.pg_dump}: {e.strerror or e}") from e
    if done.returncode != 0:
        raise BackupError(f"pg_dump failed (exit {done.returncode}): {_tail(done.stderr)}")


def _restore_list(settings: Settings, dump: Path) -> None:
    """Read the dump's table of contents first, as the guide's restore does (spec 023)."""
    try:
        with dump.open("rb") as handle:
            done = subprocess.run(  # noqa: S603
                [settings.pg_restore, "--list"], stdin=handle, capture_output=True, check=False
            )
    except OSError as e:
        raise BackupError(f"cannot run {settings.pg_restore}: {e.strerror or e}") from e
    if done.returncode != 0:
        raise BackupError(f"the backup is not a readable archive: {_tail(done.stderr)}")


def _restore_database(settings: Settings, dump: Path, database_url: str, *, force: bool = False) -> None:
    args, password_env = _libpq(database_url, what="--into")
    # With `--force` the target may hold tables: `--clean --if-exists` drops the objects the
    # archive holds before recreating them, all in the one transaction, so a failed restore
    # still rolls back. Objects the archive does not hold stay.
    clean = ["--clean", "--if-exists"] if force else []
    command = [
        settings.pg_restore,
        "--no-owner",
        "--no-password",
        "--exit-on-error",
        "--single-transaction",
        *clean,
        *args,
    ]
    try:
        with dump.open("rb") as handle:
            done = subprocess.run(  # noqa: S603
                command,
                stdin=handle,
                stderr=subprocess.PIPE,
                env=_child_env(password_env),
                check=False,
            )
    except OSError as e:
        raise BackupError(f"cannot run {settings.pg_restore}: {e.strerror or e}") from e
    if done.returncode != 0:
        raise BackupError(f"pg_restore failed (exit {done.returncode}): {_tail(done.stderr)}")


def _dsn(database_url: str) -> str:
    """`postgresql://…` (libpq) of a SQLAlchemy URL, password included for psycopg."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


def _same_database(left: URL, right: URL) -> bool:
    def norm(url: URL) -> tuple[str, int, str, str]:
        host = url.host or _query_value(url, "host") or "localhost"
        return (
            host.lower(),
            url.port or 5432,
            url.database or "",
            (url.username or "").lower(),
        )

    return norm(left) == norm(right)


def _tables_in_target(dsn: str) -> int:
    import psycopg

    with psycopg.connect(dsn, connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0


def _read_back(dsn: str) -> tuple[str | None, dict[str, int]]:
    import psycopg

    with psycopg.connect(dsn, connect_timeout=10) as conn, conn.cursor() as cur:
        # The row counts read every workspace's rows: the RLS policies of `connections`,
        # `scans` and `findings` (FORCE RLS) need the system setting, as the jobs set it
        # (spec 016); without it a role that is not a superuser counts 0 rows there.
        cur.execute("SELECT set_config('sahifa.system', 'on', false)")
        schema: str | None = None
        cur.execute("SELECT to_regclass('public.alembic_version') IS NOT NULL")
        found = cur.fetchone()
        if found and found[0]:
            cur.execute("SELECT version_num FROM alembic_version ORDER BY version_num LIMIT 1")
            row = cur.fetchone()
            schema = str(row[0]) if row else None
        counts: dict[str, int] = {}
        for table in COUNTS:
            # A backup of an older schema may lack a table: 0 rows then, not an error.
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",))
            present = cur.fetchone()
            if not (present and present[0]):
                counts[table] = 0
                continue
            cur.execute(f"SELECT count(*) FROM {table}")  # noqa: S608 - fixed table names
            number = cur.fetchone()
            counts[table] = int(number[0]) if number else 0
    return schema, counts


# -- dump, list, restore ----------------------------------------------------------------------


@dataclass(frozen=True)
class DumpReport:
    name: str
    target: str
    plain: int
    stored: int
    sha256: str
    seconds: float
    pruned: int


@dataclass(frozen=True)
class RestoreReport:
    name: str
    plain: int
    seconds: float
    schema: str | None
    head: str
    counts: dict[str, int]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _next_name(stamp: str, taken: list[str]) -> str:
    base = f"sahifa-{stamp}.dump.enc"
    if base not in taken:
        return base
    counter = 2
    while f"sahifa-{stamp}-{counter}.dump.enc" in taken:
        counter += 1
    return f"sahifa-{stamp}-{counter}.dump.enc"


async def _prune(target: Target, keep: int, new: str) -> int:
    """Delete the oldest backups beyond `keep`, never the one just stored."""
    others = sorted(
        (entry for entry in await target.names() if entry.name != new),
        key=lambda entry: _order(entry.name),
        reverse=True,
    )
    doomed = others[max(0, keep - 1) :]
    deleted = 0
    for entry in doomed:
        try:
            await target.delete(entry.name)
        except (StorageError, OSError) as e:
            raise BackupError(f"could not delete the old backup {entry.name}: {e}") from e
        deleted += 1
    return deleted


async def run_dump(settings: Settings) -> DumpReport:
    target = resolve_target(settings)
    passphrase = _passphrase(settings)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="sahifa-backup-") as tmp:
        dump = Path(tmp) / "dump"
        _dump_database(settings, dump)
        plain = dump.stat().st_size
        encrypted = Path(tmp) / "backup.enc"
        encrypt_file(dump, encrypted, passphrase)
        digest = _sha256(encrypted)
        stored = encrypted.stat().st_size
        try:
            name = _next_name(_stamp(), [entry.name for entry in await target.names()])
            await target.put(encrypted, name, digest)
        except (StorageError, OSError) as e:
            raise BackupError(f"could not store the backup: {e}") from e
        pruned = await _prune(target, settings.backup_keep, name)
    return DumpReport(
        name=name,
        target=target.description,
        plain=plain,
        stored=stored,
        sha256=digest,
        seconds=time.monotonic() - started,
        pruned=pruned,
    )


async def run_list(settings: Settings) -> list[Entry]:
    target = resolve_target(settings)
    try:
        entries = await target.names()
    except (StorageError, OSError) as e:
        raise BackupError(f"could not list the backups: {e}") from e
    return sorted(entries, key=lambda entry: _order(entry.name), reverse=True)


async def run_restore(
    settings: Settings, into: str, name: str | None = None, *, force: bool = False
) -> RestoreReport:
    target = resolve_target(settings)
    passphrase = _passphrase(settings)
    try:
        dest = make_url(into.strip())
    except ArgumentError as e:
        raise UsageError("--into: not a database URL") from e
    if dest.get_backend_name() not in ("postgresql", "postgres"):
        raise UsageError("--into must be a postgresql:// database URL")
    try:
        own = make_url(settings.database_url)
    except ArgumentError as e:
        raise UsageError("SAHIFA_DATABASE_URL is not a database URL") from e
    if _same_database(dest, own) and not force:
        raise UsageError("--into is the application's own database; pass --force to restore over it")
    try:
        entries = await target.names()
    except (StorageError, OSError) as e:
        raise BackupError(f"could not list the backups: {e}") from e
    if not entries:
        raise BackupError("no backups in the target")
    ordered = sorted(entries, key=lambda entry: _order(entry.name), reverse=True)
    if name is None:
        chosen = ordered[0]
    else:
        if not NAME.match(name):
            raise UsageError(f"not a backup name: {name}")
        match = [entry for entry in ordered if entry.name == name]
        if not match:
            raise UsageError(f"no backup named {name}")
        chosen = match[0]
    dsn = _dsn(into.strip())
    import psycopg

    try:
        existing = _tables_in_target(dsn)
    except psycopg.Error as e:
        raise BackupError(f"cannot connect to the restore target: {str(e).splitlines()[0][:200]}") from e
    if existing and not force:
        raise UsageError(
            f"the target database is not empty ({existing} tables); restore into an empty one or pass --force"
        )
    with tempfile.TemporaryDirectory(prefix="sahifa-restore-") as tmp:
        encrypted = Path(tmp) / "backup.enc"
        dump = Path(tmp) / "dump"
        try:
            await target.get(chosen.name, encrypted)
        except (StorageError, OSError) as e:
            raise BackupError(f"could not read the backup: {e}") from e
        plain = decrypt_file(encrypted, dump, passphrase)
        _restore_list(settings, dump)
        started = time.monotonic()
        _restore_database(settings, dump, into.strip(), force=force)
        seconds = time.monotonic() - started
    try:
        schema, counts = _read_back(dsn)
    except psycopg.Error as e:
        raise BackupError(f"cannot read the restored database: {str(e).splitlines()[0][:200]}") from e
    from .db.migrate import head_revision

    return RestoreReport(
        name=chosen.name, plain=plain, seconds=seconds, schema=schema, head=head_revision(), counts=counts
    )


def _stamp() -> str:
    return datetime.now(UTC).strftime(STAMP)


# -- command line -----------------------------------------------------------------------------


def _print_dump(report: DumpReport) -> None:
    print(f"backup {report.name}")  # noqa: T201
    print(f"target  {report.target}")  # noqa: T201
    print(f"plain   {report.plain} bytes")  # noqa: T201
    print(f"stored  {report.stored} bytes")  # noqa: T201
    print(f"sha256  {report.sha256}")  # noqa: T201
    print(f"took    {report.seconds:.2f} s")  # noqa: T201
    print(f"pruned  {report.pruned}")  # noqa: T201


def _print_restore(report: RestoreReport) -> None:
    print(f"restore {report.name}")  # noqa: T201
    print(f"plain     {report.plain} bytes")  # noqa: T201
    print(f"restored  {report.seconds:.2f} s")  # noqa: T201
    print(f"schema    {report.schema or 'none'} (this image: {report.head})")  # noqa: T201
    rows = ", ".join(f"{table} {report.counts[table]}" for table in COUNTS)
    print(f"rows      {rows}")  # noqa: T201
    if report.schema != report.head:
        print(  # noqa: T201
            f"warning: the restored schema {report.schema or 'none'} differs from this image's "
            f"head {report.head}; migrate before using it"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sahifa.backup",
        description="Encrypted backups of the Sahifa database and the restore drill (spec 051).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("dump", help="dump the database, encrypted, to the backup target")
    sub.add_parser("list", help="list the backups in the target, newest first")
    restore = sub.add_parser("restore", help="restore a backup into an empty database (the drill)")
    restore.add_argument("--into", required=True, help="database URL to restore into")
    restore.add_argument("--name", default=None, help="the backup to restore (default: the newest)")
    restore.add_argument(
        "--force",
        action="store_true",
        help="allow the application's database or a non-empty target; replaces the archive's objects",
    )
    args = parser.parse_args(argv)
    try:
        settings = get_settings()
        if args.command == "dump":
            _print_dump(asyncio.run(run_dump(settings)))
        elif args.command == "list":
            entries = asyncio.run(run_list(settings))
            if not entries:
                print("no backups")  # noqa: T201
            for entry in entries:
                stamp = entry.modified.isoformat(timespec="seconds") if entry.modified else "-"
                print(f"{entry.name}  {entry.size if entry.size is not None else '-'}  {stamp}")  # noqa: T201
        else:
            _print_restore(asyncio.run(run_restore(settings, args.into, args.name, force=args.force)))
    except UsageError as e:
        print(f"sahifa backup: {e}", file=sys.stderr)  # noqa: T201
        return EXIT_USAGE
    except (BackupError, StorageError, OSError) as e:
        print(f"sahifa backup: {e}", file=sys.stderr)  # noqa: T201
        return EXIT_FAILED
    except ValidationError as e:
        first = e.errors()[0] if e.errors() else {"loc": (), "msg": "invalid settings"}
        where = ".".join(str(part) for part in first.get("loc", ())) or "settings"
        print(f"sahifa backup: invalid settings ({where}): {first.get('msg', '')}", file=sys.stderr)  # noqa: T201
        return EXIT_USAGE
    return 0


if __name__ == "__main__":
    sys.exit(main())

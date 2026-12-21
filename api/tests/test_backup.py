"""Encrypted backups and the restore drill (spec 051)."""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError  # noqa: F401 - used by the settings checks in this module
from sqlalchemy.engine import make_url

from sahifa.backup import (
    CHUNK_BYTES,
    MAGIC,
    BackupError,
    S3Target,
    _libpq,
    _next_name,
    _order,
    _read_back,
    _same_database,
    _tables_in_target,
    decrypt_file,
    encrypt_file,
    main,
    run_dump,
    run_list,
    run_restore,
)
from sahifa.db.migrate import head_revision
from sahifa.services.s3 import S3Uploads, StorageError
from sahifa.settings import Settings

from .conftest import DB_URL, needs_db
from .fake_s3 import FakeS3, start_fake_s3

PASSPHRASE = "correct horse battery"
WRONG_PASSPHRASE = "the other passphrase"
KEY_ID = "AKIASAHIFABACKUPKEY"
SECRET = "bk-" * 5 + "value"
STRONG = "postgresql+psycopg://sahifa:hunter2hunter2@db:5432/sahifa"
DUMP = b"PGDMP fake dump written by the pg_dump shim\n" * 8


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"database_url": STRONG, "backup_key": PASSPHRASE}
    values.update(overrides)
    return Settings(**values)


def _shim(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def _pg_dump_shim(tmp_path: Path, payload: bytes = DUMP) -> Path:
    written = tmp_path / "payload.dump"
    written.write_bytes(payload)
    return _shim(tmp_path, "pg_dump", f'cat "{written}"\n')


def _pg_restore_shim(tmp_path: Path) -> Path:
    return _shim(
        tmp_path,
        "pg_restore",
        'if [ "$1" = "--list" ]; then echo "1; 0 1 TABLE public scans sahifa"; exit 0; fi\ncat > /dev/null\n',
    )


# -- the encrypted file -----------------------------------------------------------------------


def test_the_encrypted_file_holds_no_plain_text(tmp_path: Path) -> None:
    source = tmp_path / "dump"
    source.write_bytes(DUMP)
    dest = tmp_path / "backup.enc"
    assert encrypt_file(source, dest, PASSPHRASE) == len(DUMP)
    blob = dest.read_bytes()
    assert blob.startswith(MAGIC)
    assert len(blob) == len(MAGIC) + 16 + 8 + len(DUMP) + 12 + 16
    assert b"PGDMP" not in blob
    assert b"pg_dump shim" not in blob


def test_roundtrip_spans_chunks(tmp_path: Path) -> None:
    payload = bytes(range(256)) * (9 * 1024) + b"tail"  # 2.25 MiB, three chunks
    source = tmp_path / "dump"
    source.write_bytes(payload)
    encrypted = tmp_path / "backup.enc"
    out = tmp_path / "dump.out"
    assert encrypt_file(source, encrypted, PASSPHRASE) == len(payload)
    assert encrypted.stat().st_size == len(MAGIC) + 16 + 8 + len(payload) + 3 * (12 + 16)
    assert decrypt_file(encrypted, out, PASSPHRASE) == len(payload)
    assert out.read_bytes() == payload


def test_a_wrong_key_and_damage_fail(tmp_path: Path) -> None:
    source = tmp_path / "dump"
    source.write_bytes(DUMP)
    encrypted = tmp_path / "backup.enc"
    encrypt_file(source, encrypted, PASSPHRASE)
    out = tmp_path / "out"
    with pytest.raises(BackupError, match="key is wrong or the file is damaged"):
        decrypt_file(encrypted, out, WRONG_PASSPHRASE)
    blob = encrypted.read_bytes()
    damaged = tmp_path / "damaged.enc"
    changed = bytearray(blob)
    changed[len(blob) // 2] ^= 0x01
    damaged.write_bytes(bytes(changed))
    with pytest.raises(BackupError, match="key is wrong or the file is damaged"):
        decrypt_file(damaged, out, PASSPHRASE)
    short = tmp_path / "short.enc"
    short.write_bytes(blob[:-3])
    with pytest.raises(BackupError, match="short"):
        decrypt_file(short, out, PASSPHRASE)
    longer = tmp_path / "longer.enc"
    longer.write_bytes(blob + b"x")
    with pytest.raises(BackupError, match="trailing"):
        decrypt_file(longer, out, PASSPHRASE)
    wrong_magic = tmp_path / "wrong.enc"
    wrong_magic.write_bytes(b"not a backup at all" + blob[len(MAGIC) :])
    with pytest.raises(BackupError, match="not a Sahifa backup"):
        decrypt_file(wrong_magic, out, PASSPHRASE)


def test_a_moved_chunk_fails(tmp_path: Path) -> None:
    payload = b"A" * CHUNK_BYTES + b"B" * 100
    source = tmp_path / "dump"
    source.write_bytes(payload)
    encrypted = tmp_path / "backup.enc"
    encrypt_file(source, encrypted, PASSPHRASE)
    blob = encrypted.read_bytes()
    header = len(MAGIC) + 16 + 8
    first = blob[header : header + 12 + CHUNK_BYTES + 16]
    second = blob[header + 12 + CHUNK_BYTES + 16 :]
    swapped = tmp_path / "swapped.enc"
    swapped.write_bytes(blob[:header] + second + first)
    with pytest.raises(BackupError):
        decrypt_file(swapped, tmp_path / "out", PASSPHRASE)


# -- names and the targets --------------------------------------------------------------------


def test_next_name_adds_a_counter() -> None:
    stamp = "2026-12-21T074500Z"
    base = f"sahifa-{stamp}.dump.enc"
    assert _next_name(stamp, []) == base
    assert _next_name(stamp, [base, "notes.txt"]) == f"sahifa-{stamp}-2.dump.enc"
    assert _next_name(stamp, [base, f"sahifa-{stamp}-2.dump.enc"]) == f"sahifa-{stamp}-3.dump.enc"


def test_order_puts_the_counter_after_its_base_name() -> None:
    stamp = "2026-12-21T074500Z"
    base = f"sahifa-{stamp}.dump.enc"
    second = f"sahifa-{stamp}-2.dump.enc"
    assert sorted([second, base], key=_order) == [base, second]
    with pytest.raises(BackupError):
        _order("sahifa-2026-12-21.dump")


def test_list_prints_newest_first_and_an_empty_target(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "backups"
    settings = _settings(backup_dir=str(folder))
    assert asyncio.run(run_list(settings)) == []
    folder.mkdir()
    (folder / "sahifa-2026-01-01T000000Z.dump.enc").write_bytes(b"a")
    (folder / "sahifa-2026-01-02T000000Z.dump.enc").write_bytes(b"bb")
    (folder / "notes.txt").write_bytes(b"not a backup")
    entries = asyncio.run(run_list(settings))
    assert [entry.name for entry in entries] == [
        "sahifa-2026-01-02T000000Z.dump.enc",
        "sahifa-2026-01-01T000000Z.dump.enc",
    ]


# -- dump -------------------------------------------------------------------------------------


def test_dump_to_a_directory_writes_an_encrypted_backup(tmp_path: Path) -> None:
    shim = _pg_dump_shim(tmp_path)
    folder = tmp_path / "backups"
    report = asyncio.run(run_dump(_settings(backup_dir=str(folder), pg_dump=str(shim))))
    assert sorted(path.name for path in folder.iterdir()) == [report.name]
    assert report.name.startswith("sahifa-") and report.name.endswith(".dump.enc")
    assert report.target == f"dir:{folder}"
    assert report.plain == len(DUMP)
    assert report.stored == (folder / report.name).stat().st_size
    assert report.stored > report.plain
    assert report.pruned == 0
    assert report.sha256 == hashlib.sha256((folder / report.name).read_bytes()).hexdigest()
    plain = tmp_path / "out.dump"
    assert decrypt_file(folder / report.name, plain, PASSPHRASE) == len(DUMP)
    assert plain.read_bytes() == DUMP


def test_dump_prunes_the_oldest_backups(tmp_path: Path) -> None:
    shim = _pg_dump_shim(tmp_path)
    folder = tmp_path / "backups"
    folder.mkdir()
    for day in ("01", "02", "03"):
        (folder / f"sahifa-2026-01-{day}T000000Z.dump.enc").write_bytes(b"old")
    (folder / "notes.txt").write_text("kept")
    settings = _settings(backup_dir=str(folder), pg_dump=str(shim), backup_keep=2)
    report = asyncio.run(run_dump(settings))
    assert report.pruned == 2
    assert sorted(path.name for path in folder.iterdir()) == [
        "notes.txt",
        "sahifa-2026-01-03T000000Z.dump.enc",
        report.name,
    ]


def test_a_failed_put_leaves_no_part_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sahifa.backup import DirTarget

    folder = tmp_path / "backups"
    source = tmp_path / "payload.enc"
    source.write_bytes(b"the whole payload")

    def fail_partway(src: str, dst: str) -> None:
        assert src
        Path(dst).write_bytes(b"half")
        raise OSError("No space left on device")

    monkeypatch.setattr(shutil, "copyfile", fail_partway)
    with pytest.raises(OSError, match="No space"):
        asyncio.run(DirTarget(folder).put(source, "sahifa-2026-01-09T000000Z.dump.enc", "0" * 64))
    assert list(folder.iterdir()) == []


def test_a_forced_restore_replaces_the_archive_s_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sahifa import backup

    log = tmp_path / "pg_restore.args"
    shim = _shim(
        tmp_path,
        "pg_restore",
        'if [ "$1" = "--list" ]; then echo "1; 0 1 TABLE public scans sahifa"; exit 0; fi\n'
        f'printf "%s\\n" "$@" > "{log}"\ncat > /dev/null\n',
    )
    folder = tmp_path / "backups"
    asyncio.run(run_dump(_settings(backup_dir=str(folder), pg_dump=str(_pg_dump_shim(tmp_path)))))
    settings = _settings(backup_dir=str(folder), pg_restore=str(shim))
    monkeypatch.setattr(backup, "_read_back", lambda dsn: (head_revision(), {"scans": 1}))
    monkeypatch.setattr(backup, "_tables_in_target", lambda dsn: 0)
    asyncio.run(run_restore(settings, "postgresql://reader@scratch:5432/drill"))
    plain_args = log.read_text().split()
    assert "--single-transaction" in plain_args
    assert "--clean" not in plain_args and "--if-exists" not in plain_args
    monkeypatch.setattr(backup, "_tables_in_target", lambda dsn: 3)
    asyncio.run(run_restore(settings, "postgresql://reader@scratch:5432/drill", force=True))
    forced_args = log.read_text().split()
    assert "--clean" in forced_args and "--if-exists" in forced_args
    assert "--single-transaction" in forced_args and "--exit-on-error" in forced_args


def test_dump_fails_cleanly_when_pg_dump_fails(tmp_path: Path) -> None:
    shim = _shim(tmp_path, "pg_dump", "echo 'pg_dump: error: connection to server failed' >&2\nexit 1\n")
    folder = tmp_path / "backups"
    with pytest.raises(BackupError, match="pg_dump failed"):
        asyncio.run(run_dump(_settings(backup_dir=str(folder), pg_dump=str(shim))))
    assert not folder.exists() or list(folder.iterdir()) == []


def test_dump_without_a_target_or_key_is_usage(tmp_path: Path) -> None:
    from sahifa_core.errors import UsageError

    with pytest.raises(UsageError, match="no backup target"):
        asyncio.run(run_dump(_settings()))
    with pytest.raises(UsageError, match="no backup key"):
        asyncio.run(run_dump(Settings(database_url=STRONG, backup_dir=str(tmp_path))))
    with pytest.raises(UsageError, match="no backup target"):
        asyncio.run(run_list(Settings(database_url=STRONG)))


def test_main_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr("sahifa.backup.get_settings", lambda: Settings(database_url=STRONG))
    assert main(["dump"]) == 2
    assert "no backup target" in capsys.readouterr().err
    monkeypatch.setattr("sahifa.backup.get_settings", lambda: _settings(backup_dir=str(tmp_path / "none")))
    assert main(["list"]) == 0
    assert capsys.readouterr().out.strip() == "no backups"
    shim = _shim(tmp_path, "pg_dump", "echo boom >&2\nexit 1\n")
    monkeypatch.setattr(
        "sahifa.backup.get_settings",
        lambda: _settings(backup_dir=str(tmp_path / "out"), pg_dump=str(shim)),
    )
    assert main(["dump"]) == 3
    assert "pg_dump failed" in capsys.readouterr().err


def test_main_reports_an_os_error_or_a_storage_error_as_failed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr("sahifa.backup.get_settings", lambda: _settings(backup_dir=str(tmp_path / "out")))

    async def full_disk(settings: Settings) -> Any:
        raise OSError("No space left on device")

    monkeypatch.setattr("sahifa.backup.run_dump", full_disk)
    assert main(["dump"]) == 3
    assert "No space left on device" in capsys.readouterr().err

    async def unreachable(settings: Settings) -> Any:
        raise StorageError("bucket unreachable")

    monkeypatch.setattr("sahifa.backup.run_list", unreachable)
    assert main(["list"]) == 3
    assert "bucket unreachable" in capsys.readouterr().err


# -- the pg_dump/pg_restore connection (review of spec 051) ------------------------------------


def test_libpq_keeps_the_query_options_and_the_password_out_of_the_arguments() -> None:
    args, env = _libpq(
        "postgresql+psycopg://sahifa:pw@db:5432/sahifa?sslmode=require&sslrootcert=%2Fca.pem",
        what="SAHIFA_DATABASE_URL",
    )
    assert args == [
        "--dbname",
        "postgresql://sahifa@db:5432/sahifa?sslmode=require&sslrootcert=%2Fca.pem",
    ]
    assert env == {"PGPASSWORD": "pw"}
    assert "pw" not in " ".join(args)
    # A socket host given as a query option and a `?password=` both keep working; the
    # password moves to PGPASSWORD and out of the URI.
    args, env = _libpq("postgresql://reader:p2@/drill?host=/var/run/postgresql", what="--into")
    assert args == ["--dbname", "postgresql://reader@/drill?host=%2Fvar%2Frun%2Fpostgresql"]
    assert env == {"PGPASSWORD": "p2"}
    args, env = _libpq("postgresql://u@host/db?password=p3&sslmode=verify-full", what="SAHIFA_DATABASE_URL")
    assert args == ["--dbname", "postgresql://u@host/db?sslmode=verify-full"]
    assert env == {"PGPASSWORD": "p3"}
    args, env = _libpq("postgresql://u@db/sahifa", what="SAHIFA_DATABASE_URL")
    assert args == ["--dbname", "postgresql://u@db/sahifa"] and env == {}
    # `postgres://` is the other libpq URI scheme and is accepted like `postgresql://`.
    args, env = _libpq("postgres://u@db/sahifa", what="--into")
    assert args == ["--dbname", "postgresql://u@db/sahifa"] and env == {}


def test_same_database_sees_a_host_given_as_a_query_option() -> None:
    query_host = make_url("postgresql://sahifa:pw@/sahifa?host=db")
    plain = make_url("postgresql://sahifa:pw@db:5432/sahifa")
    assert _same_database(query_host, plain)
    assert not _same_database(make_url("postgresql://sahifa:pw@db:5432/other"), plain)
    assert not _same_database(make_url("postgresql://other:pw@db:5432/sahifa"), plain)


class _ReadBackCursor:
    """A psycopg cursor double: records the SQL and answers `fetchone` from a list."""

    def __init__(self, log: list[tuple[str, Any]], answers: list[Any]) -> None:
        self.log = log
        self.answers = answers

    def __enter__(self) -> _ReadBackCursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.log.append((sql, params))

    def fetchone(self) -> Any:
        return self.answers.pop(0) if self.answers else None


class _ReadBackConn:
    def __init__(self, log: list[tuple[str, Any]], answers: list[Any]) -> None:
        self.cursor_obj = _ReadBackCursor(log, answers)

    def __enter__(self) -> _ReadBackConn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> _ReadBackCursor:
        return self.cursor_obj


def test_read_back_sets_system_mode_and_counts_a_missing_table_as_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The four row counts read every workspace's rows: without sahifa.system = on the RLS
    # policies of connections, scans and findings give a non-superuser role 0 rows.
    answers = [
        (True,),  # alembic_version present
        ("0049_backups",),  # version_num
        (True,),  # workspaces present
        (7,),  # workspaces count
        (True,),  # connections present
        (3,),  # connections count
        (True,),  # scans present
        (11,),  # scans count
        (False,),  # findings absent: an older schema, 0 rows and no query
    ]
    log: list[tuple[str, Any]] = []
    monkeypatch.setattr("psycopg.connect", lambda *a, **k: _ReadBackConn(log, answers))
    schema, counts = _read_back("postgresql://u@db/scratch")
    assert schema == "0049_backups"
    assert counts == {"workspaces": 7, "connections": 3, "scans": 11, "findings": 0}
    sql = " ".join(statement for statement, _ in log)
    assert "set_config('sahifa.system', 'on'" in log[0][0]
    assert "to_regclass" in sql and "count(*) FROM findings" not in sql
    assert [params for statement, params in log if "to_regclass(%s)" in statement] == [
        ("public.workspaces",),
        ("public.connections",),
        ("public.scans",),
        ("public.findings",),
    ]


def test_force_bypasses_the_safety_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sahifa_core.errors import UsageError

    from sahifa import backup

    folder = tmp_path / "backups"
    folder.mkdir()
    own = "postgresql://sahifa:***@db:5432/sahifa"
    empty = _settings(backup_dir=str(folder))
    with pytest.raises(UsageError, match="application's own database"):
        asyncio.run(run_restore(empty, own))
    # With --force the own-database refusal is passed; the empty target is the next stop.
    with pytest.raises(BackupError, match="no backups in the target"):
        asyncio.run(run_restore(empty, own, force=True))
    (folder / "sahifa-2026-01-09T000000Z.dump.enc").write_bytes(b"x")
    monkeypatch.setattr(backup, "_tables_in_target", lambda dsn: 3)
    with pytest.raises(UsageError, match="not empty"):
        asyncio.run(run_restore(empty, "postgres://reader@scratch:5432/drill"))


# -- dump and restore over the S3 test double -------------------------------------------------


@pytest.fixture(scope="module")
def s3_server() -> Iterator[FakeS3]:
    fake = start_fake_s3(bucket="lake", page_size=2)
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def s3(s3_server: FakeS3, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeS3]:
    monkeypatch.setenv("BACKUPS_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("BACKUPS_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.delenv("BACKUPS_SESSION_TOKEN", raising=False)
    with s3_server.lock:
        s3_server.objects.clear()
    s3_server.requests.clear()
    s3_server.authorizations.clear()
    s3_server.headers_seen.clear()
    s3_server.fail_puts = False
    yield s3_server
    s3_server.fail_puts = False


def backup_url(bucket: FakeS3, prefix: str = "dbbackups") -> str:
    return (
        f"s3://lake/{prefix}?credentials=BACKUPS&endpoint={bucket.endpoint}"
        "&region=eu-central-1&url_style=path&use_ssl=false"
    )


def test_dump_to_s3_puts_a_signed_object(tmp_path: Path, s3: FakeS3) -> None:
    shim = _pg_dump_shim(tmp_path)
    report = asyncio.run(run_dump(_settings(backup_s3=backup_url(s3), pg_dump=str(shim))))
    key = f"dbbackups/{report.name}"
    assert s3.keys() == [key]
    data = s3.objects[key].data
    assert data[: len(MAGIC)] == MAGIC
    assert report.stored == len(data)
    assert report.target == "s3://lake/dbbackups"
    index = [method for method, _ in s3.requests].index("PUT")
    assert s3.requests[index][1].startswith("/lake/dbbackups/sahifa-")
    assert s3.authorizations[index].startswith(f"AWS4-HMAC-SHA256 Credential={KEY_ID}/")
    headers = s3.headers_seen[index]
    assert headers["x-amz-content-sha256"] == hashlib.sha256(data).hexdigest()
    assert headers["content-length"] == str(len(data))


def test_dump_to_s3_prunes_and_fails_cleanly(tmp_path: Path, s3: FakeS3) -> None:
    shim = _pg_dump_shim(tmp_path)
    for day in ("01", "02"):
        s3.put(f"dbbackups/sahifa-2026-01-{day}T000000Z.dump.enc", b"old")
    s3.put("dbbackups/notes.txt", b"kept")
    url = backup_url(s3)
    settings = _settings(backup_s3=url, pg_dump=str(shim), backup_keep=2)
    report = asyncio.run(run_dump(settings))
    assert report.pruned == 1
    assert s3.keys() == sorted(
        [
            "dbbackups/notes.txt",
            f"dbbackups/{report.name}",
            "dbbackups/sahifa-2026-01-02T000000Z.dump.enc",
        ]
    )
    s3.fail_puts = True
    with pytest.raises(BackupError, match="could not store the backup"):
        asyncio.run(run_dump(settings))
    assert sum(1 for key in s3.keys() if key.startswith("dbbackups/sahifa-")) == 2  # noqa: SIM118


def test_s3_target_lists_reads_and_deletes(s3: FakeS3, tmp_path: Path) -> None:
    s3.put("dbbackups/sahifa-2026-01-01T000000Z.dump.enc", b"data")
    s3.put("dbbackups/other.txt", b"x")
    target = S3Target(S3Uploads.from_url(backup_url(s3), what="backups"))
    entries = asyncio.run(target.names())
    assert [entry.name for entry in entries] == ["sahifa-2026-01-01T000000Z.dump.enc"]
    assert entries[0].size == 4 and entries[0].modified is not None
    dest = tmp_path / "got.enc"
    asyncio.run(target.get("sahifa-2026-01-01T000000Z.dump.enc", dest))
    assert dest.read_bytes() == b"data"
    asyncio.run(target.delete("sahifa-2026-01-01T000000Z.dump.enc"))
    assert s3.keys() == ["dbbackups/other.txt"]


# -- restore: the refusals (no database needed) -----------------------------------------------


def _backup_file(tmp_path: Path) -> tuple[Path, Settings]:
    shim = _pg_dump_shim(tmp_path)
    folder = tmp_path / "backups"
    report = asyncio.run(run_dump(_settings(backup_dir=str(folder), pg_dump=str(shim))))
    return folder / report.name, _settings(backup_dir=str(folder), pg_dump=str(shim))


def test_restore_refuses_the_application_database_without_force(tmp_path: Path) -> None:
    from sahifa_core.errors import UsageError

    _, settings = _backup_file(tmp_path)
    with pytest.raises(UsageError, match="application's own database"):
        asyncio.run(run_restore(settings, "postgresql://sahifa:other@db:5432/sahifa"))


def test_restore_refuses_an_unknown_name_or_a_path(tmp_path: Path) -> None:
    from sahifa_core.errors import UsageError

    _, settings = _backup_file(tmp_path)
    with pytest.raises(UsageError, match="no backup named"):
        asyncio.run(
            run_restore(
                settings, "postgresql://reader@scratch:5432/drill", "sahifa-2026-01-09T000000Z.dump.enc"
            )
        )
    with pytest.raises(UsageError, match="not a backup name"):
        asyncio.run(run_restore(settings, "postgresql://reader@scratch:5432/drill", "../etc/passwd"))
    with pytest.raises(UsageError, match="postgresql"):
        asyncio.run(run_restore(settings, "mysql://reader@scratch/drill"))


# -- restore: the drill (needs the test database and pg_dump/pg_restore) -----------------------


def _major(text: str) -> int | None:
    match = re.search(r"(\d+)", text)
    return int(match.group(1)) if match else None


def _server_major(dsn: str) -> int:
    import psycopg

    with psycopg.connect(dsn, connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute("SELECT current_setting('server_version_num')::int")
        row = cur.fetchone()
        assert row is not None
        return int(row[0]) // 10000


@needs_db
def test_dump_then_restore_drill_into_a_scratch_database(tmp_path: Path) -> None:
    import psycopg
    from psycopg import sql

    assert DB_URL
    dump_bin, restore_bin = shutil.which("pg_dump"), shutil.which("pg_restore")
    if not dump_bin or not restore_bin:
        pytest.skip("pg_dump and pg_restore are needed for the drill")
    base = make_url(DB_URL)
    dsn = base.set(drivername="postgresql").render_as_string(hide_password=False)
    version = subprocess.run([dump_bin, "--version"], capture_output=True, text=True, check=False).stdout
    if _major(version) != _server_major(dsn):
        pytest.skip("pg_dump has another major version than the test server")
    scratch = f"{base.database or 'sahifa'}_drill_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        try:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(scratch)))
        except psycopg.Error as e:
            pytest.skip(f"cannot create a scratch database: {e}")
    try:
        into = base.set(database=scratch).render_as_string(hide_password=False)
        scratch_dsn = make_url(into).set(drivername="postgresql").render_as_string(hide_password=False)
        folder = tmp_path / "backups"
        settings = Settings(
            database_url=DB_URL,
            backup_dir=str(folder),
            backup_key=PASSPHRASE,
            pg_dump=dump_bin,
            pg_restore=restore_bin,
        )
        report = asyncio.run(run_dump(settings))
        assert (folder / report.name).is_file()
        assert _tables_in_target(scratch_dsn) == 0
        wrong = Settings(
            database_url=DB_URL,
            backup_dir=str(folder),
            backup_key=WRONG_PASSPHRASE,
            pg_restore=restore_bin,
        )
        with pytest.raises(BackupError, match="key is wrong or the file is damaged"):
            asyncio.run(run_restore(wrong, into))
        assert _tables_in_target(scratch_dsn) == 0
        restored = asyncio.run(run_restore(settings, into))
        assert restored.name == report.name
        assert restored.plain == report.plain
        assert restored.seconds > 0
        assert restored.schema == head_revision() == restored.head
        _, source_counts = _read_back(dsn)
        assert restored.counts == source_counts
        assert source_counts["workspaces"] >= 1
        with pytest.raises(Exception, match="not empty"):
            asyncio.run(run_restore(settings, into))
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(scratch)))

"""Moving existing local uploads into the bucket (spec 056)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text

from sahifa import uploads as uploads_cli
from sahifa.db import Database
from sahifa.db.migrate import upgrade
from sahifa.services.s3 import S3Uploads, StorageError
from sahifa.services.uploads import move_local_uploads
from sahifa.settings import Settings

from .conftest import DB_URL, DEFAULT_WORKSPACE, needs_db, owner_engine
from .fake_s3 import FakeS3, start_fake_s3

KEY_ID = "AKIASAHIFATESTKEY"
SECRET = "test-" * 4 + "value"


@pytest.fixture(scope="module")
def s3_server() -> Iterator[FakeS3]:
    fake = start_fake_s3(bucket="lake")
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def bucket(s3_server: FakeS3, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeS3]:
    monkeypatch.setenv("SAHIFA_UPLOADS_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("SAHIFA_UPLOADS_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.delenv("SAHIFA_UPLOADS_SESSION_TOKEN", raising=False)
    with s3_server.lock:
        s3_server.objects.clear()
    s3_server.requests.clear()
    s3_server.fail_puts = False
    yield s3_server
    s3_server.fail_puts = False


@pytest.fixture
def owner(fresh_uploads: None) -> Iterator[Engine]:
    assert DB_URL
    upgrade(DB_URL)
    engine = owner_engine()
    yield engine
    engine.dispose()


@pytest.fixture
def fresh_uploads() -> None:
    """A move sees every upload connection there is; earlier tests leave theirs behind pointing
    at deleted temp folders, so the fixture removes them and each test has only its own."""
    assert DB_URL
    engine = owner_engine()
    try:
        with engine.connect() as conn:
            # scans, checks, findings and the rest cascade from the connection (spec 012, 022)
            conn.execute(text("DELETE FROM connections WHERE kind = 'upload'"))
    finally:
        engine.dispose()


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    assert DB_URL
    database = Database(DB_URL)
    yield database
    await database.dispose()


def uploads_url(bucket: FakeS3, prefix: str = "uploads") -> str:
    return (
        f"s3://lake/{prefix}?credentials=SAHIFA_UPLOADS&endpoint={bucket.endpoint}"
        "&region=eu-central-1&url_style=path&use_ssl=false"
    )


def s3_settings(tmp_path: Path, bucket: FakeS3, **overrides: Any) -> Settings:
    assert DB_URL
    values: dict[str, Any] = {
        "data_dir": tmp_path,
        "database_url": DB_URL,
        "uploads_s3": uploads_url(bucket),
        "commit": "test",
    }
    values.update(overrides)
    return Settings(**values)


def uploads_location(bucket: FakeS3, batch: str) -> str:
    return f"s3://lake/uploads/{batch}/"


def sql(engine: Engine, statement: str, **params: Any) -> Any:
    with engine.connect() as conn:
        result = conn.execute(text(statement), params)
        return result.all() if result.returns_rows else None


class Upload:
    """One local upload batch: its connection row, folder and the config written."""

    def __init__(self, name: str, folder: Path, config: dict[str, Any], paths: list[str]) -> None:
        self.name = name
        self.folder = folder
        self.config = config
        self.paths = paths

    @property
    def batch(self) -> str:
        return self.name.removeprefix("upload-")


def make_local_upload(
    engine: Engine,
    root: Path,
    files: dict[str, bytes] | None = None,
    *,
    scan_status: str | None = None,
    demo: bool = False,
    name: str | None = None,
) -> Upload:
    """A local upload connection as the upload endpoint writes it (spec 012): files under random
    names in `uploads/<batch>/`, `paths` and `names` absolute local paths."""
    batch = uuid.uuid4().hex
    folder = root / batch
    folder.mkdir(parents=True)
    files = {"orders.csv": b"id,name\n1,x\n"} if files is None else files
    paths: list[str] = []
    names: dict[str, str] = {}
    originals: list[str] = []
    for original, body in files.items():
        target = folder / f"{uuid.uuid4().hex[:16]}{Path(original).suffix}"
        target.write_bytes(body)
        paths.append(str(target))
        names[str(target)] = Path(original).stem
        originals.append(original)
    config: dict[str, Any] = {"paths": paths, "names": names, "files": originals}
    if demo:
        config["demo"] = True
    conn_name = name or f"upload-{batch}"
    cid = sql(
        engine,
        "INSERT INTO connections (id, name, kind, config, workspace_id)"
        f" VALUES (gen_random_uuid(), :n, 'upload', CAST(:c AS jsonb), {DEFAULT_WORKSPACE})"
        " RETURNING id",
        n=conn_name,
        c=json.dumps(config),
    )[0][0]
    if scan_status is not None:
        finished = "NULL" if scan_status in ("queued", "running") else "now()"
        sql(
            engine,
            "INSERT INTO scans (id, connection_id, status, sample_rows, created_at, finished_at)"
            f" VALUES (gen_random_uuid(), :c, :st, 0, now(), {finished})",
            c=cid,
            st=scan_status,
        )
    return Upload(conn_name, folder, config, paths)


def config_of(engine: Engine, name: str) -> dict[str, Any]:
    return dict(sql(engine, "SELECT config FROM connections WHERE name = :n", n=name)[0][0])


def put_count(bucket: FakeS3) -> int:
    return sum(1 for method, _path in bucket.requests if method == "PUT")


@needs_db
async def test_dry_run_counts_and_changes_nothing(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3
) -> None:
    settings = s3_settings(tmp_path, bucket)
    up = make_local_upload(owner, settings.uploads_dir, {"orders.csv": b"id,name\n1,x\n"})
    result = await move_local_uploads(db.system, settings, dry_run=True)
    assert (result.batches, result.files, result.size, result.skipped, result.problems) == (
        1,
        1,
        len(b"id,name\n1,x\n"),
        0,
        (),
    )
    assert bucket.keys() == [] and put_count(bucket) == 0
    assert config_of(owner, up.name) == up.config and up.folder.exists()


@needs_db
async def test_move_puts_the_files_and_rewrites_the_connection(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3
) -> None:
    settings = s3_settings(tmp_path, bucket)
    bodies = {"orders.csv": b"id,name\n1,x\n2,y\n", "items.csv": b"id,sku\n1,a\n"}
    up = make_local_upload(owner, settings.uploads_dir, bodies)
    result = await move_local_uploads(db.system, settings)
    size = sum(len(body) for body in bodies.values())
    assert (result.batches, result.files, result.size, result.problems) == (1, 2, size, ())
    keys = bucket.keys()
    assert len(keys) == 2 and all(key.startswith(f"uploads/{up.batch}/") for key in keys)
    assert sorted(obj.data for obj in bucket.objects.values()) == sorted(bodies.values())

    config = config_of(owner, up.name)
    stored = f"s3://lake/uploads/{up.batch}/"
    options = (
        "?credentials=SAHIFA_UPLOADS&endpoint="
        + bucket.endpoint
        + "&region=eu-central-1&url_style=path&use_ssl=false"
    )
    assert len(config["paths"]) == 2
    for path in config["paths"]:
        assert path.startswith(stored) and path.endswith(options)
    assert config["names"] == {
        path.split("?", 1)[0]: name for path, name in zip(config["paths"], ["orders", "items"], strict=True)
    }
    assert config["files"] == ["orders.csv", "items.csv"] and "demo" not in config
    assert not up.folder.exists()
    assert bucket.objects[keys[0]].data in bodies.values()


@needs_db
async def test_a_second_run_skips_a_moved_batch(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3
) -> None:
    settings = s3_settings(tmp_path, bucket)
    make_local_upload(owner, settings.uploads_dir)
    assert (await move_local_uploads(db.system, settings)).batches == 1
    puts = put_count(bucket)
    again = await move_local_uploads(db.system, settings)
    assert (again.batches, again.files, again.skipped, again.problems) == (0, 0, 1, ())
    assert put_count(bucket) == puts


@needs_db
async def test_a_batch_with_an_active_scan_waits(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3
) -> None:
    settings = s3_settings(tmp_path, bucket)
    up = make_local_upload(owner, settings.uploads_dir, scan_status="queued")
    result = await move_local_uploads(db.system, settings)
    assert (result.batches, result.waiting, result.problems) == (0, 1, ())
    assert bucket.keys() == [] and config_of(owner, up.name) == up.config
    assert up.folder.exists()
    sql(owner, "UPDATE scans SET status = 'succeeded', finished_at = now() WHERE status = 'queued'")
    moved = await move_local_uploads(db.system, settings)
    assert (moved.batches, moved.files, moved.waiting, moved.problems) == (1, 1, 0, ())
    assert not up.folder.exists()


@needs_db
async def test_paths_symlinks_missing_files_and_odd_names_refuse_only_their_batch(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3
) -> None:
    settings = s3_settings(tmp_path, bucket)
    root = settings.uploads_dir
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.csv"
    secret.write_bytes(b"id\n1\n")

    # A local path outside the batch folder.
    stray = Upload("upload-" + uuid.uuid4().hex, root, {}, [])
    folder = root / stray.batch
    folder.mkdir(parents=True)
    (folder / "a.csv").write_bytes(b"id\n1\n")
    stray.config = {"paths": [str(secret)], "names": {str(secret): "secret"}, "files": ["secret.csv"]}
    sql(
        owner,
        "INSERT INTO connections (id, name, kind, config, workspace_id)"
        f" VALUES (gen_random_uuid(), :n, 'upload', CAST(:c AS jsonb), {DEFAULT_WORKSPACE})",
        n=stray.name,
        c=json.dumps(stray.config),
    )

    # A symlink inside the batch folder.
    linked_file = make_local_upload(owner, root, {"orders.csv": b"id\n1\n"})
    (linked_file.folder / "link.csv").symlink_to(secret)
    linked_file.config["paths"].append(str(linked_file.folder / "link.csv"))
    linked_file.config["names"][str(linked_file.folder / "link.csv")] = "link"
    linked_file.config["files"].append("link.csv")
    sql(
        owner,
        "UPDATE connections SET config = CAST(:c AS jsonb) WHERE name = :n",
        n=linked_file.name,
        c=json.dumps(linked_file.config),
    )

    # A symlinked batch folder.
    linked_folder = make_local_upload(owner, root, {"orders.csv": b"id\n1\n"})
    target = tmp_path / "linked-target"
    target.mkdir()
    (target / linked_folder.paths[0].split("/")[-1]).write_bytes(b"id\n1\n")
    real_folder = linked_folder.folder.parent / (linked_folder.batch + "-real")
    linked_folder.folder.rename(real_folder)
    linked_folder.folder.symlink_to(real_folder, target_is_directory=True)
    linked_folder.config["paths"] = [str(target / Path(linked_folder.paths[0]).name)]
    linked_folder.config["names"] = {linked_folder.config["paths"][0]: "orders"}
    sql(
        owner,
        "UPDATE connections SET config = CAST(:c AS jsonb) WHERE name = :n",
        n=linked_folder.name,
        c=json.dumps(linked_folder.config),
    )

    # A missing file.
    missing = make_local_upload(owner, root, {"orders.csv": b"id\n1\n"})
    next(iter(missing.folder.iterdir())).unlink()

    # An empty batch name.
    empty_name = "upload-"
    empty_folder_config = {
        "paths": [str(root / "x" / "a.csv")],
        "names": {str(root / "x" / "a.csv"): "a"},
        "files": ["a.csv"],
    }
    sql(
        owner,
        "INSERT INTO connections (id, name, kind, config, workspace_id)"
        f" VALUES (gen_random_uuid(), :n, 'upload', CAST(:c AS jsonb), {DEFAULT_WORKSPACE})",
        n=empty_name,
        c=json.dumps(empty_folder_config),
    )

    good = make_local_upload(owner, root, {"orders.csv": b"id\n1\n"})

    result = await move_local_uploads(db.system, settings)
    assert (result.batches, result.files, len(result.problems)) == (1, 1, 5)
    refused = " ".join(result.problems)
    for name in (stray.name, linked_file.name, linked_folder.name, missing.name, empty_name):
        assert name in refused
    # The good batch moved; the refused ones are untouched and nothing left the uploads folder.
    assert len(bucket.keys()) == 1 and bucket.keys()[0].startswith(f"uploads/{good.batch}/")
    assert secret.read_bytes() == b"id\n1\n" and (folder / "a.csv").exists()
    assert linked_file.folder.exists() and linked_folder.folder.is_symlink()
    assert missing.folder.exists() and config_of(owner, missing.name) == missing.config
    assert config_of(owner, stray.name) == stray.config


@needs_db
async def test_a_failed_put_leaves_the_connection_and_the_folder_and_removes_its_objects(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = s3_settings(tmp_path, bucket)
    up = make_local_upload(owner, settings.uploads_dir, {"a.csv": b"id\n1\n", "b.csv": b"id\n2\n"})
    real_put = S3Uploads.put_file
    calls = {"n": 0}

    async def flaky(self: S3Uploads, source: Path, key: str, digest: str) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise StorageError("bucket said no")
        return await real_put(self, source, key, digest)

    monkeypatch.setattr(S3Uploads, "put_file", flaky)
    result = await move_local_uploads(db.system, settings)
    assert (result.batches, result.files, result.waiting) == (0, 0, 0)
    assert len(result.problems) == 1 and up.name in result.problems[0]
    assert calls["n"] == 2
    # The object the first PUT stored is gone again; the connection and the folder stay.
    assert bucket.keys() == [] and config_of(owner, up.name) == up.config
    assert up.folder.exists() and len(list(up.folder.iterdir())) == 2


@needs_db
async def test_a_put_that_stored_its_object_and_then_failed_removes_that_key(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = s3_settings(tmp_path, bucket)
    up = make_local_upload(owner, settings.uploads_dir, {"a.csv": b"id\n1\n", "b.csv": b"id\n2\n"})
    real_put = S3Uploads.put_file
    calls = {"n": 0}

    async def lost_answer(self: S3Uploads, source: Path, key: str, digest: str) -> str:
        calls["n"] += 1
        stored = await real_put(self, source, key, digest)
        if calls["n"] == 2:
            # The object is in the bucket, but its answer never arrives.
            raise StorageError("connection reset after the PUT")
        return stored

    monkeypatch.setattr(S3Uploads, "put_file", lost_answer)
    result = await move_local_uploads(db.system, settings)
    assert (result.batches, result.files) == (0, 0)
    assert len(result.problems) == 1 and up.name in result.problems[0]
    assert calls["n"] == 2
    # Both keys — the stored first and the second whose answer was lost — are removed.
    assert bucket.keys() == [] and config_of(owner, up.name) == up.config
    assert up.folder.exists()


@needs_db
async def test_a_batch_folder_that_cannot_be_searched_refuses_only_its_batch(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sahifa.services import uploads as uploads_service

    settings = s3_settings(tmp_path, bucket)
    blocked = make_local_upload(owner, settings.uploads_dir)
    good = make_local_upload(owner, settings.uploads_dir)
    real_file = uploads_service._local_upload_file

    def unreadable(root: Path, batch: str, raw: str) -> tuple[Path | None, str]:
        if batch == blocked.batch:
            raise PermissionError(13, "Permission denied", str(root / batch))
        return real_file(root, batch, raw)

    monkeypatch.setattr(uploads_service, "_local_upload_file", unreadable)
    result = await move_local_uploads(db.system, settings)
    assert (result.batches, result.files) == (1, 1)
    assert len(result.problems) == 1 and blocked.name in result.problems[0]
    assert "Permission denied" in result.problems[0]
    assert config_of(owner, blocked.name) == blocked.config and blocked.folder.exists()
    assert [item.connection for item in result.moved] == [good.name]
    assert len(bucket.keys()) == 1 and not good.folder.exists()


@needs_db
async def test_the_demo_connection_is_moved_like_an_upload(
    owner: Engine, db: Database, tmp_path: Path, bucket: FakeS3
) -> None:
    settings = s3_settings(tmp_path, bucket)
    up = make_local_upload(owner, settings.uploads_dir, demo=True)
    result = await move_local_uploads(db.system, settings)
    assert (result.batches, result.problems) == (1, ())
    config = config_of(owner, up.name)
    assert config["demo"] is True and config["paths"][0].startswith(f"s3://lake/uploads/{up.batch}/")


def test_move_without_uploads_s3_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # No database is reached: the command refuses before it opens one.
    settings = Settings(
        data_dir=tmp_path,
        database_url=DB_URL or "postgresql+psycopg://sahifa@localhost:5432/sahifa",
        uploads_s3="",
        commit="test",
    )
    monkeypatch.setattr(uploads_cli, "get_settings", lambda: settings)
    assert uploads_cli.main(["move"]) == 2
    assert "SAHIFA_UPLOADS_S3" in capsys.readouterr().err


@needs_db
def test_main_prints_each_moved_batch_then_the_summary(
    owner: Engine,
    tmp_path: Path,
    bucket: FakeS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = s3_settings(tmp_path, bucket)
    up = make_local_upload(owner, settings.uploads_dir)
    monkeypatch.setattr(uploads_cli, "get_settings", lambda: settings)
    assert uploads_cli.main(["move", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"would move {up.name}: 1 file, 12 bytes" in out
    assert "would move 1 batch" in out and "1 file" in out
    assert bucket.keys() == []
    assert uploads_cli.main(["move"]) == 0
    out = capsys.readouterr().out
    assert f"moved {up.name}: 1 file, 12 bytes" in out
    assert "moved 1 batch" in out and "1 file" in out
    assert out.index(up.name) < out.index("moved 1 batch")


@needs_db
def test_main_prints_the_summary_and_exits_on_problems(
    owner: Engine,
    tmp_path: Path,
    bucket: FakeS3,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = s3_settings(tmp_path, bucket)
    make_local_upload(owner, settings.uploads_dir)
    monkeypatch.setattr(uploads_cli, "get_settings", lambda: settings)
    assert uploads_cli.main(["move", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would move 1 batch" in out and "1 file" in out
    assert bucket.keys() == []
    assert uploads_cli.main(["move"]) == 0
    out = capsys.readouterr().out
    assert "moved 1 batch" in out and "1 file" in out

    # A refused batch makes the exit 3 and is named.
    refused = make_local_upload(owner, settings.uploads_dir)
    next(iter(refused.folder.iterdir())).unlink()
    assert uploads_cli.main(["move"]) == 3
    out = capsys.readouterr().out
    assert "refused 1 batch" in out and refused.name in out

"""Uploads in an S3 bucket (spec 049): the store, the scan, the demo and the clean-up."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sahifa_core.connectors.remote import S3Access
from sqlalchemy import text
from sqlalchemy.engine import Engine

from sahifa.db import Database
from sahifa.db.migrate import upgrade
from sahifa.main import create_app
from sahifa.services.s3 import sign
from sahifa.services.uploads import clean_uploads, delete_batch, stored_batch
from sahifa.settings import Settings

from .conftest import CSRF, DB_URL, DEFAULT_WORKSPACE, needs_db, owner_engine
from .fake_s3 import FakeS3, start_fake_s3

KEY_ID = "AKIASAHIFATESTKEY"
SECRET = "test-" * 4 + "value"
DAY = 24 * 3600
PUT_REFERENCE = (
    "AWS4-HMAC-SHA256 Credential=AKIASAHIFATESTKEY/20261220/eu-central-1/s3/aws4_request, "
    "SignedHeaders=host;x-amz-content-sha256;x-amz-date, "
    "Signature=4f284fd8065a2d03999241924ca86acf5f084c51b2d46ec7e27b393d7a83825b"
)
LIST_REFERENCE = (
    "AWS4-HMAC-SHA256 Credential=AKIASAHIFATESTKEY/20261220/eu-central-1/s3/aws4_request, "
    "SignedHeaders=host;x-amz-content-sha256;x-amz-date;x-amz-security-token, "
    "Signature=4f69a857d3d4e42564f389432d30d10100457c520a492c26f8844a50764aa4e1"
)


@pytest.fixture(scope="module")
def s3_server() -> Iterator[FakeS3]:
    """One S3 double for the module; `bucket` empties it before every test."""
    fake = start_fake_s3(bucket="lake", page_size=2)
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def bucket(s3_server: FakeS3, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeS3]:
    """The double emptied, with the keys in the environment as the api and worker get them."""
    monkeypatch.setenv("SAHIFA_UPLOADS_ACCESS_KEY_ID", KEY_ID)
    monkeypatch.setenv("SAHIFA_UPLOADS_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.delenv("SAHIFA_UPLOADS_SESSION_TOKEN", raising=False)
    with s3_server.lock:
        s3_server.objects.clear()
    s3_server.requests.clear()
    s3_server.authorizations.clear()
    s3_server.headers_seen.clear()
    s3_server.fail_puts = False
    yield s3_server
    s3_server.fail_puts = False


def uploads_url(bucket: FakeS3, prefix: str = "uploads") -> str:
    return (
        f"s3://lake/{prefix}?credentials=SAHIFA_UPLOADS&endpoint={bucket.endpoint}"
        "&region=eu-central-1&url_style=path&use_ssl=false"
    )


def s3_settings(data_dir: Path, bucket: FakeS3, **overrides: Any) -> Settings:
    values: dict[str, Any] = {"data_dir": data_dir, "uploads_s3": uploads_url(bucket)}
    if DB_URL:
        values.update(database_url=DB_URL, commit="test")
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
async def s3_client(tmp_path: Path, bucket: FakeS3) -> AsyncIterator[AsyncClient]:
    assert DB_URL
    upgrade(DB_URL)
    app = create_app(s3_settings(tmp_path, bucket))
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://t", headers=CSRF) as c,
    ):
        yield c


@pytest.fixture
def owner() -> Iterator[Engine]:
    assert DB_URL
    upgrade(DB_URL)
    engine = owner_engine()
    yield engine
    engine.dispose()


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    assert DB_URL
    database = Database(DB_URL)
    yield database
    await database.dispose()


def sql(engine: Engine, statement: str, **params: Any) -> Any:
    with engine.connect() as conn:
        result = conn.execute(text(statement), params)
        return result.all() if result.returns_rows else None


async def finished(client: AsyncClient, sid: str) -> dict[str, Any]:
    scan: dict[str, Any] = {}
    for _ in range(600):
        scan = (await client.get(f"/api/scans/{sid}")).json()
        if scan["status"] in ("succeeded", "failed"):
            break
        await asyncio.sleep(0.1)
    return scan


def test_signing_matches_a_reference_signature() -> None:
    """Both Authorization headers, frozen from botocore's S3SigV4Auth for the same requests
    (the second with a virtual-host URL and a session token)."""
    moment = datetime(2026, 12, 20, 23, 5, 7, tzinfo=UTC)
    body = b"id,name\n1,x\n"
    put = S3Access(KEY_ID, SECRET, None, "eu-central-1", "127.0.0.1:9000", "path", False)
    headers = sign(
        "PUT",
        "http://127.0.0.1:9000/lake/uploads/b/one.csv",
        access=put,
        payload_hash=hashlib.sha256(body).hexdigest(),
        now=moment,
    )
    assert headers["authorization"] == PUT_REFERENCE
    assert headers["host"] == "127.0.0.1:9000" and headers["x-amz-date"] == "20261220T230507Z"
    assert headers["x-amz-content-sha256"] == hashlib.sha256(body).hexdigest()

    vhost = S3Access(KEY_ID, SECRET, "tok123", "eu-central-1", None, "vhost", True)
    listed = sign(
        "GET",
        "https://lake.s3.eu-central-1.amazonaws.com/?continuation-token=a%2Bb%2Fc%3D"
        "&list-type=2&prefix=uploads%2Fbatch%2F",
        access=vhost,
        payload_hash=hashlib.sha256(b"").hexdigest(),
        now=moment,
    )
    assert listed["authorization"] == LIST_REFERENCE
    assert listed["host"] == "lake.s3.eu-central-1.amazonaws.com"
    assert listed["x-amz-security-token"] == "tok123"


def test_a_batch_is_recognised_in_a_stored_path() -> None:
    assert stored_batch("/data/uploads/abc123/9f0c.csv") == "/data/uploads/abc123"
    stored = "s3://lake/uploads/abc123/9f0c.csv?credentials=LAKE&region=eu-central-1"
    # The options stay on the batch: they name the store it was written with (spec 049).
    assert stored_batch(stored) == "s3://lake/uploads/abc123?credentials=LAKE&region=eu-central-1"


@needs_db
async def test_upload_is_stored_in_the_bucket(
    s3_client: AsyncClient, bucket: FakeS3, owner: Engine, tmp_path: Path
) -> None:
    body = b"id,name\n1,x\n2,y\n"
    r = await s3_client.post(
        "/api/scans/upload",
        files=[("files", ("orders.csv", body, "text/csv"))],
        data={"sample_rows": "0"},
    )
    assert r.status_code == 202, r.text
    scan = r.json()
    batch = scan["connection_name"].removeprefix("upload-")
    config = sql(owner, "SELECT config FROM connections WHERE name = :n", n=scan["connection_name"])
    paths = config[0][0]["paths"]
    assert len(paths) == 1 and paths[0].startswith(f"s3://lake/uploads/{batch}/")
    assert paths[0].endswith(
        ".csv?credentials=SAHIFA_UPLOADS&endpoint="
        + bucket.endpoint
        + "&region=eu-central-1&url_style=path&use_ssl=false"
    )
    location = paths[0].split("?", 1)[0]
    assert config[0][0]["names"] == {location: "orders"} and config[0][0]["files"] == ["orders.csv"]

    keys = bucket.keys()
    assert len(keys) == 1 and keys[0].startswith(f"uploads/{batch}/") and keys[0].endswith(".csv")
    puts = [
        (headers, auth)
        for (method, _path), headers, auth in zip(
            bucket.requests, bucket.headers_seen, bucket.authorizations, strict=True
        )
        if method == "PUT"
    ]
    assert len(puts) == 1
    headers, auth = puts[0]
    assert headers["x-amz-content-sha256"] == hashlib.sha256(body).hexdigest()
    assert headers["content-length"] == str(len(body))
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIASAHIFATESTKEY/")
    assert bucket.objects[keys[0]].data == body

    staging = tmp_path / "uploads" / ".staging"
    assert not staging.exists() or list(staging.iterdir()) == []
    assert (await finished(s3_client, scan["id"]))["status"] in ("succeeded", "failed")


@needs_db
async def test_upload_is_scanned_from_the_bucket(s3_client: AsyncClient, bucket: FakeS3) -> None:
    body = b"id,name,amount\n" + b"".join(f"{i},name {i},{i}.50\n".encode() for i in range(1, 41))
    r = await s3_client.post(
        "/api/scans/upload",
        files=[("files", ("orders.csv", body, "text/csv"))],
        data={"sample_rows": "0"},
    )
    assert r.status_code == 202, r.text
    scan = await finished(s3_client, r.json()["id"])
    assert scan["status"] == "succeeded", scan["error"]
    report = (await s3_client.get(f"/api/scans/{scan['id']}/report")).json()
    assert [asset["ref"]["name"] for asset in report["assets"]] == ["orders"]
    assert scan["score"]["overall"] is not None
    # The read came from the bucket: DuckDB asked the double for the object, not a local file.
    touched = [method for method, path in bucket.requests if "/lake/uploads/" in path]
    assert "HEAD" in touched and "GET" in touched


@needs_db
async def test_content_mismatch_stores_nothing(
    s3_client: AsyncClient, bucket: FakeS3, owner: Engine, tmp_path: Path
) -> None:
    before = sql(owner, "SELECT count(*) FROM connections")[0][0]
    r = await s3_client.post(
        "/api/scans/upload",
        files=[("files", ("orders.parquet", b"id,name\n1,x\n", "application/octet-stream"))],
        data={"sample_rows": "0"},
    )
    assert r.status_code == 415 and r.json()["detail"]["code"] == "content_mismatch"
    assert bucket.keys() == [] and not any(method == "PUT" for method, _ in bucket.requests)
    assert sql(owner, "SELECT count(*) FROM connections")[0][0] == before
    staging = tmp_path / "uploads" / ".staging"
    assert not staging.exists() or list(staging.iterdir()) == []


@needs_db
async def test_a_failed_put_answers_502_and_leaves_no_object(
    s3_client: AsyncClient, bucket: FakeS3, owner: Engine, tmp_path: Path
) -> None:
    before = sql(owner, "SELECT count(*) FROM connections")[0][0]
    bucket.fail_puts = True
    r = await s3_client.post(
        "/api/scans/upload",
        files=[("files", ("orders.csv", b"id,name\n1,x\n", "text/csv"))],
        data={"sample_rows": "0"},
    )
    assert r.status_code == 502 and r.json()["detail"]["code"] == "uploads_failed"
    assert r.json()["detail"]["message"] == "The upload could not be stored."
    assert bucket.keys() == []
    assert sql(owner, "SELECT count(*) FROM connections")[0][0] == before
    staging = tmp_path / "uploads" / ".staging"
    assert not staging.exists() or list(staging.iterdir()) == []


@needs_db
async def test_demo_scan_is_stored_in_the_bucket(
    s3_client: AsyncClient, bucket: FakeS3, tmp_path: Path
) -> None:
    r = await s3_client.post("/api/scans/demo")
    assert r.status_code == 202, r.text
    scan = r.json()
    assert scan["demo"] is True and scan["connection_kind"] == "upload" and scan["sample_rows"] == 0
    assert len(scan["files"]) == 6 and all(name.endswith(".csv") for name in scan["files"])
    batch = scan["connection_name"].removeprefix("upload-")
    assert not (tmp_path / "uploads" / batch).exists()
    keys = bucket.keys()
    assert len(keys) == 6 and all(k.startswith(f"uploads/{batch}/") for k in keys)
    assert sorted(k.rsplit("/", 1)[-1] for k in keys) == sorted(scan["files"])
    scan = await finished(s3_client, scan["id"])
    assert scan["status"] == "succeeded", scan["error"]
    assert scan["demo"] is True and scan["assets_count"] == 6 and scan["findings"]["critical"] > 0


@needs_db
async def test_clean_uploads_sweeps_the_bucket(
    owner: Engine, db: Database, bucket: FakeS3, tmp_path: Path
) -> None:
    settings = s3_settings(tmp_path, bucket, upload_ttl_days=1)

    def batch(state: str | None, age_s: float) -> str:
        name = uuid.uuid4().hex
        bucket.put(f"uploads/{name}/a.csv", b"id\n1\n", age_s=age_s if state is None else 0)
        if state is None:
            return name
        cid = sql(
            owner,
            "INSERT INTO connections (id, name, kind, config, workspace_id)"
            f" VALUES (gen_random_uuid(), :n, 'upload', '{{}}', {DEFAULT_WORKSPACE}) RETURNING id",
            n=f"upload-{name}",
        )[0][0]
        finished_at = None if state in ("queued", "running") else f"now() - interval '{int(age_s)} seconds'"
        sql(
            owner,
            "INSERT INTO scans (id, connection_id, status, sample_rows, created_at, finished_at)"
            f" VALUES (gen_random_uuid(), :c, :st, 0, now() - interval '{int(age_s)} seconds',"
            f" {finished_at or 'NULL'})",
            c=cid,
            st=state,
        )
        return name

    old_done = batch("succeeded", 2 * DAY)
    old_failed = batch("failed", 2 * DAY)
    recent = batch("succeeded", 3600)
    running = batch("running", 2 * DAY)
    queued = batch("queued", 2 * DAY)
    orphan_old = batch(None, 2 * DAY)
    orphan_new = batch(None, 3600)
    bucket.put("uploads/loose.csv", b"id\n1\n", age_s=2 * DAY)
    local = tmp_path / "uploads"
    old_local = local / uuid.uuid4().hex
    recent_local = local / uuid.uuid4().hex
    staging = local / ".staging" / uuid.uuid4().hex
    for folder in (old_local, recent_local, staging):
        folder.mkdir(parents=True)
        (folder / "a.csv").write_text("id\n1\n")
    old = time.time() - 2 * DAY
    os.utime(old_local, (old, old))
    os.utime(local / ".staging", (old, old))
    try:
        cleaned = await clean_uploads(db.system, settings)
        # Both the bucket and the local folder are swept; staging folders are never touched.
        assert cleaned.folders == 4 and cleaned.bytes == 4 * len(b"id\n1\n")
        assert not old_local.exists() and recent_local.is_dir()
        assert (staging / "a.csv").is_file()
        assert bucket.keys() == sorted(
            [
                "uploads/loose.csv",
                f"uploads/{recent}/a.csv",
                f"uploads/{running}/a.csv",
                f"uploads/{queued}/a.csv",
                f"uploads/{orphan_new}/a.csv",
            ]
        )
        remaining = bucket.keys()
        for gone in (old_done, old_failed, orphan_old):
            assert not any(k.startswith(f"uploads/{gone}/") for k in remaining)
    finally:
        sql(
            owner,
            "UPDATE scans SET status = 'failed', error = 'test' WHERE status IN ('queued', 'running')"
            " AND connection_id IN (SELECT id FROM connections WHERE name IN (:r, :q))",
            r=f"upload-{running}",
            q=f"upload-{queued}",
        )


@needs_db
async def test_delete_batch_removes_the_objects(bucket: FakeS3, tmp_path: Path) -> None:
    settings = s3_settings(tmp_path, bucket)
    bucket.put("uploads/b1/a.csv", b"id\n1\n")
    bucket.put("uploads/b1/b.csv", b"id\n22\n")
    bucket.put("uploads/b2/a.csv", b"id\n1\n")
    freed = await delete_batch(settings, "s3://lake/uploads/b1")
    assert freed == len(b"id\n1\n") + len(b"id\n22\n")
    assert bucket.keys() == ["uploads/b2/a.csv"]
    # A batch outside the bucket prefix is refused and its objects stay.
    assert await delete_batch(settings, "s3://lake/elsewhere/b1") is None
    assert bucket.keys() == ["uploads/b2/a.csv"]
    # A local batch (a stored path from before the setting) is still a folder.
    folder = tmp_path / "uploads" / "local1"
    folder.mkdir(parents=True)
    (folder / "a.csv").write_text("id\n1\n")
    assert await delete_batch(settings, stored_batch(str(folder / "a.csv"))) == len("id\n1\n")
    assert not folder.exists()


@needs_db
async def test_delete_batch_uses_the_stored_options_when_s3_is_unset(bucket: FakeS3, tmp_path: Path) -> None:
    """Clearing SAHIFA_UPLOADS_S3 must not strand earlier bucket batches (spec 049)."""
    settings = s3_settings(tmp_path, bucket, uploads_s3="")
    bucket.put("uploads/b1/a.csv", b"id\n1\n")
    stored = "s3://lake/uploads/b1/a.csv?" + uploads_url(bucket).split("?", 1)[1]
    assert bucket.keys() == ["uploads/b1/a.csv"]
    assert await delete_batch(settings, stored_batch(stored)) == len(b"id\n1\n")
    assert bucket.keys() == []
    # Options naming credentials the environment lacks are refused, not guessed.
    assert await delete_batch(settings, "s3://lake/uploads/b2?credentials=GONE") is None

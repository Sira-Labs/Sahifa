"""Error tracking with the database (spec 052): recording, pruning, the route, job failures."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.engine import Engine

from sahifa import jobs
from sahifa.db import Database
from sahifa.db.migrate import upgrade
from sahifa.requests import RequestIdMiddleware
from sahifa.services.errors import record_api_error, record_error, record_job_error
from sahifa.settings import Settings

from .conftest import DB_URL, needs_db, owner_engine
from .tenancy import add_member, make_workspace, sql
from .test_auth_flow import ALLOWED, Env
from .test_auth_flow import env as env  # the fixture
from .test_workspaces import person

pytestmark = [needs_db, pytest.mark.usefixtures("drops_workspaces")]


class Raised:
    """An exception raised inside Sahifa's code (a real traceback with an app frame)."""

    def capture(self) -> BaseException:
        from sahifa.services import errors as module

        try:
            module.normalise_path(None)  # type: ignore[arg-type]
        except AttributeError as e:
            return e
        raise RuntimeError("unreachable")


def clear_errors(owner: Engine) -> None:
    sql(owner, "DELETE FROM error_events")


@pytest.fixture
def owner() -> Iterator[Engine]:
    assert DB_URL
    upgrade(DB_URL)
    engine = owner_engine()
    clear_errors(engine)
    yield engine
    clear_errors(engine)
    engine.dispose()


def settings_for(**overrides: Any) -> Settings:
    assert DB_URL
    return Settings(database_url=DB_URL, commit="test", **overrides)


def database() -> Database:
    assert DB_URL
    return Database(DB_URL)


async def test_an_api_error_is_recorded_once_per_cause(owner: Engine) -> None:
    db = database()
    settings = settings_for()
    try:
        first = Raised().capture()
        second = Raised().capture()
        await record_api_error(
            db.system,
            settings,
            method="GET",
            path="/api/scans/3f2c1a9e-2b44-4d7a-9a1e-2c3d4e5f6a7b",
            request_id="req-1",
            exc=first,
        )
        await record_api_error(
            db.system,
            settings,
            method="GET",
            path="/api/scans/aaaa1111-2b44-4d7a-9a1e-2c3d4e5f6a7b",
            request_id="req-2",
            exc=second,
        )
        rows = sql(owner, "SELECT source, error_type, location, path, request_id, count FROM error_events")
        assert len(rows) == 1
        assert rows[0][0] == "api" and rows[0][1] == "AttributeError"
        assert rows[0][2].startswith("services/errors.py:")
        assert rows[0][3] == "/api/scans/{id}" and rows[0][4] == "req-2" and rows[0][5] == 2

        # Another cause is a second row.
        try:
            raise ValueError("token=abc123 bad input")
        except ValueError as e:
            other = e
        await record_api_error(
            db.system, settings, method="POST", path="/api/scans", request_id="req-3", exc=other
        )
        rows = sql(owner, "SELECT error_type, message, count FROM error_events ORDER BY error_type")
        assert [(r[0], r[2]) for r in rows] == [("AttributeError", 2), ("ValueError", 1)]
        assert rows[1][1] == "token=<redacted> bad input"
    finally:
        await db.dispose()


async def test_errors_are_pruned_to_the_keep_setting(owner: Engine) -> None:
    db = database()
    base = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    try:
        for i in range(3):
            await record_error(
                db.system,
                source="job",
                error_type=f"E{i}",
                message="m",
                location=f"t.py:{i}",
                frames="t.py:1",
                task="reap",
                keep=2,
                now=base + timedelta(minutes=i),
            )
        rows = sql(owner, "SELECT error_type FROM error_events ORDER BY last_seen_at")
        assert [r[0] for r in rows] == ["E1", "E2"]
    finally:
        await db.dispose()


async def test_a_job_failure_upserts_a_job_event(owner: Engine) -> None:
    db = database()
    settings = settings_for()
    try:
        exc = Raised().capture()
        await record_job_error(db.system, settings, "reap", exc)
        await record_job_error(db.system, settings, "reap", Raised().capture())
        rows = sql(owner, "SELECT source, task, count, commit FROM error_events")
        assert rows == [("job", "reap", 2, "test")]
    finally:
        await db.dispose()


async def test_errors_route_is_admin_only(env: Env) -> None:
    clear_errors(env.owner)
    sql(
        env.owner,
        "INSERT INTO error_events (id, source, error_type, task, location, message, frames,"
        " fingerprint, count) VALUES (gen_random_uuid(), 'job', 'ValueError', 'reap',"
        " 'jobs.py:1', 'one', 'jobs.py:1', 'k1', 2)",
    )
    sql(
        env.owner,
        "INSERT INTO error_events (id, source, error_type, task, location, message, frames,"
        " fingerprint, count) VALUES (gen_random_uuid(), 'api', 'KeyError', NULL, 'main.py:1',"
        " 'two', 'main.py:1', 'k2', 1)",
    )
    wid = make_workspace(env.owner)
    add_member(env.owner, wid, ALLOWED, "viewer")
    async with AsyncExitStack() as stack:
        admin = await person(env, stack, "owner@example.org")
        seen = await admin.get("/api/errors")
        assert seen.status_code == 200, seen.text
        items = seen.json()["items"]
        assert {i["error_type"] for i in items} == {"ValueError", "KeyError"}
        assert all("created_at" in i and "fingerprint" not in i for i in items)
        only_jobs = await admin.get("/api/errors", params={"source": "job"})
        assert [i["error_type"] for i in only_jobs.json()["items"]] == ["ValueError"]
        bad = await admin.get("/api/errors", params={"source": "other"})
        assert bad.status_code == 422
        limited = await admin.get("/api/errors", params={"limit": 1})
        assert len(limited.json()["items"]) == 1

        viewer = await person(env, stack, ALLOWED)
        denied = await viewer.get("/api/errors")
        assert denied.status_code == 403 and denied.json()["detail"] == "forbidden_role"
    clear_errors(env.owner)


async def test_recording_failure_does_not_change_the_500(tmp_path: Path) -> None:
    """The middleware hands the error on; a recorder that raises still leaves the 500 intact."""
    from httpx import ASGITransport
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import Route
    from starlette.types import ASGIApp

    seen: list[tuple[str, str, str, str]] = []

    async def capture(method: str, path: str, request_id: str, exc: BaseException) -> None:
        seen.append((method, path, request_id, exc.__class__.__name__))
        raise RuntimeError("the tracker is down")

    async def boom(request: Request) -> Response:
        raise ValueError("no")

    routes = Starlette(routes=[Route("/boom", boom)])
    routes.add_middleware(RequestIdMiddleware, capture=capture)
    app: ASGIApp = routes
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        response = await c.get("/boom")
    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "internal_error" and body["request_id"]
    assert seen == [("GET", "/boom", response.headers["X-Request-ID"], "ValueError")]


async def test_a_blocking_recorder_does_not_delay_the_500(monkeypatch: pytest.MonkeyPatch) -> None:
    """A recorder stuck on the database it came from: the caller still gets the 500 at once."""
    from httpx import ASGITransport
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import Route
    from starlette.types import ASGIApp

    from sahifa import requests as requests_module

    monkeypatch.setattr(requests_module, "CAPTURE_TIMEOUT_S", 0.05)
    held = asyncio.Event()

    async def capture(method: str, path: str, request_id: str, exc: BaseException) -> None:
        await held.wait()

    async def boom(request: Request) -> Response:
        raise ValueError("no")

    routes = Starlette(routes=[Route("/boom", boom)])
    routes.add_middleware(RequestIdMiddleware, capture=capture)
    app: ASGIApp = routes
    started = time.monotonic()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            response = await c.get("/boom")
        assert response.status_code == 500 and response.json()["request_id"]
        assert time.monotonic() - started < 1.0
    finally:
        held.set()


async def test_a_tracked_job_failure_is_recorded_and_raised(owner: Engine) -> None:
    """The worker's periodic wrapper records the task's error and still fails the job."""
    db = database()
    settings = settings_for()
    runtime = jobs.Runtime(settings=settings, sessions=db.system)

    async def failing() -> None:
        raise RuntimeError("the reaper could not reach the database")

    try:
        with pytest.raises(RuntimeError):
            await jobs._tracked(runtime, "reap", failing)
        rows = sql(owner, "SELECT source, task, error_type, message, count FROM error_events")
        assert rows == [("job", "reap", "RuntimeError", "the reaper could not reach the database", 1)]
    finally:
        await db.dispose()


async def test_an_exception_that_cannot_be_described_still_records_nothing_breaks(owner: Engine) -> None:
    """`describe()` runs inside the guard: a broken exception text never hides the job's own error."""
    db = database()
    settings = settings_for()

    class BrokenTextError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no text")

    try:
        await record_job_error(db.system, settings, "reap", BrokenTextError())
        assert sql(owner, "SELECT count(*) FROM error_events")[0][0] == 0
    finally:
        await db.dispose()

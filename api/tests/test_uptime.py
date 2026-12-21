"""Uptime alerts with the database (spec 052): the probe streak, the webhook and the state."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from sahifa.db import Database
from sahifa.db.migrate import upgrade
from sahifa.services import uptime
from sahifa.services.uptime import check_uptime
from sahifa.settings import Settings

from .conftest import DB_URL, needs_db, owner_engine
from .tenancy import sql

pytestmark = needs_db
T0 = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
SECRET = "ops" + "-signing-" + "0123456789abcdef"


class Posted:
    """Stands in for the webhook POST: records the calls, fails while `fail` is set."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], bytes]] = []
        self.fail = False

    async def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> None:
        if self.fail:
            raise RuntimeError("the webhook answered HTTP 502")
        self.calls.append((url, headers, body))

    def payloads(self) -> list[dict[str, Any]]:
        return [json.loads(body) for _, _, body in self.calls]


@pytest.fixture
def owner() -> Iterator[Engine]:
    assert DB_URL
    upgrade(DB_URL)
    engine = owner_engine()
    sql(engine, "DELETE FROM uptime_state")
    yield engine
    sql(engine, "DELETE FROM uptime_state")
    engine.dispose()


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> Posted:
    recorder = Posted()
    monkeypatch.setattr(uptime, "_post_webhook", recorder)
    return recorder


def settings_for(**overrides: Any) -> Settings:
    assert DB_URL
    values: dict[str, Any] = {
        "database_url": DB_URL,
        "commit": "test",
        "public_url": "https://sahifa.example.org",
        "ops_webhook": "https://hooks.example.org/ops",
        "ops_secret": SECRET,
        "uptime_failures": 3,
        "uptime_interval_minutes": 5,
    }
    values.update(overrides)
    return Settings(**values)


def database() -> Database:
    assert DB_URL
    return Database(DB_URL)


def fake_probe(result: bool, detail: str = "healthz answered HTTP 503") -> tuple[Any, list[str]]:
    calls: list[str] = []

    async def probe(public_url: str) -> tuple[bool, str]:
        calls.append(public_url)
        return result, detail

    return probe, calls


async def test_a_failing_probe_alerts_once_at_the_threshold(owner: Engine, posted: Posted) -> None:
    db = database()
    settings = settings_for()
    probe, _calls = fake_probe(False)
    try:
        for k in range(3):
            run = await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=probe)
            assert run.checked and run.ok is False
        assert run.alerts == 1 and len(posted.calls) == 1
        payload = posted.payloads()[0]
        assert payload["event"] == "uptime_down" and payload["failures"] == 3
        assert payload["detail"] == "healthz answered HTTP 503"
        assert payload["since"] == T0.isoformat()
        assert payload["link"] == "https://sahifa.example.org"
        url, headers, body = posted.calls[0]
        assert url == "https://hooks.example.org/ops"
        assert headers["X-Sahifa-Event"] == "uptime_down"
        assert headers["User-Agent"] == "sahifa-ops/test"
        expected = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        assert headers["X-Sahifa-Signature"] == expected
        # Further failures do not alert again.
        run = await check_uptime(db.system, settings, now=T0 + timedelta(minutes=24), probe_fn=probe)
        assert run.alerts == 0 and len(posted.calls) == 1
        row = sql(owner, "SELECT consecutive_failures, alerted_at IS NOT NULL, down_since FROM uptime_state")
        assert row[0][0] == 4 and row[0][1] is True and row[0][2] == T0
    finally:
        await db.dispose()


async def test_recovery_alerts_once_and_clears(owner: Engine, posted: Posted) -> None:
    db = database()
    settings = settings_for()
    failing, _ = fake_probe(False)
    healthy, _ = fake_probe(True, "ok")
    try:
        for k in range(3):
            await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=failing)
        assert len(posted.calls) == 1
        t_ok = T0 + timedelta(minutes=18)
        run = await check_uptime(db.system, settings, now=t_ok, probe_fn=healthy)
        assert run.checked and run.ok is True and run.alerts == 1
        assert posted.payloads()[1]["event"] == "uptime_recovered"
        assert posted.payloads()[1]["since"] == T0.isoformat()
        # The recovered webhook names the outage's last failure, not the healthy probe's "ok".
        assert posted.payloads()[1]["detail"] == "healthz answered HTTP 503"
        row = sql(owner, "SELECT consecutive_failures, alerted_at, down_since, detail FROM uptime_state")
        assert row[0] == (0, None, None, None)
        assert sql(owner, "SELECT last_ok_at FROM uptime_state")[0][0] == t_ok
        # Nothing more while healthy.
        run = await check_uptime(db.system, settings, now=t_ok + timedelta(minutes=6), probe_fn=healthy)
        assert run.alerts == 0 and len(posted.calls) == 2
    finally:
        await db.dispose()


async def test_a_failed_send_is_retried_at_the_next_probe(owner: Engine, posted: Posted) -> None:
    db = database()
    settings = settings_for()
    probe, _ = fake_probe(False)
    posted.fail = True
    try:
        for k in range(3):
            run = await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=probe)
            assert run.alerts == 0
        row = sql(owner, "SELECT consecutive_failures, alerted_at FROM uptime_state")
        assert row[0][0] == 3 and row[0][1] is None
        posted.fail = False
        run = await check_uptime(db.system, settings, now=T0 + timedelta(minutes=18), probe_fn=probe)
        assert run.alerts == 1 and len(posted.calls) == 1
        assert posted.payloads()[0]["event"] == "uptime_down"
        assert sql(owner, "SELECT alerted_at IS NOT NULL FROM uptime_state")[0][0] is True
    finally:
        await db.dispose()


async def test_the_interval_skips_a_check(owner: Engine, posted: Posted) -> None:
    db = database()
    settings = settings_for()
    probe, calls = fake_probe(True, "ok")
    try:
        first = await check_uptime(db.system, settings, now=T0, probe_fn=probe)
        assert first.checked and len(calls) == 1
        early = await check_uptime(db.system, settings, now=T0 + timedelta(minutes=2), probe_fn=probe)
        assert not early.checked and len(calls) == 1
        due = await check_uptime(db.system, settings, now=T0 + timedelta(minutes=5), probe_fn=probe)
        assert due.checked and len(calls) == 2
    finally:
        await db.dispose()


async def test_a_tick_that_wakes_early_still_probes(owner: Engine, posted: Posted) -> None:
    """Ticks wake a little late, by different amounts: one up to 30 s early counts; a tick a
    full minute early still skips."""
    db = database()
    settings = settings_for()
    probe, calls = fake_probe(True, "ok")
    try:
        first = await check_uptime(db.system, settings, now=T0, probe_fn=probe)
        assert first.checked and len(calls) == 1
        jitter = await check_uptime(
            db.system, settings, now=T0 + timedelta(minutes=5, seconds=-30), probe_fn=probe
        )
        assert jitter.checked and len(calls) == 2
        early = await check_uptime(db.system, settings, now=T0 + timedelta(minutes=8), probe_fn=probe)
        assert not early.checked and len(calls) == 2
    finally:
        await db.dispose()


async def test_no_webhook_or_no_public_url_does_nothing(owner: Engine, posted: Posted) -> None:
    db = database()
    probe, calls = fake_probe(False)
    try:
        for settings in (
            settings_for(ops_webhook=None),
            settings_for(public_url=None),
        ):
            run = await check_uptime(db.system, settings, now=T0, probe_fn=probe)
            assert not run.checked and not calls
        assert sql(owner, "SELECT count(*) FROM uptime_state")[0][0] == 0
        assert not posted.calls
    finally:
        await db.dispose()


async def test_a_basic_auth_gated_install_probes_nothing(owner: Engine, posted: Posted) -> None:
    """The gate hides /healthz behind basic auth (spec 021, ADR-0021): no probe, no false down."""
    db = database()
    settings = settings_for(access_gate="basic-auth-at-proxy")
    probe, calls = fake_probe(False)
    try:
        for k in range(4):
            run = await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=probe)
            assert not run.checked and run.alerts == 0
        assert not calls
        assert sql(owner, "SELECT count(*) FROM uptime_state")[0][0] == 0
        assert not posted.calls
    finally:
        await db.dispose()


async def test_the_webhook_is_unsigned_without_a_secret(owner: Engine, posted: Posted) -> None:
    db = database()
    settings = settings_for(ops_secret=None)
    probe, _ = fake_probe(False)
    try:
        for k in range(3):
            await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=probe)
        assert len(posted.calls) == 1
        assert "X-Sahifa-Signature" not in posted.calls[0][1]
    finally:
        await db.dispose()


async def test_a_pending_down_is_sent_before_recovery_on_a_healthy_probe(
    owner: Engine, posted: Posted
) -> None:
    db = database()
    settings = settings_for()
    failing, _ = fake_probe(False)
    healthy, _ = fake_probe(True, "ok")
    posted.fail = True
    try:
        for k in range(3):
            await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=failing)
        row = sql(owner, "SELECT down_owed, alerted_at FROM uptime_state")
        assert row[0] == (True, None)
        posted.fail = False
        t_ok = T0 + timedelta(minutes=18)
        run = await check_uptime(db.system, settings, now=t_ok, probe_fn=healthy)
        assert run.checked and run.alerts == 2
        assert [p["event"] for p in posted.payloads()] == ["uptime_down", "uptime_recovered"]
        down, recovered = posted.payloads()
        assert down["failures"] == 3 and down["since"] == T0.isoformat()
        assert down["detail"] == "healthz answered HTTP 503"
        assert recovered["failures"] == 3 and recovered["since"] == T0.isoformat()
        row = sql(
            owner,
            "SELECT consecutive_failures, alerted_at, down_since, detail, down_owed, alert_failures"
            " FROM uptime_state",
        )
        assert row[0] == (0, None, None, None, False, None)
    finally:
        await db.dispose()


async def test_a_failed_recovery_keeps_the_failure_count(owner: Engine, posted: Posted) -> None:
    db = database()
    settings = settings_for()
    failing, _ = fake_probe(False)
    healthy, _ = fake_probe(True, "ok")
    try:
        for k in range(3):
            await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=failing)
        assert len(posted.calls) == 1
        posted.fail = True
        t_ok = T0 + timedelta(minutes=18)
        run = await check_uptime(db.system, settings, now=t_ok, probe_fn=healthy)
        assert run.alerts == 0
        row = sql(owner, "SELECT consecutive_failures, alerted_at IS NOT NULL, down_since FROM uptime_state")
        assert row[0] == (0, True, T0)
        posted.fail = False
        run = await check_uptime(db.system, settings, now=t_ok + timedelta(minutes=6), probe_fn=healthy)
        assert run.alerts == 1
        payload = posted.payloads()[1]
        assert payload["event"] == "uptime_recovered"
        assert payload["failures"] == 3 and payload["since"] == T0.isoformat()
    finally:
        await db.dispose()


async def test_a_healthy_probe_before_the_threshold_clears_the_streak(owner: Engine, posted: Posted) -> None:
    db = database()
    settings = settings_for()
    failing, _ = fake_probe(False)
    healthy, _ = fake_probe(True, "ok")
    try:
        for k in range(2):
            await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=failing)
        row = sql(owner, "SELECT consecutive_failures, down_since FROM uptime_state")
        assert row[0] == (2, T0)
        await check_uptime(db.system, settings, now=T0 + timedelta(minutes=12), probe_fn=healthy)
        row = sql(owner, "SELECT consecutive_failures, down_since, detail FROM uptime_state")
        assert row[0] == (0, None, None)
        assert not posted.calls
        start = T0 + timedelta(minutes=18)
        for k in range(3):
            await check_uptime(db.system, settings, now=start + timedelta(minutes=6 * k), probe_fn=failing)
        payload = posted.payloads()[0]
        assert payload["event"] == "uptime_down"
        assert payload["failures"] == 3 and payload["since"] == start.isoformat()
    finally:
        await db.dispose()


async def test_concurrent_checks_probe_once_and_alert_once(owner: Engine, posted: Posted) -> None:
    db = database()
    settings = settings_for()
    probe, calls = fake_probe(False)
    try:
        for k in range(2):
            await check_uptime(db.system, settings, now=T0 + timedelta(minutes=6 * k), probe_fn=probe)
        due = T0 + timedelta(minutes=18)
        runs = await asyncio.gather(
            check_uptime(db.system, settings, now=due, probe_fn=probe),
            check_uptime(db.system, settings, now=due, probe_fn=probe),
        )
        assert sum(r.checked for r in runs) == 1
        assert len(calls) == 3
        assert len(posted.calls) == 1
        assert posted.payloads()[0]["event"] == "uptime_down"
    finally:
        await db.dispose()

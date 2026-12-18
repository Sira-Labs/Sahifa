"""Alerts with the database (spec 035): channels, the outbox a scan writes, and delivery.

The scan tests use the faulty shop: its findings open on the first scan, recur on an unchanged
rescan and reopen when a fixed column breaks again. Delivery is tested with the senders
monkeypatched, so no mail leaves the test and no webhook is called.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import shutil
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sahifa_core.synth import write_shop
from sqlalchemy import select
from sqlalchemy.engine import Engine

from sahifa import main
from sahifa.db import WORKSPACES, Database
from sahifa.db.migrate import upgrade
from sahifa.db.models import AlertChannel, AlertDelivery, Connection, Scan
from sahifa.services import alerts
from sahifa.services.alerts import deliver_pending, queue_alerts
from sahifa.settings import Settings

from .conftest import DB_URL, needs_db, owner_engine
from .tenancy import make_workspace
from .test_checks import connect, scan, sql

pytestmark = needs_db
VAT = "sah.semantic_format:invoices:vat_id"


@pytest.fixture
def owner() -> Iterator[Engine]:
    """A direct connection for setup, for reading the tables and for cleaning up."""
    assert DB_URL
    upgrade(DB_URL)
    engine = owner_engine()
    yield engine
    engine.dispose()


def default_workspace(owner: Engine) -> str:
    return str(sql(owner, "SELECT id FROM workspaces WHERE is_default")[0][0])


def set_vat_ids(path: Path, old: str, new: str) -> int:
    """Replace every invoice VAT ID equal to `old`; returns how many changed."""
    with path.open(newline="", encoding="utf-8") as f:
        data = list(csv.reader(f))
    column = data[0].index("vat_id")
    changed = 0
    for row in data[1:]:
        if row[column] == old:
            row[column], changed = new, changed + 1
    with path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(data)
    return changed


def count_deliveries(owner: Engine, channel: str, event: str | None = None) -> int:
    if event is None:
        rows = sql(owner, "SELECT count(*) FROM alert_deliveries WHERE channel_id = :c", c=channel)
    else:
        rows = sql(
            owner,
            "SELECT count(*) FROM alert_deliveries WHERE channel_id = :c AND event = :e",
            c=channel,
            e=event,
        )
    return int(rows[0][0])


def findings_rows(owner: Engine, connection: str) -> int:
    """How many findings rows the connection's checks have (one per check ever opened)."""
    rows = sql(
        owner,
        "SELECT count(*) FROM findings WHERE check_id IN"
        " (SELECT k.id FROM checks k JOIN assets a ON a.id = k.asset_id WHERE a.connection_id = :c)",
        c=connection,
    )
    return int(rows[0][0])


def remove_connection_rows(owner: Engine, workspace: str, connection: str) -> None:
    """Delete the findings, connection (with its scans and deliveries) a test created."""
    sql(
        owner,
        "DELETE FROM findings WHERE workspace_id = :w AND check_id IN"
        " (SELECT k.id FROM checks k JOIN assets a ON a.id = k.asset_id WHERE a.connection_id = :c)",
        w=workspace,
        c=connection,
    )
    sql(owner, "DELETE FROM connections WHERE id = :c", c=connection)


async def test_scan_alerts_once_per_change(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_shop(tmp_path / "shop", rows=1000)

    # The inline delivery loop starts at the next minute boundary; this test delivers itself.
    async def no_delivery(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(main, "deliver_pending", no_delivery)
    workspace = default_workspace(owner)
    created = await client.post(
        "/api/alerts/channels",
        json={"kind": "email", "target": "ops@example.org", "workspace_id": workspace},
    )
    assert created.status_code == 201, created.text
    channel = created.json()
    assert channel["kind"] == "email" and channel["enabled"] is True and channel["secret_ref"] is None
    # The same target twice in one workspace is a conflict, not a second alert per change.
    duplicate = await client.post(
        "/api/alerts/channels",
        json={"kind": "email", "target": "ops@example.org", "workspace_id": workspace},
    )
    assert duplicate.status_code == 409
    assert (
        sql(
            owner,
            "SELECT count(*) FROM audit_events WHERE action = 'alert_channel.created' AND object_id = :c",
            c=channel["id"],
        )[0][0]
        == 1
    )

    cid = await connect(client, monkeypatch, tmp_path / "shop")
    try:
        first = await scan(client, cid)
        findings = len(first["findings"])
        assert findings > 0
        # One alert per finding that opened, none for the scan itself.
        assert count_deliveries(owner, channel["id"]) == findings
        assert count_deliveries(owner, channel["id"], "finding_opened") == findings
        keys = sql(
            owner,
            "SELECT count(DISTINCT dedupe_key), bool_and(dedupe_key LIKE 'finding:%:opened:1')"
            " FROM alert_deliveries WHERE channel_id = :c",
            c=channel["id"],
        )[0]
        assert tuple(keys) == (findings, True)
        payload = sql(
            owner,
            "SELECT payload FROM alert_deliveries WHERE channel_id = :c LIMIT 1",
            c=channel["id"],
        )[0][0]
        assert payload["event"] == "finding_opened" and payload["connection"]["name"]
        assert payload["finding"]["summary"] and "examples" not in payload["finding"]

        # A rescan of unchanged data recurs the findings: no alert again.
        await scan(client, cid)
        assert count_deliveries(owner, channel["id"]) == findings

        # Delivery: each pending alert is sent once; a second run has nothing to do.
        sent: list[tuple[str, str, str]] = []

        def fake_email(settings: Settings, target: str, subject: str, text: str) -> None:
            sent.append((target, subject, text))

        monkeypatch.setattr(alerts, "_send_email", fake_email)
        settings = Settings(database_url=DB_URL, data_dir=tmp_path, commit="test")
        db = Database(DB_URL)
        try:
            run = await deliver_pending(db.system, settings)
            assert (run.sent, run.failed, run.gave_up) == (findings, 0, 0)
            assert len(sent) == findings
            assert all(
                target == "ops@example.org" and subject.startswith("Sahifa: ") for target, subject, _ in sent
            )
            assert all("Sahifa: new finding on" in subject for _, subject, _ in sent)
            assert (await deliver_pending(db.system, settings)).sent == 0
        finally:
            await db.dispose()
        listed = await client.get("/api/alerts/deliveries", params={"channel_id": channel["id"]})
        assert listed.status_code == 200
        items = listed.json()["items"]
        assert len(items) == findings and {d["status"] for d in items} == {"sent"}
        assert all(d["attempts"] == 1 and d["sent_at"] for d in items)

        # Fixed: the finding resolves itself; resolving is no alert. (The new VAT spelling opens
        # other findings of the semantic check, each with its own alert: the opened count follows
        # the findings rows the connection has, not the count of the first scan.)
        invoices = tmp_path / "shop" / "invoices.csv"
        original = tmp_path / "shop" / "invoices.orig.csv"
        shutil.copy(invoices, original)
        assert set_vat_ids(invoices, "DE12345", "DE123456789") == 4
        third = await scan(client, cid)
        assert VAT not in {f["check_id"] for f in third["findings"]}
        assert count_deliveries(owner, channel["id"], "finding_opened") == findings_rows(owner, cid)
        assert count_deliveries(owner, channel["id"], "finding_reopened") == 0

        # Broken again: the same finding reopens, and that is one new alert.
        shutil.copy(original, invoices)
        fourth = await scan(client, cid)
        assert VAT in {f["check_id"] for f in fourth["findings"]}
        assert count_deliveries(owner, channel["id"], "finding_reopened") == 1
        event, finding_id, key, reopened = sql(
            owner,
            "SELECT event, finding_id, dedupe_key, payload FROM alert_deliveries"
            " WHERE channel_id = :c AND event = 'finding_reopened'",
            c=channel["id"],
        )[0]
        assert event == "finding_reopened"
        assert key.startswith(f"finding:{finding_id}:reopened:")
        assert reopened["finding"]["check"] == VAT and reopened["finding"]["summary"]

        # Switched off, the channel gets nothing more: fix and break the VAT IDs again.
        off = await client.patch(f"/api/alerts/channels/{channel['id']}", json={"enabled": False})
        assert off.status_code == 200 and off.json()["enabled"] is False
        assert set_vat_ids(invoices, "DE12345", "DE123456789") == 4
        await scan(client, cid)
        shutil.copy(original, invoices)
        await scan(client, cid)
        assert count_deliveries(owner, channel["id"], "finding_reopened") == 1
    finally:
        sql(owner, "DELETE FROM alert_channels WHERE id = :c", c=channel["id"])
        remove_connection_rows(owner, workspace, cid)


async def test_score_drop_queues_one_alert_beyond_the_interval(owner: Engine) -> None:
    workspace = default_workspace(owner)
    channel = str(uuid.uuid4())
    connection = str(uuid.uuid4())
    scan_one, scan_two = str(uuid.uuid4()), str(uuid.uuid4())
    sql(
        owner,
        "INSERT INTO alert_channels (id, workspace_id, kind, target, created_by)"
        " VALUES (:id, :ws, 'webhook', 'https://hooks.example.org/sahifa', 'test')",
        id=channel,
        ws=workspace,
    )
    sql(
        owner,
        "INSERT INTO connections (id, name, kind, workspace_id) VALUES (:id, :n, 'duckdb', :ws)",
        id=connection,
        n=f"alerts-{connection[:8]}",
        ws=workspace,
    )
    sql(
        owner,
        "INSERT INTO scans (id, connection_id, sample_rows, status, score)"
        ' VALUES (:id, :c, 0, \'succeeded\', \'{"overall": 70, "low": 67, "high": 73}\'::jsonb)',
        id=scan_one,
        c=connection,
    )
    sql(
        owner,
        "INSERT INTO scans (id, connection_id, sample_rows, status) VALUES (:id, :c, 0, 'succeeded')",
        id=scan_two,
        c=connection,
    )
    db = Database(DB_URL)
    try:
        async with db.system() as s:
            scan_row = await s.get(Scan, uuid.UUID(scan_one))
            conn_row = await s.get(Connection, uuid.UUID(connection))
            assert scan_row is not None and conn_row is not None
            fresh = {"overall": 70.0, "low": 67.0, "high": 73.0}
            previous = {"overall": 90.0, "low": 88.0, "high": 92.0}
            n = await queue_alerts(
                s,
                scan=scan_row,
                connection=conn_row,
                changes=[],
                score=fresh,
                previous_score=previous,
                public_url="https://sahifa.test",
            )
            await s.commit()
            assert n == 1
            # The same change written again (a second delivery attempt of the same scan): no-op.
            again = await queue_alerts(
                s,
                scan=scan_row,
                connection=conn_row,
                changes=[],
                score=fresh,
                previous_score=previous,
                public_url="https://sahifa.test",
            )
            await s.commit()
            assert again == 0

            # The new interval reaches the previous score: not a drop, no alert.
            scan_row = await s.get(Scan, uuid.UUID(scan_two))
            assert scan_row is not None
            n2 = await queue_alerts(
                s,
                scan=scan_row,
                connection=conn_row,
                changes=[],
                score={"overall": 82.0, "low": 79.0, "high": 90.0},
                previous_score=previous,
                public_url=None,
            )
            await s.commit()
            assert n2 == 0

        rows = sql(
            owner,
            "SELECT event, dedupe_key, finding_id, status, payload FROM alert_deliveries"
            " WHERE channel_id = :c",
            c=channel,
        )
        assert len(rows) == 1
        event, key, finding_id, status, payload = rows[0]
        assert event == "score_drop" and key == f"score:{scan_one}" and finding_id is None
        assert status == "pending"
        assert payload["score"]["before"] == 90.0 and payload["score"]["after"] == 70.0
        assert payload["link"] == f"https://sahifa.test/scans/{scan_one}"
    finally:
        await db.dispose()
        sql(owner, "DELETE FROM alert_channels WHERE id = :c", c=channel)
        sql(owner, "DELETE FROM connections WHERE id = :c", c=connection)


def alert_world(
    owner: Engine,
    workspace: str | None = None,
    *,
    kind: str = "webhook",
    target: str | None = None,
    secret_ref: str | None = "SAHIFA_ALERT_TEST_SECRET",
) -> dict[str, str]:
    """A channel, connection, scan and one pending delivery, written directly."""
    workspace = workspace or default_workspace(owner)
    ids = {name: str(uuid.uuid4()) for name in ("channel", "connection", "scan", "delivery")}
    target = target or ("https://hooks.example.org/sahifa" if kind == "webhook" else "ops@example.org")
    payload = {
        "event": "finding_opened",
        "connection": {"id": ids["connection"], "name": "shop", "kind": "duckdb"},
        "scan_id": ids["scan"],
        "finding": {"id": str(uuid.uuid4()), "check": "sah.not_blank:orders:email", "summary": "3 rows"},
        "link": None,
    }
    sql(
        owner,
        "INSERT INTO alert_channels (id, workspace_id, kind, target, secret_ref, created_by)"
        " VALUES (:id, :ws, :kind, :target, :ref, 'test')",
        id=ids["channel"],
        ws=workspace,
        kind=kind,
        target=target,
        ref=secret_ref if kind == "webhook" else None,
    )
    sql(
        owner,
        "INSERT INTO connections (id, name, kind, workspace_id) VALUES (:id, :n, 'duckdb', :ws)",
        id=ids["connection"],
        n=f"alerts-{ids['connection'][:8]}",
        ws=workspace,
    )
    sql(
        owner,
        "INSERT INTO scans (id, connection_id, sample_rows, status) VALUES (:id, :c, 0, 'succeeded')",
        id=ids["scan"],
        c=ids["connection"],
    )
    sql(
        owner,
        "INSERT INTO alert_deliveries (id, channel_id, scan_id, event, dedupe_key, payload)"
        " VALUES (:id, :channel, :scan, 'finding_opened', :key, CAST(:payload AS jsonb))",
        id=ids["delivery"],
        channel=ids["channel"],
        scan=ids["scan"],
        key=f"finding:{payload['finding']['id']}:opened:1",
        payload=json.dumps(payload),
    )
    return ids


def drop_alert_world(owner: Engine, ids: dict[str, str]) -> None:
    sql(owner, "DELETE FROM alert_channels WHERE id = :c", c=ids["channel"])
    sql(owner, "DELETE FROM connections WHERE id = :c", c=ids["connection"])


async def test_failed_delivery_is_retried_then_failed(
    owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = alert_world(owner)
    monkeypatch.setenv("SAHIFA_ALERT_TEST_SECRET", "s3cret-value")
    settings = Settings(
        database_url=DB_URL, data_dir=tmp_path, commit="test", alert_attempts=3, alert_retry_minutes=5
    )
    calls: list[str] = []

    async def broken(url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> None:
        calls.append(url)
        raise RuntimeError("connection refused")

    monkeypatch.setattr(alerts, "_post_webhook", broken)
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    db = Database(DB_URL)
    try:
        first = await deliver_pending(db.system, settings, now=t0)
        assert (first.sent, first.failed, first.gave_up) == (0, 1, 0)
        row = sql(
            owner,
            "SELECT status, attempts, error, sent_at, last_attempt_at FROM alert_deliveries WHERE id = :d",
            d=ids["delivery"],
        )[0]
        assert row[0] == "pending" and row[1] == 1 and "connection refused" in row[2]
        assert row[3] is None and row[4] is not None

        # Before the retry interval nothing is sent again.
        early = await deliver_pending(db.system, settings, now=t0 + timedelta(minutes=1))
        assert (early.sent, early.failed, early.gave_up) == (0, 0, 0)
        assert len(calls) == 1

        second = await deliver_pending(db.system, settings, now=t0 + timedelta(minutes=6))
        assert (second.failed, second.gave_up) == (1, 0)
        assert sql(owner, "SELECT status, attempts FROM alert_deliveries WHERE id = :d", d=ids["delivery"])[
            0
        ] == (
            "pending",
            2,
        )

        third = await deliver_pending(db.system, settings, now=t0 + timedelta(minutes=12))
        assert (third.failed, third.gave_up) == (1, 1)
        assert sql(owner, "SELECT status, attempts FROM alert_deliveries WHERE id = :d", d=ids["delivery"])[
            0
        ] == (
            "failed",
            3,
        )
        assert (await deliver_pending(db.system, settings, now=t0 + timedelta(hours=1))).failed == 0
        assert len(calls) == 3
    finally:
        await db.dispose()
        drop_alert_world(owner, ids)


async def test_webhook_delivery_is_signed_and_marked_sent(
    owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = alert_world(owner)
    monkeypatch.setenv("SAHIFA_ALERT_TEST_SECRET", "s3cret-value")
    calls: list[tuple[str, dict[str, str], bytes]] = []

    async def ok(url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> None:
        calls.append((url, headers, body))

    monkeypatch.setattr(alerts, "_post_webhook", ok)
    settings = Settings(database_url=DB_URL, data_dir=tmp_path, commit="test")
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    db = Database(DB_URL)
    try:
        run = await deliver_pending(db.system, settings, now=t0)
        assert (run.sent, run.failed, run.gave_up) == (1, 0, 0)
        assert (await deliver_pending(db.system, settings, now=t0 + timedelta(minutes=1))).sent == 0
    finally:
        await db.dispose()
    assert len(calls) == 1
    url, headers, body = calls[0]
    assert url == "https://hooks.example.org/sahifa"
    assert headers["X-Sahifa-Event"] == "finding_opened"
    assert headers["X-Sahifa-Delivery"] == ids["delivery"]
    expected = "sha256=" + hmac.new(b"s3cret-value", body, hashlib.sha256).hexdigest()
    assert headers["X-Sahifa-Signature"] == expected
    assert json.loads(body)["event"] == "finding_opened"
    row = sql(
        owner,
        "SELECT status, attempts, sent_at, error FROM alert_deliveries WHERE id = :d",
        d=ids["delivery"],
    )[0]
    assert row[0] == "sent" and row[1] == 1 and row[2] is not None and row[3] is None
    drop_alert_world(owner, ids)


async def test_channel_routes_validate_and_are_audited(
    client: AsyncClient, owner: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = default_workspace(owner)
    monkeypatch.delenv("SAHIFA_ALERT_TEST_SECRET", raising=False)
    bad_bodies: list[dict[str, Any]] = [
        {"kind": "email", "target": "not-an-address", "workspace_id": workspace},
        {"kind": "webhook", "target": "http://127.0.0.1:9000/hook", "workspace_id": workspace},
        {
            "kind": "webhook",
            "target": "https://hooks.example.org/x",
            "secret_ref": "NOT_ALERT",
            "workspace_id": workspace,
        },
        {
            "kind": "email",
            "target": "ops@example.org",
            "secret_ref": "SAHIFA_ALERT_TEST_SECRET",
            "workspace_id": workspace,
        },
    ]
    for body in bad_bodies:
        response = await client.post("/api/alerts/channels", json=body)
        assert response.status_code == 422, (body, response.text)
    missing = await client.post(
        "/api/alerts/channels",
        json={
            "kind": "webhook",
            "target": "https://hooks.example.org/x",
            "secret_ref": "SAHIFA_ALERT_TEST_SECRET",
            "workspace_id": workspace,
        },
    )
    assert missing.status_code == 422 and "not set" in missing.json()["detail"]

    monkeypatch.setenv("SAHIFA_ALERT_TEST_SECRET", "s3cret-value")
    created = await client.post(
        "/api/alerts/channels",
        json={
            "kind": "webhook",
            "target": "https://hooks.example.org/x",
            "secret_ref": "SAHIFA_ALERT_TEST_SECRET",
            "workspace_id": workspace,
        },
    )
    assert created.status_code == 201, created.text
    channel = created.json()
    assert channel["secret_ref"] == "SAHIFA_ALERT_TEST_SECRET"
    assert "s3cret-value" not in json.dumps(channel)
    listed = await client.get("/api/alerts/channels", params={"workspace_id": workspace})
    assert channel["id"] in {c["id"] for c in listed.json()["items"]}
    patched = await client.patch(f"/api/alerts/channels/{channel['id']}", json={"enabled": False})
    assert patched.status_code == 200 and patched.json()["enabled"] is False
    assert (await client.delete(f"/api/alerts/channels/{channel['id']}")).status_code == 204
    assert (
        await client.patch(f"/api/alerts/channels/{channel['id']}", json={"enabled": True})
    ).status_code == 404
    actions = [
        row[0]
        for row in sql(
            owner, "SELECT action FROM audit_events WHERE object_id = :c ORDER BY at", c=channel["id"]
        )
    ]
    assert actions == ["alert_channel.created", "alert_channel.updated", "alert_channel.deleted"]


async def test_alert_tables_are_scoped_by_workspace(owner: Engine) -> None:
    """Row-level security of spec 035: a request session sees its workspaces' channels and
    deliveries only; the two tables are not among the twelve of tests/tenancy.TABLES, so their
    scope is asserted here."""
    a, b = make_workspace(owner), make_workspace(owner)
    worlds = {ws: alert_world(owner, ws) for ws in (a, b)}
    db = Database(DB_URL)
    try:
        async with db.sessions() as s:
            s.info[WORKSPACES] = (uuid.UUID(a),)
            channels = set((await s.scalars(select(AlertChannel.id))).all())
            deliveries = set((await s.scalars(select(AlertDelivery.id))).all())
        assert channels == {uuid.UUID(worlds[a]["channel"])}
        assert deliveries == {uuid.UUID(worlds[a]["delivery"])}
        # With both workspaces in scope a session sees both: the filter, not an empty table.
        async with db.sessions() as s:
            s.info[WORKSPACES] = (uuid.UUID(a), uuid.UUID(b))
            assert len((await s.scalars(select(AlertChannel.id))).all()) == 2
            assert len((await s.scalars(select(AlertDelivery.id))).all()) == 2
    finally:
        await db.dispose()
        for ws in (a, b):
            sql(owner, "DELETE FROM findings WHERE workspace_id = :w", w=ws)
            sql(owner, "DELETE FROM connections WHERE workspace_id = :w", w=ws)
            sql(owner, "DELETE FROM workspaces WHERE id = :w", w=ws)


async def test_pending_delivery_of_a_disabled_channel_or_past_the_limit_is_failed(
    owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(database_url=DB_URL, data_dir=tmp_path, commit="test", alert_attempts=2)
    disabled = alert_world(owner, target="https://hooks.example.org/off")
    lowered = alert_world(owner, target="https://hooks.example.org/limit")
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    try:
        sql(owner, "UPDATE alert_channels SET enabled = false WHERE id = :c", c=disabled["channel"])
        sql(
            owner,
            "UPDATE alert_deliveries SET attempts = 2, last_attempt_at = :t WHERE id = :d",
            t=t0 - timedelta(minutes=10),
            d=lowered["delivery"],
        )
        sent: list[str] = []

        async def ok(url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> None:
            sent.append(url)

        monkeypatch.setenv("SAHIFA_ALERT_TEST_SECRET", "s3cret-value")
        monkeypatch.setattr(alerts, "_post_webhook", ok)
        db = Database(DB_URL)
        try:
            run = await deliver_pending(db.system, settings, now=t0)
        finally:
            await db.dispose()
        assert sent == []
        assert (run.sent, run.failed, run.gave_up) == (0, 0, 2)
        off = sql(
            owner,
            "SELECT status, error, attempts FROM alert_deliveries WHERE id = :d",
            d=disabled["delivery"],
        )[0]
        assert off[0] == "failed" and "disabled" in off[1] and off[2] == 0
        lim = sql(
            owner,
            "SELECT status, error, attempts FROM alert_deliveries WHERE id = :d",
            d=lowered["delivery"],
        )[0]
        assert lim[0] == "failed" and "limit" in lim[1] and lim[2] == 2
    finally:
        drop_alert_world(owner, disabled)
        drop_alert_world(owner, lowered)


async def test_deliveries_list_filters_by_channel(client: AsyncClient, owner: Engine) -> None:
    first = alert_world(owner, target="https://hooks.example.org/first")
    second = alert_world(owner, target="https://hooks.example.org/second")
    try:
        only_first = await client.get("/api/alerts/deliveries", params={"channel_id": first["channel"]})
        assert only_first.status_code == 200
        assert [d["id"] for d in only_first.json()["items"]] == [first["delivery"]]
        only_second = await client.get("/api/alerts/deliveries", params={"channel_id": second["channel"]})
        assert [d["id"] for d in only_second.json()["items"]] == [second["delivery"]]
        everything = await client.get("/api/alerts/deliveries")
        assert everything.status_code == 200
        ids = {d["id"] for d in everything.json()["items"]}
        assert {first["delivery"], second["delivery"]} <= ids
    finally:
        drop_alert_world(owner, first)
        drop_alert_world(owner, second)

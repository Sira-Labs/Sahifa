"""Custom checks over the API: written, edited and run by a scan (spec 034)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.engine import Engine

from .conftest import needs_db
from .test_checks import act, check_by_key, make_asset, make_check, make_connection, scan, sql
from .test_checks import owner as owner  # the fixture
from .test_contracts import shop

pytestmark = needs_db

ORPHANS = "customer_id is not null and not exists (select 1 from customers c where c.id = customer_id)"


async def write(client: AsyncClient, aid: str, **body: Any) -> Any:
    return await client.post(f"/api/assets/{aid}/checks", json={"name": "Orders have a customer", **body})


async def test_a_custom_rule_is_written_and_a_scan_runs_it(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid, aid = await shop(client, monkeypatch, tmp_path)
    r = await write(client, aid, sql=ORPHANS, severity="high", dimension="consistency")
    assert r.status_code == 201, r.text
    check = r.json()
    assert (check["type"], check["origin"], check["status"], check["version"]) == (
        "sah.custom_sql",
        "manual",
        "active",
        1,
    )
    assert check["key"] == "sah.custom_sql:orders:Orders have a customer"
    assert check["title"] == "Orders have a customer"
    assert check["params"] == {"name": "Orders have a customer", "sql": ORPHANS}
    assert check["columns"] == ["customer_id"] and check["column"] is None
    events = (await client.get(f"/api/checks/{check['id']}/events")).json()
    assert [(e["action"], e["to_status"]) for e in events] == [("created", "active")]
    assert events[0]["actor"] != "scanner" and events[0]["params_after"] == check["params"]
    entry = sql(owner, "SELECT action, summary FROM audit_events WHERE object_id = :id", id=check["id"])
    assert entry == [("check.create", "Wrote the custom rule “Orders have a customer” on orders")]

    report = await scan(client, cid)
    result = next(c for a in report["assets"] for c in a["checks"] if c["spec"]["id"] == check["key"])
    assert result["failed"] > 0 and "fail the custom rule “Orders have a customer”" in result["summary"]
    assert '"customers" AS "t1"' in result["sql"] and ORPHANS not in result["sql"]
    # The scan kept the rule as it was written.
    after = await check_by_key(client, aid, check["key"])
    assert (after["params"], after["version"], after["status"]) == (check["params"], 1, "active")
    assert after["last_scan_id"] is not None
    findings = (await client.get("/api/findings", params={"asset_id": aid, "limit": 200})).json()["items"]
    mine = [f for f in findings if f["check"]["id"] == check["id"]]
    assert len(mine) == 1 and mine[0]["check"]["title"] == "Orders have a customer"
    assert mine[0]["severity"] == "high"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"sql": "read_text('/etc/passwd') is not null"}, "the function read_text is not on the list"),
        ({"sql": "select * from orders"}, "not a statement"),
        ({"sql": "amount < 0; drop table orders"}, "one condition"),
        ({"sql": "nope > 1"}, "orders has no column nope"),
        ({"sql": "exists (select 1 from secrets)"}, "no table secrets"),
        ({"sql": "exists (select 1 from customers c where c.email = 'ada@example.org')"}, "personal data"),
        ({"sql": ""}, "empty"),
        ({"sql": "amount < 0", "column": "nope"}, "orders has no column nope"),
        ({"sql": "amount < 0", "name": " "}, "needs a name"),
        ({"sql": "amount < 0", "name": "two\nlines"}, "one line"),
        ({"sql": "sum(amount) > 0"}, "SELECT in brackets"),
        ({"sql": "replace(status, 'a', 'b') = 'c'"}, "REPLACE is not on the list"),
    ],
)
async def test_what_the_core_refuses_is_a_422_with_its_reason(
    client: AsyncClient,
    owner: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
    reason: str,
) -> None:
    _, aid = await shop(client, monkeypatch, tmp_path)
    r = await write(client, aid, **body)
    assert r.status_code == 422, r.text
    assert reason in r.json()["detail"]
    assert sql(
        owner, "SELECT count(*) FROM checks WHERE type = 'sah.custom_sql' AND asset_id = :a", a=aid
    ) == [(0,)]


async def test_bad_requests(client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, aid = await shop(client, monkeypatch, tmp_path)
    assert (await write(client, aid, sql="amount < 0", severity="urgent")).status_code == 422
    assert (await write(client, aid, sql="amount < 0", max_fail_ratio=1.5)).status_code == 422
    assert (await write(client, aid, sql="amount < 0", dimension="beauty")).status_code == 422
    missing = "00000000-0000-0000-0000-000000000000"
    assert (await write(client, missing, sql="amount < 0")).status_code == 404
    assert (await write(client, aid, sql="amount < 0")).status_code == 201
    again = await write(client, aid, sql="amount > 5")
    assert again.status_code == 409 and again.json()["detail"] == "name_taken"
    # Another name, and the same name on another table, are other rules.
    assert (await write(client, aid, sql="amount > 5", name="Small amounts")).status_code == 201


async def test_a_table_has_a_limit_of_rules_and_odd_input_is_refused(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sahifa.routers.checks import MAX_RULES

    _, aid = await shop(client, monkeypatch, tmp_path)
    nul = await write(client, aid, sql="amount < 0", column="a\u0000b")
    assert nul.status_code == 422
    hidden = await write(client, aid, sql="amount < 0", name="a\u202eb")
    assert hidden.status_code == 422
    for i in range(MAX_RULES):
        assert (await write(client, aid, sql="amount < 0", name=f"rule {i}")).status_code == 201
    full = await write(client, aid, sql="amount < 0", name="one more")
    assert full.status_code == 422 and "at most" in full.json()["detail"]
    # A retired rule frees its place.
    first = await check_by_key(client, aid, "sah.custom_sql:orders:rule 0")
    retired = await act(client, first, "retire")
    assert (await write(client, aid, sql="amount < 0", name="one more")).status_code == 201
    # Restoring it into the full table is refused like a new rule.
    back = await client.post(f"/api/checks/{retired['id']}/restore", json={"version": retired["version"]})
    assert back.status_code == 422 and "at most" in back.json()["detail"]


async def test_a_rule_is_edited_with_its_version(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid, aid = await shop(client, monkeypatch, tmp_path)
    check = (await write(client, aid, sql="amount < 0")).json()
    url = f"/api/checks/{check['id']}"

    r = await client.patch(url, json={"version": 1, "sql": "amount < 0"})
    assert r.status_code == 200 and r.json()["version"] == 1  # nothing changed

    r = await client.patch(
        url, json={"version": 1, "sql": "quantity < 1", "column": "status", "severity": "critical"}
    )
    assert r.status_code == 200, r.text
    edited = r.json()
    assert (edited["version"], edited["severity"], edited["column"], edited["columns"]) == (
        2,
        "critical",
        "status",
        ["quantity"],
    )
    assert edited["params"] == {"name": check["params"]["name"], "sql": "quantity < 1"}
    assert edited["key"] == check["key"]
    events = (await client.get(f"/api/checks/{check['id']}/events")).json()
    newest = next(e for e in events if e["action"] == "edited")
    assert newest["params_before"]["sql"] == "amount < 0" and newest["params_after"]["sql"] == "quantity < 1"
    assert (newest["params_before"]["severity"], newest["params_after"]["severity"]) == ("medium", "critical")
    assert sql(
        owner, "SELECT action FROM audit_events WHERE object_id = :id ORDER BY at", id=check["id"]
    ) == [
        ("check.create",),
        ("check.edit",),
    ]

    stale = await client.patch(url, json={"version": 1, "sql": "amount < 1"})
    assert stale.status_code == 409 and stale.json()["detail"] == "stale_version"
    refused = await client.patch(url, json={"version": 2, "sql": "pg_sleep(10) is null"})
    assert refused.status_code == 422 and "pg_sleep" in refused.json()["detail"]
    unknown = await client.patch(url, json={"version": 2, "column": "nope"})
    assert unknown.status_code == 422
    cleared = await client.patch(url, json={"version": 2, "column": None})
    assert cleared.status_code == 200 and cleared.json()["column"] is None and cleared.json()["version"] == 3

    # Locked: still the author's to edit. Retired: restore it first.
    locked = await act(client, cleared.json(), "lock")
    r = await client.patch(url, json={"version": locked["version"], "max_fail_ratio": 0.5})
    assert r.status_code == 200 and r.json()["status"] == "locked" and r.json()["max_fail_ratio"] == 0.5
    retired = await act(client, await act(client, r.json(), "unlock"), "retire")
    r = await client.patch(url, json={"version": retired["version"], "sql": "amount < 2"})
    assert r.status_code == 409 and r.json()["detail"] == "invalid_transition"
    # A retired rule is not run.
    report = await scan(client, cid)
    assert not [c for a in report["assets"] for c in a["checks"] if c["spec"]["id"] == check["key"]]


async def test_only_a_custom_rule_is_edited(client: AsyncClient, owner: Engine) -> None:
    aid = make_asset(owner, make_connection(owner), "t")
    generated = make_check(owner, aid, "active")
    r = await client.patch(f"/api/checks/{generated}", json={"version": 1, "sql": "c > 1"})
    assert r.status_code == 422 and "only a custom rule" in r.json()["detail"]
    missing = "00000000-0000-0000-0000-000000000000"
    assert (await client.patch(f"/api/checks/{missing}", json={"version": 1})).status_code == 404


async def test_a_rule_whose_column_is_gone_is_listed_not_run(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid, aid = await shop(client, monkeypatch, tmp_path)
    check = (await write(client, aid, sql="quantity < 1")).json()
    orders = tmp_path / "shop" / "orders.csv"
    orders.write_text(orders.read_text().replace("quantity", "pieces", 1))
    report = await scan(client, cid)
    listed = [
        u["reason"] for a in report["assets"] for u in a["unevaluated"] if u["spec"]["id"] == check["key"]
    ]
    assert listed == ["column_missing"]
    assert all(a["error"] is None for a in report["assets"])

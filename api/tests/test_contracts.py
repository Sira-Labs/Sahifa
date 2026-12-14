"""An asset's ODCS contract over the API: download and import (spec 033)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import AsyncClient
from sahifa_core.synth import write_shop
from sqlalchemy import text
from sqlalchemy.engine import Engine

from .conftest import needs_db
from .test_checks import act, asset_id, check_by_key, connect, scan, sql
from .test_checks import owner as owner  # the fixture

pytestmark = needs_db


async def shop(client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[str, str]:
    """A scanned shop; returns the connection id and the id of `orders`."""
    write_shop(tmp_path / "shop", rows=600)
    cid = await connect(client, monkeypatch, tmp_path / "shop")
    await scan(client, cid)
    return cid, await asset_id(client, cid, "orders")


async def contract_of(client: AsyncClient, aid: str) -> tuple[str, dict[str, Any]]:
    r = await client.get(f"/api/assets/{aid}/contract")
    assert r.status_code == 200, r.text
    return r.text, yaml.safe_load(r.text)


def carried(rule: dict[str, Any]) -> dict[str, Any]:
    if rule["type"] == "custom":
        return dict(rule["implementation"])
    return dict(next(p["value"] for p in rule["customProperties"] if p["property"] == "sahifaCheck"))


async def test_the_contract_is_downloaded_as_yaml(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, aid = await shop(client, monkeypatch, tmp_path)
    r = await client.get(f"/api/assets/{aid}/contract")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/yaml")
    assert r.headers["content-disposition"] == 'attachment; filename="orders.odcs.yaml"'
    doc = yaml.safe_load(r.text)
    assert (doc["apiVersion"], doc["kind"], doc["id"], doc["name"]) == (
        "v3.1.0",
        "DataContract",
        f"sahifa-{aid}",
        "orders",
    )
    (table,) = doc["schema"]
    detail = (await client.get(f"/api/assets/{aid}")).json()
    assert [p["name"] for p in table["properties"]] == [c["name"] for c in detail["columns"]]
    checks = (await client.get("/api/checks", params={"asset_id": aid})).json()
    scoring = sorted(c["type"] for c in checks if c["status"] in ("active", "locked"))
    rules = [r for p in table["properties"] for r in p.get("quality", [])] + table.get("quality", [])
    assert sorted(carried(r)["type"] for r in rules) == scoring and scoring
    assert (await client.get("/api/assets/00000000-0000-0000-0000-000000000000/contract")).status_code == 404


async def test_an_exported_contract_imports_to_the_same_checks(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid, aid = await shop(client, monkeypatch, tmp_path)
    # A baseline a person approved and locked is part of the contract.
    proposed = next(
        c
        for c in (await client.get("/api/checks", params={"asset_id": aid})).json()
        if c["status"] == "proposed"
    )
    locked = await act(client, await act(client, proposed, "approve"), "lock")
    text, doc = await contract_of(client, aid)
    before = {
        c["key"]: c
        for c in (await client.get("/api/checks", params={"asset_id": aid})).json()
        if c["status"] in ("active", "locked")
    }

    first = (await client.post(f"/api/assets/{aid}/contract", content=text)).json()
    assert first == {"created": 0, "updated": len(before), "unchanged": 0, "skipped": []}
    after = {c["key"]: c for c in (await client.get("/api/checks", params={"asset_id": aid})).json()}
    for key, was in before.items():
        now = after[key]
        assert {k: v for k, v in now["params"].items() if k not in ("measured", "age_hours")} == {
            k: v for k, v in was["params"].items() if k not in ("measured", "age_hours")
        }
        assert (now["type"], now["column"], now["severity"], now["max_fail_ratio"]) == (
            was["type"],
            was["column"],
            was["severity"],
            was["max_fail_ratio"],
        )
        assert (now["origin"], now["status"], now["version"]) == ("manual", was["status"], was["version"] + 1)
    assert after[locked["key"]]["status"] == "locked"
    untouched = [c for k, c in after.items() if k not in before]
    assert untouched and all(c["origin"] != "manual" for c in untouched)

    # The same contract again changes nothing, and the contract of the imported checks is the same.
    second = (await client.post(f"/api/assets/{aid}/contract", content=text)).json()
    assert second == {"created": 0, "updated": 0, "unchanged": len(before), "skipped": []}
    assert (await contract_of(client, aid))[1] == doc

    events = (await client.get(f"/api/checks/{after[locked['key']]['id']}/events")).json()
    assert events[0]["action"] == "imported" and (events[0]["from_status"], events[0]["to_status"]) == (
        "locked",
        "locked",
    )
    audits = sql(
        owner,
        "SELECT summary, after FROM audit_events WHERE action = 'contract.import' AND object_id = :a",
        a=aid,
    )
    assert len(audits) == 1 and f"{len(before)} updated" in audits[0][0]

    # A scan keeps the imported checks as they are.
    await scan(client, cid)
    scanned = {c["key"]: c for c in (await client.get("/api/checks", params={"asset_id": aid})).json()}
    for key in before:
        assert scanned[key]["origin"] == "manual" and scanned[key]["version"] == after[key]["version"]
    assert (await contract_of(client, aid))[1] == doc


async def test_a_foreign_contract_creates_and_changes_checks(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, aid = await shop(client, monkeypatch, tmp_path)
    retired = await act(client, await check_by_key(client, aid, "sah.not_null:orders:id"), "retire")
    doc = {
        "apiVersion": "v3.0.2",
        "kind": "DataContract",
        "id": "theirs",
        "version": "2.0.0",
        "status": "active",
        "schema": [
            {
                "name": "orders",
                "properties": [
                    {"name": "id", "required": True},
                    {
                        "name": "status",
                        "quality": [
                            {
                                "metric": "invalidValues",
                                "arguments": {"validValues": ["paid", "open"]},
                                "mustBe": 0,
                            },
                            {
                                "metric": "nullValues",
                                "mustBeLessOrEqualTo": 3,
                                "unit": "percent",
                                "severity": "low",
                            },
                            {"type": "sql", "query": "SELECT 1", "mustBe": 1},
                        ],
                    },
                    {"name": "no_such_column", "unique": True},
                ],
                "quality": [
                    {
                        "type": "custom",
                        "engine": "sahifa",
                        "implementation": {"type": "sah.length", "params": {"min": "1; DROP"}},
                    }
                ],
            }
        ],
    }
    out = (await client.post(f"/api/assets/{aid}/contract", content=yaml.safe_dump(doc))).json()
    assert out["unchanged"] == 0 and out["created"] + out["updated"] == 3
    assert [(s["where"], s["reason"]) for s in out["skipped"]] == [
        ("column status, rule 3", "sql rules are not read yet (custom SQL checks)"),
        ("column no_such_column", "a column the table does not have"),
        ("table, rule 1", "sah.length is a check of one column"),
    ]
    # The contract states no severity for `required`: the check keeps the one it had.
    assert (await check_by_key(client, aid, "sah.not_null:orders:id"))["severity"] == retired["severity"]
    restored = await check_by_key(client, aid, "sah.not_null:orders:id")
    assert (restored["status"], restored["origin"], restored["version"]) == (
        "active",
        "manual",
        retired["version"] + 1,
    )
    accepted = await check_by_key(client, aid, "sah.accepted_values:orders:status")
    assert accepted["params"] == {"values": ["open", "paid"]} and accepted["status"] == "active"
    nulls = await check_by_key(client, aid, "sah.not_null:orders:status")
    assert (nulls["max_fail_ratio"], nulls["severity"], nulls["origin"]) == (0.03, "low", "manual")


@pytest.mark.parametrize(
    ("body", "status", "said"),
    [
        (b"a: &x [1]\nb: *x\n", 422, "aliases"),
        (b"- 1\n", 422, "YAML mapping"),
        (b"kind: Other\n", 422, "kind is not DataContract"),
        (b"kind: DataContract\napiVersion: v2.2.2\n", 422, "only ODCS v3"),
        (
            b"kind: DataContract\napiVersion: v3.1.0\nschema: [{name: a}, {name: b}]\n",
            422,
            "does not describe orders",
        ),
        (b"\xff\xfe\x00", 422, "not valid YAML"),
        (b"x" * 1_000_001, 413, ""),
    ],
)
async def test_what_is_not_a_contract_is_refused(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes, status: int, said: str
) -> None:
    _, aid = await shop(client, monkeypatch, tmp_path)
    before = (await client.get("/api/checks", params={"asset_id": aid})).json()
    r = await client.post(f"/api/assets/{aid}/contract", content=body)
    assert r.status_code == status, r.text
    assert said in r.text
    assert (await client.get("/api/checks", params={"asset_id": aid})).json() == before


async def test_rules_that_do_not_fit_the_table_are_skipped_not_stored(
    client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid, aid = await shop(client, monkeypatch, tmp_path)
    before = (await client.get("/api/checks", params={"asset_id": aid})).json()

    def rule(check: dict[str, Any]) -> dict[str, Any]:
        return {"type": "custom", "engine": "sahifa", "implementation": check}

    doc = {
        "apiVersion": "v3.1.0",
        "kind": "DataContract",
        "schema": [
            {
                "name": "orders",
                "properties": [
                    {
                        "name": "status",
                        "quality": [
                            rule({"type": "sah.range", "params": {"min": 1, "max": 2}}),
                            rule({"type": "sah.accepted_values", "params": {"values": ["a\u0000b"]}}),
                            rule({"type": "sah.not_null", "maxFailRatio": 16**300}),
                        ],
                    },
                    {
                        "name": "customer_id",
                        "quality": [
                            rule(
                                {
                                    "type": "sah.foreign_key",
                                    "params": {
                                        "parent": "customers",
                                        "parent_column": "nope",
                                        "inferred": False,
                                    },
                                }
                            )
                        ],
                    },
                ],
            }
        ],
    }
    r = await client.post(f"/api/assets/{aid}/contract", content=yaml.safe_dump(doc))
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["created"], out["updated"], out["unchanged"]) == (0, 0, 0)
    assert [s["reason"] for s in out["skipped"]] == [
        "sah.range does not run on a column of this type",
        "sah.accepted_values takes the parameters values, each of the kind the check uses",
        "its tolerance is not between 0 and 1",
        "its parent table does not have that column",
    ]
    assert (await client.get("/api/checks", params={"asset_id": aid})).json() == before
    await scan(client, cid)  # and the next scan runs as before


async def test_a_stored_check_on_other_columns_is_not_overwritten_through_its_key(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, aid = await shop(client, monkeypatch, tmp_path)
    # A stored check whose key an import would come to with another column.
    sql_text = (
        "UPDATE checks SET column_name = 'status' WHERE asset_id = :a AND key = 'sah.not_null:orders:id'"
    )
    with owner.begin() as conn:
        conn.execute(text("SELECT set_config('sahifa.system', 'on', true)"))
        assert conn.execute(text(sql_text), {"a": aid}).rowcount == 1
    doc = {
        "apiVersion": "v3.1.0",
        "kind": "DataContract",
        "schema": [{"name": "orders", "properties": [{"name": "id", "required": True}]}],
    }
    out = (await client.post(f"/api/assets/{aid}/contract", content=yaml.safe_dump(doc))).json()
    assert (out["created"], out["updated"]) == (0, 0)
    assert out["skipped"] == [
        {"where": "sah.not_null:orders:id", "reason": "a stored check on other columns has the same key"}
    ]
    assert (await check_by_key(client, aid, "sah.not_null:orders:id"))["column"] == "status"

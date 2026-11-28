"""Anomalies as findings (spec 027): an approved anomaly check is judged by the measures the
scans before stored, and an unusual reading is a finding like any other."""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sahifa_core.checks import BY_TYPE
from sahifa_core.models import ColumnProfile
from sahifa_core.synth import write_shop
from sqlalchemy.engine import Engine

from sahifa.services.findings import passed_keys
from sahifa.services.measures import measures_of, readings_before

from .conftest import needs_db
from .test_checks import act, asset_id, check_by_key, connect, scan, sql
from .test_checks import owner as owner  # the fixture
from .test_history import make_scan
from .test_measures import reading

KEY = "sah.metric_anomaly:orders:amount:mean"


def add_history(
    owner: Engine,
    cid: str,
    aid: str,
    column: str,
    values: list[float],
    measure: str,
    *,
    newest_hours_ago: float = 62,
) -> None:
    """One earlier scan per value, 31 hours apart (no daily series), oldest first."""
    newest = datetime.now(UTC) - timedelta(hours=newest_hours_ago)
    for i, value in enumerate(values):
        at = newest - timedelta(hours=31 * (len(values) - 1 - i))
        sql(
            owner,
            "INSERT INTO column_measures (id, scan_id, connection_id, asset_id, column_name, measured_at,"
            " rows, measures) VALUES (gen_random_uuid(), :s, :c, :a, :col, :at, 1000, CAST(:m AS jsonb))",
            s=make_scan(owner, cid, at=at),
            c=cid,
            a=aid,
            col=column,
            at=at,
            m=f'{{"{measure}": {value}}}',
        )


def result_of(report: dict[str, Any], key: str) -> dict[str, Any]:
    found: dict[str, Any] = next(r for a in report["assets"] for r in a["checks"] if r["spec"]["id"] == key)
    return found


def scale_amounts(path: Path, factor: float) -> None:
    with path.open(newline="", encoding="utf-8") as f:
        data = list(csv.reader(f))
    amount = data[0].index("amount")
    for row in data[1:]:
        row[amount] = str(round(float(row[amount]) * factor, 2))
    with path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(data)


@needs_db
async def test_approved_anomaly_check_reports_and_resolves(
    client: AsyncClient,
    owner: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_shop(tmp_path / "shop", rows=1000, clean=True)
    cid = await connect(client, monkeypatch, tmp_path / "shop")
    first = await scan(client, cid)
    orders = await asset_id(client, cid, "orders")

    proposed = await check_by_key(client, orders, KEY)
    assert proposed["status"] == "proposed" and proposed["title"] == "Unusual measure"
    assert proposed["params"] == {"measure": "mean", "rate": 0.05} and proposed["column"] == "amount"
    unjudged = result_of(first, KEY)
    assert unjudged["evaluated"] == 0 and "a verdict takes an approved check" in unjudged["summary"]

    # 25 earlier scans measured about the mean the shop has now.
    mean = next(
        c["profile"]["mean"]
        for a in first["assets"]
        if a["ref"]["name"] == "orders"
        for c in a["columns"]
        if c["profile"]["name"] == "amount"
    )
    add_history(owner, cid, orders, "amount", [mean * (1 + (i % 5 - 2) / 100) for i in range(25)], "mean")
    scale_amounts(tmp_path / "shop" / "orders.csv", 3)
    still_proposed = await scan(client, cid)
    assert result_of(still_proposed, KEY)["evaluated"] == 0  # a proposal gets no verdict
    scale_amounts(tmp_path / "shop" / "orders.csv", 1 / 3)

    await act(client, proposed, "approve")
    ordinary = await scan(client, cid)
    judged = result_of(ordinary, KEY)
    assert (judged["evaluated"], judged["failed"], judged["passed"]) == (1, 0, True)
    # 25 seeded scans and the two before this one, which stored their mean like every scan.
    assert "within" in judged["summary"] and "the 27 scans before it" in judged["summary"]

    add_history(owner, cid, orders, "amount", [mean] * 30, "mean", newest_hours_ago=1)
    scale_amounts(tmp_path / "shop" / "orders.csv", 10)
    report = await scan(client, cid)
    finding = next(f for f in report["findings"] if f["check_id"] == KEY)
    assert (finding["evaluated"], finding["failed"], finding["column"]) == (1, 1, "amount")
    assert "The mean of orders.amount was" in finding["summary"] and "outside" in finding["summary"]
    assert "expected" in finding["examples"][0]["value"]
    stored = (await client.get("/api/findings", params={"asset_id": orders})).json()["items"]
    assert [(f["check"]["type"], f["status"]) for f in stored] == [("sah.metric_anomaly", "open")]
    after = await check_by_key(client, orders, KEY)
    assert after["status"] == "active" and after["params"] == {"measure": "mean", "rate": 0.05}

    scale_amounts(tmp_path / "shop" / "orders.csv", 1 / 10)
    add_history(owner, cid, orders, "amount", [mean] * 30, "mean", newest_hours_ago=0.5)
    back = await scan(client, cid)
    assert KEY not in {f["check_id"] for f in back["findings"]}
    resolved = await client.get("/api/findings", params={"asset_id": orders, "status": "resolved"})
    assert [f["check"]["key"] for f in resolved.json()["items"]] == [KEY]


def test_the_check_reads_measures_as_they_are_stored() -> None:
    """Core and API name and compute a measure the same way: what the check judges is what
    the history holds."""
    profile = ColumnProfile(
        name="amount",
        position=0,
        physical_type="DOUBLE",
        logical_type="decimal",
        rows=200,
        nulls=30,
        mean=12.5,
    )
    stored = measures_of(profile.model_dump(mode="json"))
    check = BY_TYPE["sah.metric_anomaly"]
    for measure in check.MEASURES:  # type: ignore[attr-defined]
        assert check.value_of(profile, measure) == stored[measure]  # type: ignore[attr-defined]


def test_readings_before_a_scan_follow_the_series() -> None:
    """A scan that continues an unbroken daily series long enough for a verdict is judged with
    the weekly cycle and by that series only; any other scan by every reading, without one."""
    daily = [reading(day, mean=float(day % 7)) for day in range(40)]
    start = daily[0].measured_at
    period, values = readings_before(daily, "mean", start + timedelta(days=40))
    assert period == 7 and len(values) == 40
    # Stored times are finish times: a scan that starts four hours before the day is over
    # (and runs that long) still continues the series; one two hours after the last does not.
    assert readings_before(daily, "mean", start + timedelta(days=39, hours=20))[0] == 7
    assert readings_before(daily, "mean", start + timedelta(days=39, hours=2))[0] is None
    assert readings_before(daily, "mean", start + timedelta(days=41))[0] is None
    earlier = [reading(-10.5, mean=99.0), *daily]
    period, values = readings_before(earlier, "mean", start + timedelta(days=40))
    assert period == 7 and len(values) == 40 and 99.0 not in values
    # A measure one scan of the series lacks is read without the cycle, from every scan that has it.
    holed = [*daily[:5], reading(5, null_share=0.0), *daily[6:]]
    period, values = readings_before(holed, "mean", start + timedelta(days=40))
    assert period is None and len(values) == 39
    assert readings_before([], "mean", start) == (None, [])


def test_a_broken_series_keeps_an_approved_check_judging() -> None:
    """60 daily scans, an extra one an hour after the last, then daily again: the new series is
    too short for a verdict with the cycle for weeks. Until it is long enough the scan is judged
    by every reading without the cycle, never by a handful."""
    before = [reading(day, mean=1.0) for day in range(60)]
    extra = reading(59 + 1 / 24, mean=1.0)
    for more in (0, 13, 20, 31):
        after = [reading(60 + day, mean=1.0) for day in range(more)]
        points = [*before, extra, *after]
        now = points[-1].measured_at + timedelta(days=1)
        period, values = readings_before(points, "mean", now)
        assert period is None and len(values) == len(points), more
    points = [*before, extra, *(reading(60 + day, mean=1.0) for day in range(32))]
    period, values = readings_before(points, "mean", points[-1].measured_at + timedelta(days=1))
    # The extra scan is the first of the new series (a day before the next): 33 readings.
    assert period == 7 and len(values) == 33
    # A stricter rate needs a longer series before the cycle is used.
    assert readings_before(points, "mean", points[-1].measured_at + timedelta(days=1), rate=0.01)[0] is None


def test_an_unjudged_anomaly_check_is_not_a_pass() -> None:
    """Too little history says nothing: the check's open finding is not resolved by it. Any
    other check that evaluates no row still counts as passed, as before."""

    def result(check_type: str, evaluated: int) -> dict[str, Any]:
        spec = {"id": f"{check_type}:t:c", "type": check_type, "status": "active", "asset": {"name": "t"}}
        return {"spec": spec, "evaluated": evaluated, "failed": 0, "passed": True}

    report = {
        "assets": [
            {
                "checks": [
                    result("sah.metric_anomaly", 0),
                    result("sah.range", 0),
                    result("sah.not_null", 10),
                ]
            },
            {"checks": [result("sah.metric_anomaly", 1)], "ref": {"name": "u"}},
        ]
    }
    report["assets"][1]["checks"][0]["spec"]["asset"] = {"name": "u"}
    assert passed_keys(report) == {
        ("t", "sah.range:t:c"),
        ("t", "sah.not_null:t:c"),
        ("u", "sah.metric_anomaly:t:c"),
    }

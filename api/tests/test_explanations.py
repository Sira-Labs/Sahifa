"""Explanations in the API (spec 031): where a finding's failing rows cluster, as the scan found
it, on the scan's findings, on the stored finding and on each of its occurrences."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sahifa_core.synth import CLUSTER_COUNTRY, write_shop
from sqlalchemy.engine import Engine

from sahifa.schemas import ExplanationOut
from sahifa.services.findings import explanation_of, occurrence_of

from .conftest import needs_db
from .test_checks import asset_id, connect, scan, sql
from .test_checks import owner as owner  # the fixture

IBAN = "sah.semantic_format:customers:iban"
EXPLANATION = {
    "column": "country",
    "value": "FR",
    "failed_in_segment": 23,
    "failed": 25,
    "rows_in_segment": 150,
    "rows": 1000,
    "support": 0.92,
    "lift": 6.13,
    "text": "92.0 % of the failing rows (23 of 25) have country = FR; …",
}


def core_finding(**extra: Any) -> dict[str, Any]:
    return {
        "check_id": "sah.x:t:c",
        "check_type": "sah.x",
        "asset": "t",
        "column": "c",
        "dimension": "validity",
        "severity": "high",
        "evaluated": 1000,
        "failed": 25,
        "ratio": 0.975,
        "low": 0.96,
        "high": 0.98,
        "summary": "s",
        "next_step": "n",
        **extra,
    }


def test_the_explanation_is_stored_with_the_occurrence_when_there_is_one() -> None:
    import uuid

    scan_id = uuid.uuid4()
    with_one = occurrence_of(scan_id, core_finding(explanation=EXPLANATION), None)
    assert with_one.evidence["explanation"] == EXPLANATION
    assert explanation_of(with_one.evidence) == {**EXPLANATION, "value_truncated": False}
    for absent in (core_finding(), core_finding(explanation=None)):
        assert "explanation" not in occurrence_of(scan_id, absent, None).evidence


def test_a_stored_explanation_that_is_not_whole_is_left_out() -> None:
    assert set(EXPLANATION) | {"value_truncated"} == set(ExplanationOut.model_fields)
    assert explanation_of(None) is None and explanation_of({}) is None
    assert explanation_of({"explanation": "country = FR"}) is None
    partial = {k: v for k, v in EXPLANATION.items() if k != "lift"}
    assert explanation_of({"explanation": partial}) is None
    extra = {**EXPLANATION, "note": "ignored"}
    assert explanation_of({"explanation": extra}) == {**EXPLANATION, "value_truncated": False}
    cut = {**EXPLANATION, "value_truncated": True}
    assert explanation_of({"explanation": cut}) == cut
    assert explanation_of({"explanation": {**EXPLANATION, "value": None}})["value"] is None  # type: ignore[index]
    # A whole-number lift comes back from JSON as an integer.
    assert explanation_of({"explanation": {**EXPLANATION, "lift": 6, "support": 1}})["lift"] == 6.0  # type: ignore[index]


@pytest.mark.parametrize(
    "broken",
    [
        {"lift": None},
        {"text": None},
        {"value": 5},
        {"rows": 1000.5},
        {"support": "x"},
        {"support": 1.5},
        {"rows_in_segment": 0},
        {"rows": 0},
        {"failed": 0},
        {"failed_in_segment": -1},
        {"lift": float("inf")},
        {"support": True},
        {"support": "0.92"},
        {"lift": "6"},
        {"lift": 10**400},
        {"value_truncated": "yes"},
        {"column": None},
    ],
)
def test_a_stored_explanation_of_the_wrong_kind_is_left_out(broken: dict[str, Any]) -> None:
    """Such a row must not fail the route that lists it, nor put a division by zero on a page."""
    assert explanation_of({"explanation": {**EXPLANATION, **broken}}) is None


@needs_db
async def test_explanations_through_the_api(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_shop(tmp_path / "shop", rows=5000)
    cid = await connect(client, monkeypatch, tmp_path / "shop")
    report = await scan(client, cid)
    scan_id = report["scan_id"]

    listed = (await client.get(f"/api/scans/{scan_id}/findings")).json()["items"]
    iban = next(f for f in listed if f["check_id"] == IBAN)
    found = iban["explanation"]
    assert (found["column"], found["value"]) == ("country", CLUSTER_COUNTRY)
    assert found["failed_in_segment"] == found["failed"] == iban["failed"] == 10
    assert (
        found["support"] == 1.0
        and found["lift"] > 2
        and found["text"].startswith("100.0 % of the failing rows")
    )
    # A finding whose failing rows are spread has the field, empty.
    spread = next(f for f in listed if f["check_type"] == "sah.outliers")
    assert spread["explanation"] is None
    assert sum(1 for f in listed if f["explanation"]) == 2

    customers = await asset_id(client, cid, "customers")
    stored = (await client.get("/api/findings", params={"asset_id": customers})).json()["items"]
    by_key = {f["check"]["key"]: f for f in stored}
    assert by_key[IBAN]["latest"]["explanation"] == found
    assert by_key["sah.semantic_format:customers:email"]["latest"]["explanation"] is None

    detail = (await client.get(f"/api/findings/{by_key[IBAN]['id']}")).json()
    assert detail["latest"]["explanation"] == found
    assert [o["explanation"] for o in detail["occurrences_list"]] == [found]

    # An occurrence stored before this change has no explanation in its evidence.
    sql(
        owner,
        "UPDATE finding_occurrences SET evidence = evidence - 'explanation' WHERE finding_id = :f",
        f=by_key[IBAN]["id"],
    )
    older = (await client.get(f"/api/findings/{by_key[IBAN]['id']}")).json()
    assert older["latest"]["explanation"] is None and older["occurrences_list"][0]["explanation"] is None
    again = (await client.get(f"/api/scans/{scan_id}/findings")).json()["items"]
    assert next(f for f in again if f["check_id"] == IBAN)["explanation"] is None

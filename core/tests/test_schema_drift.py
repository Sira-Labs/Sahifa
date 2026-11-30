"""Schema drift (spec 028, check 24): a table's columns and types against its locked baseline."""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import pytest

from sahifa_core.checks import BY_TYPE
from sahifa_core.models import CheckResult, CheckSpec, CheckStatus, ScanReport
from sahifa_core.scan import ScanOptions, run_scan
from sahifa_core.synth import SCHEMA_DRIFT_RENAME, write_shop

DRIFT = "sah.schema_drift"
ROWS = 5000


def locked(report: ScanReport) -> dict[str, list[CheckSpec]]:
    saved: dict[str, list[CheckSpec]] = {}
    for spec in report.checks:
        if spec.type == DRIFT:
            saved.setdefault(spec.asset.label, []).append(
                spec.model_copy(update={"status": CheckStatus.LOCKED})
            )
    return saved


def results(report: ScanReport) -> dict[str, CheckResult]:
    return {r.spec.asset.label: r for a in report.assets for r in a.checks if r.spec.type == DRIFT}


def rewrite(path: Path, change) -> None:  # type: ignore[no-untyped-def]
    with path.open(newline="", encoding="utf-8") as f:
        data = list(csv.reader(f))
    with path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(change(data))


@pytest.fixture(scope="module")
def baselines(clean_report: ScanReport) -> dict[str, list[CheckSpec]]:
    return locked(clean_report)


def test_changes_are_listed_removed_then_retyped_then_added() -> None:
    check = BY_TYPE[DRIFT]
    before = {"id": "BIGINT", "email": "VARCHAR", "amount": "DOUBLE", "note": "VARCHAR"}
    now = {"id": "BIGINT", "amount": "VARCHAR", "phone": "VARCHAR", "note": "VARCHAR"}
    assert check.changes(before, now) == [  # type: ignore[attr-defined]
        ("removed", "removed: email (VARCHAR)"),
        ("retyped", "type: amount DOUBLE → VARCHAR"),
        ("added", "added: phone (VARCHAR)"),
    ]
    assert check.changes(before, dict(reversed(before.items()))) == []  # type: ignore[attr-defined]


def test_proposed_once_per_table_with_its_columns(clean_report: ScanReport) -> None:
    found = results(clean_report)
    assert set(found) == {"customers", "products", "orders", "invoices", "events"}
    products = found["products"]
    assert products.spec.id == "sah.schema_drift:products:" and products.spec.column is None
    assert products.spec.status == CheckStatus.PROPOSED and products.spec.kind == "baseline"
    assert [c["name"] for c in products.spec.params["columns"]] == [
        "id",
        "sku",
        "title",
        "price",
        "currency",
        "category",
    ]
    assert all(c["type"] for c in products.spec.params["columns"])
    assert (products.evaluated, products.failed, products.passed) == (6, 0, True)
    assert "match the baseline (6 columns)" in products.summary
    assert all("measured" not in s.params for s in clean_report.checks)


def test_renamed_column_is_reported_as_gone_and_new(
    tmp_path: Path, baselines: dict[str, list[CheckSpec]], shop_now: datetime
) -> None:
    write_shop(tmp_path, rows=ROWS, drift=True, now=shop_now)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now), saved=baselines)
    finding = next(f for f in report.findings if f.check_type == DRIFT)
    assert (finding.asset, finding.column, finding.severity.value) == ("products", None, "high")
    assert (finding.evaluated, finding.failed) == (7, 2)
    assert finding.summary == (
        "The schema of products changed against its baseline: 1 removed, 1 new (2 of 7 columns)."
    )
    assert [e.value for e in finding.examples] == [
        "removed: currency (VARCHAR)",
        f"added: {SCHEMA_DRIFT_RENAME} (VARCHAR)",
    ]
    assert finding.next_step and finding.title == "Schema changed"
    assert len([f for f in report.findings if f.check_type == DRIFT]) == 1
    others = results(report)
    assert all(r.passed and r.failed == 0 for label, r in others.items() if label != "products")
    # The saved checks of the column that is gone are listed as unevaluated, not as failures.
    products = next(a for a in report.assets if a.ref.name == "products")
    assert not [r for r in products.checks if r.spec.column == "currency"]


def test_another_type_is_reported(
    tmp_path: Path, baselines: dict[str, list[CheckSpec]], shop_now: datetime
) -> None:
    write_shop(tmp_path, rows=ROWS, clean=True, now=shop_now)

    def as_text(data: list[list[str]]) -> list[list[str]]:
        at = data[0].index("payload_size")
        return [data[0], *([*row[:at], f"{row[at]} bytes", *row[at + 1 :]] for row in data[1:])]

    rewrite(tmp_path / "events.csv", as_text)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now), saved=baselines)
    result = results(report)["events"]
    assert (result.evaluated, result.failed, result.passed) == (4, 1, False)
    assert result.spec.params["measured"] == {"removed": 0, "retyped": 1, "added": 0}
    assert result.examples[0].value == "type: payload_size BIGINT → VARCHAR"
    assert "1 of another type (1 of 4 columns)" in result.summary


def test_same_schema_and_another_column_order_stay_silent(
    tmp_path: Path, clean_shop: Path, baselines: dict[str, list[CheckSpec]], shop_now: datetime
) -> None:
    same = run_scan(str(clean_shop), ScanOptions(sample_rows=0, now=shop_now), saved=baselines)
    assert all(r.passed and r.failed == 0 for r in results(same).values()) and same.findings == []

    write_shop(tmp_path, rows=ROWS, clean=True, now=shop_now)
    rewrite(tmp_path / "events.csv", lambda data: [list(reversed(row)) for row in data])
    reordered = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now), saved=baselines)
    assert results(reordered)["events"].passed
    assert not [f for f in reordered.findings if f.check_type == DRIFT]
    # Sampling reads fewer rows and the same schema.
    sampled = run_scan(str(clean_shop), ScanOptions(sample_rows=500, now=shop_now), saved=baselines)
    assert all(r.failed == 0 for r in results(sampled).values())


def test_every_difference_is_kept_as_an_example(
    tmp_path: Path, baselines: dict[str, list[CheckSpec]], shop_now: datetime
) -> None:
    """Other checks keep five examples as a sample; here each one is a column to act on."""
    write_shop(tmp_path, rows=ROWS, clean=True, now=shop_now)
    extra = [f"extra_{i}" for i in range(7)]
    rewrite(
        tmp_path / "events.csv", lambda data: [[*data[0], *extra], *([*row, *("x" * 7)] for row in data[1:])]
    )
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now), saved=baselines)
    finding = next(f for f in report.findings if f.check_type == DRIFT)
    assert finding.failed == 7 and len(finding.examples) == 7
    assert [e.value for e in finding.examples] == [f"added: {name} (VARCHAR)" for name in extra]
    assert BY_TYPE[DRIFT].max_examples == 50 and BY_TYPE["sah.range"].max_examples == 5

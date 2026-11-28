"""Metric anomaly (spec 027, check 17): a measure of this scan against the history handed to
the scan. Proposed without a verdict, judged once approved and enough history is there."""

from __future__ import annotations

import random
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from sahifa_core import anomaly
from sahifa_core.checks import BY_TYPE
from sahifa_core.models import CheckResult, CheckSpec, CheckStatus, Dimension, ScanReport
from sahifa_core.scan import ScanOptions, run_scan

ANOMALY = "sah.metric_anomaly"
NEEDED = anomaly.readings_needed(anomaly.DEFAULT_RATE)


def approved(report: ScanReport) -> dict[str, list[CheckSpec]]:
    """Every proposed anomaly check of a scan, approved."""
    saved: dict[str, list[CheckSpec]] = {}
    for spec in report.checks:
        if spec.type == ANOMALY:
            saved.setdefault(spec.asset.label, []).append(
                spec.model_copy(update={"status": CheckStatus.ACTIVE})
            )
    return saved


def results(report: ScanReport) -> dict[str, CheckResult]:
    return {r.spec.id: r for a in report.assets for r in a.checks if r.spec.type == ANOMALY}


def around(centre: float, spread: float, n: int = 30, seed: int = 3) -> list[float]:
    rng = random.Random(seed)
    return [centre + rng.uniform(-spread, spread) for _ in range(n)]


def history(asset: str, column: str, measure: str, readings: list[float], period: int | None = None) -> Any:
    return {asset: {column: {measure: {"period": period, "values": readings}}}}


def scan(shop: Path, now: datetime, saved: Any = None, past: Any = None) -> ScanReport:
    return run_scan(str(shop), ScanOptions(sample_rows=0, now=now), saved=saved, history=past)


def test_proposed_per_column_and_measure_without_a_verdict(clean_report: ScanReport) -> None:
    found = results(clean_report)
    assert "sah.metric_anomaly:orders:amount:null_share" in found
    assert "sah.metric_anomaly:orders:amount:mean" in found
    assert "sah.metric_anomaly:orders:status:null_share" in found
    # A mean for numbers that are measures only: no text, no keys, no foreign keys.
    assert {k.rsplit(":", 1)[0].split(":", 1)[1] for k in found if k.endswith(":mean")} == {
        "orders:quantity",
        "orders:amount",
        "products:price",
        "invoices:total",
        "events:payload_size",
    }
    for result in found.values():
        assert result.spec.status == CheckStatus.PROPOSED and result.spec.kind == "baseline"
        assert result.spec.params["rate"] == anomaly.DEFAULT_RATE
        assert (result.evaluated, result.failed, result.passed) == (0, 0, True)
        assert f"a verdict takes an approved check and {NEEDED} earlier scans" in result.summary
    assert all("measured" not in s.params for s in clean_report.checks)
    assert BY_TYPE[ANOMALY].needs_history and BY_TYPE[ANOMALY].release == "R2"
    assert not [f for f in clean_report.findings if f.check_type == ANOMALY]


def test_ordinary_reading_passes(clean_shop: Path, clean_report: ScanReport, shop_now: datetime) -> None:
    amount = next(
        c
        for a in clean_report.assets
        if a.ref.name == "orders"
        for c in a.columns
        if c.profile.name == "amount"
    )
    mean = amount.profile.mean
    assert mean is not None
    past = history("orders", "amount", "mean", around(mean, 0.02 * mean))
    report = scan(clean_shop, shop_now, approved(clean_report), past)
    result = results(report)["sah.metric_anomaly:orders:amount:mean"]
    assert (result.evaluated, result.failed, result.passed) == (1, 0, True)
    measured = result.spec.params["measured"]
    assert measured["low"] < mean < measured["high"] and measured["readings"] == 30
    assert "within" in result.summary and "the 30 scans before it" in result.summary
    assert "about one ordinary scan in 20" in result.summary
    assert report.findings == []
    # The same check without history on another column judges nothing and does not score.
    other = results(report)["sah.metric_anomaly:orders:quantity:mean"]
    assert (other.evaluated, other.failed) == (0, 0)
    # Approved but unjudged checks add nothing to the score: the columns' accuracy has as many
    # checks behind it as in the scan without them, plus the one that was judged.
    orders = next(a for a in report.assets if a.ref.name == "orders")
    before = next(a for a in clean_report.assets if a.ref.name == "orders")
    accuracy, was = orders.score.dimensions[Dimension.ACCURACY], before.score.dimensions[Dimension.ACCURACY]
    assert accuracy.checks == was.checks + 1


def test_unusual_mean_is_a_finding(clean_shop: Path, clean_report: ScanReport, shop_now: datetime) -> None:
    past = history("orders", "amount", "mean", around(1000.0, 20.0))
    report = scan(clean_shop, shop_now, approved(clean_report), past)
    finding = next(f for f in report.findings if f.check_type == ANOMALY)
    assert finding.check_id == "sah.metric_anomaly:orders:amount:mean" and finding.column == "amount"
    assert (finding.evaluated, finding.failed) == (1, 1) and finding.severity.value == "medium"
    assert finding.title == "Unusual measure" and finding.next_step
    assert "The mean of orders.amount was" in finding.summary and "outside" in finding.summary
    assert finding.examples and "expected" in (finding.examples[0].value or "")
    assert len([f for f in report.findings if f.check_type == ANOMALY]) == 1
    assert report.score.overall < 100.0


def test_first_empty_values_are_unusual(shop: Path, shop_report: ScanReport, shop_now: datetime) -> None:
    """The faulty shop has customers without an email; every scan before had none."""
    past = history("customers", "email", "null_share", [0.0] * NEEDED)
    report = scan(shop, shop_now, approved(shop_report), past)
    result = results(report)["sah.metric_anomaly:customers:email:null_share"]
    assert (result.evaluated, result.failed, result.passed) == (1, 1, False)
    assert "share of empty values of customers.email was" in result.summary
    assert result.spec.params["measured"]["low"] == 0.0  # a share's interval stays in 0 to 1
    assert "%" in (result.examples[0].value or "")


def test_too_little_history_judges_nothing(
    clean_shop: Path, clean_report: ScanReport, shop_now: datetime
) -> None:
    past = history("orders", "amount", "mean", around(1000.0, 20.0, n=NEEDED - 1))
    report = scan(clean_shop, shop_now, approved(clean_report), past)
    result = results(report)["sah.metric_anomaly:orders:amount:mean"]
    assert (result.evaluated, result.failed, result.passed) == (0, 0, True)
    assert f"that takes {NEEDED} earlier scans, and there are {NEEDED - 1}" in result.summary
    assert not [f for f in report.findings if f.check_type == ANOMALY]


def test_weekly_history_is_read_with_its_cycle(
    clean_shop: Path, clean_report: ScanReport, shop_now: datetime
) -> None:
    """A weekend dip that returns every week is ordinary when the history carries the cycle."""
    amount = next(
        c
        for a in clean_report.assets
        if a.ref.name == "orders"
        for c in a.columns
        if c.profile.name == "amount"
    )
    mean = amount.profile.mean or 0.0
    weeks = 6
    # The reading this scan adds is the 43rd: position 0 of the cycle, a dip day.
    readings = [mean if day % 7 == 0 else 3 * mean for day in range(7 * weeks)]
    with_cycle = scan(
        clean_shop, shop_now, approved(clean_report), history("orders", "amount", "mean", readings, 7)
    )
    assert results(with_cycle)["sah.metric_anomaly:orders:amount:mean"].failed == 0
    needed = results(with_cycle)["sah.metric_anomaly:orders:amount:mean"].spec.params["measured"][
        "readings_needed"
    ]
    assert needed == anomaly.readings_needed(anomaly.DEFAULT_RATE, 7)


@pytest.mark.parametrize("measure", ["null_share", "mean"])
def test_measures_are_the_stored_ones(clean_report: ScanReport, measure: str) -> None:
    """The check reads a measure as spec 024 stores it (the API test compares both sides)."""
    check = BY_TYPE[ANOMALY]
    profile = next(
        c.profile
        for a in clean_report.assets
        if a.ref.name == "orders"
        for c in a.columns
        if c.profile.name == "amount"
    )
    value = check.value_of(profile, measure)  # type: ignore[attr-defined]
    assert value == (profile.nulls / profile.rows if measure == "null_share" else profile.mean)


def test_readings_too_large_to_compute_with_judge_nothing(
    clean_shop: Path, clean_report: ScanReport, shop_now: datetime
) -> None:
    past = history("orders", "amount", "mean", [1e308] * 30)
    report = scan(clean_shop, shop_now, approved(clean_report), past)
    result = results(report)["sah.metric_anomaly:orders:amount:mean"]
    assert (result.evaluated, result.failed, result.passed) == (0, 0, True)
    assert "could not be judged" in result.summary and "the 30 scans before it" in result.summary


def test_a_proposal_gets_no_verdict_even_with_history(
    clean_shop: Path, clean_report: ScanReport, shop_now: datetime
) -> None:
    past = history("orders", "amount", "mean", around(1000.0, 20.0))
    report = scan(clean_shop, shop_now, None, past)
    result = results(report)["sah.metric_anomaly:orders:amount:mean"]
    assert result.spec.status == CheckStatus.PROPOSED
    assert (result.evaluated, result.failed, result.passed) == (0, 0, True)
    assert "a verdict takes an approved check" in result.summary

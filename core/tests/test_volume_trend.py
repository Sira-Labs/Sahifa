"""Volume trend (spec 029, check 29): the rows of the last complete day against the days
before it, read from the table's own timestamps."""

from __future__ import annotations

import csv
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from sahifa_core import anomaly
from sahifa_core.checks import BY_TYPE
from sahifa_core.models import CheckResult, CheckSpec, CheckStatus, ScanReport
from sahifa_core.scan import ScanOptions, run_scan
from sahifa_core.synth import write_shop

VOLUME = "sah.volume_trend"
ROWS = 5000
WEEKDAY, WEEKEND = 100, 20


def results(report: ScanReport) -> dict[str, CheckResult]:
    return {r.spec.asset.label: r for a in report.assets for r in a.checks if r.spec.type == VOLUME}


def approved(report: ScanReport) -> dict[str, list[CheckSpec]]:
    saved: dict[str, list[CheckSpec]] = {}
    for spec in report.checks:
        if spec.type == VOLUME:
            saved.setdefault(spec.asset.label, []).append(
                spec.model_copy(update={"status": CheckStatus.ACTIVE})
            )
    return saved


def usual(day: datetime) -> int:
    """A feed with a weekly cycle: full on weekdays, a fifth of that at the weekend."""
    return WEEKEND if day.weekday() >= 5 else WEEKDAY


def write_loads(
    directory: Path, now: datetime, rows_on: Callable[[int, datetime], int], days: int = 50
) -> None:
    """`loads.csv` with `rows_on(days ago, day)` rows per day, spread over the day; day 0 is
    the day of `now` and holds a few rows (it is still filling)."""
    start = now.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    with (directory / "loads.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "loaded_at"])
        number = 0
        for ago in range(days, -1, -1):
            day = start - timedelta(days=ago)
            for i in range(3 if ago == 0 else rows_on(ago, day)):
                number += 1
                writer.writerow(
                    [number, (day + timedelta(seconds=37 * i + 60)).strftime("%Y-%m-%d %H:%M:%S")]
                )


def scan(directory: Path, now: datetime, saved: dict[str, list[CheckSpec]] | None = None) -> ScanReport:
    return run_scan(str(directory), ScanOptions(sample_rows=0, now=now), saved=saved)


def judged(
    tmp_path: Path, now: datetime, rows_on: Callable[[int, datetime], int], days: int = 50
) -> CheckResult:
    write_loads(tmp_path, now, rows_on, days)
    first = scan(tmp_path, now)
    return results(scan(tmp_path, now, approved(first)))["loads"]


def test_an_ordinary_day_passes_with_its_weekly_cycle(tmp_path: Path, shop_now: datetime) -> None:
    """Yesterday relative to the fixture's Friday is a Thursday; shifted, a Sunday's 20 rows are
    as ordinary as a Thursday's 100."""
    for shift in range(7):
        now = shop_now + timedelta(days=shift)
        result = judged(tmp_path, now, lambda _ago, day: usual(day))
        assert (result.evaluated, result.failed, result.passed) == (1, 0, True), shift
        measured = result.spec.params["measured"]
        yesterday = (now - timedelta(days=1)).date()
        assert measured["day"] == yesterday.isoformat()
        assert measured["rows"] == usual(datetime.combine(yesterday, datetime.min.time()))
        assert measured["days"] == 49 and "no drop against" in result.summary


def test_a_short_weekday_is_a_finding(tmp_path: Path, shop_now: datetime) -> None:
    write_loads(tmp_path, shop_now, lambda ago, day: 20 if ago == 1 else usual(day))
    first = scan(tmp_path, shop_now)
    proposed = results(first)["loads"]
    assert proposed.spec.status == CheckStatus.PROPOSED and proposed.spec.column == "loaded_at"
    stored = next(c for c in first.checks if c.type == VOLUME)
    assert stored.params == {"rate": anomaly.DEFAULT_RATE, "days": 56}  # what a scan saves
    assert proposed.failed == 1 and not first.findings  # a proposal shows its verdict and does not score

    report = scan(tmp_path, shop_now, approved(first))
    finding = next(f for f in report.findings if f.check_type == VOLUME)
    yesterday = (shop_now - timedelta(days=1)).date().isoformat()
    assert (finding.asset, finding.column, finding.severity.value) == ("loads", "loaded_at", "high")
    assert (finding.evaluated, finding.failed) == (1, 1) and finding.title == "Rows missing for a day"
    assert finding.summary == (
        f"loads has 20 rows for {yesterday} (by loaded_at); the 49 days before it make 100 to 100 "
        f"ordinary, and about 100 were expected."
    )
    assert finding.examples[0].value == f"{yesterday}: 20 rows (expected 100 to 100)"
    assert finding.examples[0].count == 20 and finding.next_step


def test_a_day_without_rows_is_a_finding(tmp_path: Path, shop_now: datetime) -> None:
    result = judged(tmp_path, shop_now, lambda ago, day: 0 if ago == 1 else usual(day))
    assert (result.evaluated, result.failed) == (1, 1)
    assert "has 0 rows for" in result.summary and result.spec.params["measured"]["rows"] == 0


def test_more_rows_and_a_small_dip_are_not_reported(tmp_path: Path, shop_now: datetime) -> None:
    doubled = judged(tmp_path, shop_now, lambda ago, day: 2 * usual(day) if ago == 1 else usual(day))
    assert doubled.failed == 0  # a day with twice the rows is not a missing load
    dipped = judged(tmp_path, shop_now, lambda ago, day: 70 if ago == 1 else usual(day))
    assert dipped.failed == 0  # below the interval, but more than half of what was expected


def test_an_earlier_gap_is_history_not_a_finding(tmp_path: Path, shop_now: datetime) -> None:
    """Only the last complete day is judged; a hole three weeks back is counted as zero rows."""
    result = judged(tmp_path, shop_now, lambda ago, day: 0 if ago == 22 else usual(day))
    assert (result.evaluated, result.failed) == (1, 0)
    assert result.spec.params["measured"]["days"] == 49


def test_too_few_days_or_rows_get_no_check_or_no_verdict(tmp_path: Path, shop_now: datetime) -> None:
    write_loads(tmp_path, shop_now, lambda _ago, day: usual(day), days=20)
    assert "loads" not in results(scan(tmp_path, shop_now))
    # Enough days, but a handful of rows a day: proposed, and judged nothing.
    quiet = judged(tmp_path, shop_now, lambda ago, _day: 0 if ago == 1 else 18)
    assert (quiet.evaluated, quiet.failed, quiet.passed) == (0, 0, True)
    assert "are not judged: that takes 33 days of history with about 20 rows a day" in quiet.summary


def test_the_shop(tmp_path: Path, clean_shop: Path, clean_report: ScanReport, shop_now: datetime) -> None:
    """The events feed is judged and ordinary; in the drift twin its last complete day is short.
    The feed stopping altogether (the twin's freshness fault) does not hide that."""
    clean = results(clean_report)
    assert clean["events"].spec.column == "occurred_at" and clean["events"].evaluated == 1
    assert clean["events"].failed == 0
    assert all(r.spec.status == CheckStatus.PROPOSED for r in clean.values())
    assert BY_TYPE[VOLUME].level == "asset" and BY_TYPE[VOLUME].release == "R2"

    saved = approved(clean_report)
    assert not [f for f in scan(clean_shop, shop_now, saved).findings if f.check_type == VOLUME]
    write_shop(tmp_path, rows=ROWS, drift=True, now=shop_now)
    drift = scan(tmp_path, shop_now, saved)
    assert [(f.asset, f.column) for f in drift.findings if f.check_type == VOLUME] == [
        ("events", "occurred_at")
    ]
    short = results(drift)["events"].spec.params["measured"]
    assert short["rows"] <= 0.5 * short["expected"] and short["rows"] < short["low"]


@pytest.mark.parametrize("seed", [11, 12, 13])
def test_new_clean_data_stays_silent(
    tmp_path: Path, clean_report: ScanReport, shop_now: datetime, seed: int
) -> None:
    write_shop(tmp_path, rows=ROWS, clean=True, seed=seed, now=shop_now)
    report = scan(tmp_path, shop_now, approved(clean_report))
    assert not [f for f in report.findings if f.check_type == VOLUME]


def add_rows(directory: Path, stamps: list[str]) -> None:
    with (directory / "loads.csv").open("a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([900_000 + i, stamp] for i, stamp in enumerate(stamps))


@pytest.mark.parametrize("ahead", ["two days", "year 9999"])
def test_dates_after_the_scan_are_left_out(tmp_path: Path, shop_now: datetime, ahead: str) -> None:
    """One row dated ahead of the scan neither makes an empty day the one judged nor moves the
    window away from the data."""
    write_loads(tmp_path, shop_now, lambda _ago, day: usual(day))
    future = shop_now + timedelta(days=2) if ahead == "two days" else datetime(9999, 12, 31, 8)
    add_rows(tmp_path, [future.strftime("%Y-%m-%d %H:%M:%S")])
    first = scan(tmp_path, shop_now)
    result = results(scan(tmp_path, shop_now, approved(first)))["loads"]
    assert (result.evaluated, result.failed) == (1, 0)
    assert result.spec.params["measured"]["day"] == (shop_now - timedelta(days=1)).date().isoformat()


def test_a_date_column_that_runs_ahead_is_judged_up_to_the_scan(tmp_path: Path, shop_now: datetime) -> None:
    """`delivery_date` is a few days after the order: its thinning days ahead are no short days."""
    start = shop_now.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    with (tmp_path / "orders.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "delivery_date"])
        number = 0
        for ago in range(50, -1, -1):
            for i in range(100):
                number += 1
                due = start - timedelta(days=ago) + timedelta(days=1 + i % 10, seconds=60 + i)
                writer.writerow([number, due.strftime("%Y-%m-%d %H:%M:%S")])
    first = scan(tmp_path, shop_now)
    result = results(scan(tmp_path, shop_now, approved(first)))["orders"]
    assert (result.evaluated, result.failed) == (1, 0)
    assert result.spec.params["measured"]["day"] == (shop_now - timedelta(days=1)).date().isoformat()


def test_a_day_without_rows_is_reported_on_an_uneven_feed(tmp_path: Path, shop_now: datetime) -> None:
    """Counts that jump between 20 and 300 give an interval down to zero; no rows is still short."""
    uneven = [20, 40, 60, 150, 300]
    result = judged(tmp_path, shop_now, lambda ago, _day: 0 if ago == 1 else uneven[(ago * 7) % 5])
    measured = result.spec.params["measured"]
    assert measured["low"] == 0.0 and measured["rows"] == 0
    assert (result.evaluated, result.failed) == (1, 1)
    # A few rows on such a feed are within what it does.
    some = judged(tmp_path, shop_now, lambda ago, _day: 15 if ago == 1 else uneven[(ago * 7) % 5])
    assert some.failed == 0


def test_a_small_sample_keeps_the_check(tmp_path: Path, shop_now: datetime) -> None:
    write_loads(tmp_path, shop_now, lambda ago, day: 20 if ago == 1 else usual(day))
    sampled = run_scan(str(tmp_path), ScanOptions(sample_rows=300, now=shop_now))
    result = results(sampled)["loads"]
    assert (result.evaluated, result.failed) == (1, 1)  # the days are counted on the whole table


def test_a_saved_check_without_its_settings_uses_the_defaults(tmp_path: Path, shop_now: datetime) -> None:
    write_loads(tmp_path, shop_now, lambda _ago, day: usual(day))
    first = scan(tmp_path, shop_now)
    saved = {
        label: [s.model_copy(update={"status": CheckStatus.LOCKED, "params": {"days": 56.0}}) for s in specs]
        for label, specs in approved(first).items()
    }
    result = results(scan(tmp_path, shop_now, saved))["loads"]
    assert (result.evaluated, result.failed) == (1, 0) and "no drop against" in result.summary


def test_a_sample_that_misses_the_old_days_keeps_the_check(tmp_path: Path, shop_now: datetime) -> None:
    """Sparse rows five weeks back, dense ones since: a small sample rarely holds the old ones,
    so its span says nothing about the table's. The days are counted on the whole table."""
    write_loads(tmp_path, shop_now, lambda ago, day: (20 if ago == 1 else usual(day)) if ago <= 32 else 1)
    for seed in range(5):
        sampled = run_scan(str(tmp_path), ScanOptions(sample_rows=60, seed=seed, now=shop_now))
        assert "loads" in results(sampled), seed
    # Read in full, a table that really is too short has no check (the test above); sampled, it
    # is proposed and judged nothing.
    write_loads(tmp_path, shop_now, lambda _ago, day: usual(day), days=20)
    short = results(run_scan(str(tmp_path), ScanOptions(sample_rows=60, now=shop_now)))["loads"]
    assert (short.evaluated, short.failed) == (0, 0) and "are not judged" in short.summary

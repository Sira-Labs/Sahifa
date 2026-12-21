"""Where failing rows cluster (spec 030): the rule that picks a segment, and the explanations
a scan attaches to its findings."""

from __future__ import annotations

import csv
import time
from datetime import datetime
from pathlib import Path

import pytest

from sahifa_core import explain
from sahifa_core.explain import Segment, binomial_tail, clearest, cluster
from sahifa_core.models import Finding, ScanReport
from sahifa_core.scan import ScanOptions, run_scan
from sahifa_core.synth import CLUSTER_COUNTRY, CLUSTER_STATUS


def segments(column: str, **counts: tuple[int, int]) -> list[Segment]:
    """`value=(failed, rows)` per segment."""
    return [Segment(column, value, failed, rows) for value, (failed, rows) in counts.items()]


# --- The rule --------------------------------------------------------------------------------


def test_binomial_tail() -> None:
    assert binomial_tail(0, 10, 0.3) == 1.0
    assert binomial_tail(10, 10, 0.5) == pytest.approx(0.5**10)
    assert binomial_tail(3, 5, 0.5) == pytest.approx(0.5)
    assert binomial_tail(1, 4, 0.25) == pytest.approx(1 - 0.75**4)
    assert binomial_tail(5, 5, 0.0) == 0.0 and binomial_tail(5, 5, 1.0) == 1.0
    assert binomial_tail(600, 1000, 0.5) < 1e-9  # no overflow on large counts
    assert binomial_tail(50_000, 100_000, 0.5) == pytest.approx(0.5, abs=0.01)
    # Far in the tail every term underflows: the sum must still stop at once.
    started = time.monotonic()
    assert binomial_tail(5_000_000, 10_000_000, 0.2) == 0.0
    assert time.monotonic() - started < 0.5


def test_a_segment_with_most_failures_and_a_higher_rate_explains() -> None:
    found = cluster(segments("country", FR=(23, 150), DE=(1, 450), AT=(1, 400)))
    assert found is not None and found.segment.value == "FR"
    assert (found.failed, found.rows) == (25, 1000)
    assert found.support == pytest.approx(0.92) and found.lift == pytest.approx((23 / 150) / (25 / 1000))


def test_failures_spread_like_the_rows_explain_nothing() -> None:
    # Half the failures in the segment that holds half the rows: support, but no lift.
    assert cluster(segments("country", DE=(50, 5000), FR=(50, 5000))) is None
    # The largest segment holds most failures, as it holds most rows.
    assert cluster(segments("country", DE=(80, 8000), FR=(12, 1000), AT=(8, 1000))) is None


def test_too_little_evidence_explains_nothing() -> None:
    assert cluster(segments("country", FR=(4, 10), DE=(0, 990))) is None  # fewer than five rows
    assert cluster(segments("country", FR=(2, 100), DE=(2, 900))) is None  # four failures in all
    assert cluster(segments("flag", yes=(10, 10))) is None  # one segment: nothing to compare with
    assert cluster([]) is None
    # A lift of two that chance produces: 6 of 10 failures in a segment with 30 % of the rows.
    assert cluster(segments("country", FR=(6, 300), DE=(4, 700))) is None
    assert explain.MIN_SUPPORT == 0.5 and explain.MIN_LIFT == 2.0 and explain.MIN_FAILED == 5


def test_a_segment_without_a_value_can_explain() -> None:
    found = cluster([Segment("region", None, 40, 60), Segment("region", "north", 2, 940)])
    assert found is not None and found.segment.value is None


def test_the_clearest_of_several_columns_is_named() -> None:
    by_country = cluster(segments("country", FR=(18, 150), DE=(7, 850)))
    by_status = cluster(segments("status", cancelled=(25, 200), paid=(0, 800)))
    assert by_country is not None and by_status is not None
    assert clearest([by_country, by_status]) is by_status
    assert clearest([]) is None


# --- In a scan -------------------------------------------------------------------------------


def finding(report: ScanReport, check: str, column: str) -> Finding:
    return next(f for f in report.findings if f.check_type == check and (f.column or "").startswith(column))


def test_the_faulty_shop_names_where_two_faults_come_from(shop_report: ScanReport) -> None:
    iban = finding(shop_report, "sah.semantic_format", "iban").explanation
    assert iban is not None and (iban.column, iban.value) == ("country", CLUSTER_COUNTRY)
    assert iban.failed_in_segment == iban.failed == 10 and iban.support == 1.0
    # 1,000 customers and the 10 written twice (spec 042).
    assert iban.rows == 1010 and iban.lift == pytest.approx(iban.rows / iban.rows_in_segment)
    assert iban.text.startswith(f"100.0 % of the failing rows (10 of 10) have country = {CLUSTER_COUNTRY}; ")
    assert "times as often as the table as a whole" in iban.text

    order = finding(shop_report, "sah.column_order", "ordered_at").explanation
    assert order is not None and (order.column, order.value) == ("status", CLUSTER_STATUS)
    assert order.failed_in_segment == 15 and order.lift > 3

    # Faults placed at random are not explained, and a check is not explained by its own column.
    explained = {f.check_id for f in shop_report.findings if f.explanation}
    assert explained == {
        "sah.semantic_format:customers:iban",
        "sah.column_order:orders:ordered_at,shipped_at",
    }
    result = next(
        r for a in shop_report.assets for r in a.checks if r.spec.id == "sah.semantic_format:customers:iban"
    )
    assert result.explanation == iban


def test_the_clean_shop_explains_nothing(clean_report: ScanReport) -> None:
    assert not [r for a in clean_report.assets for r in a.checks if r.explanation]


def test_only_findings_cost_queries(shop: Path, clean_shop: Path, shop_now: datetime) -> None:
    """One query per segment column of a table that has findings to explain; none elsewhere."""
    clean = run_scan(str(clean_shop), ScanOptions(sample_rows=0, now=shop_now))
    again = run_scan(str(clean_shop), ScanOptions(sample_rows=0, now=shop_now))
    assert clean.stats.queries == again.stats.queries
    faulty = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now))
    assert faulty.stats.queries_per_asset_max <= 30


def write_table(path: Path, header: list[str], rows: list[list[object]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


def test_a_cluster_in_a_sample_and_under_hostile_names(tmp_path: Path, shop_now: datetime) -> None:
    """Segment column and value go through the dialect: a name and a value that would break out
    of naive SQL are read as what they are."""
    column, value = 'so"urce; DROP TABLE x', "feed'); DELETE FROM t; --"
    rows: list[list[object]] = []
    for i in range(3000):
        bad = i % 100 == 0
        rows.append(
            [i, "N/A" if bad else f"user{i}@example.org", value if bad or i % 10 == 1 else f"feed {i % 3}"]
        )
    write_table(tmp_path / "contacts.csv", ["id", "email", column], rows)
    for sample_rows in (0, 1500):
        report = run_scan(str(tmp_path), ScanOptions(sample_rows=sample_rows, now=shop_now))
        found = finding(report, "sah.not_blank", "email").explanation
        assert found is not None, sample_rows
        assert (found.column, found.value) == (column, value)
        assert found.support == 1.0 and found.lift > 5
        assert f"have {column} = {value}; " in found.text


def test_a_python_checks_failing_values_are_found_again(tmp_path: Path, shop_now: datetime) -> None:
    """An invalid e-mail address is found by reading values; its rows are looked up by value,
    also when the value holds a quote."""
    rows: list[list[object]] = []
    for i in range(2000):
        bad = i % 50 == 0
        rows.append(
            [i, f"o'brien{i} at example" if bad else f"user{i}@example.org", "import" if bad else "web"]
        )
        if i % 4 == 0 and not bad:
            rows[-1][2] = "import"
    write_table(tmp_path / "people.csv", ["id", "email", "channel"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now))
    found = finding(report, "sah.semantic_format", "email").explanation
    assert found is not None and (found.column, found.value) == ("channel", "import")
    assert found.failed == 40 and found.failed_in_segment == 40


def test_missing_values_are_explained(tmp_path: Path, shop_now: datetime) -> None:
    """The most common finding: every row without a creation time came through one channel."""
    rows: list[list[object]] = []
    for i in range(4000):
        imported = i % 4 == 0
        missing = imported and i % 8 == 0
        rows.append([i, "" if missing else "2026-09-01 10:00:00", "import" if imported else "web"])
    write_table(tmp_path / "orders.csv", ["id", "created_at", "channel"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now))
    found = finding(report, "sah.not_null", "created_at").explanation
    assert found is not None and (found.column, found.value) == ("channel", "import")
    assert (found.failed_in_segment, found.failed, found.rows) == (500, 500, 4000)
    assert found.lift == pytest.approx(4.0)


def test_more_failing_values_than_are_looked_up_get_no_explanation(
    tmp_path: Path, shop_now: datetime
) -> None:
    """600 distinct invalid addresses spread evenly over the channels, spelled with their
    channel. Looking up the first 500 by spelling would find them in the channels that sort
    first and call that the cause."""
    channels = ["a-web", "b-shop", "c-import", "d-partner"]
    rows: list[list[object]] = []
    for i in range(15_000):
        channel = channels[i % 4]
        bad = i % 25 == 0
        rows.append([i, f"zz {channel} {i:05d} at example" if bad else f"user{i}@example.org", channel])
    write_table(tmp_path / "people.csv", ["id", "email", "channel"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now))
    invalid = finding(report, "sah.semantic_format", "email")
    assert invalid.failed == 600 and invalid.explanation is None
    # With fewer of them (the first 400 rows' worth dropped) every failing value is looked up,
    # and they are spread evenly: still no explanation, now because there is no cluster.
    write_table(tmp_path / "people.csv", ["id", "email", "channel"], rows[5000:])
    fewer = finding(
        run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=shop_now)), "sah.semantic_format", "email"
    )
    assert fewer.failed == 400 and fewer.explanation is None


def test_a_failing_explanation_query_costs_only_the_explanation(
    shop: Path, shop_report: ScanReport, shop_now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout in the extra queries leaves every check and finding of the asset as it was."""
    from sahifa_core import scan as scan_module
    from sahifa_core.connectors.base import Connector
    from sahifa_core.errors import SourceError

    plain = Connector.query

    def failing(self: Connector, sql: str) -> list[tuple[object, ...]]:
        if " AS v, SUM(CASE" in sql:
            raise SourceError("canceling statement due to statement timeout")
        return plain(self, sql)

    monkeypatch.setattr(Connector, "query", failing)
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now))
    assert [f.check_id for f in report.findings] == [f.check_id for f in shop_report.findings]
    assert not [f for f in report.findings if f.explanation]
    assert scan_module.SEGMENT_COLUMNS == 8


def test_counts_that_differ_from_the_checks_get_no_explanation(
    shop: Path, shop_report: ScanReport, shop_now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check and explanation are separate statements. When the source changed in between, the
    segments no longer add up to the finding's failing rows, and nothing is said."""
    from sahifa_core.connectors.base import Connector

    plain = Connector.query

    def one_more(self: Connector, sql: str) -> list[tuple[object, ...]]:
        rows = plain(self, sql)
        if " AS v, SUM(CASE" in sql and rows:
            first = list(rows[0])
            for at in range(1, len(first), 2):  # a failing row per check that arrived after it ran
                first[at] = int(first[at] or 0) + 1
            rows = [tuple(first), *rows[1:]]
        return rows

    monkeypatch.setattr(Connector, "query", one_more)
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now))
    assert [f.check_id for f in report.findings] == [f.check_id for f in shop_report.findings]
    assert not [f for f in report.findings if f.explanation]
    for f in shop_report.findings:
        if f.explanation:
            assert f.explanation.failed == f.failed


def test_a_long_or_unprintable_value_is_kept_short_and_on_one_line() -> None:
    from sahifa_core.explain import Cluster
    from sahifa_core.scan import SEGMENT_VALUE_SHOWN, explanation_of

    def explained(value: str | None):  # type: ignore[no-untyped-def]
        return explanation_of(Cluster(Segment("note", value, 40, 100), failed=50, rows=1000))

    long = explained("x" * 5000)
    assert long.value == "x" * SEGMENT_VALUE_SHOWN and len(long.text) < SEGMENT_VALUE_SHOWN + 250
    assert f"note = {'x' * SEGMENT_VALUE_SHOWN}…;" in long.text  # marked as cut
    assert "…" not in explained("x" * SEGMENT_VALUE_SHOWN).text
    assert long.value_truncated and not explained("x" * SEGMENT_VALUE_SHOWN).value_truncated
    broken = explained("line one\nline two\x1b[31m")
    assert broken.value == "line one\nline two\x1b[31m"  # the value as it is, for the page
    assert (
        "\n" not in broken.text
        and "\x1b" not in broken.text
        and "note = line one line two [31m;" in broken.text
    )
    assert "have note = empty text;" in explained("").text and explained("").value == ""
    assert "have note = empty text;" in explained("   ").text
    assert "have note = no value;" in explained(None).text and explained(None).value is None

"""A scan with saved checks (spec 007): locked and retired checks change the report."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from sahifa_core.models import CheckStatus, Dimension, ScanReport
from sahifa_core.scan import ScanOptions, run_scan


def test_saved_checks_change_the_report(shop: Path, shop_report: ScanReport, shop_now: datetime) -> None:
    specs = {s.id: s for s in shop_report.checks}
    retired = specs["sah.foreign_key:orders:customer_id"].model_copy(update={"status": CheckStatus.RETIRED})
    locked = specs["sah.accepted_values:orders:status"].model_copy(update={"status": CheckStatus.LOCKED})
    report = run_scan(
        str(shop), ScanOptions(sample_rows=0, now=shop_now), saved={"orders": [retired, locked]}
    )

    before = next(a for a in shop_report.assets if a.ref.label == "orders")
    after = next(a for a in report.assets if a.ref.label == "orders")
    results = {r.spec.id: r for r in after.checks}
    assert retired.id not in results and retired.id not in {s.id for s in report.checks}
    assert retired.id not in {f.check_id for f in report.findings}
    assert results[locked.id].spec.status == CheckStatus.LOCKED
    assert locked.id not in {r.spec.id for r in report.proposed}
    assert {s.id: s.status for s in report.checks}[locked.id] == CheckStatus.LOCKED

    # The retired check leaves consistency; the locked baseline now counts toward validity.
    consistency, validity = Dimension.CONSISTENCY, Dimension.VALIDITY
    assert after.score.dimensions[consistency].checks == before.score.dimensions[consistency].checks - 1
    assert after.score.dimensions[consistency].value > before.score.dimensions[consistency].value
    assert after.score.dimensions[validity].checks == before.score.dimensions[validity].checks + 1
    assert report.stats.checks_proposed == shop_report.stats.checks_proposed - 1


def test_report_lists_every_reconciled_check(shop_report: ScanReport) -> None:
    evaluated = {r.spec.id for a in shop_report.assets for r in a.checks}
    assert {s.id for s in shop_report.checks} == evaluated
    assert len(shop_report.checks) == len(evaluated)
    # Evaluation never leaks into the persisted spec (freshness notes the age it measured).
    assert all("age_hours" not in s.params for s in shop_report.checks)


def test_scan_measures_against_the_given_time(
    shop: Path, shop_report: ScanReport, shop_now: datetime
) -> None:
    """The shop has a date 40 days ahead: in the future at its own time, in the past later."""
    assert shop_report.started_at == shop_now
    assert any(f.check_type == "sah.future_dates" for f in shop_report.findings)
    later = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now + timedelta(days=60)))
    assert later.started_at == shop_now + timedelta(days=60)
    assert not any(f.check_type == "sah.future_dates" for f in later.findings)


def shop_database(path: Path) -> Path:
    """A DuckDB database with two tables and a view over both."""
    import duckdb

    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE customers (id integer, email varchar)")
    con.execute("CREATE TABLE orders (id integer, customer_id integer, total double)")
    con.execute("INSERT INTO customers VALUES (1, 'a@example.org'), (2, NULL)")
    con.execute("INSERT INTO orders VALUES (1, 1, 10.0), (2, 1, 5.0)")
    con.execute(
        "CREATE VIEW v_orders AS SELECT o.id AS order_id, lower(c.email) AS email, o.total "
        "FROM orders o JOIN customers c ON c.id = o.customer_id"
    )
    con.close()
    return path


def test_scan_reports_view_lineage(tmp_path: Path) -> None:
    """The scan reads a view's SQL and records which upstream column each column comes from (spec 044)."""
    report = run_scan(str(shop_database(tmp_path / "shop.duckdb")), ScanOptions(sample_rows=0))
    views = {entry.asset.label: entry for entry in report.lineage}
    assert set(views) == {"v_orders"}
    view = views["v_orders"]
    assert view.error is None and view.source == "view"
    assert {(e.downstream.column, e.upstream.label) for e in view.edges} == {
        ("order_id", "orders.id"),
        ("email", "customers.email"),
        ("total", "orders.total"),
    }
    assert [r.label for r in view.references] == ["customers", "orders"]


def test_scan_records_a_view_it_cannot_parse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Broken view SQL is recorded on the lineage entry; the scan still succeeds (spec 044)."""
    from sahifa_core.connectors.duckdb import DuckDBConnector

    monkeypatch.setattr(DuckDBConnector, "view_definition", lambda self, ref: "SELECT FROM WHERE (")
    report = run_scan(str(shop_database(tmp_path / "broken.duckdb")), ScanOptions(sample_rows=0))
    assert len(report.lineage) == 1
    entry = report.lineage[0]
    assert entry.error is not None and "cannot parse" in entry.error
    assert entry.edges == []
    assert {a.ref.name for a in report.assets} == {"customers", "orders", "v_orders"}


def test_tables_have_no_lineage(tmp_path: Path) -> None:
    """Files and tables are not views: their own columns start the chain."""
    report = run_scan(str(shop_database(tmp_path / "tables.duckdb")), ScanOptions(sample_rows=0))
    assert all(entry.asset.kind == "view" for entry in report.lineage)


def test_scan_records_a_view_without_a_definition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A view whose SQL the source no longer gives is an entry with an error (spec 044)."""
    from sahifa_core.connectors.duckdb import DuckDBConnector

    monkeypatch.setattr(DuckDBConnector, "view_definition", lambda self, ref: None)
    report = run_scan(str(shop_database(tmp_path / "nodef.duckdb")), ScanOptions(sample_rows=0))
    assert len(report.lineage) == 1
    entry = report.lineage[0]
    assert entry.error is not None and "no view definition" in entry.error
    assert entry.edges == []

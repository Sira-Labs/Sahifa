"""Approximate functional dependencies (spec 041, check 22): the search on hand-made rows, its
column choice, and the planted `city → country` dependency of the shop."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sahifa_core import contract, functional
from sahifa_core.checks import BY_TYPE
from sahifa_core.models import (
    CheckResult,
    CheckSpec,
    CheckStatus,
    ColumnProfile,
    LogicalType,
    ScanReport,
)
from sahifa_core.scan import ScanOptions, run_scan
from sahifa_core.synth import write_shop

FD = "sah.functional_dependency"
NOW = datetime(2026, 10, 2, 6, 0, tzinfo=UTC)


def profile(
    name: str, distinct: int, *, rows: int = 100, non_null: int | None = None, semantic: str | None = None
) -> ColumnProfile:
    nn = rows if non_null is None else non_null
    return ColumnProfile(
        name=name,
        position=0,
        physical_type="VARCHAR",
        logical_type=LogicalType.TEXT,
        semantic_type=semantic,
        rows=rows,
        nulls=rows - nn,
        distinct=distinct,
    )


def cities(n: int = 60) -> list[tuple[Any, ...]]:
    """`city`, `country` (planted), `size`: Berlin→DE, Wien→AT, size varies."""
    pairs = [("Berlin", "DE"), ("Wien", "AT")]
    return [(pairs[i % 2][0], pairs[i % 2][1], i % 3) for i in range(n)]


# --- the search ------------------------------------------------------------------------------


def test_discover_ranks_the_exact_dependency_first() -> None:
    found = functional.discover(["city", "country", "size"], cities())
    assert found
    top = found[0]
    assert (top.determinant, top.dependent) == (("city",), "country")
    assert (top.rows, top.violations, top.groups) == (60, 0, 2)
    assert top.confidence == 1.0


def test_discover_skips_a_pair_when_one_column_already_determines() -> None:
    """zip → city → country holds; no pair for a dependent one of its columns already
    determines is reported."""
    noise = [3, 1, 4, 1, 5, 9, 2, 6, 5, 3, 5, 8, 9, 7, 9, 3, 2, 3, 8, 4, 6, 2, 6, 4, 3, 3]
    rows = []
    for i in range(80):
        city = ["Berlin", "Wien", "Paris", "Oslo"][i % 4]
        zipcode = f"{city}-{i % 2}"
        country = {"Berlin": "DE", "Wien": "AT", "Paris": "FR", "Oslo": "NO"}[city]
        rows.append((zipcode, city, country, noise[i % len(noise)]))
    found = functional.discover(["zip", "city", "country", "n"], rows)
    pairs = {(c.determinant, c.dependent) for c in found}
    assert (("city",), "country") in pairs
    assert (("zip",), "city") in pairs
    assert (("zip",), "country") in pairs
    pairs_to_shown = {(c.determinant, c.dependent) for c in found if c.dependent in ("city", "country")}
    assert all(len(det) == 1 for det, _dep in pairs_to_shown), pairs_to_shown


def test_discover_finds_a_two_column_determinant_and_ranks_a_one_column_one_first() -> None:
    """`a → b` and `(x, y) → z` both hold exactly: neither x nor y alone determines z, and on
    equal confidence a one-column determinant ranks before the pair (behaviour 4)."""
    rows = []
    for i in range(90):
        a, x, y = i % 2, i % 3, (i // 3) % 2
        rows.append((f"A{a}", f"B{a}", f"X{x}", f"Y{y}", f"Z{x}{y}"))
    found = functional.discover(["a", "b", "x", "y", "z"], rows)
    by = {(c.determinant, c.dependent): c for c in found}
    pair = by[(("x", "y"), "z")]
    assert (pair.rows, pair.violations, pair.groups) == (90, 0, 6)
    assert pair.confidence == 1.0
    assert not any(len(c.determinant) == 1 and c.dependent == "z" for c in found)
    one = found.index(by[(("a",), "b")])
    at = found.index(pair)
    assert one < at
    # Every one-column determinant of the same confidence comes before the pair.
    assert all(i < at for i, c in enumerate(found) if c.confidence == 1.0 and len(c.determinant) == 1)


def test_discover_counts_only_the_rows_beyond_the_most_frequent_value() -> None:
    """A large group with one odd row breaks by one row, not by the group's size."""
    rows = [("Berlin", "DE")] * 90 + [("Berlin", "FR")] + [("Wien", "AT")] * 58 + [("Wien", "DE")]
    found = functional.discover(["city", "country"], rows)
    top = next(c for c in found if (c.determinant, c.dependent) == (("city",), "country"))
    assert (top.groups, top.rows, top.violations) == (2, 150, 2)
    assert top.confidence == pytest.approx(1 - 2 / 150)


def test_discover_rejects_more_than_two_percent_violations() -> None:
    rows = [("Berlin", "DE")] * 45 + [("Berlin", "FR")] * 5 + [("Wien", "AT")] * 50
    found = functional.discover(["city", "country"], rows)
    assert [c for c in found if c.dependent == "country"] == []


def test_discover_ignores_nulls_on_either_side() -> None:
    rows = [("Berlin", "DE")] * 30 + [("Wien", "AT")] * 30 + [(None, "DE")] * 10 + [("Berlin", None)] * 10
    found = functional.discover(["city", "country"], rows)
    top = found[0]
    assert (top.rows, top.violations) == (60, 0)


def test_discover_needs_enough_rows_repeats_and_two_values() -> None:
    assert functional.discover(["city", "country"], cities(29)) == []
    # A unique column is no determinant and no dependent: it agrees with nothing.
    rows = [(f"c{i}", f"v{i % 3}", f"u{i}") for i in range(60)]
    assert functional.discover(["city", "region", "id"], rows) == []
    # A constant column has one value: every determinant would "hold", so it is no dependent.
    flat = [(f"c{i % 4}", "x") for i in range(60)]
    assert functional.discover(["city", "country"], flat) == []


def test_discover_caps_nothing_but_sorts_strongest_first() -> None:
    rows = []
    for i in range(100):
        rows.append((f"a{i % 5}", f"b{i % 5}", f"c{i % 3}", "x" if i % 5 else "y"))
    found = functional.discover(["a", "b", "c", "d"], rows)
    assert found
    confidences = [c.confidence for c in found]
    assert confidences == sorted(confidences, reverse=True)


# --- the columns -------------------------------------------------------------------------------


def test_dependency_columns_skip_personal_unique_constant_and_wide() -> None:
    columns = [
        profile("steuer_id", 10, semantic="eu_vat"),
        profile("email", 100, semantic="email"),
        profile("id", 100, non_null=100),  # unique
        profile("constant", 1),
        profile("wide", 900),
        profile("city", 10),
        profile("country", 3),
    ]
    names = [c.name for c in functional.dependency_columns(columns)]
    assert names == ["country", "city"]  # ordered by (distinct, name)


def test_dependency_columns_keep_at_most_eight() -> None:
    columns = [profile(f"c{i:02d}", 10 + i) for i in range(12)]
    assert len(functional.dependency_columns(columns)) == functional.MAX_COLUMNS


# --- the shop -----------------------------------------------------------------------------------


def fd_results(report: ScanReport) -> list[CheckResult]:
    return [r for a in report.assets if a.ref.label == "customers" for r in a.checks if r.spec.type == FD]


def locked(report: ScanReport) -> dict[str, list[CheckSpec]]:
    saved: dict[str, list[CheckSpec]] = {}
    for spec in report.checks:
        if spec.type == FD:
            saved.setdefault(spec.asset.label, []).append(
                spec.model_copy(update={"status": CheckStatus.LOCKED})
            )
    return saved


@pytest.fixture(scope="module")
def clean_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("fd_clean")
    write_shop(d, rows=5000, clean=True, now=NOW)
    return d


@pytest.fixture(scope="module")
def faulty_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("fd_faulty")
    write_shop(d, rows=5000, now=NOW)
    return d


@pytest.fixture(scope="module")
def drift_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("fd_drift")
    write_shop(d, rows=5000, drift=True, now=NOW)
    return d


def scan(directory: Path, saved: dict[str, list[CheckSpec]] | None = None) -> ScanReport:
    return run_scan(str(directory), ScanOptions(sample_rows=0, now=NOW), saved=saved)


def test_the_clean_shop_proposes_city_to_country_first(clean_dir: Path) -> None:
    report = scan(clean_dir)
    results = fd_results(report)
    assert results
    top = results[0]
    assert (top.spec.asset.label, top.spec.column) == ("customers", None)
    assert top.spec.columns == ["city", "country"]
    assert top.spec.params == {"determinant": ["city"], "dependent": "country", "confidence": 1.0}
    assert top.spec.status == CheckStatus.PROPOSED and top.spec.kind == "baseline"
    assert (top.evaluated, top.failed, top.passed) == (1000, 0, True)
    assert not any(f.check_type == FD for f in report.findings)


def test_a_locked_dependency_reports_the_rows_that_break_it(faulty_dir: Path) -> None:
    first = scan(faulty_dir)
    proposed = next(r for r in fd_results(first) if r.spec.params.get("determinant") == ["city"])
    assert proposed.spec.status == CheckStatus.PROPOSED
    assert proposed.spec.params["dependent"] == "country"
    # The faulty twin's customers are 1,000 rows plus the 10 duplicates spec 042 plants there.
    assert 0 < proposed.failed <= 20 and proposed.evaluated == 1010
    assert not any(f.check_type == FD for f in first.findings)  # a proposal does not score

    second = scan(faulty_dir, locked(first))
    finding = next(f for f in second.findings if f.check_type == FD)
    assert (finding.asset, finding.column, finding.severity.value) == (
        "customers",
        "city, country",
        "medium",
    )
    assert finding.evaluated == 1010 and 0 < finding.failed <= 20
    assert "city → country" in finding.summary and finding.next_step
    assert finding.examples, "a broken dependency names the differing pairs"
    assert all(" → " in (e.value or "") for e in finding.examples)
    assert any((e.value or "").endswith("→ FR") for e in finding.examples)  # the broken IBANs


def test_a_locked_dependency_on_the_clean_shop_has_no_finding(clean_dir: Path) -> None:
    first = scan(clean_dir)
    second = scan(clean_dir, locked(first))
    assert not any(f.check_type == FD for f in second.findings)
    assert all(r.passed for r in fd_results(second))


def test_the_clean_dependency_still_holds_on_the_drift_shop(clean_dir: Path, drift_dir: Path) -> None:
    """The drift twin carries one fault per baseline check, none on `customers.city` or
    `country`: the dependency locked on the clean twin is not reported there."""
    first = scan(clean_dir)
    second = scan(drift_dir, locked(first))
    assert not any(f.check_type == FD for f in second.findings)
    assert all(r.passed for r in fd_results(second))


def test_a_table_without_eligible_columns_proposes_nothing(tmp_path: Path) -> None:
    """Two unique columns and a constant: nothing to mine."""
    (tmp_path / "codes.csv").write_text(
        "id,value\n" + "".join(f"{i},x\n" for i in range(50)), encoding="utf-8"
    )
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not any(r.spec.type == FD for a in report.assets for r in a.checks)


def test_a_table_proposes_at_most_five_dependencies(tmp_path: Path) -> None:
    """Seven columns determined by `grp`, one of them less strongly: only the five strongest
    are proposed, strongest first."""
    lines = ["grp," + ",".join(f"x{i}" for i in range(1, 7))]
    for i in range(60):
        g = i % 4
        lines.append(f"g{g}," + ",".join(f"v{v[g]}" for v in _VECTORS))
    lines.append("g0," + ",".join(f"v{v[0]}" for v in _VECTORS[:5]) + ",v0")  # breaks grp → x6
    (tmp_path / "wide.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    found = [r for a in report.assets for r in a.checks if r.spec.type == FD]
    assert len(found) == functional.MAX_PROPOSALS == 5
    assert all(r.spec.status == CheckStatus.PROPOSED for r in found)
    confidences = [r.spec.params["confidence"] for r in found]
    assert confidences == sorted(confidences, reverse=True)
    # The five exact ones are proposed; the weaker x6 (0.9836) is the one dropped.
    assert [r.spec.params["dependent"] for r in found] == ["x1", "x2", "x3", "x4", "x5"]
    assert confidences == [1.0] * 5


# Six distinct functions of the four `grp` values: no column determines another, pairs of them
# do. Used to check the proposal cap picks the strongest dependencies.
_VECTORS = (
    (0, 0, 1, 1),
    (0, 1, 0, 1),
    (0, 0, 0, 1),
    (0, 1, 0, 0),
    (0, 0, 1, 0),
    (1, 0, 0, 0),
)


def test_a_locked_pair_dependency_counts_and_names_the_breaking_rows(tmp_path: Path) -> None:
    """A two-column determinant: proposed, locked, and evaluated with one arrow in the example."""
    lines = ["grp1,grp2,val"]
    for i in range(90):
        g1, g2 = i % 3, (i // 3) % 3
        lines.append(f"a{g1},b{g2},v{g1}{g2}")
    lines.append("a0,b0,vXX")  # one row breaks (a0, b0) → v00
    (tmp_path / "pairs.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    pair = next(
        r
        for a in first.assets
        for r in a.checks
        if r.spec.type == FD and r.spec.params.get("determinant") == ["grp1", "grp2"]
    )
    assert pair.spec.columns == ["grp1", "grp2", "val"]
    assert pair.spec.params["dependent"] == "val"
    assert pair.spec.status == CheckStatus.PROPOSED

    second = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved=locked(first))
    finding = next(f for f in second.findings if f.check_type == FD and f.column == "grp1, grp2, val")
    assert (finding.evaluated, finding.failed) == (91, 1)
    assert "grp1, grp2 → val" in finding.summary
    values = [e.value or "" for e in finding.examples]
    assert values == ["a0, b0 → vXX"], values


def test_a_column_named_like_an_internal_alias_is_measured_correctly(tmp_path: Path) -> None:
    """A dependent called `total` or `cnt` meets no computed column: the count stays exact."""
    lines = ["total,cnt,v"]
    for i in range(90):
        lines.append(f"g{i % 3},c{i % 3},v{i % 2}")
    lines.append("g0,cx,v0")
    (tmp_path / "aliases.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    second = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved=locked(first))
    finding = next(f for f in second.findings if f.check_type == FD and f.column == "total, cnt")
    assert finding.evaluated == 91 and finding.failed == 1
    values = [e.value or "" for e in finding.examples]
    assert "g0 → cx" in values, values


def test_a_tie_keeps_the_lexicographically_first_dependent_value(tmp_path: Path) -> None:
    """Equal counts of 2 and 10: the text order puts "10" first, so "2" is the breaking row."""
    lines = ["grp,val"]
    for g in range(40):
        lines.extend([f"g{g},10"] * 20)
    lines.extend(["tie,2", "tie,10"])
    (tmp_path / "ties.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert any(
        r.spec.params.get("determinant") == ["grp"] and r.spec.params.get("dependent") == "val"
        for a in first.assets
        for r in a.checks
    )
    second = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved=locked(first))
    finding = next(f for f in second.findings if f.check_type == FD)
    values = [e.value or "" for e in finding.examples]
    assert finding.failed == 1
    assert any(v.endswith("→ 2") for v in values), values
    assert not any(v.endswith("→ 10") for v in values), values


def test_the_check_is_not_in_the_accuracy_benchmark() -> None:
    check = BY_TYPE[FD]
    assert not check.generated and check.kind == "baseline" and check.own_query
    assert check.own_query and check.evaluation == "sql"


def test_its_parameters_have_a_contract_form() -> None:
    params = {"determinant": ["city"], "dependent": "country", "confidence": 0.99}
    assert contract.params_problem(FD, params) is None
    assert contract.params_problem(FD, {**params, "confidence": 1.5}) is not None
    assert contract.SHAPE[FD] == "columns"
    assert contract.COLUMNS_NEEDED[FD](2) and contract.COLUMNS_NEEDED[FD](3)
    assert not contract.COLUMNS_NEEDED[FD](1) and not contract.COLUMNS_NEEDED[FD](4)

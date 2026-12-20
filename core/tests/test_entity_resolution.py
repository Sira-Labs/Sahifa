"""Entity resolution with Splink (spec 042, check 27): the linkage on hand-made rows, the
columns it compares, and the planted duplicate customers of the shop."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from sahifa_core import entity
from sahifa_core.checks import BY_TYPE
from sahifa_core.models import CheckStatus, ColumnProfile, LogicalType, ScanReport
from sahifa_core.scan import ScanOptions, run_scan
from sahifa_core.sql import DuckDBDialect
from sahifa_core.synth import write_shop

NOW = datetime(2026, 10, 2, 6, 0, tzinfo=UTC)
CHECK = "sah.near_duplicates"

FIRST = ["Anna", "Bilal", "Clara", "David", "Elif", "Farid", "Greta", "Hamza"]
LAST = ["Schmidt", "Yilmaz", "Weber", "Haddad", "Fischer", "Rahman", "Wagner", "Becker"]


def profile(name: str, distinct: int, *, kind: LogicalType = LogicalType.TEXT) -> ColumnProfile:
    return ColumnProfile(
        name=name,
        position=0,
        physical_type="VARCHAR",
        logical_type=kind,
        rows=100,
        nulls=0,
        distinct=distinct,
    )


def people(n: int = 40) -> list[tuple[Any, ...]]:
    """`n` distinct people: `(uid, name, email, phone)`, each value its own."""
    rows = []
    for i in range(1, n + 1):
        first, last = FIRST[(i - 1) % len(FIRST)], LAST[((i - 1) // len(FIRST)) % len(LAST)]
        rows.append(
            (i, f"{first} {last}", f"{first.lower()}.{last.lower()}{i}@example.org", f"+49 30 {1000000 + i}")
        )
    return rows


def rewritten(row: tuple[Any, ...]) -> tuple[Any, ...]:
    """The same record written differently, under an id of its own: doubled spaces in the
    name, the e-mail in capitals."""
    return (row[0] + 1000, f"  {str(row[1]).replace(' ', '  ')} ", str(row[2]).upper(), row[3])


# --- the columns -----------------------------------------------------------------------------


def test_matching_columns_takes_text_columns_most_distinct_first_and_caps() -> None:
    columns = [
        profile("id", 100, kind=LogicalType.INTEGER),
        profile("country", 1),
        profile("city", 10),
        profile("name", 40),
        profile("email", 100),
        profile("invoice", 90),
        profile("street", 80),
        profile("note", 70),
    ]
    names = [c.name for c in entity.matching_columns(columns)]
    assert names == ["email", "invoice", "street", "note", "name"]  # the five most distinct text columns
    assert "id" not in names and "country" not in names and "city" not in names


def test_matching_columns_need_two_columns_to_compare() -> None:
    """A table with one categorical text column: one matching column, fewer than two."""
    columns = [profile("id", 100, kind=LogicalType.INTEGER), profile("city", 10), profile("country", 1)]
    assert [c.name for c in entity.matching_columns(columns)] == ["city"]
    assert len(entity.matching_columns(columns)) < 2


def test_normalise_lowercases_and_collapses_whitespace() -> None:
    assert entity.normalise("  Anna   Schmidt ") == "anna schmidt"
    assert entity.normalise("ANNA.SCHMIDT1@EXAMPLE.ORG") == "anna.schmidt1@example.org"
    assert entity.normalise(None) is None


def test_blocking_columns_skip_a_block_too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entity, "MAX_BLOCK", 5)
    columns = ["name", "phone"]
    values = {
        "name": ["anna", "anna 2", "bernd", "clara", "dora", "erik"],
        "phone": ["+49 1"] * 6,  # one block of six rows: too large
    }
    assert entity.blocking_columns(columns, values) == ["name"]  # "ann" has two rows
    assert entity.blocking_columns(columns, {"name": ["anna"] * 6, "phone": ["+49 1"] * 6}) == []


# --- the linkage --------------------------------------------------------------------------------


def test_resolve_links_the_planted_duplicates_with_their_match_weight() -> None:
    rows = people(40)
    found = entity.resolve(["name", "email", "phone"], [*rows, rewritten(rows[0]), rewritten(rows[10])])
    assert (found.rows, found.duplicates) == (42, 2)
    assert [c.ids for c in found.clusters] == [(1, 1001), (11, 1011)]
    examples = found.examples()
    assert len(examples) == 2
    assert all("match weight" in text and " ≈ " in text for text, _count in examples)
    assert any("Anna  Schmidt" in text or "ANNA.SCHMIDT1" in text for text, _count in examples)
    assert [count for _text, count in examples] == [2, 2]


def test_resolve_finds_nothing_in_rows_without_duplicates() -> None:
    found = entity.resolve(["name", "email", "phone"], people(40))
    assert (found.links, found.clusters, found.duplicates) == ((), (), 0)


def test_resolve_is_deterministic() -> None:
    rows = people(40)
    rows.append(rewritten(rows[3]))
    first, again = (
        entity.resolve(["name", "email", "phone"], rows),
        entity.resolve(["name", "email", "phone"], rows),
    )
    assert first.links == again.links and first.clusters == again.clusters


def test_resolve_needs_two_columns_and_enough_rows() -> None:
    rows = people(40)
    assert entity.resolve(["email"], rows).links == ()
    assert entity.resolve(["name", "email", "phone"], rows[: entity.MIN_ROWS - 1]).links == ()
    # Rows too few: a duplicate pair is not linked either.
    short = [*rows[: entity.MIN_ROWS - 2], rewritten(rows[0])]
    assert entity.resolve(["name", "email", "phone"], short).links == ()


def test_resolve_links_a_small_customer_table_when_a_level_collapses() -> None:
    """A 100-row customer table: the EM pass on the finest blocking rule can drive a level's m
    below what a double can hold. The linkage tries the next rule in a fresh linker and still
    links the five planted duplicates (GLM review of #103)."""
    import random

    rng = random.Random(0)
    first = [
        "Anna",
        "Bilal",
        "Clara",
        "David",
        "Elif",
        "Farid",
        "Greta",
        "Hamza",
        "Ines",
        "Jonas",
        "Karim",
        "Lea",
        "Mina",
        "Nora",
        "Omar",
        "Paula",
        "Qasim",
        "Rosa",
        "Sven",
        "Tamar",
    ]
    last = [
        "Schmidt",
        "Yilmaz",
        "Weber",
        "Haddad",
        "Fischer",
        "Rahman",
        "Wagner",
        "Becker",
        "Koch",
        "Klein",
        "Lang",
        "Mert",
        "Neumann",
        "Otto",
    ]
    cities = ["Berlin", "Hamburg", "München", "Köln", "Frankfurt", "Wien", "Zürich", "Leipzig"]
    rows: list[tuple[Any, ...]] = []
    for i in range(1, 101):
        given, family = rng.choice(first), rng.choice(last)
        rows.append(
            (
                i,
                f"{given} {family}",
                f"{given.lower()}.{family.lower()}{i}@example.org",
                f"+49 30 {rng.randrange(1000000, 9999999)}",
                rng.choice(cities),
            )
        )
    planted: list[tuple[int, int]] = []
    for j in range(5):
        src = rows[j]
        planted.append((src[0], src[0] + 1000))
        rows.append(
            (
                src[0] + 1000,
                f"  {str(src[1]).replace(' ', '  ')} ",
                str(src[2]).upper(),
                src[3],
                src[4],
            )
        )
    found = entity.resolve(["name", "email", "phone", "city"], rows)
    assert found.rows == 105
    for left, right in planted:
        assert any({left, right} <= set(c.ids) for c in found.clusters), (left, right)


def test_resolve_without_a_usable_blocking_rule_links_nothing() -> None:
    """Every value starts alike: every blocking rule would have a block larger than MAX_BLOCK."""
    rows = [
        (i, f"same {i}", f"same{i}@example.org", "+49 30 1234567") for i in range(1, entity.MAX_BLOCK + 60)
    ]
    found = entity.resolve(["name", "email", "phone"], [*rows, rewritten(rows[0])])
    assert found.links == () and found.rows == len(rows) + 1


# --- the shop -----------------------------------------------------------------------------------


def near_duplicates(report: ScanReport) -> list[Any]:
    return [r for a in report.assets for r in a.checks if r.spec.type == CHECK]


def test_the_faulty_shop_reports_the_planted_duplicate_customers(shop_report: ScanReport) -> None:
    results = near_duplicates(shop_report)
    assert [r.spec.asset.label for r in results] == ["customers"]  # not products, orders, events
    result = results[0]
    assert result.spec.id.startswith(f"{CHECK}:customers:")
    assert result.spec.status == CheckStatus.ACTIVE and result.spec.kind == "rule"
    assert set(result.spec.columns) == {"name", "email", "iban", "phone", "city"}
    assert result.spec.column is None and result.spec.params == {}
    # 1,000 customers and the 10 written twice (spec 042).
    assert (result.evaluated, result.failed) == (1010, 10)
    assert (
        result.summary
        == "10 of the 1,010 rows compared in customers are probable duplicates of another row (0.99 %)."
    )
    # Every compared column that identifies a customer is personal: the examples are masked.
    assert result.examples and all(e.masked for e in result.examples)
    finding = next(f for f in shop_report.findings if f.check_id == result.spec.id)
    assert finding.check_type == CHECK and finding.failed == 10
    # The finding carries the query that read the rows (spec 042).
    assert finding.sql and "md5" in finding.sql, finding.sql
    # The finding's query is the read `_rows` runs: one row past the limit shows a cut group.
    assert f"LIMIT {entity.MATCH_ROWS + 1}" in finding.sql, finding.sql
    assert BY_TYPE[CHECK].evaluation == "records" and BY_TYPE[CHECK].level == "asset"


def test_a_source_column_named_sahifa_uid_is_not_shadowed_by_the_row_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source column called like the linkage's row-number alias keeps its own values: the
    alias is renamed when a source column has that name (DeepSeek review of #103), in any
    case — identifiers are case-insensitive (DeepSeek review, round 4)."""
    import duckdb

    from sahifa_core.checks import catalogue

    for header in ("sahifa_uid", "SAHIFA_UID"):
        db = tmp_path / f"store-{header}.duckdb"
        con = duckdb.connect(str(db))
        con.execute(
            f"CREATE TABLE customers ({header} VARCHAR, name VARCHAR, email VARCHAR, "
            "phone VARCHAR, city VARCHAR)"
        )
        for i in range(1, 41):
            con.execute(
                "INSERT INTO customers VALUES (?, ?, ?, ?, ?)",
                [f"SH-{i:04d}", f"Person {i}", f"p{i}@example.org", f"+49 30 {1000000 + i}", "Berlin"],
            )
        con.close()

        captured: list[tuple[tuple[str, ...], list[tuple[Any, ...]]]] = []

        def fake_resolve(columns: Any, rows: Any, sink: Any = captured) -> entity.Resolution:
            sink.append((tuple(columns), [tuple(r) for r in rows]))
            return entity.Resolution(len(rows), tuple(columns), table=tuple(tuple(r) for r in rows))

        monkeypatch.setattr(catalogue.entity, "resolve", fake_resolve)
        run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
        assert len(captured) == 1
        columns, rows = captured[0]
        assert header in columns
        index = columns.index(header) + 1  # rows are (uid, value of each column)
        assert {row[index] for row in rows} == {f"SH-{i:04d}" for i in range(1, 41)}
        assert [row[0] for row in rows] == list(range(1, 41))


def test_the_clean_shop_has_no_near_duplicate_check(clean_report: ScanReport) -> None:
    assert near_duplicates(clean_report) == []
    assert not [f for f in clean_report.findings if f.check_type == CHECK]


def test_a_table_above_the_read_limit_is_read_in_a_consistent_sample(tmp_path: Any) -> None:
    """2,020 customers (above MATCH_ROWS): the read keeps the records of one hash bucket, so
    identical copies are read together, and the ratio estimates the table's share with an
    interval against the table's 2,020 rows (not the rows read)."""
    write_shop(tmp_path, rows=10_000, now=NOW)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    customers = next(a for a in report.assets if a.ref.label == "customers")
    assert (customers.population, customers.sampled) == (2020, False)
    result = near_duplicates(report)[0]
    assert 0 < result.evaluated < 2020 and result.evaluated <= entity.MATCH_ROWS
    assert result.failed > 0
    assert result.population == 2020
    assert result.low < result.ratio < result.high
    assert result.summary.startswith(
        f"{result.failed:,} of the {result.evaluated:,} rows compared in customers"
    )
    assert result.sql and "md5" in result.sql


def test_a_sampled_table_reads_a_hash_bucket_of_the_records(tmp_path: Any) -> None:
    """A sample of 10,000 rows of a 50,000-row table: the read is a hash bucket of the records
    (step 6 at 10,000 sample rows), at most MATCH_ROWS rows, and the interval is against the
    table's own rows."""
    write_shop(tmp_path, rows=50_000, now=NOW)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=10_000, now=NOW))
    customers = next(a for a in report.assets if a.ref.label == "customers")
    assert customers.sampled and customers.population > 2_000 and customers.sample_rows == 10_000
    result = near_duplicates(report)[0]
    assert 0 < result.evaluated <= entity.MATCH_ROWS
    assert result.population == customers.population
    assert result.low < result.ratio < result.high


def test_adjacent_duplicate_rows_in_a_table_above_the_read_limit_are_found(tmp_path: Path) -> None:
    """A doubled import writes each copy right after its original. 2,200 customers with 44
    adjacent copies: the content sample reads both rows of a copy or neither, so the copies
    are found — a stride over row numbers missed every one of them (DeepSeek review, #103)."""
    import duckdb

    db = tmp_path / "store.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE customers (name VARCHAR, email VARCHAR, phone VARCHAR, city VARCHAR)")
    for i in range(2_200):
        row = [f"Person {i}", f"p{i}@example.org", f"+49 30 {1000000 + i}", "Berlin"]
        con.execute("INSERT INTO customers VALUES (?, ?, ?, ?)", row)
        if i % 50 == 0:
            con.execute("INSERT INTO customers VALUES (?, ?, ?, ?)", row)
    con.close()
    report = run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
    customers = next(a for a in report.assets if a.ref.label == "customers")
    assert customers.population == 2_244
    results = near_duplicates(report)
    assert results, "the adjacent copies of a table above the read limit are found"
    result = results[0]
    assert 0 < result.evaluated <= entity.MATCH_ROWS
    assert result.failed > 0
    assert result.population == customers.population


def test_exact_duplicates_groups_rows_equal_after_normalisation() -> None:
    """Above the read limit the check compares rows identical after normalisation; a row of
    nothing but NULL or empty values identifies no record (DeepSeek review of #103)."""
    rows = [
        (1, "Anna Schmidt", "anna@example.org", "+49 30 1"),
        (2, "  anna  schmidt ", "ANNA@EXAMPLE.ORG", "+49 30 1"),
        (3, "Bilal Yilmaz", "bilal@example.org", "+49 30 2"),
        (4, None, None, None),
        (5, "", None, ""),
    ]
    found = entity.exact_duplicates(["name", "email", "phone"], rows)
    assert [cluster.ids for cluster in found.clusters] == [(1, 2)]
    assert found.duplicates == 1 and found.rows == 5 and found.exact
    example = found.examples()[0][0]
    assert "(identical after normalisation)" in example and "match weight" not in example


def test_a_table_above_the_read_limit_compares_records_identical_after_normalisation(
    tmp_path: Path,
) -> None:
    """Above MATCH_ROWS the read is a sample by record content: a pair identical after
    normalisation is read together and counted, a pair that differs in one compared value (a
    typo in the phone) is not claimed — the check says so in its summary (DeepSeek review of
    #103: a content sample cannot keep a fuzzy pair together)."""
    import duckdb

    db = tmp_path / "store.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE customers (name VARCHAR, email VARCHAR, phone VARCHAR, city VARCHAR)")
    for i in range(2_200):
        row = [f"Person {i}", f"p{i}@example.org", f"+49 30 {1000000 + i}", "Berlin"]
        con.execute("INSERT INTO customers VALUES (?, ?, ?, ?)", row)
        if i < 20:
            # identical after normalisation: the spaces doubled and the e-mail in capitals
            con.execute(
                "INSERT INTO customers VALUES (?, ?, ?, ?)",
                [f"  Person  {i} ", f"P{i}@EXAMPLE.ORG", f"+49 30 {1000000 + i}", "Berlin"],
            )
        elif 100 <= i < 600:
            # a typo in one compared value: the very near-duplicate the model would link
            con.execute(
                "INSERT INTO customers VALUES (?, ?, ?, ?)",
                [f"Person {i}", f"p{i}@example.org", f"+49 30 {1000000 + i + 5}", "Berlin"],
            )
    con.close()
    report = run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
    results = near_duplicates(report)
    assert results, "the identical copies of a table above the read limit are found"
    result = results[0]
    assert result.evaluated <= entity.MATCH_ROWS and result.failed <= 20
    assert "identical duplicates of another row after normalisation" in result.summary
    assert "not probable duplicates" in result.summary
    # every counted row is one of the 20 exact copies; the 500 typo copies are not claimed
    assert 0 < result.failed <= 20


def test_a_table_above_the_read_limit_with_only_typo_duplicates_claims_no_finding(
    tmp_path: Path,
) -> None:
    """A table whose only duplicates differ in a compared value is left without the check above
    MATCH_ROWS: the summary of a remaining one says the comparison is exact, and the scan does
    not report probable duplicates it cannot sample (DeepSeek review of #103)."""
    import duckdb

    db = tmp_path / "store.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE customers (name VARCHAR, email VARCHAR, phone VARCHAR, city VARCHAR)")
    for i in range(2_200):
        con.execute(
            "INSERT INTO customers VALUES (?, ?, ?, ?)",
            [f"Person {i}", f"p{i}@example.org", f"+49 30 {1000000 + i}", "Berlin"],
        )
        if i % 50 == 0:
            con.execute(
                "INSERT INTO customers VALUES (?, ?, ?, ?)",
                [f"Person {i}", f"p{i}@example.org", f"+49 30 {1000000 + i + 5}", "Berlin"],
            )
    con.close()
    report = run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
    assert near_duplicates(report) == []
    assert not [f for f in report.findings if f.check_type == CHECK]


def test_a_contract_listing_the_columns_in_another_order_shares_the_read(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved check naming the compared columns in another order shares the read, the sample
    and the comparison of the generated one — one call of the comparison for both (DeepSeek
    review of #103: the criterion was ticked without a test)."""
    calls: list[tuple[str, ...]] = []
    real = entity.resolve

    def counting(columns: Any, rows: Any) -> entity.Resolution:
        calls.append(tuple(columns))
        return real(columns, rows)

    monkeypatch.setattr(entity, "resolve", counting)
    first = run_scan(str(shop), ScanOptions(sample_rows=0, now=NOW))
    spec = near_duplicates(first)[0].spec
    calls.clear()
    saved = spec.model_copy(
        update={
            "id": f"{CHECK}:customers:reversed",
            "columns": list(reversed(spec.columns)),
            "origin": "manual",
            "kind": "manual",
        }
    )
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=NOW), saved={"customers": [saved]})
    assert calls.count(tuple(sorted(spec.columns))) == 1
    results = near_duplicates(report)
    assert len(results) == 2
    assert {r.evaluated for r in results} == {1010} and {r.failed for r in results} == {10}


def test_a_model_that_fails_proposes_no_near_duplicate_check(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error of the model during generation costs the check, not the table: the scan ends
    and the asset keeps its other results (spec 042 §5, DeepSeek review of #103)."""
    from sahifa_core.errors import SourceError

    def failing(columns: Any, rows: Any) -> entity.Resolution:
        raise SourceError("the model could not be fitted")

    monkeypatch.setattr(entity, "resolve", failing)
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=NOW))
    customers = next(a for a in report.assets if a.ref.label == "customers")
    assert customers.error is None
    assert near_duplicates(report) == []
    assert customers.checks, "the table keeps its other checks"


def test_a_saved_near_duplicate_check_that_cannot_run_costs_only_itself(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved check whose evaluation raises is listed as cannot_run; the table keeps its
    other results (spec 042 §5, DeepSeek review of #103)."""
    from sahifa_core.errors import SourceError

    first = run_scan(str(shop), ScanOptions(sample_rows=0, now=NOW))
    spec = near_duplicates(first)[0].spec
    saved = spec.model_copy(
        update={
            "id": f"{CHECK}:customers:saved",
            "origin": "manual",
            "kind": "manual",
            "status": CheckStatus.ACTIVE,
        }
    )

    def failing(columns: Any, rows: Any) -> entity.Resolution:
        raise SourceError("the model could not be fitted")

    monkeypatch.setattr(entity, "resolve", failing)
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=NOW), saved={"customers": [saved]})
    customers = next(a for a in report.assets if a.ref.label == "customers")
    assert customers.error is None
    assert {u.spec.id: u.reason for u in customers.unevaluated}.get(saved.id) == "cannot_run"
    assert customers.checks, "the table keeps its other checks"


def test_a_sampled_table_scales_the_duplicate_count_to_the_table() -> None:
    """Both rows of a pair must survive the connector's sample (probability (S/N)²), so the
    read shows a share smaller by S/N; the count is scaled by N/S and never above the rows read
    (CodeRabbit review of #103: duplicate-aware estimate)."""
    from typing import cast

    from sahifa_core.checks.base import Context
    from sahifa_core.checks.catalogue import NearDuplicates
    from sahifa_core.models import AssetProfile, AssetRef

    nothing = cast(Any, None)
    sampled = Context(
        asset=AssetProfile(ref=AssetRef(name="customers"), population=1_000, sample_rows=100, sampled=True),
        assets={},
        src=nothing,
        rel=nothing,
        scan_time=NOW,
    )
    assert NearDuplicates._scaled(3, 50, sampled) == 30
    assert NearDuplicates._scaled(60, 50, sampled) == 50
    full = Context(
        asset=AssetProfile(
            ref=AssetRef(name="customers"), population=1_000, sample_rows=1_000, sampled=False
        ),
        assets={},
        src=nothing,
        rel=nothing,
        scan_time=NOW,
    )
    assert NearDuplicates._scaled(3, 50, full) == 3


class _Conn:
    """A DuckDB connection as the connector `NearDuplicates._rows` queries through."""

    dialect = DuckDBDialect()

    def __init__(self, con: Any) -> None:
        self.con = con

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        rows: list[tuple[Any, ...]] = self.con.execute(sql).fetchall()
        return rows


def _read_context(con: Any, sample_rows: int, population: int) -> Any:
    from sahifa_core.checks.base import Context
    from sahifa_core.connectors.base import Relation
    from sahifa_core.models import AssetProfile, AssetRef

    ref = AssetRef(name="customers")
    return Context(
        asset=AssetProfile(ref=ref, population=population, sample_rows=sample_rows, sampled=False),
        assets={},
        src=cast(Any, _Conn(con)),
        rel=Relation(asset=ref, ref="customers", full="customers"),
        scan_time=NOW,
    )


def test_a_no_break_space_meets_a_space_in_a_sampled_table() -> None:
    """The read's whitespace class is `entity.normalise`'s — Unicode whitespace, not RE2's
    ASCII `\\s`: a pair that differs only in a no-break space shares its record bucket above
    `MATCH_ROWS` and is read together (CodeRabbit review of #103)."""
    import duckdb

    from sahifa_core.checks.catalogue import NearDuplicates

    con = duckdb.connect()
    con.execute("CREATE TABLE customers (name VARCHAR, email VARCHAR)")
    # step = ceil(6000 / 1800) = 4: take a record whose normalised key falls in a read bucket.
    for k in range(10_000):
        name, email = f"Anna {k} Schmidt", f"a{k}@example.org"
        key = f"anna {k} schmidt\x1fa{k}@example.org"
        if int(hashlib.md5(key.encode()).hexdigest()[:15], 16) % 4 == 0:
            break
    con.execute("INSERT INTO customers VALUES (?, ?)", [name, email])
    con.execute("INSERT INTO customers VALUES (?, ?)", [name.replace(" ", "\u00a0", 1), email.upper()])
    rows = NearDuplicates._rows(_read_context(con, 6000, 6000), ("name", "email"))
    found = entity.exact_duplicates(("name", "email"), rows)
    assert len(rows) == 2
    assert [cluster.ids for cluster in found.clusters] == [(1, 2)]


def test_the_read_never_holds_a_record_group_cut_by_the_limit() -> None:
    """A record repeated more often than `MATCH_ROWS` would let the `LIMIT` cut its group: the
    read takes one row more, sees the cut and drops the group, so no count or rate comes from a
    prefix of a group (CodeRabbit review of #103)."""
    import duckdb

    from sahifa_core.checks.catalogue import NearDuplicates

    con = duckdb.connect()
    con.execute("CREATE TABLE customers (name VARCHAR, email VARCHAR)")
    for k in range(10_000):
        name, email = f"Bulk {k}", f"b{k}@example.org"
        key = f"bulk {k}\x1fb{k}@example.org"
        if int(hashlib.md5(key.encode()).hexdigest()[:15], 16) % 3 == 0:
            break
    con.executemany("INSERT INTO customers VALUES (?, ?)", [[name, email]] * 3000)
    con.executemany(
        "INSERT INTO customers VALUES (?, ?)",
        [[f"Person {i}", f"p{i}@example.org"] for i in range(2000)],
    )
    rows = NearDuplicates._rows(_read_context(con, 5000, 5000), ("name", "email"))
    assert len(rows) <= entity.MATCH_ROWS
    assert not [row for row in rows if row[1] == name]
    assert entity.exact_duplicates(("name", "email"), rows).duplicates == 0

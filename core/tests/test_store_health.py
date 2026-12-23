"""Store health items of spec 045: evidence, a next step and the R3 store items."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.transforms import IdentityTransform

from sahifa_core import health
from sahifa_core.cli import pretty
from sahifa_core.errors import SourceError
from sahifa_core.health import StoreFacts, health_items
from sahifa_core.models import AssetProfile, AssetRef, ColumnProfile, HealthItem, LogicalType
from sahifa_core.scan import ScanOptions, run_scan
from sahifa_core.sql import DuckDBDialect, PostgresDialect

NOW = datetime(2026, 10, 2, 6, 0, tzinfo=UTC)


def _profile(name: str, columns: list[ColumnProfile] | None = None, **kw: Any) -> AssetProfile:
    return AssetProfile(
        ref=AssetRef(namespace="public", name=name, kind="table"),
        population=kw.pop("population", 10),
        columns=columns or [],
        **kw,
    )


def _scan_db(tmp_path: Path, statements: list[str]) -> Path:
    db = tmp_path / "store.duckdb"
    con = duckdb.connect(str(db))
    for sql in statements:
        con.execute(sql)
    con.close()
    return db


# -- evidence and next step on every item ------------------------------------------------------


def test_every_health_item_has_evidence_and_a_next_step(shop_report: Any, clean_report: Any) -> None:
    for report in (shop_report, clean_report):
        for item in report.health:
            assert item.evidence, item
            assert item.next_step, item
    assert [h.type for h in shop_report.health if h.type == "store.empty_table"]


def test_profile_items_carry_their_evidence() -> None:
    numbers = ColumnProfile(
        name="amount",
        position=1,
        physical_type="VARCHAR",
        logical_type=LogicalType.TEXT,
        rows=8,
        nulls=0,
        numeric_like=8,
    )
    profiles = [
        _profile("empty", population=0),
        _profile("orders", columns=[numbers]),
    ]
    items = {h.type: h for h in health._profile_items(profiles, "duckdb")}
    assert items["store.empty_table"].evidence == "A full count of public.empty returned 0 rows."
    assert items["store.empty_table"].next_step.startswith("Drop the table")
    assert items["store.numbers_as_text"].evidence == (
        "8 of 8 non-null values are numbers without a leading zero."
    )
    assert "Store the column as a number" in (items["store.numbers_as_text"].next_step or "")

    missing_key = {h.type: h for h in health._profile_items([_profile("orders")], "postgres")}
    assert missing_key["store.no_primary_key"].evidence == (
        "The catalog declares no primary key on public.orders."
    )
    assert missing_key["store.no_primary_key"].next_step.startswith("Declare a primary key")


def test_an_old_report_loads_without_evidence() -> None:
    item = HealthItem(type="store.empty_table", asset="orders", summary="orders has no rows.")
    assert item.evidence is None and item.next_step is None
    parsed = HealthItem.model_validate({"type": "store.empty_table", "asset": "a", "summary": "s"})
    assert parsed.evidence is None and parsed.next_step is None
    assert item.model_dump()["evidence"] is None


def test_pretty_prints_evidence_and_next_step(shop_report: Any) -> None:
    text = pretty(shop_report.model_dump())
    empty = next(h for h in shop_report.health if h.type == "store.empty_table")
    assert empty.evidence and empty.evidence in text
    assert f"Next: {empty.next_step}" in text


# -- store.unused_table ------------------------------------------------------------------------


def test_unused_table_needs_no_reads() -> None:
    profiles = [_profile("idle"), _profile("busy")]
    facts = StoreFacts(
        window_start=NOW - timedelta(days=100),
        reset=True,
        reads={("public", "idle"): 0, ("public", "busy"): 3},
    )
    items = health._unused_tables(profiles, None, facts, NOW, 90)  # type: ignore[arg-type]
    assert [h.asset for h in items] == ["public.idle"]
    assert items[0].type == "store.unused_table"
    assert items[0].evidence == (
        "No reads (seq_scan 0, idx_scan 0) in the 100 days of statistics since "
        "the statistics were reset on 2026-06-24."
    )
    assert items[0].next_step.startswith("Confirm no scheduled query reads it")


def test_unused_table_needs_a_window_of_the_configured_age() -> None:
    profiles = [_profile("idle")]
    young = StoreFacts(window_start=NOW - timedelta(days=30), reset=False, reads={("public", "idle"): 0})
    assert health._unused_tables(profiles, None, young, NOW, 90) == []  # type: ignore[arg-type]
    assert health._unused_tables(profiles, None, young, NOW, 30) != []  # type: ignore[arg-type]
    old = StoreFacts(window_start=NOW - timedelta(days=100), reset=False, reads={("public", "idle"): 0})
    items = health._unused_tables(profiles, None, old, NOW, 90)  # type: ignore[arg-type]
    assert "since the server started on" in (items[0].evidence or "")
    assert health._unused_tables(profiles, None, None, NOW, 90) == []  # type: ignore[arg-type]


def test_a_table_missing_from_the_snapshot_is_skipped() -> None:
    profiles = [_profile("orders")]
    facts = StoreFacts(window_start=NOW - timedelta(days=100), reset=True, reads={})
    assert health._unused_tables(profiles, None, facts, NOW, 90) == []  # type: ignore[arg-type]


# -- store.missing_index -----------------------------------------------------------------------


class _FakeSource:
    def __init__(self, kind: str, rows: list[list[tuple[Any, ...]]]) -> None:
        self.kind = kind
        self.dialect = PostgresDialect()
        self._rows = list(rows)

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        assert sql in (health.INDEXES_SQL, health.FOREIGN_KEYS_SQL), sql
        return self._rows.pop(0)


def _missing(indexes: list[tuple[Any, ...]], fks: list[tuple[Any, ...]]) -> list[HealthItem]:
    profiles = [_profile("orders"), _profile("customers")]
    return health._missing_indexes(profiles, _FakeSource("postgres", [indexes, fks]))


def test_missing_index_names_the_statement() -> None:
    fks = [("public", "orders", "orders_customer_id_fkey", ["customer_id"], "public", "customers")]
    items = _missing([("public", "orders", ["id"])], fks)
    assert len(items) == 1
    item = items[0]
    assert item.type == "store.missing_index"
    assert item.asset == "public.orders"
    assert item.evidence == (
        "Foreign key orders_customer_id_fkey on (customer_id) references public.customers: "
        "no index on public.orders starts with these columns."
    )
    assert item.next_step == 'CREATE INDEX ON "public"."orders" ("customer_id");'
    odd = [("public", "orders", "fk_odd", ["Mixed Case"], "public", "customers")]
    assert _missing([], odd)[0].next_step == 'CREATE INDEX ON "public"."orders" ("Mixed Case");'


def test_missing_index_is_covered_by_an_index_on_its_columns() -> None:
    fks = [("public", "orders", "fk_one", ["customer_id"], "public", "customers")]
    assert _missing([("public", "orders", ["customer_id", "created_at"])], fks) == []
    assert _missing([("public", "orders", ["id", "customer_id"])], fks) != []
    # a composite foreign key is covered by an index on the same columns in another order
    composite = [("public", "orders", "fk_two", ["customer_id", "day"], "public", "customers")]
    assert _missing([("public", "orders", ["day", "customer_id", "id"])], composite) == []
    assert _missing([("public", "orders", ["customer_id"])], composite) != []
    # an expression index has no column name at the leading position — not even for a
    # column that happens to be called `(expression)`
    assert _missing([("public", "orders", [None, "customer_id"])], fks) != []
    odd_name = [("public", "orders", "fk_expression", ["(expression)"], "public", "customers")]
    assert _missing([("public", "orders", [None])], odd_name) != []
    # a foreign key of a table the scan did not see is not reported
    other = [("elsewhere", "child", "fk_elsewhere", ["parent_id"], "elsewhere", "parent")]
    assert health._missing_indexes([_profile("orders")], _FakeSource("postgres", [[], other])) == []


# -- store.duplicate_tables --------------------------------------------------------------------


def test_duplicate_tables_are_found_by_minhash(tmp_path: Path) -> None:
    db = _scan_db(
        tmp_path,
        [
            "CREATE TABLE orders AS SELECT i AS id, 'p' || i AS place FROM range(40) t(i)",
            "CREATE TABLE orders_copy AS SELECT * FROM orders",
            "CREATE TABLE orders_other AS SELECT * FROM orders LIMIT 3",
            "CREATE VIEW orders_view AS SELECT * FROM orders_copy",
        ],
    )
    report = run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.duplicate_tables"]
    assert [(h.asset, h.summary) for h in items] == [
        (
            "orders",
            "orders and orders_copy overlap: an estimated 100.0 % of their rows are shared.",
        )
    ]
    assert items[0].evidence == (
        "MinHash over 40 rows read from orders and 40 from orders_copy: 64 of 64 signature positions agree."
    )
    assert "Keep one of orders and orders_copy" in (items[0].next_step or "")


def test_tables_with_different_rows_are_not_duplicates(tmp_path: Path) -> None:
    db = _scan_db(
        tmp_path,
        [
            "CREATE TABLE a AS SELECT i AS id, 'x' || i AS place FROM range(40) t(i)",
            "CREATE TABLE b AS SELECT i + 100 AS id, 'x' || i AS place FROM range(40) t(i)",
        ],
    )
    report = run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
    assert not [h for h in report.health if h.type == "store.duplicate_tables"]


def test_duplicate_tables_with_rows_in_another_order_are_found(tmp_path: Path) -> None:
    """The sample is a content hash, not the first rows in physical order (spec 047)."""
    db = _scan_db(
        tmp_path,
        [
            "CREATE TABLE orders AS SELECT i AS id, 'p' || i AS place FROM range(400) t(i)",
            "CREATE TABLE orders_copy AS SELECT * FROM orders ORDER BY id DESC",
        ],
    )
    report = run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.duplicate_tables"]
    assert [(h.asset, h.summary) for h in items] == [
        ("orders", "orders and orders_copy overlap: an estimated 100.0 % of their rows are shared.")
    ]


def test_the_duplicate_sample_reads_the_lowest_row_hashes(tmp_path: Path) -> None:
    """More than 200 rows: exactly 200 are read, the ones with the lowest row hash (spec 047)."""
    db = _scan_db(
        tmp_path,
        [
            "CREATE TABLE big AS SELECT i AS id, 'p' || i AS place FROM range(5000) t(i)",
            "CREATE TABLE big_copy AS SELECT * FROM big",
        ],
    )
    report = run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.duplicate_tables"]
    assert [h.asset for h in items] == ["big"]
    evidence = items[0].evidence or ""
    read = int(evidence.split("MinHash over ")[1].split(" rows")[0].replace(",", ""))
    assert read == 200, evidence
    assert "big and big_copy" in items[0].summary


def test_duplicate_tables_with_close_row_counts_are_still_found(tmp_path: Path) -> None:
    """A copy that has picked up a row is still a duplicate: the sample is not a per-table bucket.

    Before, each table took its own step (480 rows -> 3, 481 rows -> 4), the two buckets
    barely overlapped and the pair went unreported (both reviews of spec 047).
    """
    db = _scan_db(
        tmp_path,
        [
            "CREATE TABLE orders AS SELECT i AS id, 'p' || i AS place FROM range(480) t(i)",
            "CREATE TABLE orders_copy AS SELECT * FROM orders UNION ALL SELECT 480 AS id, 'p480' AS place",
        ],
    )
    report = run_scan(str(db), ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.duplicate_tables"]
    assert [h.asset for h in items] == ["orders"], report.health
    share = float(items[0].summary.split("an estimated ")[1].split(" %")[0])
    assert share >= 95.0, items[0].summary


def _duplicate_source(rows: dict[str, list[tuple[Any, ...]]], failing: frozenset[str] = frozenset()) -> Any:
    """A source that answers the duplicate sample from fixed rows, optionally timing out on tables."""

    class _Source:
        kind = "duckdb"
        dialect = DuckDBDialect()

        def __init__(self) -> None:
            self.queries: list[str] = []

        def full_ref(self, ref: AssetRef) -> str:
            return ref.name

        def query(self, sql: str) -> list[tuple[Any, ...]]:
            self.queries.append(sql)
            table = sql.split(" FROM ")[1].split(" ORDER BY ")[0].split(" LIMIT ")[0]
            if table in failing:
                raise SourceError(f"canceled: statement timeout on {table}")
            return rows.get(table, [])

    return _Source()


def _table_profile(name: str, population: int) -> AssetProfile:
    column = ColumnProfile(name="id", position=0, physical_type="BIGINT", logical_type=LogicalType.INTEGER)
    return AssetProfile(ref=AssetRef(name=name, kind="table"), population=population, columns=[column])


def test_duplicate_tables_are_found_when_populations_differ() -> None:
    """Two identical tables with different row-count estimates still read the same 200 rows."""
    same = [(i,) for i in range(400)]
    src = _duplicate_source({"a": same, "b": same})
    items = health._duplicate_tables([_table_profile("a", 500_000), _table_profile("b", 500_001)], src)
    assert [(h.asset, h.summary) for h in items] == [
        ("a", "a and b overlap: an estimated 100.0 % of their rows are shared.")
    ]
    assert all(" ORDER BY hash(" in sql for sql in src.queries), src.queries


def test_a_timeout_on_one_table_keeps_the_other_duplicate_findings() -> None:
    """One table that runs into the statement timeout loses its pairs, not the whole group."""
    rows = {"a": [(1,), (2,)], "a_copy": [(1,), (2,)], "b": [(3,), (4,)], "b_copy": [(3,), (4,)]}
    rows["slow"] = [(1,), (2,)]
    src = _duplicate_source(rows, failing=frozenset({"slow"}))
    profiles = [_table_profile(n, 2) for n in ("a", "a_copy", "b", "b_copy", "slow")]
    items = health._duplicate_tables(profiles, src)
    assert sorted(h.asset for h in items) == ["a", "b"], items


def test_the_row_hash_expression_is_rendered_per_dialect() -> None:
    columns = ['"a"', '"b"']
    assert DuckDBDialect().row_hash(columns) == 'hash("a", "b")'
    assert PostgresDialect().row_hash(columns) == 'hashtextextended(ROW("a", "b")::text, 0)'


def test_a_table_above_the_ordered_sample_limit_keeps_the_plain_limit() -> None:
    """A full pass over a very large table is not made: above the cap the old LIMIT 200 stands."""
    src = _duplicate_source({})
    columns = [ColumnProfile(name="id", position=0, physical_type="BIGINT", logical_type=LogicalType.INTEGER)]
    profile = AssetProfile(
        ref=AssetRef(name="huge", kind="table"),
        population=health.DUPLICATE_ORDERED_ROWS + 1,
        columns=columns,
    )
    health._minhash(src, profile)
    assert src.queries == [f'SELECT "id" FROM huge LIMIT {health.DUPLICATE_ROWS}']
    profile.population = health.DUPLICATE_ORDERED_ROWS
    health._minhash(src, profile)
    assert src.queries[-1] == (f'SELECT "id" FROM huge ORDER BY hash("id") LIMIT {health.DUPLICATE_ROWS}')


# -- store.small_files -------------------------------------------------------------------------


def _iceberg_table(root: Path, appends: int, partitioned: bool = False) -> str:
    root.mkdir(parents=True, exist_ok=True)
    catalog = SqlCatalog("local", uri=f"sqlite:///{root}/catalog.db", warehouse=f"file://{root}/warehouse")
    catalog.create_namespace("shop")
    rows = pa.table({"id": pa.array(range(40), pa.int64()), "city": pa.array(["Berlin", "Paris"] * 20)})
    table = catalog.create_table("shop.cities", schema=rows.schema)
    if partitioned:
        with table.update_spec() as spec:
            spec.add_field("city", IdentityTransform())
    for _ in range(appends):
        table.append(rows)
    return table.location().removeprefix("file://")


def test_small_files_lists_a_partition_of_more_than_four_files(tmp_path: Path) -> None:
    folder = _iceberg_table(tmp_path / "six", appends=6)
    report = run_scan(f"iceberg:{folder}", ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.small_files"]
    assert [(h.asset, h.summary) for h in items] == [
        ("cities", "Iceberg table cities has 6 data files in the whole table.")
    ]
    assert items[0].evidence == (
        "6 data files in the whole table of the newest version, 240 records in them."
    )
    assert items[0].next_step.startswith("Compact the partition into at most four files")

    four = _iceberg_table(tmp_path / "four", appends=4)
    report4 = run_scan(f"iceberg:{four}", ScanOptions(sample_rows=0, now=NOW))
    assert not [h for h in report4.health if h.type == "store.small_files"]


def test_a_partitioned_table_reports_each_partition(tmp_path: Path) -> None:
    folder = _iceberg_table(tmp_path / "part", appends=6, partitioned=True)
    report = run_scan(f"iceberg:{folder}", ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.small_files"]
    assert [h.summary for h in items] == [
        "Iceberg table cities has 6 data files in partition city=Berlin.",
        "Iceberg table cities has 6 data files in partition city=Paris.",
    ]
    assert items[0].evidence == (
        "6 data files in partition city=Berlin of the newest version, 120 records in them."
    )

    three = _iceberg_table(tmp_path / "part3", appends=3, partitioned=True)
    report3 = run_scan(f"iceberg:{three}", ScanOptions(sample_rows=0, now=NOW))
    assert not [h for h in report3.health if h.type == "store.small_files"]


def _delta_table(folder: Path, appends: int, partitioned: bool = False) -> str:
    import deltalake

    rows = pa.table({"id": pa.array(range(40), pa.int64()), "city": pa.array(["Berlin", "Paris"] * 20)})
    for _ in range(appends):
        deltalake.write_deltalake(
            str(folder), rows, mode="append", partition_by=["city"] if partitioned else None
        )
    return str(folder)


def test_small_files_lists_a_delta_partition_of_more_than_four_files(tmp_path: Path) -> None:
    six = _delta_table(tmp_path / "six" / "cities", appends=6)
    report = run_scan(f"delta:{six}", ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.small_files"]
    assert [(h.asset, h.summary) for h in items] == [
        ("cities", "Delta table cities has 6 data files in the whole table.")
    ]
    assert items[0].evidence == (
        "6 data files in the whole table of the newest version, 240 records in them."
    )
    assert items[0].next_step == (
        "Compact the partition into at most four files (OPTIMIZE), and have the writer produce "
        "fewer, larger files."
    )

    four = _delta_table(tmp_path / "four" / "cities", appends=4)
    report4 = run_scan(f"delta:{four}", ScanOptions(sample_rows=0, now=NOW))
    assert not [h for h in report4.health if h.type == "store.small_files"]

    part = _delta_table(tmp_path / "part" / "cities", appends=5, partitioned=True)
    report5 = run_scan(f"delta:{part}", ScanOptions(sample_rows=0, now=NOW))
    items5 = [h for h in report5.health if h.type == "store.small_files"]
    assert [h.summary for h in items5] == [
        "Delta table cities has 5 data files in partition city=Berlin.",
        "Delta table cities has 5 data files in partition city=Paris.",
    ]
    assert items5[0].evidence == (
        "5 data files in partition city=Berlin of the newest version, 100 records in them."
    )


def test_small_files_of_a_delta_table_ignore_compacted_files(tmp_path: Path) -> None:
    import deltalake

    folder = _delta_table(tmp_path / "cities", appends=6)
    deltalake.DeltaTable(folder).optimize.compact()
    assert len(list(Path(folder).glob("*.parquet"))) == 7, "the six old files are still in the folder"
    report = run_scan(f"delta:{folder}", ScanOptions(sample_rows=0, now=NOW))
    assert not [h for h in report.health if h.type == "store.small_files"]
    assert report.assets[0].population == 240


def test_a_delta_file_without_statistics_gives_no_record_count(tmp_path: Path) -> None:
    import json

    folder = Path(_delta_table(tmp_path / "cities", appends=6))
    # Two of the six commits lose the statistics a writer may leave out.
    for entry in sorted((folder / "_delta_log").glob("*.json"))[-2:]:
        actions = [json.loads(line) for line in entry.read_text().splitlines()]
        for action in actions:
            action.get("add", {}).pop("stats", None)
        entry.write_text("\n".join(json.dumps(a) for a in actions) + "\n")
    report = run_scan(f"delta:{folder}", ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.small_files"]
    assert [h.evidence for h in items] == ["6 data files in the whole table of the newest version."]
    assert report.assets[0].population == 240


def test_delta_partitions_of_several_columns_and_missing_values(tmp_path: Path) -> None:
    import deltalake

    rows = pa.table(
        {
            "id": pa.array(range(4), pa.int64()),
            "year": pa.array([2026, 2026, 2025, 2025], pa.int64()),
            "city": pa.array(["Berlin", None, "a/b=c\nd", "x" * 60]),
        }
    )
    folder = tmp_path / "events"
    for _ in range(5):
        deltalake.write_deltalake(str(folder), rows, mode="append", partition_by=["year", "city"])
    report = run_scan(f"delta:{folder}", ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.small_files"]
    # Columns in name order; a missing value reads NULL; a value stays on one line and short.
    assert [h.summary for h in items] == [
        "Delta table events has 5 data files in partition city=Berlin, year=2026.",
        "Delta table events has 5 data files in partition city=NULL, year=2026.",
        "Delta table events has 5 data files in partition city=a/b=c d, year=2025.",
        f"Delta table events has 5 data files in partition city={'x' * 39}…, year=2025.",
    ]
    assert all("5 records in them" in (h.evidence or "") for h in items)


def test_delta_partitions_shown_alike_stay_apart() -> None:
    rows: list[tuple[Any, ...]] = [
        ({"city": "x" * 50 + "a"}, 1),
        ({"city": "x" * 50 + "b"}, 2),
        ({"city": "x" * 50 + "a"}, health.DELTA_NO_COUNT),
        ({}, 7),
        ({}, 1),
    ]
    shown = "city=" + "x" * 39 + "…"
    assert sorted(health._delta_partitions(rows)) == sorted(
        [(shown, (2, None)), (shown, (1, 2)), (health.WHOLE_TABLE, (2, 8))]
    )


def test_a_delta_table_that_cannot_be_listed_keeps_the_others_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from sahifa_core.connectors.duckdb import DuckDBConnector

    good = _delta_table(tmp_path / "good", appends=6)
    bad = _delta_table(tmp_path / "bad", appends=6)
    execute = DuckDBConnector._execute

    def failing(self: DuckDBConnector, sql: str) -> list[tuple[Any, ...]]:
        if "delta_list_files" in sql and "/bad'" in sql:
            raise SourceError("the log cannot be read")
        return execute(self, sql)

    monkeypatch.setattr(DuckDBConnector, "_execute", failing)
    with caplog.at_level("WARNING", logger="sahifa_core.health"):
        report = run_scan([f"delta:{good}", f"delta:{bad}"], ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "store.small_files"]
    assert [h.asset for h in items] == ["good"]
    assert "small_files of bad" in caplog.text
    assert not report.assets[0].error and not report.assets[1].error


def test_a_deleted_manifest_entry_is_not_a_live_file() -> None:
    rows = [
        ("s3://lake/orders/data/city=Berlin/a.parquet", "DATA", "ADDED", 10),
        ("s3://lake/orders/data/city=Berlin/b.parquet", "DATA", "EXISTING", 10),
        ("s3://lake/orders/data/city=Berlin/c.parquet", "DATA", "DELETED", 10),
        ("s3://lake/orders/data/city=Berlin/d.parquet", "DELETE", "ADDED", 4),
    ]
    assert health._partitions(rows) == {"city=Berlin": (2, 20)}


def test_a_failing_health_query_loses_only_its_group(monkeypatch: pytest.MonkeyPatch) -> None:
    from sahifa_core.errors import SourceError

    def broken(*_: Any) -> list[HealthItem]:
        raise SourceError("no statistics for this login")

    monkeypatch.setattr(health, "_duplicate_tables", broken)
    items = health_items([_profile("empty", population=0)], _FakeSource("duckdb", []), None, NOW)
    assert [h.type for h in items] == ["store.empty_table"]

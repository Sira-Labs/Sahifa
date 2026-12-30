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


# -- index advice (spec 058), with the catalog rows and the statistics handed in ----------------


class _IndexSource:
    """A stand-in Postgres source that answers the catalog queries of the index advice."""

    kind = "postgres"

    def __init__(
        self,
        indexes: list[tuple[Any, ...]],
        fks: list[tuple[Any, ...]] | None = None,
        sizes: dict[str, int] | None = None,
    ) -> None:
        self.dialect = PostgresDialect()
        self._indexes, self._fks, self._sizes = indexes, fks or [], sizes
        self.asked: list[str] = []

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        self.asked.append(sql)
        if sql == health.FOREIGN_KEYS_SQL:
            return self._fks
        if "pg_relation_size" in sql:
            if self._sizes is None:
                raise SourceError("canceling statement due to lock timeout")
            return [
                ("public", name, size) for name, size in self._sizes.items() if f"('public', '{name}')" in sql
            ]
        assert sql == health.INDEX_CATALOG_SQL.format(schemas="'public'"), sql
        return self._indexes


def _index_row(name: str, columns: list[str | None], **kw: Any) -> tuple[Any, ...]:
    """One row of `INDEX_CATALOG_SQL`, for an index on `public.orders` unless `table` says
    otherwise. `rest` stands for everything the query joins into one text."""
    return (
        "public",
        kw.get("table", "orders"),
        name,
        kw.get("method", "btree"),
        kw.get("unique", False),
        kw.get("clustered", False),
        kw.get("constraints", []),
        columns,
        kw.get("key_columns", len(columns)),
        kw.get("rest", " ".join("0" if c is None else c for c in columns)),
        kw.get("pred"),
    )


def _facts(days: int, **kw: Any) -> StoreFacts:
    return StoreFacts(window_start=NOW - timedelta(days=days), reset=kw.pop("reset", True), **kw)


def _index_items(src: _IndexSource, facts: StoreFacts | None, unused_days: int = 90) -> list[HealthItem]:
    return health._index_advice([_profile("orders")], src, facts, NOW, unused_days)  # type: ignore[arg-type]


def test_unused_index_needs_a_long_enough_window() -> None:
    rows = [_index_row("orders_note_idx", ["note"])]
    sizes = {"orders_note_idx": 3 * 1024**2}
    scans = {("public", "orders_note_idx"): 0}
    young = _IndexSource(rows, sizes=sizes)
    assert _index_items(young, _facts(89, index_scans=scans)) == []
    # Neither the foreign keys nor a size is asked for when nothing can be reported.
    assert len(young.asked) == 1
    src = _IndexSource(rows, sizes=sizes)
    items = _index_items(src, _facts(90, index_scans=scans))
    assert [(h.type, h.asset) for h in items] == [("store.unused_index", "public.orders")]
    assert items[0].summary == (
        "Index orders_note_idx on public.orders was not used in the 90 days of the server's statistics."
    )
    assert items[0].evidence == (
        "No index scans (idx_scan 0) in the 90 days of statistics since the statistics were reset "
        "on 2026-07-04; the index takes 3.0 MB."
    )
    assert (items[0].next_step or "").startswith("Confirm that it is not new (Postgres does not record")
    assert (items[0].next_step or "").endswith('then: DROP INDEX "public"."orders_note_idx";')
    assert len(src.asked) == 3 and "'orders_note_idx'" in src.asked[2]
    # A size the server would not give is left out, and the item stands.
    (unsized,) = _index_items(_IndexSource(rows), _facts(90, index_scans=scans))
    assert (unsized.evidence or "").endswith("were reset on 2026-07-04.")
    # A used index, one the statistics do not list, and no snapshot at all give nothing.
    assert _index_items(_IndexSource(rows), _facts(90, index_scans={("public", "orders_note_idx"): 3})) == []
    assert _index_items(_IndexSource(rows), _facts(90, index_scans={})) == []
    assert _index_items(_IndexSource(rows), _facts(90)) == []
    assert _index_items(_IndexSource(rows), None) == []


def test_unused_index_spares_what_something_else_needs() -> None:
    rows = [
        _index_row("orders_pkey", ["id"], unique=True, constraints=["orders_pkey"]),
        _index_row("orders_code_key", ["code"], unique=True),
        _index_row("orders_slot_excl", ["slot"], constraints=["orders_slot_excl"]),
        _index_row("orders_day_idx", ["day"], clustered=True),
        _index_row("orders_customer_idx", ["customer_id", "note"], key_columns=1),
        _index_row("orders_note_customer", ["note", "customer_id"]),
        _index_row("orders_partial", ["customer_id"], pred="(slot > 0)"),
        _index_row('odd"name', ["note"]),
        _index_row("elsewhere", ["note"], table="items"),  # a table the scan did not cover
    ]
    fks = [("public", "orders", "orders_customer_id_fkey", ["customer_id"], "public", "customers")]
    scans = {("public", str(r[2])): 0 for r in rows}
    items = _index_items(_IndexSource(rows, fks, {}), _facts(400, index_scans=scans, reset=False))
    # In the catalog's order: the query sorts by name, these rows are as written above.
    assert [h.summary.split(" on ")[0] for h in items] == [
        "Index orders_note_customer",
        "Index orders_partial",
        'Index "odd""name"',
    ]
    assert "since the server started on" in (items[0].evidence or "")
    assert (items[2].next_step or "").endswith('then: DROP INDEX "public"."odd""name";')


def test_duplicate_indexes_are_grouped_by_their_whole_definition() -> None:
    rows = [
        _index_row("a", ["note"]),
        _index_row("b", ["note"]),
        _index_row("c", ["note"], method="hash"),
        _index_row("d", ["note"], pred="(id > 0)"),
        _index_row("e", ["note"], pred="(id > 0)"),
        _index_row("f", ["note"], rest="note fillfactor=50"),
        _index_row("g", ["note", "day"], key_columns=1),
        _index_row("h", ["note", "day"], key_columns=1),
        _index_row("i", ["note", "day"]),
        _index_row("a", ["note"], table="items"),  # a table the scan did not cover
    ]
    sizes = {name: 16384 for name in "abcdefghi"}
    scans = {("public", "a"): 0, ("public", "b"): 7, ("public", "d"): 2, ("public", "e"): 2}
    src = _IndexSource(rows, sizes=sizes)
    items = _index_items(src, _facts(0, index_scans=scans))
    assert [(h.summary, h.evidence, h.next_step) for h in items] == [
        (
            "public.orders has 2 indexes with the same definition: a, b.",
            "Each is a btree index on (note); together they take 32 kB. Index scans so far: a 0, b 7.",
            # The one the planner uses is kept, not the first by name.
            'Keep b and drop a: DROP INDEX "public"."a";',
        ),
        (
            "public.orders has 2 indexes with the same definition: d, e.",
            "Each is a btree index on (note), partial; together they take 32 kB. "
            "Index scans so far: d 2, e 2.",
            'Keep d and drop e: DROP INDEX "public"."e";',
        ),
        (
            "public.orders has 2 indexes with the same definition: g, h.",
            "Each is a btree index on (note) INCLUDE (day); together they take 32 kB. "
            "Index scans so far: g 0, h 0.",
            'Keep g and drop h: DROP INDEX "public"."h";',
        ),
    ]
    # Sizes are asked only for the indexes an item names.
    asked = src.asked[-1]
    assert "pg_relation_size" in asked and "('public', 'a')" in asked
    assert "('public', 'c')" not in asked and "('public', 'i')" not in asked


def test_no_member_of_a_duplicate_group_is_also_called_unused() -> None:
    rows = [_index_row("a", ["note"]), _index_row("b", ["note"]), _index_row("lonely", ["day"])]
    scans = {("public", "a"): 0, ("public", "b"): 0, ("public", "lonely"): 0}
    items = _index_items(_IndexSource(rows, sizes={}), _facts(400, index_scans=scans))
    assert [(h.type, h.summary.split(" on ")[0].split(" has ")[0]) for h in items] == [
        ("store.duplicate_index", "public.orders"),
        ("store.unused_index", "Index lonely"),
    ]


def test_duplicate_next_steps_drop_only_what_nothing_needs() -> None:
    def step(rows: list[tuple[Any, ...]]) -> str:
        (item,) = _index_items(_IndexSource(rows, sizes={}), _facts(0, index_scans={}))
        return item.next_step or ""

    # A constraint, a unique index, a clustered one and a plain one: only the plain one goes.
    assert step(
        [
            _index_row("code_clustered", ["code"], clustered=True),
            _index_row("code_idx", ["code"]),
            _index_row("code_key", ["code"], unique=True, constraints=["code_key"]),
            _index_row("code_uniq", ["code"], unique=True),
        ]
    ) == (
        "Keep code_key (code_clustered, code_uniq stays too: unique, clustered or under a constraint) "
        'and drop code_idx: DROP INDEX "public"."code_idx";'
    )
    # Three constraints: none is dropped by a statement, and the count is not called two.
    assert step(
        [
            _index_row("orders_pkey", ["id"], unique=True, constraints=["orders_pkey"]),
            _index_row("u1", ["id"], unique=True, constraints=["u1"]),
            _index_row("u2", ["id"], unique=True, constraints=["u2"]),
        ]
    ) == (
        "These constraints enforce the same thing (orders_pkey, u1, u2); drop all but one, "
        "keeping one a foreign key references."
    )
    # A unique index next to a constraint: nothing can simply go.
    assert step(
        [
            _index_row("one", ["id"], unique=True),
            _index_row("two", ["id"], unique=True, constraints=["two"]),
        ]
    ).startswith("Each is unique, clustered or under a constraint; ")
    # The clustered index is kept although the other is used more.
    rows = [_index_row("a", ["day"]), _index_row("b", ["day"], clustered=True)]
    (item,) = _index_items(_IndexSource(rows, sizes={}), _facts(0, index_scans={("public", "a"): 9}))
    assert item.next_step == 'Keep b and drop a: DROP INDEX "public"."a";'


def test_names_in_index_items_stay_one_name_on_one_line() -> None:
    assert [health._plain(n) for n in ("orders_note_idx", "Ünï_1", "a, b", 'c"d\ne', "has.dot", "")] == [
        "orders_note_idx",
        "Ünï_1",
        '"a, b"',
        '"c""d e"',
        '"has.dot"',
        '""',
    ]


def test_a_server_that_does_not_count_gets_no_index_advice(caplog: pytest.LogCaptureFixture) -> None:
    class Source:
        kind = "postgres"

        def __init__(self, counting: str) -> None:
            self.counting = counting

        def query(self, sql: str) -> list[tuple[Any, ...]]:
            return [("public", "orders_note_idx", 0, self.counting)]

    facts = _facts(400)
    health._index_facts(Source("on"), facts)  # type: ignore[arg-type]
    assert facts.index_scans == {("public", "orders_note_idx"): 0}
    off = _facts(400)
    with caplog.at_level("WARNING", logger="sahifa_core.health"):
        health._index_facts(Source("off"), off)  # type: ignore[arg-type]
    assert off.index_scans is None and "track_counts is off" in caplog.text


def test_sizes_are_shown_in_readable_units() -> None:
    assert [health._size(n) for n in (0, 1023, 1024, 16384, 1024**2 - 1, 1024**2, 5 * 1024**3 // 2)] == [
        "0 bytes",
        "1023 bytes",
        "1 kB",
        "16 kB",
        "1,024 kB",
        "1.0 MB",
        "2.5 GB",
    ]


def test_a_duckdb_source_gets_no_index_advice(tmp_path: Path) -> None:
    con = duckdb.connect(str(tmp_path / "shop.duckdb"))
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, note VARCHAR)")
    con.execute("CREATE INDEX a ON orders (note)")
    con.execute("CREATE INDEX b ON orders (note)")
    con.execute("INSERT INTO orders VALUES (1, 'x')")
    con.close()
    report = run_scan(str(tmp_path / "shop.duckdb"), ScanOptions(sample_rows=0, now=NOW, unused_days=0))
    assert not {h.type for h in report.health} & {"store.unused_index", "store.duplicate_index"}


# -- store.unindexed_filter (spec 059), with the statements handed in --------------------------


class _StatementSource:
    """A stand-in Postgres source with the extension: its statements, indexes and reset time."""

    kind = "postgres"

    def __init__(
        self,
        statements: list[tuple[Any, ...]],
        indexes: list[tuple[Any, ...]] | None = None,
        *,
        extension: str | None = "public",
        reset: Any = datetime(2026, 9, 1, 8, 0, tzinfo=UTC),
        shared: list[str] | None = None,
    ) -> None:
        self.dialect = PostgresDialect()
        self._shared = shared or []
        self._statements, self._indexes = statements, indexes or []
        self._extension, self._reset = extension, reset
        self.asked: list[str] = []

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        self.asked.append(sql)
        if sql == health.STATEMENTS_SCHEMA_SQL:
            return [(self._extension,)] if self._extension else []
        if "pg_stat_statements_info" in sql:
            if self._reset is None:
                raise SourceError('relation "pg_stat_statements_info" does not exist')
            return [(self._reset,)]
        if "s.total_exec_time" in sql:
            assert "GROUP BY s.query" in sql and "sum(s.calls)" in sql, "the limit counts texts"
            assert f'FROM "{self._extension}"."pg_stat_statements" s' in sql and "LIMIT 1000" in sql, sql
            assert "'toplevel'" in sql, "statements run inside functions are left out"
            return self._statements
        if sql == health.SHARED_NAMES_SQL.format(names="'orders'"):
            return [(name,) for name in self._shared]
        assert sql == health.LEADING_COLUMNS_SQL.format(schemas="'public'"), sql
        return self._indexes


def _column(name: str, distinct: int | None) -> ColumnProfile:
    return ColumnProfile(
        name=name, position=1, physical_type="text", logical_type=LogicalType.TEXT, distinct=distinct
    )


def _orders(population: int = 50_000, distinct: int | None = 5_000) -> AssetProfile:
    columns = [_column("customer_id", distinct), _column("status", 3), _column("odd name", distinct)]
    return _profile("orders", columns, population=population)


BY_CUSTOMER = "SELECT * FROM public.orders WHERE customer_id = $1"


def test_unindexed_filter_thresholds() -> None:
    def items(statements: list[tuple[Any, ...]], profile: AssetProfile, **kw: Any) -> list[HealthItem]:
        src = _StatementSource(statements, kw.pop("indexes", None), **kw)
        return health._unindexed_filters([profile], src)  # type: ignore[arg-type]

    busy = [(BY_CUSTOMER, 60, 900.0), ("SELECT 1 FROM orders o WHERE o.customer_id IN ($1, $2)", 40, 600.5)]
    (item,) = items(busy, _orders())
    assert (item.type, item.asset, item.column) == ("store.unindexed_filter", "public.orders", "customer_id")
    assert item.summary == (
        "public.orders is filtered on customer_id by frequent statements, and no index starts "
        "with that column."
    )
    assert item.evidence == (
        "2 statements of other logins filter public.orders on customer_id: 100 calls taking 1.5 s "
        "in all since 2026-09-01. The table has 50,000 rows. The statements name the table "
        "without its schema; no other table or view in this database has that name today."
    )
    # Another relation of that name somewhere in the database (a tenant's schema, a temporary
    # table): only the statement that says the schema counts.
    assert items(busy, _orders(), shared=["orders"]) == []
    (named,) = items([(BY_CUSTOMER, 100, 1.0)], _orders(), shared=["orders"])
    assert (named.evidence or "").endswith("The table has 50,000 rows.")
    # A planner estimate in place of a count is said to be one.
    (rough,) = items([(BY_CUSTOMER, 100, 1.0)], _orders().model_copy(update={"population_exact": False}))
    assert (rough.evidence or "").endswith("The table has about 50,000 rows.")
    # The same text under two logins is one statement, with the calls of both.
    (twice,) = items([(BY_CUSTOMER, 60, 1.0), (BY_CUSTOMER, 40, 2.0)], _orders())
    assert (twice.evidence or "").startswith("1 statement of other logins filters public.orders")
    assert "100 calls taking 3 ms" in (twice.evidence or "")
    assert item.next_step == (
        "Look at one of the statements with EXPLAIN (pg_stat_statements lists them); if it reads "
        'the whole table: CREATE INDEX ON "public"."orders" ("customer_id");'
    )
    # One step below each threshold is silent.
    assert items([(BY_CUSTOMER, 99, 1.0)], _orders()) == []
    assert items(busy, _orders(population=9_999)) == []
    assert items(busy, _orders(distinct=99)) == []
    assert items([("SELECT * FROM orders WHERE status = $1", 5000, 1.0)], _orders()) == []
    # A sample of 60 rows cannot show 100 values: half of them being different is enough.
    sampled = _orders(distinct=30).model_copy(update={"sampled": True, "sample_rows": 60})
    assert len(items(busy, sampled)) == 1
    assert items(busy, _orders(distinct=29).model_copy(update={"sampled": True, "sample_rows": 60})) == []
    assert items(busy, _orders(distinct=99).model_copy(update={"sampled": True, "sample_rows": 5000})) == []
    # A column the profile did not count passes; one statement reads in the singular.
    (single,) = items([(BY_CUSTOMER, 100, 1.0)], _orders(distinct=None), reset=None)
    assert single.evidence == (
        "1 statement of other logins filters public.orders on customer_id: 100 calls taking 1 ms "
        "in all. The table has 50,000 rows."
    )
    # An index whose first key column is the column settles it (the rows of
    # `LEADING_COLUMNS_SQL`); another column in first place, or another table's index, does not.
    assert items(busy, _orders(), indexes=[("public", "orders", "customer_id")]) == []
    assert len(items(busy, _orders(), indexes=[("public", "orders", "status")])) == 1
    assert len(items(busy, _orders(), indexes=[("public", "items", "customer_id")])) == 1
    # A name that is not a plain word is quoted in the text and in the statement.
    (odd,) = items([('SELECT * FROM orders WHERE "odd name" = $1', 500, 1.0)], _orders())
    assert 'on "odd name":' in (odd.evidence or "") and odd.next_step.endswith('("odd name");')


def test_unindexed_filter_needs_readable_statements(caplog: pytest.LogCaptureFixture) -> None:
    profile = _orders()
    # No extension: one query, no item. No large table: none at all.
    bare = _StatementSource([], extension=None)
    assert health._unindexed_filters([profile], bare) == [] and len(bare.asked) == 1  # type: ignore[arg-type]
    small = _StatementSource([(BY_CUSTOMER, 500, 1.0)])
    assert health._unindexed_filters([_orders(population=10)], small) == [] and small.asked == []  # type: ignore[arg-type]
    # Every text hidden: no item, and the log names the role, not a text.
    hidden = _StatementSource([(health.HIDDEN_TEXT, 500, 1.0), (health.HIDDEN_TEXT, 300, 1.0)])
    with caplog.at_level("INFO", logger="sahifa_core.health"):
        assert health._unindexed_filters([profile], hidden) == []  # type: ignore[arg-type]
    assert "pg_read_all_stats" in caplog.text
    caplog.clear()
    # A text that does not parse, with a value in it, is counted and not repeated.
    secret = "SELECT FROM orders WHERE email = 'jo@example.org' AND"
    mixed = _StatementSource([(secret, 900, 1.0), (BY_CUSTOMER, 100, 1.0)])
    with caplog.at_level("INFO", logger="sahifa_core.health"):
        items = health._unindexed_filters([profile], mixed)  # type: ignore[arg-type]
    assert len(items) == 1 and "1 of 2 statements were not parsed" in caplog.text
    assert "example.org" not in caplog.text
    assert "example.org" not in "".join(f"{h.summary}{h.evidence}{h.next_step}" for h in items)
    assert sum("pg_index" in sql for sql in mixed.asked) == 1


def test_durations_are_shown_in_readable_units() -> None:
    assert [health._duration(ms) for ms in (0.4, 999.4, 1000, 119_949, 120_000, 7_199_000, 7_200_000)] == [
        "0 ms",
        "999 ms",
        "1.0 s",
        "119.9 s",
        "2.0 min",
        "120.0 min",
        "2.0 h",
    ]

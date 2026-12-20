# Spec 047 — A content-hash sample for `store.duplicate_tables`

Sprint 11, follow-up of S11-2 (spec 045). Depends on: 045 (`store.duplicate_tables`),
ADR-0001 (the dialects). Packages: `core/` (`sahifa_core/health.py`, `sahifa_core/sql.py`,
`tests/`), `docs/`. No migration, no API route, no console change.

Status: written and implemented by the nightly run of 20 December 2026 (ADR-0016).

## Goal

The rows `store.duplicate_tables` compares are chosen by what a row contains, not by where
it lies in the table: each table keeps the rows whose row hash falls into one fixed bucket.
Two tables that hold the same rows in a different physical order therefore give the same
estimate, and a copy always scores 1.0 — the unordered `LIMIT` that spec 045 named as its
follow-up is gone.

## User story

As a data engineer who reads the store health report, I see `store.duplicate_tables` for a
table and its copy whether the copy was loaded in another order, so that a duplicate the
report misses never looks like two different tables.

## Interface

### A row-hash predicate on the dialect

`Dialect.row_hash_mod(columns: Sequence[str], modulus: int) -> str` returns a SQL predicate
that holds for a row when the engine's 64-bit hash of the row's `columns` is a multiple of
`modulus`. `columns` are identifiers the dialect has already quoted.

| Dialect | Predicate for columns `"a"`, `"b"` and modulus 8 |
|---|---|
| DuckDB | `(hash("a", "b") % 8) = 0` |
| Postgres | `(hashtextextended(ROW("a", "b")::text, 0) % 8) = 0` |

The hash is computed inside the engine from the values; only the rows of the bucket are
sent back to Sahifa.

### The sample of `store.duplicate_tables`

`health._minhash(src, p)` keeps reading at most `DUPLICATE_ROWS` (200) rows per table, now:

    SELECT <columns, by name> FROM <table>
    [WHERE <row_hash_mod(columns, step)>]
    LIMIT 200

with `step = 1` (no `WHERE`: a table of at most 200 rows is read whole) when
`p.population <= DUPLICATE_ROWS`, else
`step = max(2, ceil(p.population / (DUPLICATE_ROWS * 0.8)))`.

The summary, the evidence and the next step of the item do not change (spec 045).

## Behaviour

1. A table with `population <= 200` is read whole, as before (`LIMIT 200` without a
   predicate).
2. A larger table is read by a content-hash bucket: one row in `step` is kept, `step =
   ceil(population / 160)`, so about 160 rows are expected — the fifth of headroom leaves
   room for a bucket that comes out large and for a planner estimate that is low.
   `LIMIT 200` still bounds the read whatever the estimate says.
3. The sample depends only on the values of the rows: a table and a copy loaded in another
   order (`ORDER BY id DESC`) keep the same rows and score `100.0 %`.
4. The step uses `AssetProfile.population`: an exact count, or the planner estimate on a
   Postgres table above `EXACT_COUNT_LIMIT`. A table whose real row count is far above a
   low estimate may keep more rows in its bucket than `LIMIT 200` returns: the rows that
   are cut are then the bucket's first rows in physical order (still a hash-selected set).
5. Each dialect hashes in its own engine; the column names go through `Dialect.ident`, and
   no value is concatenated into the SQL text.
6. The evidence sentence keeps its meaning: `MinHash over <n> rows read from <a> and <m>
   from <b>: <k> of 64 signature positions agree.` `n` and `m` are the rows the bucket
   returned.
7. Health items still change no score, finding or check; the sampling query is counted in
   `scan.stats.queries` like any other.

## Acceptance criteria

- [x] Two tables with the same rows in a different physical order give
      `store.duplicate_tables` with `100.0 %` (DuckDB and Postgres).
- [x] A table of more than 200 rows is sampled by a hash bucket of at most 200 rows: the
      evidence names fewer rows than the table holds, and at least 100.
- [x] Two tables of 200 rows or fewer are read whole, unchanged.
- [x] `Dialect.row_hash_mod` renders the table above for both dialects.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`core/tests/test_store_health.py`):
`test_duplicate_tables_with_rows_in_another_order_are_found` (400 rows, the copy loaded
`ORDER BY id DESC`, still `100.0 %`),
`test_the_duplicate_sample_reads_a_hash_bucket` (5 000 rows: the evidence names between
100 and 200 rows read, not the 5 000),
`test_the_row_hash_predicate_is_rendered_per_dialect` (`DuckDBDialect` and
`PostgresDialect`). Postgres (`core/tests/test_postgres_health.py`, needs
`SAHIFA_TEST_SOURCE_URL`): `test_duplicate_tables_with_rows_in_another_order_are_found`.

## Out of scope

- Other health detectors and the scan's sample (`Connector.sample`, seeded `TABLESAMPLE`):
  they keep their reproducibility by seed.
- `store.small_files` for Delta tables and unused tables for DuckDB: TASKS.md, follow-up
  of S11-2.
- A streaming MinHash over every row of a table (no sample at all): a later spec if the
  200-row estimate proves too coarse.

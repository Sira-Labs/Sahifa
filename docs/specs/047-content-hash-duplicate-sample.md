# Spec 047 — A content-hash sample for `store.duplicate_tables`

Sprint 11, follow-up of S11-2 (spec 045). Depends on: 045 (`store.duplicate_tables`),
ADR-0001 (the dialects), ADR-0020 (the full pass and its bound). Packages: `core/`
(`sahifa_core/health.py`, `sahifa_core/sql.py`, `tests/`), `docs/`. No migration, no API route,
no console change.

Status: written and implemented by the nightly run of 20 December 2026 (ADR-0016); the sample
was made independent of the row count after both reviews of its first version (blocking
findings on the per-table bucket step).

## Goal

The rows `store.duplicate_tables` compares are chosen by what a row contains, not by where
it lies in the table: each table keeps the 200 rows with the lowest row hash. Two tables
that hold the same rows in a different physical order, or that differ by a few rows, read
the same rows and score near 1.0 — the unordered `LIMIT` that spec 045 named as its
follow-up is gone. The sample does not depend on the row count, so two identical tables
whose row-count estimate differs read the same rows.

## User story

As a data engineer who reads the store health report, I see `store.duplicate_tables` for a
table and its copy whether the copy was loaded in another order or has picked up a few rows,
so that a duplicate the report misses never looks like two different tables.

## Interface

### A row-hash expression on the dialect

`Dialect.row_hash(columns: Sequence[str]) -> str` returns a SQL expression: the engine's
64-bit hash of the row's `columns`. `columns` are identifiers the dialect has already quoted.

| Dialect | Expression for columns `"a"`, `"b"` |
|---|---|
| DuckDB | `hash("a", "b")` |
| Postgres | `hashtextextended(ROW("a", "b")::text, 0)` |

The hash is computed inside the engine from the values; only the 200 sampled rows are sent
back to Sahifa.

### The sample of `store.duplicate_tables`

`health._minhash(src, p)` reads at most `DUPLICATE_ROWS` (200) rows per table:

```sql
SELECT <columns, by name> FROM <table> ORDER BY <row_hash(columns)> LIMIT 200
```

for a table with `p.population <= DUPLICATE_ORDERED_ROWS` (2,000,000), and without the
`ORDER BY` (the plain `LIMIT 200` of spec 045) above that count — a very large table is not
read in full (ADR-0020).

The summary, the evidence and the next step of the item do not change (spec 045).

## Behaviour

1. A table with `population <= 200` is read whole, as before (its rows are all returned).
2. A larger table is sampled by the rows with the lowest row hash: exactly `DUPLICATE_ROWS`
   rows are read, 200 of them, whatever the table's size or its row-count estimate.
3. The sample depends only on the values of the rows: a table and a copy loaded in another
   order (`ORDER BY id DESC`) keep the same rows and score `100.0 %`; a copy with a few
   extra rows shares nearly all of its 200 rows and is reported (`>= 95 %`).
4. Two identical tables whose `AssetProfile.population` values differ (a Postgres planner
   estimate above `EXACT_COUNT_LIMIT`, or a stale count) still read the same 200 rows: no
   quantity of the sample is taken from the population.
5. Above `DUPLICATE_ORDERED_ROWS` (2,000,000) rows the sample is the plain `LIMIT 200` of
   spec 045: the ordering would read the whole table, and Postgres sessions run with a 60 s
   `statement_timeout` (ADR-0006). Such a table's sample is again in physical order; its
   pairs may score low when the copy lies in another order (limitation, ADR-0020).
6. A table whose sample query fails (`SourceError`, e.g. the statement timeout) loses its
   own pairs only; the other tables of the store keep their `store.duplicate_tables` items.
7. Each dialect hashes in its own engine; the column names go through `Dialect.ident`, and
   no value is concatenated into the SQL text.
8. The evidence sentence keeps its meaning: `MinHash over <n> rows read from <a> and <m>
   from <b>: <k> of 64 signature positions agree.` `n` and `m` are the rows read (200 for a
   table above 200 rows, the table's count below that).
9. Health items still change no score, finding or check; the sampling query is counted in
   `scan.stats.queries` like any other.

## Acceptance criteria

- [x] Two tables with the same rows in a different physical order give
      `store.duplicate_tables` with `100.0 %` (DuckDB and Postgres).
- [x] A copy with one extra row (480 vs 481) is still reported (`>= 95 %`), DuckDB and
      Postgres.
- [x] Two identical tables with different `population` values are reported with `100.0 %`.
- [x] A table of more than 200 rows is sampled by its 200 lowest row hashes: the evidence
      names 200 rows read.
- [x] A table above `DUPLICATE_ORDERED_ROWS` is read with the plain `LIMIT 200`.
- [x] One table whose sample query fails leaves the other pairs reported.
- [x] `Dialect.row_hash` renders the table above for both dialects.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`core/tests/test_store_health.py`):
`test_duplicate_tables_with_rows_in_another_order_are_found` (400 rows, the copy loaded
`ORDER BY id DESC`, still `100.0 %`),
`test_duplicate_tables_with_close_row_counts_are_still_found` (480 vs 481 rows, `>= 95 %`),
`test_the_duplicate_sample_reads_the_lowest_row_hashes` (5 000 rows: the evidence names 200
rows read),
`test_duplicate_tables_are_found_when_populations_differ` (identical rows, populations
500 000 and 500 001, `100.0 %`),
`test_a_timeout_on_one_table_keeps_the_other_duplicate_findings` (one table raises
`SourceError`, the other pairs are reported),
`test_the_row_hash_expression_is_rendered_per_dialect`,
`test_a_table_above_the_ordered_sample_limit_keeps_the_plain_limit`.
Postgres (`core/tests/test_postgres_health.py`, needs `SAHIFA_TEST_SOURCE_URL`):
`test_duplicate_tables_with_rows_in_another_order_are_found`,
`test_duplicate_tables_with_close_row_counts_are_still_found`.

## Out of scope

- Other health detectors and the scan's sample (`Connector.sample`, seeded `TABLESAMPLE`):
  they keep their reproducibility by seed.
- A content-ordered duplicate sample for tables above `DUPLICATE_ORDERED_ROWS`: they keep
  the plain `LIMIT 200` (ADR-0020).
- `store.small_files` for Delta tables and unused tables for DuckDB: TASKS.md, follow-up
  of S11-2.
- A streaming MinHash over every row of a table (no sample at all): a later spec if the
  200-row estimate proves too coarse.

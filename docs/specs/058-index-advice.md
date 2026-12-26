# Spec 058 — Index advice from Postgres statistics

Sprint 11, the rest of story S11-2 (TASKS.md: "index advice beyond the foreign key (Dexter,
HypoPG)"). Depends on: spec 045 (the store health report, its statistics snapshot and
`store.missing_index`), ADR-0006 (Sahifa never writes to a source), ADR-0016.
Packages: `core/`, `docs/`, `.github/workflows/ci.yml` (a Postgres service for the core tests).

Status: written and implemented by the nightly run of 27 December 2026 (ADR-0016).

## Goal

The store health report of a Postgres source says three more things about indexes, each read
from the catalog and the server's statistics without writing anything: an index nothing has
used, two indexes that are the same index, and a large table that is read row by row again
and again. Each item has its evidence and a next step.

## User story

As a platform owner, I see which indexes cost writes and disk without serving a read, and
which large tables are read without an index, so that I can drop the first and look at the
queries of the second.

## Why not Dexter or HypoPG

Both were named in spec 045 as the later way to index advice. HypoPG is an extension that has
to be installed in the source database, and its hypothetical indexes are created by statements
Sahifa would have to run there; Dexter builds on HypoPG and on the server's query log. ADR-0006
rules both out: a source session is read-only, and Sahifa asks nothing of a source beyond a
login that can read. What the catalog and the statistics views already hold is read instead.

## Interface

Three new store health item types, Postgres only, for the tables of the scan. No item changes
a score, a finding or a check.

### `store.unused_index` — an index nothing has used

- **Reported when** the statistics window (spec 045: since the last reset, else since the
  server started) covers at least `ScanOptions.unused_days` (default 90), the index had
  `idx_scan = 0` in the snapshot taken when the scan started, and the index is valid, not
  unique, backs no constraint, and does not start with the columns of a foreign key of its
  table (`store.missing_index` would ask for it back).
- **Summary:** `Index <index> on <table> was not used in the <days> days of the server's
  statistics.` **Evidence:** `No index scans (idx_scan 0) in the <days> days of statistics
  since <the statistics were reset on | the server started on> <date>; the index takes
  <size>.` **Next step:** `Confirm no rare job needs it (a month-end report) and that no
  replica uses it (statistics are kept per server), then: DROP INDEX <schema>.<index>;` with
  the identifiers quoted as the source needs.

### `store.duplicate_index` — indexes with one definition

- **Reported when** two or more valid indexes of one table have the same access method, the
  same columns and expressions in the same order (included columns too), the same operator
  classes, collations and sort options, the same predicate and the same treatment of NULLs
  (`NULLS NOT DISTINCT`, Postgres 15 and later). One item per group.
- **Summary:** `<table> has <n> indexes with the same definition: <a>, <b>.` (in name order).
  **Evidence:** `Each is a <method> index on (<columns>)<, partial>; together they take
  <size>.` An expression position reads `<expression>`.
  **Next step:** the indexes that back no constraint and are not unique can go: `Keep <kept>
  and drop <names>: DROP INDEX <schema>.<index>; …`, naming only what the statements drop
  (another unique index of the group is said to stay). Kept is the first index that backs a
  constraint, else the first unique one, else the first by name. When every index of the
  group backs a constraint: `Two constraints enforce the same thing; drop one of the
  constraints (<names>).` When none can simply go but not all back a constraint (a unique
  index next to a constraint): `Each is unique or backs a constraint; drop the one no
  constraint and no ON CONFLICT clause names.`
- An index a duplicate item says to drop is not listed again by `store.unused_index`.

### `store.sequential_scans` — a large table read row by row

- **Reported when**, in the snapshot taken when the scan started, the table holds at least
  100,000 live rows (`n_live_tup`), was read by at least 100 sequential scans, by more
  sequential scans than index scans, and a sequential scan read on average at least half of
  the table's live rows (`seq_tup_read / seq_scan`). No minimum window: the counts carry the
  item, and the evidence names the window.
- **Summary:** `<table> (<rows> rows) was read by <n> sequential scans and <m> index scans.`
  **Evidence:** `seq_scan <n>, idx_scan <m>, <avg> rows read per sequential scan of about
  <rows> live rows, in the <days> days of statistics since <…> <date>.` **Next step:** `Find
  the queries that filter or join this table (pg_stat_statements, or the slow query log) and
  index the columns they filter on; a scheduled export that reads the whole table needs
  none.`

### Where it is computed

`collect_facts` (spec 045) also snapshots, before the scan reads a table, `idx_scan` per
index (`pg_stat_user_indexes`) and `seq_scan`, `seq_tup_read`, `idx_scan`, `n_live_tup` per
table (`pg_stat_user_tables`). `health_items` adds the three groups after
`store.missing_index`, each under spec 045's rule: a query that fails with `SourceError` is
logged and costs that group only.

## Behaviour

1. Only indexes and tables of the scan's assets are looked at; views are skipped. A source
   that is not Postgres gets none of the three items.
2. The snapshot is taken before the scan reads: the scan's own sequential scans and index
   scans change no item of the same scan.
3. A snapshot query that fails leaves the facts of spec 045 (`store.unused_table`) intact:
   the three new items are left out and a warning is logged.
4. `store.unused_index` is silent while the statistics window is shorter than `unused_days`,
   for a unique or primary-key index, for an index that backs a constraint, for an invalid
   index, and for an index that starts with a foreign key's columns.
5. `store.duplicate_index` tells indexes apart by anything that changes what they serve: the
   column order, a descending column, another operator class or collation, a predicate, an
   included column, the access method. Two expression indexes are the same when their
   expressions are.
6. `store.sequential_scans` is silent below any one of its four thresholds, and for a
   partitioned parent (Postgres keeps its counts on the partitions).
7. Index and table names reach SQL statements in a next step only as identifiers quoted by
   `sql.py`; names in summaries and evidence are the labels the report uses elsewhere.
8. Sizes are shown as `<n> bytes`, `<n> kB`, `<n> MB` or `<n> GB` (powers of 1024, one
   decimal from MB up).
9. The queries are counted in `scan.stats.queries`.

## Acceptance criteria

- [x] An index without scans is reported once the statistics window is long enough, with its
      size and a `DROP INDEX` statement, and not after it has been used.
- [x] A unique index, a primary key, an index that backs a constraint, and an index under a
      foreign key are never called unused.
- [x] Two indexes with one definition are reported as one item naming both; indexes that
      differ in column order, sort order, predicate, included columns or method are not.
- [x] The next step of a duplicate keeps the index a constraint needs and drops the others;
      a primary key and a unique constraint on the same column are reported as two
      constraints.
- [x] A large table read by many sequential scans is reported with its counts; the scan's own
      reads do not make or unmake the item; a table below a threshold is silent.
- [x] A failing snapshot query costs only the new items; `store.unused_table` still works.
- [x] A DuckDB source gets none of the three items.
- [x] The catalogue lists the three types.

## Test cases

Unit (`core/tests/test_store_health.py`, catalog rows and statistics handed in):
`test_unused_index_needs_a_long_enough_window`,
`test_unused_index_spares_what_a_constraint_or_a_foreign_key_needs`,
`test_duplicate_indexes_are_grouped_by_their_whole_definition`,
`test_sequential_scans_thresholds`, `test_sizes_are_shown_in_readable_units`,
`test_a_duckdb_source_gets_no_index_advice`.

Integration (`core/tests/test_postgres_health.py`, a live Postgres from
`SAHIFA_TEST_SOURCE_URL`; the CI job `python core` now has one):
`test_an_index_without_scans_is_reported_until_it_is_used`,
`test_indexes_a_constraint_or_a_foreign_key_needs_are_not_called_unused`,
`test_two_indexes_with_one_definition_are_one_item`,
`test_indexes_that_differ_are_not_duplicates`,
`test_a_primary_key_and_a_unique_constraint_on_one_column`,
`test_a_large_table_read_by_sequential_scans_is_reported` (thresholds lowered for the test),
`test_a_failing_index_snapshot_keeps_the_unused_tables`.

## Out of scope

- Which column to index: that needs the queries (`pg_stat_statements` texts, which hold
  literals and may hold personal data; a later spec would parse them with SQLGlot and keep
  only table and column names).
- An index that is a prefix of another (`(a)` next to `(a, b)`): often redundant, but not
  always (size, uniqueness, index-only scans), so only exact duplicates are reported.
- Statistics of replicas: each server keeps its own; the next step says so.
- Index bloat and indexes on other engines.
- Unused tables for DuckDB sources or from query logs (the other half of the TASKS.md line):
  DuckDB keeps no read statistics, and warehouse query logs arrive with the warehouse
  connectors (S7-1, S7-2).

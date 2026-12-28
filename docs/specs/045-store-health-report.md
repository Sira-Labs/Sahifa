# Spec 045 — Store health report: evidence, a next step and the R3 store items

Sprint 11, story S11-2. Depends on: 003 (health items in the scan report), 032 (Iceberg through
DuckDB), 036 (the SAP deletion flag), ADR-0016. Packages: `core/` (`sahifa_core/health.py`,
`scan.py`, `models.py`, `connectors/base.py`, `connectors/duckdb.py`, `cli.py`), `web/`
(`Report.tsx`, `types.ts`), `docs/`. No migration, no API route, no new table.

Status: written and implemented by the nightly run of 20 December 2026 (ADR-0016).

## Goal

Every store health item a scan reports carries the fact it was measured from and the step to
take. Besides the items of spec 003 and 036, a scan reports the four store items the catalogue
lists for R3: `store.unused_table` and `store.missing_index` for a Postgres source,
`store.duplicate_tables` for any source and `store.small_files` for an Iceberg table. They sit
beside the scores, as before, and change none of them.

## User story

As a data engineer who runs Sahifa over a warehouse, I read in one place which tables nobody
has queried, which foreign keys have no index, which tables hold the same rows and which
Iceberg partitions lie in small files — each with its evidence and the next step — so that I
can act on the store without opening another tool.

## Interface

### The item

`HealthItem` (report version 2, unchanged; spec 007) gains two optional fields:

| Field | Type | Meaning |
|---|---|---|
| `evidence` | `str \| None` | the measured fact: counts, the statistics window, the sample size, the estimate |
| `next_step` | `str \| None` | the concrete action a person can take |

Both default to `None`, so stored reports load as they are. A scan sets both on every item.
`sahifa scan --pretty` prints the evidence under the summary and `Next: <next_step>`.
The console's "Store health" section shows the evidence and the next step under the summary
when they are present.

### Existing items, now with evidence and next step

| Type | Evidence | Next step |
|---|---|---|
| `store.empty_table` | `A full count of <table> returned 0 rows.` | `Drop the table, or find the load that stopped filling it.` |
| `store.no_primary_key` | `The catalog declares no primary key on <table>.` | `Declare a primary key on the columns that identify a row, or keep the table as staging.` |
| `store.numbers_as_text` | `<n> of <n> non-null values are numbers without a leading zero.` | `Store the column as a number (ALTER TABLE … ALTER COLUMN … TYPE numeric), and keep text only where leading zeros matter.` |
| `sap.deletion_flag_share` | the same sentence as the summary (`<k> of <n> rows flagged for deletion`) | `Archive or delete the flagged rows, and stop the load marking rows for deletion.` |

### New items

#### `store.unused_table` — a Postgres table nobody reads

- **Whose statistics.** The rows of `pg_stat_user_tables` and `pg_stat_database.stats_reset` of
  the current database are read **when the scan starts**, before the scan itself reads any
  table; a scan's own reads therefore never make a table look used to that scan. They do to
  a later one, once Postgres has reported them: the statistics do not say who read
  (ADR-0022). A table is reported only while no earlier scan's read of it is in the
  statistics, so a table that is scanned regularly is not reported at all (its first scan
  reads it before the window covers `unused_days`); the item can appear, for a table nobody
  else has read, when its first scan comes on a server whose statistics already cover the
  threshold. Without a reset time
  (`stats_reset` is NULL) the window starts at `pg_postmaster_start_time()`.
- **Window.** `options.unused_days` (default 90) is the shortest statistics window that can
  call a table unused: `now − window start ≥ unused_days`. A younger window reports nothing,
  because it cannot tell.
- **Reported when** the table is a table (not a view), the statistics cover at least
  `unused_days` and `coalesce(seq_scan, 0) + coalesce(idx_scan, 0) = 0`. Postgres counts the
  reads of a partitioned table on its partitions, so the reads of a table and all its
  partitions are summed under the partitioned parent (`pg_partition_root`); a partitioned
  table read through its partitions is not called unused.
- **Evidence:** `No reads (seq_scan 0, idx_scan 0) in the <days> days of statistics since
  <date>.` **Next step:** `Confirm no scheduled query reads it, then drop the table or move it
  to an archive.`

#### `store.missing_index` — a Postgres foreign key without an index

- **Reported when** a foreign key of a scanned table has no valid, non-partial index on the
  same table whose first columns are exactly the foreign key's columns (in any order; the
  index may have more columns after them).
- **Evidence:** `Foreign key <name> on (<columns>) references <table>: no index on <table>
  starts with these columns.` **Next step:** the statement `CREATE INDEX ON <schema>.<table>
  (<columns>);`, identifiers quoted as the source needs. Views are skipped.

#### `store.duplicate_tables` — two tables that hold the same rows

- **Candidate pairs:** two scanned tables (not views) with rows, with the same column names
  and logical types in any order. A pair is read in the same column order (by name).
- **Overlap:** up to 200 rows are read from each table and each row is hashed with BLAKE2b
  over its values; MinHash with 64 permutations (64-bit hashes) gives the estimated Jaccard
  similarity of the two row sets. A pair is reported when the estimate is at least 0.5.
- **No value is stored or printed** — only hashes are compared.
- **Summary:** `<a> and <b> overlap: an estimated <p> of their rows are shared.` (the item's
  `asset` is the first of the two labels in name order). **Evidence:** `MinHash over <n> rows
  read from each table: <m> of 64 signature positions agree.` **Next step:** `Keep one of <a>
  and <b> — drop the other, or tell them apart by what loads them.`

#### `store.small_files` — an Iceberg partition of many small files

- **Whose files.** For each Iceberg table of the source, the metadata file the connector reads
  it at (spec 032) is queried with DuckDB's `iceberg_metadata`: the rows with `content
  = 'DATA'`. A data file's partition is the path between `/data/` and the file name
  (`city=Berlin`, or empty for an unpartitioned table, shown as `(whole table)`).
- **Reported when** a partition of the newest version holds more than four data files.
- **Evidence:** `<n> data files in <partition> of the newest version, <rows> records in them.`
  **Summary:** `Iceberg table <table> has <n> data files in one partition (<partition>).`
  **Next step:** `Compact the partition into at most four files, and have the writer produce
  fewer, larger files.`
- **Delta** tables: added by spec 057, which reads the table's live files from its
  transaction log.

### Where health is computed

`health_items(profiles, src, facts, now)` in `sahifa_core/health.py`; the scan calls
`collect_facts(src)` when it starts (one statistics query for a Postgres source, nothing
else) and `health_items` before it closes its sessions:

1. the profile-based items in profile order — `store.empty_table`, `store.no_primary_key`,
   `store.numbers_as_text`, `sap.deletion_flag_share`;
2. `store.unused_table`, `store.missing_index` (Postgres only);
3. `store.duplicate_tables` (any source);
4. `store.small_files` (Iceberg tables).

Within each group items are ordered by asset label, column, type. A health query that fails
with `SourceError` is logged (`health.failed`) and that group is left out; the scan and the
rest of the report stand.

### Options

`ScanOptions.unused_days: int = 90` — the shortest statistics window that can call a table
unused (default 90).

## Behaviour

1. A scan reads the Postgres statistics once at the start, before it lists or reads any table;
   a table the scan itself reads still counts as unused when it had no reads before.
2. `store.unused_table` is reported only when the statistics window is at least `unused_days`
   old; a fresh database (or one whose statistics were just reset) reports none. Postgres
   counts an index build as one sequential scan of the table, so a table created with a
   primary key shows one read and is not reported until its counters are reset
   (`pg_stat_reset_single_table_counters`); no rule is added for that case.
3. `store.missing_index` renders the next step with quoted identifiers; a column named
   `select` or `Mixed Case` is quoted as the dialect quotes it.
4. `store.duplicate_tables` returns at most 200 rows per table (spec 047: the rows with the
   lowest row hash, which reads the table once, up to `DUPLICATE_ORDERED_ROWS` rows), only
   for pairs with the same column signature; identical copies score 1.0, tables with
   disjoint rows 0.0 and are not reported.
5. `store.small_files` reports one item per partition with five or more data files; a
   partition with four or fewer is silent; an unpartitioned table with six appends is one
   partition.
6. Every item from a scan has `evidence` and `next_step` set; a report stored before this
   spec (no such fields) loads and renders as before.
7. Health items never change a score, a finding or a check; the queries health runs are
   counted in `scan.stats.queries`.
8. A manifest entry with `status = 'DELETED'` and a `DELETE` file (`content = 'DELETE'`) are
   not live data files and are not counted by `store.small_files`.
9. (Replaced by spec 047.) The duplicate sample was an unordered `LIMIT`: two tables with the
   same rows stored in a different physical order could give different samples. Spec 047
   orders each table by its row hash and reads the first 200 rows (ADR-0020).

## Acceptance criteria

- [x] Every health item of a scan has `evidence` and `next_step` set.
- [x] A Postgres table with no reads before the scan and a statistics window of at least
      `unused_days` gives `store.unused_table`; a table the scan reads is not reported on the
      next scan; a window younger than `unused_days` reports none.
- [x] A Postgres foreign key without an index gives `store.missing_index` with a `CREATE
      INDEX` next step; adding the index clears it.
- [x] Two tables with the same rows give `store.duplicate_tables`; two with the same columns
      and different rows do not.
- [x] An Iceberg partition with more than four data files gives `store.small_files`, one with
      four does not.
- [x] `sahifa scan --pretty` prints the evidence and next step of every item; the web report
      shows them; an old report without them still renders.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`core/tests/test_store_health.py`):
`test_every_health_item_has_evidence_and_a_next_step`,
`test_profile_items_carry_their_evidence`, `test_an_old_report_loads_without_evidence`,
`test_pretty_prints_evidence_and_next_step`, `test_unused_table_needs_no_reads`,
`test_unused_table_needs_a_window_of_the_configured_age`,
`test_a_table_missing_from_the_snapshot_is_skipped`, `test_missing_index_names_the_statement`,
`test_missing_index_is_covered_by_an_index_on_its_columns`,
`test_duplicate_tables_are_found_by_minhash`,
`test_tables_with_different_rows_are_not_duplicates`
(the view in that database is not compared),
`test_small_files_lists_a_partition_of_more_than_four_files` (an unpartitioned table is one
partition), `test_a_partitioned_table_reports_each_partition`,
`test_a_failing_health_query_loses_only_its_group`. Postgres
(`core/tests/test_postgres_health.py`, needs `SAHIFA_TEST_SOURCE_URL`):
`test_a_young_statistics_window_calls_no_table_unused`,
`test_a_table_without_reads_is_called_unused_until_the_scan_reads_it`,
`test_a_read_partitioned_table_is_not_called_unused`,
`test_a_foreign_key_without_an_index_is_reported_until_it_has_one`. Web
(`web/src/__tests__/Report.test.tsx`): the store health section shows evidence and next step;
a test renders an item of an older report without them.

## Out of scope

- Delta small files: done in spec 057, which also adds the Delta reader.
- Unused tables from query logs or for DuckDB sources (no statistics to read).
- Index advice beyond a missing foreign-key index: spec 058 (unused and duplicate indexes;
  it says why Dexter and HypoPG are not used, and that a scan's own reads un-report an
  unused table on the next scan).
- Schema normal-form advice: the `next_step` of each item carries Sahifa's advice (e.g. for
  `store.numbers_as_text`).
- An order-independent sample for `store.duplicate_tables`: done in spec 047 (the 200 lowest
  row hashes per dialect; ADR-0020 bounds the full pass).
- The console view of the scan's lineage (S11-1) and any new console page.

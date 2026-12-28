# Spec 058 — Index advice from Postgres statistics

Sprint 11, the rest of story S11-2 (TASKS.md: "index advice beyond the foreign key (Dexter,
HypoPG)"). Depends on: spec 045 (the store health report, its statistics snapshot and
`store.missing_index`), ADR-0006 (Sahifa never writes to a source), ADR-0016.
Packages: `core/`, `docs/`, `.github/workflows/ci.yml` (a Postgres service for the core tests).

Status: written and implemented by the nightly run of 27 December 2026 (ADR-0016). Revised in
the same PR after its reviews: `store.sequential_scans` was taken out (see *Out of scope*),
and a duplicate group is now treated as one index.

## Goal

The store health report of a Postgres source says two more things about indexes, each read
from the catalog and the server's statistics without writing anything: an index nothing has
used, and indexes that are the same index. Each item has its evidence and a next step.

## User story

As a platform owner, I see which indexes cost writes and disk without serving a read, so that
I can drop them.

## Why not Dexter or HypoPG

Both were named in spec 045 as the later way to index advice. HypoPG is an extension that has
to be installed in the source database, and its hypothetical indexes are created by statements
Sahifa would have to run there; Dexter builds on HypoPG and on the server's query log. ADR-0006
rules both out: a source session is read-only, and Sahifa asks nothing of a source beyond a
login that can read. What the catalog and the statistics views already hold is read instead.

## Interface

Two new store health item types, Postgres only, for the tables of the scan. No item changes a
score, a finding or a check.

### `store.unused_index` — an index nothing has used

- **Reported when** the statistics window (spec 045: since the last reset, else since the
  server started) covers at least `ScanOptions.unused_days` (default 90), the index had
  `idx_scan = 0` in the snapshot taken when the scan started, and nothing but reads could
  need it: it is valid, not unique, backs no constraint, is not the index a `CLUSTER` sorts
  the table by, does not start with the columns of a foreign key of its table
  (`store.missing_index` would ask for it back), and is not a member of a duplicate group
  (that item speaks for it).
- **Summary:** `Index <index> on <table> was not used in the <days> days of the server's
  statistics.` **Evidence:** `No index scans (idx_scan 0) in the <days> days of statistics
  since <the statistics were reset on | the server started on> <date>; the index takes
  <size>.` The size is left out when the server would not give it.
  **Next step:** `Confirm that it is not new (Postgres does not record when an index was
  made), that no rare job needs it (a month-end report) and that no replica uses it
  (statistics are kept per server), then: DROP INDEX <schema>.<index>;` with the identifiers
  quoted as the source needs.

### `store.duplicate_index` — indexes with one definition

- **Reported when** two or more valid indexes of one table have the same access method, the
  same columns and expressions in the same order (included columns too), the same operator
  classes with the same parameters, the same collations and sort options, the same predicate,
  the same storage parameters and tablespace, and the same treatment of NULLs (`NULLS NOT
  DISTINCT`, Postgres 15 and later). A constraint that is deferrable, and an exclusion
  constraint with its operators, are part of the definition of their index: two exclusion
  constraints with different operators are not the same. One item per group.
- **Summary:** `<table> has <n> indexes with the same definition: <a>, <b>.` (in name order).
  **Evidence:** `Each is a <method> index on (<columns>)< INCLUDE (<columns>)><, partial>;
  together they take <size>. Index scans so far: <a> <n>, <b> <m>.` An expression position
  reads `<expression>`; the size is left out when the server would not give it for each.
- **Next step.** Kept is the index a constraint needs, else a unique one, else the one a
  `CLUSTER` sorts by, else the one with the most index scans, else the first by name. The
  others go when nothing but reads needs them: `Keep <kept> and drop <names>: DROP INDEX
  <schema>.<index>; …`, naming only what the statements drop; a unique, clustered or
  constraint index of the group that is neither kept nor dropped is said to stay. When every
  index of the group backs a constraint: `These constraints enforce the same thing (<names>);
  drop all but one, keeping one a foreign key references.` When none can simply go but not
  all back a constraint: `Each is unique, clustered or under a constraint; drop the one no
  constraint, no ON CONFLICT clause and no CLUSTER names.`

### Names in the items

An index or column name is shown as it is when it is a plain word, else in double quotes and
on one line, so that an index called `a, b` reads as one name. Table names are the labels the
report uses elsewhere.

### Where it is computed

`collect_facts` (spec 045) also snapshots `idx_scan` per index (`pg_stat_user_indexes`)
before the scan reads a table. `health_items` adds the group after `store.missing_index`,
under spec 045's rule: a query that fails with `SourceError` is logged and costs that group
only.

## Behaviour

1. Only indexes of the scan's tables are reported, and the catalog is read for the scan's
   schemas only (they are named in the statement). Views are skipped. A source that is not
   Postgres gets neither item.
2. The snapshot is taken before the scan reads, so a scan does not change its own items. It
   does change later ones: Sahifa's reads are reads. A scan can use an index (measured: a
   timestamp index was used by the profile of a 150,000-row table), and the next scan no
   longer calls that index unused. The item can therefore miss an index that only Sahifa
   uses; it never reports one because of Sahifa.
3. A snapshot query that fails leaves the facts of spec 045 (`store.unused_table`) intact:
   the new items are left out and a warning is logged. So does a server that does not count
   (`track_counts = off`): every index would read as unused.
4. No statement of the index advice waits for a lock on an index outside the items: the
   catalog query reads catalogs only, and sizes (`pg_relation_size`, which locks what it
   measures) are asked for the indexes an item names, in a query of their own. When that
   query fails, the items stand without sizes.
5. A duplicate group is one index as far as use goes: none of its members is reported by
   `store.unused_index`, so the two items never say together to drop every index of a column.
   When the duplicates are gone, a later scan reports the survivor if nothing uses it.
6. Index and table names reach SQL statements in a next step only as identifiers quoted by
   `sql.py`; schema and index names reach the two queries only as literals rendered by
   `sql.py`.
7. Sizes are shown as `<n> bytes`, `<n> kB`, `<n> MB` or `<n> GB` (powers of 1024, one
   decimal from MB up).
8. The queries are counted in `scan.stats.queries`: one for the snapshot, one for the
   catalog, one for the foreign keys when the window is long enough, one for sizes when
   there is an item.

## Acceptance criteria

- [x] An index without scans is reported once the statistics window is long enough, with its
      size and a `DROP INDEX` statement, and not after it has been used.
- [x] A unique index, a primary key, an index that backs a constraint, a clustered index and
      an index under a foreign key are never called unused.
- [x] Two indexes with one definition are reported as one item naming both and their scans;
      indexes that differ in column order, sort order, predicate, included columns, method,
      operator class or its parameters, collation, storage parameters, NULL treatment,
      deferral or exclusion operators are not.
- [x] The next step of a duplicate keeps the index a constraint needs, else the one in use,
      and drops only what nothing else needs; constraints on the same column are reported as
      constraints; every statement a next step gives runs.
- [x] No member of a duplicate group is also reported as unused.
- [x] A lock held elsewhere in the database costs no item; a size that cannot be read costs
      only the size.
- [x] Names with commas, quotes or line breaks stay one name on one line, and the statement
      drops the right index.
- [x] A failing snapshot query, or a server that does not count, costs only the new items;
      `store.unused_table` still works.
- [x] A DuckDB source gets neither item.
- [x] The catalogue lists the two types.

## Test cases

Unit (`core/tests/test_store_health.py`, catalog rows and statistics handed in):
`test_unused_index_needs_a_long_enough_window`,
`test_unused_index_spares_what_something_else_needs`,
`test_duplicate_indexes_are_grouped_by_their_whole_definition`,
`test_no_member_of_a_duplicate_group_is_also_called_unused`,
`test_duplicate_next_steps_drop_only_what_nothing_needs`,
`test_names_in_index_items_stay_one_name_on_one_line`,
`test_a_server_that_does_not_count_gets_no_index_advice`,
`test_sizes_are_shown_in_readable_units`, `test_a_duckdb_source_gets_no_index_advice`.

Integration (`core/tests/test_postgres_health.py`, a live Postgres from
`SAHIFA_TEST_SOURCE_URL`; the CI job `python core` now has one):
`test_an_index_without_scans_is_reported_until_it_is_used`,
`test_indexes_something_else_needs_are_not_called_unused`,
`test_duplicate_indexes_are_one_item_and_the_used_one_is_kept`,
`test_indexes_that_differ_are_not_duplicates`,
`test_duplicates_among_constraints_unique_and_clustered_indexes`,
`test_odd_index_names_stay_one_name_and_drop_the_right_index`,
`test_a_lock_elsewhere_in_the_database_costs_no_item`,
`test_an_index_whose_size_cannot_be_read_is_still_reported`,
`test_a_failing_index_snapshot_keeps_the_unused_tables`.

## Out of scope

- **`store.sequential_scans`** (a large table read mostly by sequential scans), which the
  first version of this spec had. Sahifa's own scans read every table in full: measured on
  two 120,000-row tables nothing else read, one scan added 1 to 11 sequential scans per
  table, each of at least the whole table, so after some 20 to 100 nightly scans the item
  reported every large idle table, and the queries it told the reader to look for were
  Sahifa's. It needs Sahifa's own reads taken out first. The way first put down here,
  counters kept between scans and compared, was tried and does not hold: ADR-0022 has the
  measurements and moves the question to the query statistics. The same limit holds for
  `store.unused_table` of spec 045, which a scan of the table also un-reports.
- Which column to index: that needs the queries (`pg_stat_statements` texts, which hold
  literals and may hold personal data; a later spec would parse them with SQLGlot and keep
  only table and column names).
- An index that is a prefix of another (`(a)` next to `(a, b)`): often redundant, but not
  always (size, uniqueness, index-only scans), so only exact duplicates are reported.
- The age of an index: Postgres does not record it, so an index made yesterday on a server
  with a long statistics window reads as unused; the next step says to check.
- Indexes of partitioned tables: the parent's index has no statistics of its own and a
  partition's attached index cannot be dropped alone; neither is reported.
- Statistics of replicas: each server keeps its own; the next step says so.
- Index bloat and indexes on other engines.
- Unused tables for DuckDB sources or from query logs (the other half of the TASKS.md line):
  DuckDB keeps no read statistics, and warehouse query logs arrive with the warehouse
  connectors (S7-1, S7-2).

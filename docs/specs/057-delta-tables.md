# Spec 057 — Delta tables through DuckDB, and their small files

Sprint 11, follow-up of story S11-2 (TASKS.md: "`store.small_files` for Delta tables — blocked
on a Delta reader"). Depends on: spec 032 (S3 and Iceberg sources, whose mechanism this
reuses), spec 045 (the store health report and `store.small_files`), spec 021 (what a
source's login may do), ADR-0002 (DuckDB for files and object storage), ADR-0006 (read-only,
credentials by reference), ADR-0008 (licences), ADR-0016.
Packages: `core/`, `api/` (the image and the production guard), `deploy/`, `docs/`.

Status: written and implemented by the nightly run of 24 December 2026 (ADR-0016).

## Goal

A source can be a Delta table, on S3 or in a local folder. It scans like the same rows in a
Parquet file: the same profile, checks, findings and score. The store health report lists a
Delta partition that lies in more than four data files, as it does for Iceberg.

## User story

As a data engineer, I point Sahifa at `delta:s3://lake/warehouse/shop/orders` and get the
findings I would get for the same rows in a local Parquet file, and I am told which
partitions of the table are spread over many small files.

## Interface

### Source strings

For `sahifa scan`, `sahifa access` and the value of a `SAHIFA_CONN_<NAME>` variable, next to
those of spec 032:

| Source | Read as |
|---|---|
| `delta:s3://bucket/warehouse/shop/orders` | the Delta table in that folder: one table named `orders` |
| `delta:/sources/warehouse/orders` | a Delta table in a local folder |

The options after `?` are those of spec 032 (`credentials`, `region`, `endpoint`,
`url_style`, `use_ssl`), for a table on S3 only. Delta sources can be given together with
files, S3 objects and Iceberg tables.

### Store health

`store.small_files` (spec 045) also covers Delta tables:

- **Whose files.** The live data files of the table's newest version, from DuckDB's
  `delta_list_files`, with the partition values and the record count the transaction log
  holds for each. A file's partition is its partition values as DuckDB hands them over,
  shown as `column=value`, joined by `, `, in the order of the column names (not the table's
  own order); a missing value reads `NULL`. A value is shown on one line and up to 40
  characters; partitions are told apart by their full values. A table without partition
  columns is one partition, shown as `(whole table)`.
- **Reported when** a partition holds more than four data files (`SMALL_FILES_LIMIT`).
- **Summary:** `Delta table <table> has <n> data files in partition <partition>.` (or `in the
  whole table.`). **Evidence:** `<n> data files <where> of the newest version, <rows> records
  in them.`; when the log holds no record count for one of the files (an entry without
  statistics, which DuckDB reports as the largest UBIGINT), the sentence ends after
  `version`. **Next step:** `Compact the partition into at most four files (OPTIMIZE),
  and have the writer produce fewer, larger files.`

### Connector

`Connector.delta_table_location(ref) -> str | None`: where the Delta table behind an asset
lies; `None` for any other asset (the default).

### Image

The API image carries DuckDB's `delta` extension next to `httpfs` and `iceberg`, installed at
build time for the runtime user. The extension is MIT-licensed and builds on `delta-kernel-rs`
(Apache-2.0), both within ADR-0008.

## Behaviour

1. A source that starts with `delta:` is taken apart before anything is read, as in spec 032,
   behaviour 1 and 2. What follows is an `s3://` location or a local folder; anything else
   with `://` in it, and an empty rest, is a `UsageError`. A local table takes no options.
   A location with `*` or `[` in it is a `UsageError`: a Delta table is one folder, and
   DuckDB would read the characters as a pattern. So is one with `%`, `\` or a control
   character: the Delta reader turns `%20` into a space and the listing of behaviour 4 does
   not (`\` is an escape to that listing), so one folder would be checked and another read.
2. The connector loads `delta` (and `httpfs` for a table on S3). Where the extension is
   neither installed nor fetchable it raises `SourceError` saying how to install it.
3. For a table on S3 the temporary secret's scope is the table's folder
   (`s3://bucket/path/orders/`): a Delta table's data files lie under it. The rule of spec
   032 about overlapping scopes with different access holds.
4. A folder without `_delta_log/` entries is a `SourceError`: `no Delta table at <location>:
   no _delta_log there`. The location is shown without options.
5. One view over `delta_scan(<location>)`, kind `table`, named after the table's folder. The
   table is read at its newest version: files a later version removed are not read.
   Deletion vectors are left to the reader and are not covered by a test (the writer of the
   tests rewrites a file instead of writing one). Two sources that would give the same table name are refused as in spec 032.
6. The location reaches SQL only as a literal rendered by `sql.py`, the table name only as an
   identifier.
7. `access_report()`: a Delta table in a local folder is checked like local files (its
   folder); with S3 in the source the verdict is `unknown` with the reason and advice of spec
   032, naming the table's folder as where the key needs `s3:GetObject` and `s3:ListBucket`.
8. In `prod` the API refuses to start when the secret key of a `delta:s3://` source
   registered through `SAHIFA_CONN_*` is short or a placeholder (spec 032, behaviour 10).
9. `store.small_files` runs one `delta_list_files` query per Delta table of the scan, counted
   in `scan.stats.queries`; a table whose listing fails gives no item, is logged as a
   warning, and costs neither the scan nor the other tables (Iceberg ones included) their
   items. A compacted table lists its live files only: files a later version removed are not
   counted.

## Acceptance criteria

- [x] A Delta table on S3 gives the same findings and score as a local Parquet file with the
      same rows.
- [x] A Delta table in a local folder opens as one table named after the folder, with the
      rows of its newest version (appends, a delete and a compaction are honoured).
- [x] A folder that is no Delta table, a pattern, `%`, `\` or a control character in the
      location, options on a local table, another store than S3 and an empty source are
      refused with a plain message that repeats no option value.
- [x] A table on S3 gets its keys for its own folder only (the secret's scope is asserted);
      files, an Iceberg table and a Delta table scan together, and so do an S3 object and a
      Delta table on S3.
- [x] A Delta partition with more than four data files gives `store.small_files`; one with
      four or fewer is silent; an unpartitioned table is one partition; after a compaction
      the removed files are not counted; a file without statistics leaves the record count
      out; a table that cannot be listed keeps the other tables' items.
- [x] A local Delta table in a writable folder is reported as `can_write`.
- [x] `prod` refuses a placeholder secret of a `delta:s3://` source.
- [x] The API image installs the `delta` extension at build time (the build fails when it is
      missing; CI builds the image).
- [x] The guides say how to add a Delta source; the catalogue lists Delta under
      `store.small_files`.

## Test cases

Unit (`core/tests/test_remote.py`): `test_delta_sources_are_recognised_and_taken_apart`,
`test_a_wrong_delta_source_is_said_plainly`, `test_a_delta_tables_keys_are_scoped_to_its_folder`.

Integration (`core/tests/test_remote.py`, the local S3 server of spec 032, tables written
with `deltalake`, a development dependency only):
`test_a_delta_table_on_s3_scans_like_a_local_parquet_file`,
`test_a_local_delta_table_is_read_at_its_newest_version`,
`test_a_folder_without_a_log_is_no_delta_table`,
`test_files_an_iceberg_and_a_delta_table_scan_together`,
`test_a_writable_local_delta_table_is_reported`.

Store health (`core/tests/test_store_health.py`):
`test_small_files_lists_a_delta_partition_of_more_than_four_files`,
`test_small_files_of_a_delta_table_ignore_compacted_files`,
`test_a_delta_file_without_statistics_gives_no_record_count` (a real log without `stats`),
`test_delta_partitions_of_several_columns_and_missing_values` (two partition columns, a
missing value, a value with `/`, `=` and a line break, a long value),
`test_delta_partitions_shown_alike_stay_apart`,
`test_a_delta_table_that_cannot_be_listed_keeps_the_others_items`.

API (`api/tests/test_settings.py`): `test_prod_refuses_placeholder_s3_secret` covers a
`delta:s3://` source.

## Out of scope

- A version or a point in time of the table (`delta_scan(..., version => n)`): the newest
  version is read. Later, with the same option for Iceberg.
- Delta through a catalog (Unity, Glue): the table is named by where it lies. With the
  warehouse connectors of sprint 7.
- A table whose log names data files outside its folder (a shallow clone with absolute
  paths): its keys are set for the folder only.
- Azure Blob Storage and Google Cloud Storage, credentials from an instance role: as in spec
  032.
- File sizes in bytes: the item counts files, as for Iceberg. `delta_list_files` does not
  return a size.
- A missing partition value and the text `NULL` in a partition column: DuckDB hands both over
  as `NULL`, so their files count as one partition.
- Partition values are shown as they are, as for Iceberg; a partition column that holds
  personal data shows in the item.
- A reader error (a damaged log, a reader feature the extension lacks) is a `SourceError`
  whose text ends with DuckDB's echo of the view statement, as for any file source: no key
  is in it.
- The other open points of S11-2 (unused tables for DuckDB or from query logs, index advice
  beyond the foreign key) stay in TASKS.md.

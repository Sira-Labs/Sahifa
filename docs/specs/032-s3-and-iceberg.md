# Spec 032 — S3 and Iceberg through DuckDB

Sprint 7, story S7-3. Depends on: spec 001 (the DuckDB connector), spec 004 (connections by
reference, `SAHIFA_CONN_*`), spec 021 (what a source's login may do), ADR-0002 (DuckDB for
files and object storage), ADR-0006 (read-only, credentials by reference), ADR-0016.
Packages: `core/`, `api/` (the image and the production guard), `deploy/`, `docs/`.

Status: written and implemented by the nightly run of 12 December 2026 (ADR-0016).

## Goal

A source can be objects on S3 (or a store that speaks its protocol, such as MinIO) and an
Iceberg table, on S3 or in a local folder. Both scan like local files: the same profile,
checks, findings and score. The source names where the data is and which environment
variables hold the keys; it never holds a key.

## User story

As a data engineer, I point Sahifa at `iceberg:s3://lake/warehouse/shop/orders` and get the
findings I would get for the same rows in a local Parquet file, with the keys staying in the
environment of the install.

## Interface

### Source strings

For `sahifa scan`, `sahifa access` and the value of a `SAHIFA_CONN_<NAME>` variable:

| Source | Read as |
|---|---|
| `s3://bucket/path/orders.parquet` | one object: one table named `orders` |
| `s3://bucket/path/` | each CSV, TSV, TXT, Parquet and JSON object directly under the prefix |
| `s3://bucket/path/*.parquet`, `s3://bucket/2026-*/part-*.parquet` | each object the pattern matches (`*`, `**`, `[a-z]`) |
| `iceberg:s3://bucket/warehouse/shop/orders` | the Iceberg table in that folder: one table named `orders` |
| `iceberg:s3://bucket/.../orders/metadata/00003-….metadata.json` | that table at that metadata file |
| `iceberg:/sources/warehouse/orders` | an Iceberg table in a local folder |

Several sources can be given at once, mixed with local files. `gs://` and `http(s)://` are
refused with a message that names S3.

### Options

After `?`, joined by `&`. None is a secret; any other option is refused, so a key cannot be
put into a source.

| Option | Meaning | Default |
|---|---|---|
| `credentials=<PREFIX>` | the keys are in `<PREFIX>_ACCESS_KEY_ID`, `<PREFIX>_SECRET_ACCESS_KEY` and, when set, `<PREFIX>_SESSION_TOKEN` | `AWS` |
| `region=` | the bucket's region | `<PREFIX>_REGION`, then `AWS_DEFAULT_REGION`, then `us-east-1` |
| `endpoint=` | host, with port and `http://` or `https://` when needed, of a store other than AWS | `<PREFIX>_ENDPOINT_URL` |
| `url_style=` | `path` or `vhost` | `path` with an endpoint, else DuckDB's default |
| `use_ssl=` | `true` or `false` | the endpoint's scheme, else `true` |

Because `?` starts the options, a pattern cannot use `?` for "one character". A location is
taken as written: `%20` is not turned into a space, and a key with `#` in it is reached
through its prefix.

### Image

The API image carries DuckDB's `httpfs` and `iceberg` extensions, installed at build time
for the runtime user. Elsewhere the connector loads an installed extension or fetches it
once.

## Behaviour

1. A source that starts with `s3://` or `iceberg:` is taken apart before anything is read.
   A malformed location, an unknown option, a bucket with a pattern in it, a prefix that is
   not capital letters, digits and `_`, a wrong region, endpoint, `url_style` or `use_ssl`
   raise `UsageError` (CLI exit 2; the connection test shows the message). The message never
   repeats an option's value or a login written into a URL.
2. Keys: both variables set gives signed access. Neither set gives unsigned access, for a
   public bucket. One of the two set, or `credentials=` given and the keys missing, is a
   `UsageError` that names the missing variable.
3. The connector loads `httpfs` (and `iceberg` for a table). Where the extension is neither
   installed nor fetchable it raises `SourceError` saying how to install it.
4. For each S3 source it creates a temporary DuckDB secret for that source's scope: the
   location up to the last `/` before a pattern, the whole bucket for an Iceberg table (its
   metadata names data files anywhere in the bucket, and tables written by Spark or Hadoop
   name them as `s3a://` or `s3n://`, which get the same keys). The statement holds the
   keys: it is run directly, is never logged, and a failure reports the scope and the
   error's type only. DuckDB picks keys by where an object lies, so two sources whose scopes
   overlap and whose keys, region or endpoint differ are refused (`UsageError`); with the
   same access they scan together.
5. Objects: a single object needs a supported file type (a name without a dot has none: an
   object called `csv` is not a CSV file); a prefix or pattern is listed with
   DuckDB's `glob`, other file types are left out, no data object is a `UsageError`, more
   than 200 is a `UsageError` asking for a narrower pattern or a table format. A listed
   object whose name holds `?`, `*` or `[` is a `UsageError` too: DuckDB would read such a
   name as a pattern again, or what follows `?` as settings of the request (an endpoint),
   so whoever can write an object could point a signed request elsewhere. The message does
   not repeat the name. The same holds for a table's listed metadata files. Each object
   becomes a view named after the object, like a local file.
6. Iceberg: one view over `iceberg_scan(<metadata file>)`, kind `table`, named after the
   table's folder. A source that names the folder is read at its newest metadata file: the
   connector lists `metadata/*.metadata.json` and takes the highest version by number
   (`v10` after `v9`, `00010-…` after `00009-…`), not by spelling as DuckDB's own guess
   does. No metadata file is a `SourceError`; a name of another form, or two files with the
   highest version (a failed commit leaves one behind), is a `UsageError` that asks for the
   metadata file to be named. To pin a version, name the metadata file. An Iceberg table in
   a local folder takes no options.
7. Two sources that would give the same table name are refused (`UsageError`). Names are
   compared without regard to the case of A to Z, as DuckDB does (`Ä` and `ä` are two
   names); of two files with one name the second
   gets its type added (`a` and `a_csv`), as for local files.
8. Locations and object names reach SQL only as literals and identifiers rendered by
   `sql.py`.
9. `access_report()`: an Iceberg table in a local folder is checked like local files (its
   folder). For a source with S3 in it: `can_write` when a local file or table scanned
   with it is writable, else verdict `unknown`, with the reason that
   reading objects does not show what the key's policy allows, and the advice to give Sahifa
   a key limited to `s3:GetObject` and `s3:ListBucket` where the data lies (an Iceberg
   table's metadata can name data files outside its folder). Sahifa itself only
   reads.
10. In `prod` the API refuses to start when the secret key of an S3 source registered through
    `SAHIFA_CONN_*` is short or a placeholder, as it does for a database password.

## Acceptance criteria

- [x] An Iceberg table on S3 gives the same findings and score as a local Parquet file with
      the same rows.
- [x] The faulty shop as objects under an S3 prefix gives the same findings and score as the
      local folder.
- [x] A single object, a pattern, a table by its metadata file, and files and tables together
      open with the expected names and kinds.
- [x] Keys come only from the named environment variables; an option that is not in the table
      is refused without repeating its value.
- [x] Neither key nor secret appears in a log line or an error message.
- [x] An object name with quotes and SQL in it stays data.
- [x] A public object is read without keys; a private one is not.
- [x] The access report of an S3 source is `unknown` with a reason and advice.
- [x] The API image installs both extensions at build time (the build fails when one is
      missing; CI builds the image).
- [x] `prod` refuses a placeholder S3 secret.
- [x] The guides say how to add an S3 or Iceberg source.
- [x] Sources whose scopes overlap cannot name different keys; a table's `s3a://` paths get
      its keys; an object without a file type is not read as one; names differing in case do
      not collide; a writable local file next to an S3 source is still reported.
- [x] A listed object with `?`, `*` or `[` in its name is refused, never read as a pattern
      or as request settings.
- [x] The newest metadata file is told by number; an ambiguous table asks for the file; a
      local Iceberg table is checked like local files; no refused option value is repeated.

## Test cases

Unit (`core/tests/test_remote.py`): parsing of sources, options, keys, endpoint, scope and
table names; every refusal with its message.

Integration (`core/tests/test_remote.py`, a local S3 server from `moto`, tables written with
`pyiceberg`, both development dependencies only): `test_a_prefix_lists_its_data_files`,
`test_a_pattern_and_a_single_object`, `test_a_public_object_is_read_without_keys`,
`test_the_shop_on_s3_scans_like_the_local_shop`,
`test_an_iceberg_table_on_s3_scans_like_a_local_parquet_file`,
`test_an_iceberg_table_by_its_metadata_file`, `test_files_and_tables_scan_together`,
`test_two_sources_with_one_name_are_refused`, `test_nothing_found_and_wrong_type`,
`test_hostile_object_names_stay_data`, `test_the_secret_reaches_no_log_and_no_error`.

API (`api/tests/test_settings.py`): `test_prod_refuses_placeholder_s3_secret`,
`test_prod_accepts_public_and_unreadable_s3_sources`.

## Out of scope

- Iceberg through a catalog (REST, Glue, Unity): the table is named by where it lies. With
  the warehouse connectors of sprint 7.
- An Iceberg table whose data files lie in another bucket than the table: the keys are set
  for the table's bucket only, so those files are read without them and the scan fails
  unless that bucket is public. Keep a table's files in one bucket.
- Hudi tables; Google Cloud Storage and Azure Blob Storage: later stories, on the same
  mechanism. Delta tables are spec 057.
- Credentials from an instance role or a web identity: only static keys and session tokens
  from the environment.
- Partitioned folders read as one table (`year=2026/month=12/…`): each object is a table; a
  partitioned data set belongs in a table format.
- The version hint of a table written without a catalog (`version-hint.text`) is not read:
  the highest-numbered metadata file is taken, which is the same file unless a writer
  crashed between the two writes. Catalogs remove the question.
- Each scan worker lists a prefix again, and the 200-object limit applies after the listing.
- Adding an S3 source in the web interface: sources stay settings of the install (spec 004).

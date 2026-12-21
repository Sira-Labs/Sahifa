# Spec 051 — Encrypted off-site backups and the restore drill

Sprint 12, story S12-3 (first part: encrypted backups to another location and the timed
restore drill; error tracking and uptime alerts follow in the next spec). Depends on: spec
023 (the backup guide and the CI restore), spec 032 (S3 locations and their credentials),
spec 048 (the Helm chart), spec 049 (the API's own SigV4 client), ADR-0012, ADR-0016.
Packages: `api/src/sahifa/backup.py`, `api/src/sahifa/settings.py`,
`api/src/sahifa/services/s3.py`, `api/tests/`, `api/Dockerfile`, `deploy/.env.example`,
`deploy/README.md`, `docs/guides/backup-and-restore.md`, `docs/roadmap/sprints.md`,
`TASKS.md`, `CHANGELOG.md`.

Status: written and implemented by the nightly run of 21 December 2026 (ADR-0016).

## Goal

A backup of Sahifa's database is written **encrypted to another location** — an S3 bucket or
a directory on another disk — and can be **restored into a throwaway database as a timed
drill**: `python -m sahifa.backup dump`, `… list` and `… restore --into <url>`. Today the
guide's `pg_dump` writes an unencrypted file wherever the operator puts it, and the drill is
a manual block of commands.

## User story

As an operator (persona 3) who runs Sahifa for real users (ADR-0012), I run a nightly
encrypted backup off the machine and time a restore into a throwaway database, so that a
lost database is recovered in minutes and the backup is known to work (gate G4).

## Interface

### Settings

| Setting | Default | Meaning |
|---|---|---|
| `SAHIFA_BACKUP_S3` | `""` | `s3://bucket/prefix` with the options and `<PREFIX>_*` credential variables of spec 032 — the bucket backups are written to |
| `SAHIFA_BACKUP_DIR` | `""` | a directory on another disk or a mounted volume — where the encrypted files are written |
| `SAHIFA_BACKUP_KEY` | unset (`SecretStr`) | the passphrase of the backup encryption; at least 16 characters |
| `SAHIFA_BACKUP_KEEP` | `14` | how many backups the target keeps: the newest N, counted over the `sahifa-*.dump.enc` names |
| `SAHIFA_PG_DUMP` | `pg_dump` | the `pg_dump` binary (path or name on `PATH`) |
| `SAHIFA_PG_RESTORE` | `pg_restore` | the `pg_restore` binary |

- `SAHIFA_BACKUP_S3` is validated like `SAHIFA_UPLOADS_S3` (spec 049): it must parse with
  `sahifa_core.connectors.remote.parse`, name credentials (a public bucket cannot be written
  to) and have no glob character; a bad value fails validation with a message naming
  `SAHIFA_BACKUP_S3`. Blank is off.
- **At most one target.** With both `SAHIFA_BACKUP_S3` and `SAHIFA_BACKUP_DIR` set the
  settings fail validation naming both: one place is the backup's home, and a second copy is
  the operator's own `cp`/sync. Neither set is fine for the API and the worker; `dump`,
  `list` and `restore` then exit 2.
- `SAHIFA_BACKUP_KEY`, when a target is set, must be at least 16 characters. In `prod`
  `prod_problems` lists a placeholder or short backup secret key (as for `SAHIFA_UPLOADS_S3`),
  and a missing, short or placeholder `SAHIFA_BACKUP_KEY` while a target is set.
- `SAHIFA_BACKUP_KEEP` must be at least 1.

### Command `python -m sahifa.backup dump`

1. Reads the settings. No target, no key or no database URL: a message on stderr, exit 2.
2. Runs `<SAHIFA_PG_DUMP> --format=custom --no-owner --no-password` against
   `Settings.database_url` (after `SAHIFA_DATABASE_PASSWORD` is applied): host, port, user and
   database as arguments, the password only in the child's `PGPASSWORD`, never on the
   command line. A non-zero exit fails the command (exit 3) and leaves nothing in the target.
3. Encrypts the dump (see *The encrypted file*) under the name
   `sahifa-<YYYY-MM-DDTHHMMSSZ>.dump.enc` (UTC, seconds). A second backup in the same
   second that already exists in the target takes the next free name (`-2`, `-3`, …), so a
   backup never overwrites another.
4. Stores the file: in `SAHIFA_BACKUP_DIR` as `<name>.part`, renamed when complete; or with
   `SAHIFA_BACKUP_S3` as an object `sahifa-<stamp>.dump.enc` under the bucket's prefix, PUT
   with `Content-Length` and the file's SHA-256 (SigV4 of spec 049). A failed PUT is exit 3.
5. Prunes the target to the newest `SAHIFA_BACKUP_KEEP` backups: only names matching
   `sahifa-*.dump.enc` (ordered by their time stamp and counter) are counted and deleted; a
   `.part` file and any other file or object are left alone. A failed delete is exit 3 after
   the new backup is stored (the backup exists; the old one would otherwise go unnoticed).
6. Prints one line per fact and exits 0: the backup name, the target, the plain and the
   stored size, the SHA-256 of the stored file, the seconds taken and how many old backups
   were deleted. No key, password or signature is printed.

### Command `python -m sahifa.backup list`

Lists the backups in the target, newest first: name, size in bytes and, from S3, the
modified time. No target: exit 2. An empty target prints `no backups` and exits 0.

### Command `python -m sahifa.backup restore --into <url> [--name <name>] [--force]`

1. `--into` is the database the backup is restored into, as a libpq URL
   (`postgresql://…`, `postgresql+psycopg://…` accepted). It is required: there is no
   default, so a drill can never land in the application's database by accident.
2. Safety checks before anything is read: `--into` naming the application's own database
   (same host, port, database name and user as `Settings.database_url`) exits 2 unless
   `--force`; a target holding any table in schema `public` exits 2 ("the target database is
   not empty") unless `--force`.
3. Takes the backup named by `--name` or the newest one in the target (exit 2 for an
   unknown name, exit 3 for an empty target), fetches it (S3 GET or the directory), decrypts
   it to a temporary file and runs `<SAHIFA_PG_RESTORE> --list` on it. A wrong key, a short
   or a modified file fails here, **before the database is touched** (exit 3).
4. Runs `<SAHIFA_PG_RESTORE> --no-owner --exit-on-error --single-transaction` into the
   target (the password in the child's `PGPASSWORD` only) and times the step: with `--force`
   `--clean --if-exists` is added, so the objects the archive holds are dropped and recreated
   in the same transaction (objects it does not hold stay); a restore that
   fails partway rolls back, so the target stays as it was (empty for a drill) and can be
   retried. The drop does not use `CASCADE`: when a table kept outside the archive has a
   foreign key to an archived table, `pg_restore` fails, the transaction rolls back and the
   command exits 3 (the guide's replace-the-database route drops the database first). Both commands get the URL as a libpq URI in `--dbname` with every query option
   kept (`sslmode`, `sslrootcert`, `host`, `connect_timeout`, …); `postgres://` is accepted
   as the scheme as well; a password in the URL or a `?password=` goes to `PGPASSWORD` and
   is removed from the URI, never on the command line.
5. Reads from the target `alembic_version.version_num` and the row counts of `workspaces`,
   `connections`, `scans` and `findings` **in system mode** (`sahifa.system = on` on the
   read-back connection: the row-level security of `connections`, `scans` and `findings`,
   FORCE RLS, gives any other role 0 rows), and prints the drill report: backup name, plain
   size, the restore seconds, the schema revision next to this image's head (a different
   revision is a warning line: the as-new-or-newer rule of the guide applies), and the four
   counts. A table an older backup lacks counts 0.
6. Exit 0 after a complete restore, 3 on a failed restore, 2 on usage or a safety refusal.

### The encrypted file

- `SAHIFA-BACKUP-1\n` (16 bytes), a random 16-byte salt, the plaintext length as an 8-byte
  big-endian integer; then the dump in 1 MiB chunks, each stored as a random 12-byte nonce
  followed by its AES-256-GCM ciphertext and 16-byte tag. The additional data of a chunk is
  the header, the number of the chunk (8 bytes) and whether it is the last one, so chunks
  cannot be dropped, reordered or swapped between files.
- Key: `scrypt(passphrase, salt, n=2**15, r=8, p=1, dklen=32)` (`cryptography`'s scrypt —
  already in the dependency tree through `joserfc`). Salt and nonces are drawn per backup
  and per chunk from `secrets`.
- The plaintext never appears in the file, and a wrong passphrase or a single changed byte
  fails authentication before any restore starts.

### The api image

`api/Dockerfile` installs `postgresql-client-17` from the PostgreSQL apt repository
(`apt.postgresql.org`, signed key), so `pg_dump` and `pg_restore` exist in the api image with
the major version of the `postgres:17` database (pg_dump refuses a newer server). The
compose bundle runs `docker compose exec -T api python -m sahifa.backup dump`; the backup
needs the `SAHIFA_BACKUP_*` settings in `.env` / the Secret, and the database URL already
set for the api.

## Behaviour

1. `SAHIFA_BACKUP_S3` and `SAHIFA_BACKUP_DIR` blank: settings load; `dump`, `list` and
   `restore` exit 2 with a message naming the two settings.
2. A valid `SAHIFA_BACKUP_S3` with its keys in the environment loads; a value that is not
   `s3://bucket/prefix…`, has a glob character, an unknown option or missing keys fails
   validation; both targets set fails validation naming both; `SAHIFA_BACKUP_KEY` shorter
   than 16 characters or `SAHIFA_BACKUP_KEEP` 0 fails validation.
3. In `prod`, a placeholder S3 secret key of the backup bucket, and a missing, short or
   placeholder `SAHIFA_BACKUP_KEY` while a target is set, are listed by `prod_problems`.
4. `dump` with `SAHIFA_BACKUP_DIR`: one `sahifa-<stamp>.dump.enc` file appears, no `.part`
   remains, the file starts with the magic, holds no plain SQL, and decrypts with the
   passphrase to exactly the dump `pg_dump` wrote. A store that fails partway removes its
   `.part` file and leaves nothing in the directory.
5. `dump` with `SAHIFA_BACKUP_S3`: one object `sahifa-<stamp>.dump.enc` under the prefix is
   PUT with a SigV4 `Authorization`, the SHA-256 as `x-amz-content-sha256` and a
   `Content-Length`; its bytes equal the local file's bytes.
6. A second backup in the same second gets `-2`; with `SAHIFA_BACKUP_KEEP=2` a third
   backup deletes the oldest and leaves two; other objects and files in the target are not
   touched.
7. A failing `pg_dump` (non-zero exit) leaves nothing in the target and exits 3; a failing
   PUT exits 3 and leaves no object of the new backup.
8. `restore --into <scratch>` with the newest backup: decrypts, restores into an empty
   database, prints the schema revision and counts that match the dumped database's rows,
   and the seconds; exit 0. `--name` selects another backup; an unknown name exits 2.
9. `restore --into` the application's own database, or into a non-empty database, exits 2
   without touching it; `--force` overrides both and restores over the existing objects
   (`--clean --if-exists`), which the guide's *Restoring an encrypted backup* uses. The
   guide's examples keep the password in `PGPASSWORD` (exported in the host shell and passed
   with `-e PGPASSWORD`), never in the `--into` URL. An `OSError` or `StorageError` that
   escapes a command exits 3, invalid settings exit 2.
10. A wrong `SAHIFA_BACKUP_KEY`, a truncated file or one changed byte exits 3 before the
    target database is changed (it stays empty).
11. `list` prints the backups in the target newest first; an empty target says `no backups`.
12. `make lint`, `make test` and the CI `images` build (which now carries `pg_dump` and
    `pg_restore` 17) pass.

## Acceptance criteria

- [x] `python -m sahifa.backup dump` writes an encrypted `sahifa-*.dump.enc` to
  `SAHIFA_BACKUP_DIR` or the `SAHIFA_BACKUP_S3` bucket (SigV4), prunes to
  `SAHIFA_BACKUP_KEEP`, prints the report and stores nothing on a failed dump or PUT.
- [x] The stored file holds no plain SQL and decrypts with the passphrase to the dump.
- [x] `python -m sahifa.backup restore --into <url>` restores into an empty database, prints
  the restore seconds, the schema revision and the four row counts, and exits 0.
- [x] `restore` refuses the application's database and a non-empty target without `--force`;
  a wrong key or a changed byte fails before the database is touched.
- [x] The settings validate, at most one target is allowed, and `prod_problems` names a
  placeholder bucket key and a missing or short passphrase.
- [x] The api image carries `pg_dump` and `pg_restore` 17 (the `Dockerfile` installs
  `postgresql-client-17`; the CI `images` job builds the image).
- [x] `docs/guides/backup-and-restore.md`, `deploy/.env.example`, `deploy/README.md`,
  `TASKS.md`, `docs/roadmap/sprints.md` and `CHANGELOG.md` describe spec 051.
- [x] `make lint` and `make test` pass.
- [x] The connection to `pg_dump`/`pg_restore` takes the URL as a libpq URI with its query
  options kept and the password in `PGPASSWORD` only; the row counts are read in system mode
  and a missing table counts 0; `--force` passes both safety refusals.

## Test cases

Unit (`api/tests/test_backup.py`, `api/tests/test_settings.py`):
`test_the_encrypted_file_holds_no_plain_text` (a dump with a known string encrypted; the
string does not occur in the file, the header is the magic), `test_roundtrip_spans_chunks`
(encrypt then decrypt a 2.5 MiB payload: several chunks, byte-identical),
`test_a_wrong_key_and_damage_fail`, `test_a_moved_chunk_fails`,
`test_next_name_adds_a_counter`, `test_order_puts_the_counter_after_its_base_name`,
`test_list_prints_newest_first_and_an_empty_target`,
`test_dump_to_a_directory_writes_an_encrypted_backup` (a shim script as `SAHIFA_PG_DUMP`
that writes a fixed payload), `test_dump_prunes_the_oldest_backups`,
`test_dump_fails_cleanly_when_pg_dump_fails`, `test_dump_without_a_target_or_key_is_usage`,
`test_main_exit_codes`, `test_main_reports_an_os_error_or_a_storage_error_as_failed`, `test_libpq_keeps_the_query_options_and_the_password_out_of_the_arguments`,
`test_same_database_sees_a_host_given_as_a_query_option`,
`test_read_back_sets_system_mode_and_counts_a_missing_table_as_zero`,
`test_force_bypasses_the_safety_refusals`, `test_a_forced_restore_replaces_the_archive_s_objects`
(a logging `pg_restore` shim: `--clean --if-exists` only with `--force`),
`test_a_failed_put_leaves_no_part_file`, `test_dump_to_s3_puts_a_signed_object` (the
in-process S3 test double of spec 049), `test_dump_to_s3_prunes_and_fails_cleanly`,
`test_s3_target_lists_reads_and_deletes`,
`test_restore_refuses_the_application_database_without_force`,
`test_restore_refuses_an_unknown_name_or_a_path`, and settings tests for both targets, a
short key, a bad bucket location and `prod_problems`.

Integration (`api/tests/test_backup.py`, `@needs_db`, needs the test database and `pg_dump` /
`pg_restore` of the server's major version): `test_dump_then_restore_drill_into_a_scratch_database`
dumps the test database to a directory, restores it into a second empty database on the same
server and reads the schema revision and the row counts back; skipped when the binaries have
another major version than the server, the binaries are missing, or the second database
cannot be created (in CI the runner's `pg_dump` is 16 against the `postgres:17` service, so
the drill is skipped there; installing `postgresql-client-17` on the runner is a workflow
change, noted in `TASKS.md`).

## Out of scope

- Error tracking and uptime alerts: the rest of S12-3, next spec.
- A backup CronJob in the Helm chart (spec 048 left it out; the chart is a draft and
  production runs on CapRover, ADR-0012). Noted in `TASKS.md` for the owner.
- WAL archiving and point-in-time recovery: an operator step named in ADR-0012, not a
  command of Sahifa.
- Backing up `.env` and the overrides: they hold other secrets and stay the operator's copy.
- Uploaded files: not part of a backup (spec 023's guide).

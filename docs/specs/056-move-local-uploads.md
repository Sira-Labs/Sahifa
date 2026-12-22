# Spec 056 — Move existing local uploads into the bucket

Sprint 12, story S12-2 (the follow-up spec 049 left open: uploads written before
`SAHIFA_UPLOADS_S3` was set stay in the local folder). Depends on: spec 004 (uploads),
spec 008 (the upload clean-up), spec 049 (uploads on S3, the SigV4 client of
`services/s3.py`, `stored_batch`), spec 051 (`python -m sahifa.backup` as the pattern for a
maintenance command), ADR-0006, ADR-0016. Packages: `api/src/sahifa/uploads.py` (new),
`api/src/sahifa/services/uploads.py`, `api/tests/test_move_uploads.py` (new),
`deploy/README.md`, `docs/roadmap/sprints.md`, `TASKS.md`, `CHANGELOG.md`.

Status: written and implemented by the nightly run of 21 December 2026 (ADR-0016).

## Goal

An install that switches on `SAHIFA_UPLOADS_S3` after it already took uploads cannot read
those earlier batches on another node: their connections' `paths` are local files of the
old node's `SAHIFA_DATA_DIR/uploads/<batch>/`, and the hourly clean-up will delete the
folders after `SAHIFA_UPLOAD_TTL_DAYS`. `python -m sahifa.uploads move` puts every local
batch into the bucket, rewrites the connection to the bucket's paths, and removes the local
folder — so the earlier scans and any new scan of the same connection work on a multi-node
install and nothing has to be uploaded again.

## User story

As an operator (persona 3) who moved the api and the worker onto two nodes and set
`SAHIFA_UPLOADS_S3`, I run `python -m sahifa.uploads move` once (first with `--dry-run`) so
that the uploads already stored locally lie in the bucket too and the worker on the other
node can scan them, without re-uploading files by hand.

## Interface

### Command `python -m sahifa.uploads move [--dry-run]` (new module `api/src/sahifa/uploads.py`)

- `move` moves every local upload batch; `--dry-run` validates and prints what would be
  moved, without a PUT, a database change or a deletion.
- Settings are the api's (`get_settings()`): `SAHIFA_DATABASE_URL`, `SAHIFA_DATA_DIR` and
  `SAHIFA_UPLOADS_S3` with its `<PREFIX>_*` keys. Without `SAHIFA_UPLOADS_S3` the command
  refuses with exit code 2 (`SAHIFA_UPLOADS_S3 is not set`); an invalid setting is exit 2
  with the setting's name, as `sahifa.backup` does.
- The connection rows are read and written through the system scope (`Database.system`), so
  the batches of every workspace are found under row-level security (as the clean-up and
  the backup's row counts do).
- One line per moved batch and a summary, in the style of `sahifa.backup`:
  `moved upload-<batch>: 2 files, 123 bytes` for each moved batch, then
  `moved 2 batches, 5 files, 12345 bytes`, `skipped 1 batch already in the bucket`,
  `waiting 1 batch with an active scan`, `refused 1 batch:` followed by one indented line
  per refusal naming the connection and the reason. With `--dry-run` the lines read
  `would move …`.
- Exit codes: 0 done (also when there was nothing to move, or a batch waits for its scan),
  2 usage or settings refusal, 3 a batch was refused or the bucket failed for one.

### What one batch is (in `services/uploads.py`, `move_local_uploads(sessions, settings, dry_run=False)`)

- The candidates are the connections with `kind = 'upload'` whose name starts with
  `upload-`; the batch is the name without that prefix (the folder of spec 012/049). A
  connection whose `paths` are all `s3://` locations is already in the bucket and counted
  as skipped; a connection without paths is skipped too.
- A local path is accepted only when it is a plain file directly in
  `SAHIFA_DATA_DIR/uploads/<batch>/`: no symlink (the path or the batch folder), and its
  resolved parent must be that folder. A path anywhere else, a missing file or a batch the
  folder cannot be named for refuses the whole connection (nothing PUT, nothing changed).
- A batch with a scan `queued` or `running` is skipped and reported as waiting: the scan may
  be reading the local file now. Re-running the command later moves it once the scan ends.
- For every accepted batch each local file is PUT to the key `<batch>/<file name>` under
  `SAHIFA_UPLOADS_S3` with the SHA-256 as `x-amz-content-sha256` (`S3Uploads.put_file`, spec
  049). That key is what an upload of spec 049 would have used, so the bucket clean-up,
  `stored_batch` and the workspace deletion treat the batch like any other.
- The connection's `config` keeps `files` and every other key; `paths` keeps its order with
  each local path replaced by `store.stored(key)` (the `s3://…?<options>` value an upload of
  spec 049 stores), and `names` maps each new location (`store.location(key)`, without the
  options, as spec 049 writes it) to the same stem. The update is committed before the local
  folder is touched.
- Only after that commit is the local batch folder deleted (`delete_folder`, the clean-up's
  guard: a symlink, a folder outside `uploads_dir` or a non-folder is refused and reported as
  a problem while the connection stays moved). Nothing else in `uploads_dir` is touched —
  `.staging` in particular is never looked at.
- A failed PUT (or a delete the bucket refuses) refuses that batch, not the command: every
  key PUT for the batch — including one whose PUT failed after the object was stored — is
  deleted again (best effort, like a failed upload of spec 049), the connection is unchanged
  and the local folder stays. Batches are independent; the command continues with the next
  and exits 3 at the end. A batch folder the process cannot search refuses only its own batch.
- Running the command twice is safe: a moved connection has only `s3://` paths and is
  skipped; a batch refused before any change is retried.

## Behaviour

1. A local batch becomes an S3 batch: objects under `<prefix>/<batch>/<file>`, the
   connection's `paths` and `names` in the shape spec 049 stores, local folder gone.
2. `--dry-run` changes nothing (no object, no row, no folder).
3. A connection already in the bucket is not written again.
4. A batch with a queued or running scan is left alone and reported.
5. A local path outside `uploads/<batch>/`, a symlink, a missing file and an empty batch
   name refuse the connection; other batches are still moved.
6. A failed PUT leaves the connection and the folder as they were, cleans up the keys
   already PUT for that batch, and makes the command exit 3.
7. The clean-up deletes the moved batch later by the same rule as any S3 batch (spec 049).

## Acceptance criteria

- [x] `python -m sahifa.uploads move --dry-run` on an install with local uploads puts
      nothing in the bucket, changes no connection and deletes no folder; it counts the
      batches, files and bytes it would move.
- [x] `python -m sahifa.uploads move` moves every eligible local batch: the objects hold the
      files' bytes, the connection's `paths` are the bucket's stored locations and `names`
      the bucket's locations with the original stems, `files` is unchanged, and the local
      folders are gone.
- [x] A second run moves nothing and exits 0.
- [x] A batch with a queued or running scan is skipped and reported as waiting; after the
      scan finishes a run moves it.
- [x] A path outside `uploads/<batch>/`, a symlinked file or folder, a missing file, a
      batch folder that cannot be read and an empty batch name refuse only their own batch.
- [x] A failed PUT leaves the connection's config and the local folder unchanged, removes
      the objects it already PUT for that batch, and the command exits 3.
- [x] Without `SAHIFA_UPLOADS_S3` the command exits 2 naming the setting.
- [x] `ruff check`, `ruff format --check`, `mypy` and `pytest` (with PostgreSQL) are clean.

## Test cases

Unit and DB tests (`api/tests/test_move_uploads.py`, with the in-process S3 double of spec
049's `test_uploads_s3.py`, skipped without `SAHIFA_TEST_DATABASE_URL` for the DB ones):

- `test_dry_run_counts_and_changes_nothing`: a local upload connection, a file; dry run
  counts one batch and its bytes; the bucket stays empty, the config and the folder stay.
- `test_move_puts_the_files_and_rewrites_the_connection`: object keys, bytes, `paths`,
  `names`, `files`, the local folder removed; the stored path carries the options.
- `test_a_second_run_skips_a_moved_batch`: nothing PUT, `skipped` 1, exit 0.
- `test_a_batch_with_an_active_scan_waits`: queued scan → waiting, unchanged; after it
  finishes, the move runs.
- `test_paths_outside_the_batch_folder_a_symlink_and_a_missing_file_refuse_only_their_batch`.
- `test_a_failed_put_leaves_the_connection_and_the_folder_and_removes_its_objects`.
- `test_a_symlinked_batch_folder_refuses_a_local_batch`.
- `test_the_demo_connection_is_moved_like_an_upload` (`config.demo` stays).
- `test_main_without_uploads_s3_is_usage` (exit 2), `test_main_prints_each_moved_batch_then_the_summary`
  (exit 0, one `moved upload-<batch>:` line per batch before the summary), `test_main_prints_the_summary_and_exits_on_problems`.
- `test_a_put_that_stored_its_object_and_then_failed_removes_that_key`: the second PUT
  stored its object before its answer was lost; cleanup removes both keys.
- `test_a_batch_folder_that_cannot_be_searched_refuses_only_its_batch`: an `OSError` while
  validating one batch's paths refuses that batch; the other batch moves.

## Out of scope

- Moving a connection's uploads the other way (bucket to local), or from one bucket to
  another; the move is local → the configured `SAHIFA_UPLOADS_S3`.
- Presigned URLs, multipart uploads, bucket policies and lifecycle rules (spec 049).
- Orphan local folders without a connection row (the hourly clean-up removes them after the
  TTL; the command reports nothing about them).

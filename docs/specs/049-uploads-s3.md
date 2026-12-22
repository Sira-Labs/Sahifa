# Spec 049 — Uploads in an S3 bucket

Sprint 12, story S12-2 (second part: uploads on S3; the multi-node story follows). Depends
on: spec 004 (uploads), spec 008 (the worker, the hourly upload clean-up), spec 012 (upload
limits), spec 020 (workspace deletion), spec 022 (the demo shop), spec 032 (S3 sources and
their credentials), spec 048 (the Helm chart), ADR-0006, ADR-0016. Packages:
`core/src/sahifa_core/connectors/duckdb.py`, `api/src/sahifa/settings.py`,
`api/src/sahifa/services/s3.py`, `api/src/sahifa/services/uploads.py`,
`api/src/sahifa/routers/scans.py`, `api/src/sahifa/routers/workspaces.py`,
`api/src/sahifa/services/workspaces.py`, `api/tests/`, `core/tests/`,
`deploy/README.md`, `deploy/.env.example`, `docs/roadmap/sprints.md`, `TASKS.md`,
`CHANGELOG.md`.

Status: written and implemented by the nightly run of 20 December 2026 (ADR-0016).

## Goal

Uploaded files can live in an S3 bucket instead of the local `SAHIFA_DATA_DIR/uploads`
folder, so an api and workers on different nodes read the same uploads without a shared
volume (`ReadWriteMany`). The setting is one more `s3://` location with the options and
credential variables of spec 032; blank keeps the local folder exactly as today.

## User story

As an operator (persona 3) who runs the api and a worker on two nodes (spec 048), I set
`SAHIFA_UPLOADS_S3` to a bucket prefix so that a file uploaded on one node is scanned by a
worker on the other, and old uploads are deleted from the bucket by the same clean-up.

## Interface

### Setting `SAHIFA_UPLOADS_S3`

`Settings.uploads_s3: str = ""` (blank = local `SAHIFA_DATA_DIR/uploads`, unchanged). A
value is an `s3://bucket/prefix` location with the options of spec 032: `credentials=`
(names the variables `<PREFIX>_ACCESS_KEY_ID` and `<PREFIX>_SECRET_ACCESS_KEY`, optional
`<PREFIX>_SESSION_TOKEN`), `region=`, `endpoint=`, `url_style=`, `use_ssl=`. `region`,
endpoint and TLS may also come from `<PREFIX>_REGION` / `<PREFIX>_ENDPOINT_URL` as in
spec 032. The setting names no key; the process environment holds the keys for the api, the
worker and the clean-up alike.

At load the value must parse with `sahifa_core.connectors.remote.parse` and name
credentials (a public bucket cannot be written to): a bad location, unknown option, glob
character or missing key raises a validation error naming `SAHIFA_UPLOADS_S3`. In prod a
placeholder secret key is a start problem (`prod_problems`), as for a spec 032 source.

### Where objects lie

Batch and object names follow the local layout: one upload is one batch
(`uuid4().hex`, connection `upload-<batch>`); each file is stored as
`<prefix>/<batch>/<16 hex><suffix>`. The stored path in the connection's `config.paths` is
the object's location with the setting's options appended:

`s3://bucket/uploads/<batch>/<token>.csv?credentials=SAHIFA_UPLOADS`

`config.names` maps the location **without** the options to the asset name (the original
file stem), as it maps a local path today; `config.files` and `config.demo` are unchanged.
A scan hands the paths to the core, which reads each object like any spec 032 S3 source.
`core` registers remote objects under `names[location]` when given (today only local files
take `names`).

### Storing an upload

With `SAHIFA_UPLOADS_S3` set, `POST /api/scans/upload` streams each file into the local
staging folder `SAHIFA_DATA_DIR/uploads/.staging/<batch>/` (the same size limit, content
sniffing and free-disk reserve as today), then PUTs it to the bucket with `Content-Length`
and the SHA-256 of the file, and removes the staging folder. `POST /api/scans/demo` writes
the shop to the staging folder, PUTs its six files and removes the folder; the connection
keeps `demo: true`.

An S3 failure while storing answers 502 `uploads_failed` ("The upload could not be
stored."): the connection and scan are not created, the staging folder is removed and
objects already PUT for the batch are deleted (best effort). A file that fails the content
check answers 415 exactly as today and stores nothing.

The API signs its S3 requests itself (AWS Signature Version 4, path or virtual-host style,
region endpoint or a custom `endpoint=`), with a small client of its own: PUT an object,
ListObjectsV2 (paginated) and DELETE an object. No key and no signature is logged; an error
names the operation and the HTTP status.

### Deleting old uploads

`clean_uploads` (hourly, in the worker or the api inline) sweeps the bucket when
`SAHIFA_UPLOADS_S3` is set and **always** sweeps the local uploads folder as well:
a bucket setting must not leave older local folders behind, and the counts are the sum of
both sweeps. The local sweep skips `.staging`, where uploads in flight are staged. The
bucket sweep lists the prefix, groups objects by batch folder and deletes a batch's objects
under the same rule as a local folder — kept while a scan of its connection is `queued` or
`running`, deleted once every scan finished more than `SAHIFA_UPLOAD_TTL_DAYS` ago, and an
orphan batch (no connection or scan) deleted once its newest object is older than that.
Objects directly under the prefix (not in a batch folder) are left alone. The counts report
batches and bytes.

When a workspace is deleted (spec 020), the batch of each of its upload connections is
deleted from the bucket after the commit, as the local folder is today. A batch is
recognised by its stored path: a local path's folder, or an `s3://` location's parent with
its options kept, so a local upload stays deletable after the setting changes and the other
way round. An S3 batch outside the configured bucket is deleted with the options of its own
stored path (`credentials=`, `region=`, `endpoint=`, `url_style=`, `use_ssl=`, parsed by the
same rules with the keys from the same environment) and refused when they do not parse or
name missing keys.

## Behaviour

1. `SAHIFA_UPLOADS_S3` blank: nothing changes (local folder, disk reserve, sweep, workspace
   deletion).
2. A valid `SAHIFA_UPLOADS_S3` with its keys in the environment loads; a value that is not
   `s3://bucket/prefix…`, has a glob character, an unknown option or missing keys fails
   validation; in prod a placeholder secret key is listed by `prod_problems`.
3. `POST /api/scans/upload` with a CSV: the object is PUT with `Content-Length`, a SHA-256
   `x-amz-content-sha256` and a valid SigV4 `Authorization`; the connection's `paths` hold
   the location with the options, `names` maps the location without them to the stem, and
   the staging folder is gone when the request returns 202.
4. The scan of that upload succeeds (inline), reads the asset from the bucket and reports
   it under the original stem (the core uses `names` for the S3 object).
5. A file that fails the content check, an oversized file and a failed PUT store no
   connection or scan; a failed PUT answers 502 `uploads_failed` and leaves no object of the
   batch in the bucket.
6. The demo scan stores six objects under its batch, leaves no local folder, and scans the
   shop from the bucket.
7. `clean_uploads` deletes the batches the rule selects in the bucket and the local folders
   older than the TTL (skipping `.staging`), keeps active and recent ones and leaves objects
   outside a batch folder; the counts are the sum of both sweeps.
8. Deleting a workspace deletes the batch of its upload connections from the bucket; a
   failed deletion of one batch is logged and does not undo the workspace deletion. An
   earlier bucket batch is still deleted after `SAHIFA_UPLOADS_S3` is cleared, through the
   options on its stored path.
9. `make lint` and `make test` pass.

## Acceptance criteria

- [ ] The setting is validated at load and in `prod_problems`.
- [ ] An upload and the demo scan store their objects in the bucket (SigV4-signed),
  keep the layout above in `config`, and leave no staging files.
- [ ] A scan reads an S3 upload from the bucket and names its asset after the original file.
- [ ] `clean_uploads` and workspace deletion remove S3 batches by the same rules as local
  folders; local paths keep working.
- [ ] `deploy/README.md` and `deploy/.env.example` describe the setting and the keys the
  api and the worker need; `TASKS.md`, `docs/roadmap/sprints.md` and `CHANGELOG.md` name
  spec 049.
- [ ] `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_uploads_s3.py`): an in-process S3 test double over `http.server`
(PUT, HEAD, GET with `Range`, DELETE, ListObjectsV2 with pagination), which records every
request and ignores the signature; the SigV4 signature is compared with a fixed vector made
with botocore (`test_signing_matches_a_reference_signature`).
`test_upload_is_stored_in_the_bucket`, `test_upload_is_scanned_from_the_bucket`,
`test_content_mismatch_stores_nothing`, `test_a_failed_put_answers_502_and_leaves_no_object`,
`test_demo_scan_is_stored_in_the_bucket`, `test_clean_uploads_sweeps_the_bucket`,
`test_delete_batch_removes_the_objects`, `test_a_batch_is_recognised_in_a_stored_path`,
`test_delete_batch_uses_the_stored_options_when_s3_is_unset`.

Unit (`api/tests/test_settings.py`): `test_uploads_s3_must_be_a_signed_location`,
`test_prod_refuses_placeholder_uploads_s3_key`.

Unit (`core/tests/test_remote.py`): `test_a_remote_object_takes_its_name_from_names`.

## Out of scope

- The two-node install story of S12-2 (the next spec; it uses this setting instead of a
  `ReadWriteMany` claim).
- Presigned URLs, multipart uploads above one PUT, server-side encryption settings,
  bucket creation and lifecycle rules (bucket policy); moving existing local uploads to the
  bucket is spec 056.
- Changes to the Helm chart: `SAHIFA_UPLOADS_S3` and the `<PREFIX>_*` keys reach the pods
  through `existingSecret` already.
- Changes to `deploy/compose.yaml` or `deploy/caprover.md` (the local folder stays the
  default).

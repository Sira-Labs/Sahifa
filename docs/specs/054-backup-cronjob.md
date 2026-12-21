# Spec 054 — A backup CronJob in the Helm chart

Sprint 12, story S12-3 (the rest of the story after spec 051's commands and spec 052's error
tracking; the owner's production drill stays open). Depends on: spec 051 (the encrypted backup
commands and `pg_dump` 17 in the api image), spec 048 (the Helm chart), spec 050 (the chart
values and tests), ADR-0012 (production on CapRover; the chart is a draft for Kubernetes),
ADR-0016. Packages: `deploy/helm/sahifa/`, `api/tests/test_helm_chart.py`,
`docs/guides/backup-and-restore.md`, `docs/roadmap/sprints.md`, `TASKS.md`, `CHANGELOG.md`.

Status: written and implemented by the nightly run of 21 December 2026 (ADR-0016).

## Goal

A Kubernetes install of the Helm chart gets its **nightly encrypted backup without a host
cron entry**: with `backup.enabled=true` the chart renders a CronJob (`<fullname>-backup`) that
runs `python -m sahifa.backup dump` in the api image, so `SAHIFA_BACKUP_S3` or `SAHIFA_BACKUP_DIR`
in the existing Secret are enough (spec 051).

## User story

As an operator (persona 3) who installs Sahifa with the Helm chart, I turn on a CronJob that
dumps the database every night to the backup target, so that a lost database is recovered from
the previous night's encrypted backup without a separate cron job on a host.

## Interface

### Values (`deploy/helm/sahifa/values.yaml`, block `backup`)

| Value | Default | Meaning |
|---|---|---|
| `backup.enabled` | `false` | render the CronJob; off, the chart is unchanged (no CronJob) |
| `backup.schedule` | `"0 2 * * *"` | a five-field cron expression; required (empty fails the render, naming `backup.schedule`) |
| `backup.timeZone` | `"UTC"` | an IANA time zone name for the schedule (Kubernetes 1.27+), rendered as `timeZone`; `""` renders none and follows the controller's local zone (clusters before 1.27) |
| `backup.successfulJobsHistoryLimit` | `3` | finished jobs kept (with their pods and logs) |
| `backup.failedJobsHistoryLimit` | `3` | failed jobs kept |
| `backup.activeDeadlineSeconds` | `3600` | a dump not finished in this many seconds is stopped; `0` renders no limit |
| `backup.backoffLimit` | `2` | retries of a failed pod before the job counts as failed |
| `backup.existingClaim` | `""` | a PersistentVolumeClaim mounted at `mountPath` for backups written to `SAHIFA_BACKUP_DIR` |
| `backup.mountPath` | `"/backup"` | where that claim is mounted; the Secret's `SAHIFA_BACKUP_DIR` names the same path |
| `backup.resources` | `{}` | the container's resources |

### CronJob (`templates/cronjob-backup.yaml`, `batch/v1`)

- Metadata name `<fullname>-backup` with the fullname cut to 45 characters before the suffix:
  Kubernetes limits a CronJob's name to 52 (its Jobs add a timestamp),
  labels `sahifa.labels` plus `app.kubernetes.io/component: backup`; the pod template carries
  the same component label.
- `schedule` from `backup.schedule` (quoted), `timeZone` when `backup.timeZone` is not empty
  (the default `UTC` is rendered, so the schedule does not follow the controller's local zone),
  `concurrencyPolicy: Forbid` (never two dumps at once: the second would prune the first's file
  and both would run `pg_dump`), the two history limits.
- `jobTemplate.spec`: `backoffLimit`, `activeDeadlineSeconds` only when greater than 0;
  `template.spec.restartPolicy: OnFailure`, `securityContext.fsGroup: 10001` (the image's user
  writes the mounted claim).
- One container `backup`: the api image (`sahifa.apiImage`: `api.tag`/`api.digest`), `command:
  ["python", "-m", "sahifa.backup", "dump"]` — it replaces the image's `CMD` (`sahifa-api`), so
  the entrypoint's migration and uvicorn never run, and the image's `pg_dump` 17 (spec 051)
  dumps the database. `envFrom` the ConfigMap and the `existingSecret` (so `SAHIFA_BACKUP_S3`,
  `SAHIFA_BACKUP_KEY`, `SAHIFA_BACKUP_KEEP`, `SAHIFA_CONN_*` reach the job), `env`
  `SAHIFA_ENV` set to `prod` and, with `postgres.enabled`, the `sahifa.databaseEnv` block
  (`SAHIFA_DATABASE_PASSWORD` from the Secret's `POSTGRES_PASSWORD` and the in-cluster
  `SAHIFA_DATABASE_URL`); without the bundled database both come from `envFrom` as for the api.
- With `backup.existingClaim` the pod gets a `backup` volume from that claim and a volume mount
  at `backup.mountPath`; without it neither is rendered (S3 target), and `NOTES.txt` warns that
  a local `SAHIFA_BACKUP_DIR` then lives in the pod.
- `NOTES.txt`: with `backup.enabled` names the CronJob, the schedule and the Secret's needs
  (`SAHIFA_BACKUP_KEY` and one target); without it, one line that no nightly backup runs.
- The chart does not verify the Secret: a missing target or key makes the dump exit 2 and the
  failed job stays in the history. Written up in the chart README and the backup guide.

## Acceptance criteria

- [x] `backup.enabled=false` (default) renders no CronJob; every existing test passes unchanged.
- [x] `backup.enabled=true` renders `CronJob/<fullname>-backup` (`batch/v1`) with
  `concurrencyPolicy: Forbid`, the schedule, the history limits, `backoffLimit`,
  `activeDeadlineSeconds` and the pod's `restartPolicy: OnFailure` and `fsGroup: 10001`.
- [x] The container runs the api image with `command: ["python", "-m", "sahifa.backup", "dump"]`,
  `envFrom` the ConfigMap and the existing Secret, `SAHIFA_ENV` set to `prod` and the database
  env of the release when `postgres.enabled` (none when `postgres.enabled=false`).
- [x] `backup.existingClaim` mounts the claim at `backup.mountPath` (default `/backup`); without
  it no volume or mount is rendered.
- [x] An empty `backup.schedule` with `backup.enabled=true` fails the render naming
  `backup.schedule`; `backup.timeZone` renders `timeZone` (`UTC` by default) unless it is `""`;
  `0` `activeDeadlineSeconds` renders no limit; the CronJob name stays within 52 characters
  with a long release name and keeps its `-backup` suffix.
- [x] `helm lint` is clean with the backup enabled; the chart README and
  `docs/guides/backup-and-restore.md` describe the CronJob and the claim or bucket target.

## Test cases

`api/tests/test_helm_chart.py` (skipped when `helm` is not on the runner, as the other chart
tests): `test_chart_renders_no_backup_cronjob_by_default`,
`test_chart_renders_the_backup_cronjob_when_enabled`,
`test_chart_backup_schedule_timezone_history_and_deadline`,
`test_chart_backup_requires_a_schedule`, `test_chart_backup_mounts_the_claim_for_a_directory`,
`test_chart_backup_without_the_bundled_database_leaves_the_urls_to_the_secret`,
`test_chart_backup_name_stays_within_the_cronjob_limit`,
`test_chart_backup_resources_and_lint`; `test_chart_files_exist` names
`cronjob-backup.yaml`. The chart tests were red before the template (7 failed) and green after
(25 passed; 26 with the name limit added from the CodeRabbit review of #122, which also made
`backup.timeZone` default to `UTC` instead of following the controller's zone).

## Out of scope

- Running a backup (or its restore) on a cluster: the chart is linted and rendered only, still
  not installed on one; the objects are the CronJob's.
- WAL archiving and point-in-time recovery (an operator step, ADR-0012).
- Restoring from the cluster: `restore --into <url>` stays a command in a pod
  (`docs/guides/backup-and-restore.md`), not a Kubernetes Job of the chart.
- The owner's first timed drill on production (gate G4) and the CI runner's `pg_dump` 17
  (a workflow change, noted in `TASKS.md`).
- A backup of uploaded files or of the Secret: not part of a backup (spec 023's guide).
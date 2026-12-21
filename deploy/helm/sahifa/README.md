# Sahifa Helm chart (draft)

A draft chart for Kubernetes (spec 048 and spec 050, story S12-2): the same images as
`deploy/compose.yaml` — the api, one or more workers and the Caddy web edge, optionally
PostgreSQL and an Ingress. It has been linted and rendered by the tests and **not** been
installed on a cluster.

## Before you install

Create the Secret the chart refers to (`existingSecret`), holding the environment of
`deploy/.env.example`: `SAHIFA_PUBLIC_URL`, `SAHIFA_SESSION_SECRET`, the sign-in settings (or
the password gate of spec 021) and one `SAHIFA_CONN_<NAME>` line per source.

- With `postgres.enabled` (default) the Secret also needs `POSTGRES_PASSWORD`. The chart
  passes it as `SAHIFA_DATABASE_PASSWORD`; the api and workers percent-encode it into
  `SAHIFA_DATABASE_URL`, so a value with `@` or `/` works. Name an api image that reads that
  setting — published images up to v0.1.0 do not, which is why `api.tag`/`api.digest` and
  `web.tag`/`web.digest` are required (there is no `appVersion` default).
- With `postgres.enabled=false` the Secret must carry `SAHIFA_DATABASE_URL` itself.
- The chart creates no Secret and holds no credentials.

## Install

```sh
helm install sahifa deploy/helm/sahifa \
  --namespace sahifa --create-namespace \
  --set existingSecret=sahifa-env \
  --set api.tag=<release> --set web.tag=<release> \
  --set uploads.existingClaim=sahifa-uploads   # ReadWriteMany for workers on other nodes
```

Values: see the comments in `values.yaml`. The chart is a draft: no ServiceAccount, RBAC,
NetworkPolicy, PodDisruptionBudget or HPA, and no `helm test`.

Without `uploads.existingClaim` the uploads folder is an `emptyDir` private to each pod, so
an upload written by the api is invisible to a worker on another pod (or node): name a
ReadWriteMany claim, set `SAHIFA_UPLOADS_S3` in the Secret (spec 049), or set
`worker.enabled=false` and let the api scan inline.

## Two nodes

`worker.replicas: 2` runs a worker pod on each of two nodes (the default `soft` spread only
prefers it, see `worker.spread` below); they share the one scan queue in
PostgreSQL (Procrastinate), so each scan is claimed by one of them and the maintenance jobs
(reaper, clean-up, due schedules, alerts) keep their queueing locks and still run once per
tick. The chart spreads the worker pods over nodes as best it can and lets a stopping pod
finish its scan:

```sh
helm install sahifa deploy/helm/sahifa --namespace sahifa --create-namespace \
  --set existingSecret=sahifa-env \
  --set api.tag=<release> --set web.tag=<release> \
  --set worker.replicas=2
```

- `worker.spread` (default `soft`): with more than one replica the worker pods get a
  `topologySpreadConstraints` by `kubernetes.io/hostname` (`ScheduleAnyway`; `hard` renders
  `DoNotSchedule`, `""` renders none). With one replica no constraint is rendered. `soft`
  only prefers a balanced placement — a pod still starts wherever it fits, so one worker per
  node is not guaranteed; `hard` makes a pod wait until a node has room. Neither setting is
  a node-separation guarantee.
- `worker.terminationGracePeriodSeconds` (default `300`): on SIGTERM the worker stops taking
  jobs and waits for its running scan; keep the scan's own time inside this window.
- Uploads: set `SAHIFA_UPLOADS_S3` in the Secret (spec 049) so a file uploaded on the api's
  node is read by the worker on the other, or name a `ReadWriteMany` claim in
  `uploads.existingClaim`. The `emptyDir` of the default install is private to each pod.
- Which node ran a scan: the scan's `worker` field, `<commit>@<pod>` (`GET /api/scans/{id}`);
  inline scans show `api@<pod>`. `/healthz` lists the workers' connections by commit.

## Nightly backups

`backup.enabled=true` adds a CronJob (`<fullname>-backup`, spec 054) that runs
`python -m sahifa.backup dump` in the api image — the encrypted backup of spec 051, no host
cron entry needed:

```sh
helm install sahifa deploy/helm/sahifa --namespace sahifa --create-namespace \
  --set existingSecret=sahifa-env \
  --set api.tag=<release> --set web.tag=<release> \
  --set backup.enabled=true
```

The Secret chooses the target; the chart does not verify it (a missing target or key makes the
dump exit 2 and leaves a failed job in the history):

- `SAHIFA_BACKUP_S3` (with its `<PREFIX>_ACCESS_KEY_ID` / `<PREFIX>_SECRET_ACCESS_KEY`):
  leave `backup.existingClaim` empty; nothing is mounted.
- `SAHIFA_BACKUP_DIR`: name a claim in `backup.existingClaim`. The chart mounts it at
  `backup.mountPath` (default `/backup`); set `SAHIFA_BACKUP_DIR` in the Secret to that path.
  The pod sets `fsGroup: 10001`, so the image's user can write the claim.

- `backup.schedule` (default `0 2 * * *`) is a five-field cron expression; `backup.timeZone`
  (default `UTC`, e.g. `Europe/Berlin`; Kubernetes 1.27+) is rendered as `timeZone` so the
  schedule does not follow the controller's local zone — set it to `""` on older clusters.
- `concurrencyPolicy: Forbid`: a run never starts while the previous dump is still running.
- `backup.activeDeadlineSeconds` (3600; `0` = no limit) stops a stuck dump; `backup.backoffLimit`
  (2) retries a failed pod; `successfulJobsHistoryLimit`/`failedJobsHistoryLimit` (3 each) keep
  the recent jobs and their logs: `kubectl -n sahifa get cronjobs,jobs` and
  `kubectl -n sahifa logs job/<name>`.
- Restoring and the drill stay commands in a pod: `docs/guides/backup-and-restore.md`.

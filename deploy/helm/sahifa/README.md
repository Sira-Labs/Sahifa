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

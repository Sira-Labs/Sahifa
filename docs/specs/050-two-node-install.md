# Spec 050 — Two nodes: a worker on each node, and a scan names the node that ran it

Sprint 12, story S12-2 (third part: the two-node install). Depends on: spec 008 (the worker,
the job queue, the maintenance tasks and their queueing locks), spec 048 (the Helm chart),
spec 049 (uploads on S3, the setting a two-node install uses in place of a shared claim),
ADR-0009, ADR-0016. Packages: `api/src/sahifa/services/scans.py`, `api/src/sahifa/jobs.py`,
`api/src/sahifa/db/models.py`, `api/src/sahifa/db/migrations/versions/0022_*.py`,
`api/src/sahifa/schemas.py`, `api/src/sahifa/routers/scans.py`, `api/tests/`,
`deploy/helm/sahifa/`, `docs/roadmap/sprints.md`, `TASKS.md`, `CHANGELOG.md`.

Status: written and implemented by the nightly run of 21 December 2026 (ADR-0016).

## Goal

An install runs the api and two worker pods on two nodes. All workers claim scans from the
same queue in the database, so every scan runs on whichever node is free; a scan records
which worker and node ran it, the chart spreads worker pods over nodes, and a pod that is
stopped gets the time its running scan needs instead of being killed at Kubernetes' 30 s
default.

## User story

As an operator (persona 3) who runs two worker pods on two nodes (spec 048), I set
`worker.replicas=2` (and `SAHIFA_UPLOADS_S3` in the Secret, spec 049, so uploads reach the
other node) so that the workers share the scan queue, each scan runs on one of them and
names the node in `worker`, and the maintenance jobs (reaper, clean-up, due schedules, alerts)
still run once per tick, not once per worker.

## Interface

### `scans.worker` (migration 0022)

A nullable text column `worker` on `scans` (`Scan.worker`). The process that claims a
`queued` scan writes its identity when it marks the scan `running`:

- queue mode: `<commit>@<node>` — `SAHIFA_COMMIT` (`settings.commit`) and the node's
  `socket.gethostname()` (the pod name in Kubernetes, the container hostname in compose);
  `unknown` when the hostname is empty;
- inline mode (the API runs the scan itself): `api@<node>`.

`GET /api/scans` and `GET /api/scans/{id}` return `worker` (`ScanOut.worker`, `str | None`;
a scan from before the migration or a queued one has none). The log lines of the worker keep
the `worker` field, now the full identity.

Claiming stays what it was (spec 008): `execute_scan` locks the `queued` row with
`FOR UPDATE` and returns when it is no longer `queued`, so with several workers a scan is
run by one of them and a repeated job changes neither its status nor its `worker`.

### The chart (`worker.spread`, `worker.terminationGracePeriodSeconds`)

`values.yaml`:

- `worker.spread`: `soft` (default), `hard` or `""`. With `worker.replicas > 1`, `soft`
  renders a `topologySpreadConstraints` on the worker pods (maxSkew 1, topologyKey
  `kubernetes.io/hostname`, `whenUnsatisfiable: ScheduleAnyway`, labelSelector the worker's
  selector labels) — a preference only: a pod still starts wherever it fits, so one worker
  per node is not guaranteed; `hard` renders `DoNotSchedule` and a pod waits for a free
  node; `""` renders none. Any value other than those three (tested on the raw value, so
  `false` and `0` are refused too) fails `helm template` with a message naming
  `worker.spread`, whether or not `worker.enabled` is set. With one replica no constraint is
  rendered.
- `worker.terminationGracePeriodSeconds`: default `300`, rendered on the worker pod. On
  SIGTERM Procrastinate stops taking jobs and waits for the running scans; Kubernetes would
  otherwise kill the pod after 30 s and leave the scan interrupted.

`NOTES.txt` and the chart README describe the two-node install: `worker.replicas: 2`,
`SAHIFA_UPLOADS_S3` in the Secret (spec 049) instead of a `ReadWriteMany` claim, the spread
value, the grace period, and where to see the node that ran a scan (`worker` in the scan
response; `/healthz` lists the workers' connections).

## Behaviour

1. A queue-mode scan run by the worker records `worker = "<commit>@<hostname>"` and the API
   returns it on the scan; `/healthz` keeps listing the worker connections by commit.
2. An inline scan records `worker = "api@<hostname>"`.
3. A second worker that runs `execute_scan` for a scan that is running or finished changes
   nothing: not its status, not its timestamps, not its `worker`.
4. Migration 0022 adds the nullable column; its downgrade drops it; `alembic check` is clean.
5. The chart renders the worker spread for `soft`/`hard`, none for `""` or one replica, fails
   on any other value (including a non-string `false`/`0` and with `worker.enabled=false`),
   and renders `terminationGracePeriodSeconds` on the worker pod (300 by default,
   overridable).
6. The periodic maintenance tasks keep their queueing locks of spec 008, so two workers do
   not run the reaper, the clean-up, the due schedules or the alert delivery twice.
7. `make lint` and `make test` pass.

## Acceptance criteria

- [x] Migration 0022 adds the nullable `scans.worker` column; `ScanOut` carries `worker`.
- [x] A queue-mode scan records `<commit>@<hostname>`; an inline scan `api@<hostname>`; a
  repeated job leaves status and `worker` as they were.
- [x] The chart renders the worker spread (`soft`, `hard`, off), refuses an unknown spread and
  renders the worker's grace period.
- [x] The chart README and `NOTES.txt` explain the two-node install (uploads on S3 or a
  shared claim, replicas, spread, grace).
- [x] `TASKS.md`, `docs/roadmap/sprints.md` and `CHANGELOG.md` name spec 050.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_jobs.py`, needs the test database):
`test_a_scan_records_the_worker_and_node_that_ran_it`,
`test_worker_identity_names_the_commit_and_node`.

Unit (`api/tests/test_helm_chart.py`, helm tests skip without helm):
`test_chart_spreads_workers_over_nodes_when_replicas_exceed_one`,
`test_chart_worker_spread_hard_and_off`,
`test_chart_refuses_an_unknown_worker_spread`, `test_chart_worker_grace_period`.

`api/tests/test_api.py`: `test_health_and_version` expects schema revision `0022`.

## Out of scope

- Scheduling of the api and web pods (anti-affinity, replicas beyond one) and a PodDisruptionBudget.
- A per-node worker inventory in `/healthz`: `pg_stat_activity` gives the pod's IP only; the
  `worker` of a scan is the record of which node ran what.
- `helm test`, HPA, NetworkPolicy, ServiceAccount/RBAC (as spec 048).
- Installing the chart on a real two-node cluster: done by the owner (gate G4 area); the
  tests render and lint the chart.

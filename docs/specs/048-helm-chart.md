# Spec 048 — A Helm chart draft for Sahifa

Sprint 12, story S12-2 (first part: the chart; uploads on S3 and the multi-node worker story
follow). Depends on: spec 004 (`SAHIFA_DATABASE_URL`), spec 006 and 021 (sign-in, the password
gate), spec 008 (`SAHIFA_ROLE=worker`, `SAHIFA_SCAN_EXECUTION=queue`), spec 012 (uploads),
spec 032 (S3 sources), ADR-0002, ADR-0009, ADR-0012, ADR-0016, `deploy/compose.yaml`,
`deploy/.env.example`. Packages: `deploy/helm/sahifa/`, `api/src/sahifa/settings.py`,
`api/tests/`, `deploy/README.md`, `docs/roadmap/sprints.md`, `TASKS.md`, `CHANGELOG.md`.

Status: written and implemented by the nightly run of 20 December 2026 (ADR-0016).

## Goal

`deploy/helm/sahifa` renders Sahifa into a Kubernetes cluster from the same images as the
compose bundle: the api, one or more workers and the web edge (Caddy), optionally PostgreSQL
and an Ingress. The chart creates no Secret: an existing Secret carries the environment of
`deploy/.env.example`, and the api and workers take the database password from it as
`SAHIFA_DATABASE_PASSWORD`, which the app percent-encodes into the URL, so a password with
`@` or `/` still works (Kubernetes would expand `$(VAR)` verbatim). The chart is a draft: it
is linted and rendered by the tests and has not been installed on a cluster.

## User story

As an operator (persona 3) who runs Kubernetes, I install Sahifa from a chart that uses the
image, configuration and database of the compose bundle, so that I can run the api and a
worker on different nodes without writing the manifests myself.

## Interface

### The chart: `deploy/helm/sahifa/`

`Chart.yaml` (`apiVersion: v2`, name `sahifa`, version 0.1.0, appVersion 0.1.0 — the last
published release, informational only), `values.yaml`, `README.md`, `templates/`:

| Template | What it renders |
|---|---|
| `deployment-api.yaml` | the api Deployment: image `api.repository:api.tag` or `@api.digest`, `SAHIFA_ENV=prod`, `SAHIFA_DATA_DIR=/data`, `SAHIFA_SCAN_EXECUTION` (`queue`, or `inline` with `worker.enabled=false`), env from the ConfigMap and the Secret (`envFrom`), `GET /healthz` readiness and liveness probes and a `startupProbe` with its own window (the entrypoint migrates before uvicorn answers), the uploads volume |
| `deployment-worker.yaml` | only with `worker.enabled`: the worker Deployment (`replicas`), the api image with `SAHIFA_ROLE=worker`, `SAHIFA_SCAN_EXECUTION=queue`, `SAHIFA_DATA_DIR=/data`, env from the ConfigMap and the Secret, the image's own healthcheck (`sahifa-api healthcheck`) as liveness probe, the uploads volume |
| `deployment-web.yaml`, `service-web.yaml`, `service-api.yaml` | the web Deployment (Caddy; `SAHIFA_API_UPSTREAM=<fullname>-api:8000`, `SAHIFA_DOMAIN` only when `web.domain` is set, the optional password gate as named optional Secret keys `SAHIFA_EDGE_AUTH`, `SAHIFA_BASIC_AUTH_USER`, `SAHIFA_BASIC_AUTH_HASH`, a TCP readiness probe — `/` answers 401 behind the gate), its Service on ports 80 and 443, and the cluster-internal api Service on port 8000 |
| `statefulset-postgres.yaml`, `service-postgres.yaml` | only with `postgres.enabled`: the database of the compose bundle (same image, resolved by the test below), one replica, `POSTGRES_USER=POSTGRES_DB=sahifa`, `PGDATA` in a sub-folder, `POSTGRES_PASSWORD` from the Secret, a `pg_isready -h 127.0.0.1` readiness probe, a `volumeClaimTemplates` PVC of `postgres.storage` |
| `configmap.yaml` | the non-secret environment: `SAHIFA_ENV` is `prod` |
| `ingress.yaml` | only with `ingress.enabled`: host, class, TLS secret name; path `/` to the web Service port `http` |
| `_helpers.tpl`, `NOTES.txt` | names, labels, the image references, the database env, and the next steps printed by `helm install` |

Values (the surface a test asserts):

| Key | Default | Meaning |
|---|---|---|
| `existingSecret` | `""` | **required**: a Secret in the release namespace holding the environment of `deploy/.env.example`; `helm template` without it fails with a message naming the key |
| `api.repository`, `api.tag`, `api.digest` | `ghcr.io/sira-labs/sahifa-api`, `""`, `""` | one of `tag` or `digest` is **required** (`helm template` fails naming it): there is no `appVersion` default, because the chart passes the database password as `SAHIFA_DATABASE_PASSWORD` and published images up to v0.1.0 do not read it; a digest wins over a tag, as in the compose bundle |
| `web.repository`, `web.tag`, `web.digest` | `ghcr.io/sira-labs/sahifa-web`, `""`, `""` | the same for the web image: tag or digest of the same release as the api |
| `api.replicas`, `web.replicas` | 1, 1 | |
| `web.domain` | `""` | `SAHIFA_DOMAIN`: the host Caddy serves with automatic TLS (needs a reachable host; the web Service publishes 80 and 443); empty behind an Ingress that ends TLS itself |
| `worker.enabled`, `worker.replicas` | `true`, 1 | the worker Deployment; with `enabled: false` the api runs scans inline |
| `uploads.existingClaim`, `uploads.sizeLimit` | `""`, `10Gi` | `/data/uploads` on the api and the workers: an existing claim when named (ReadWriteMany to reach pods on several nodes; a ReadWriteOnce claim works while both pods run on one node), otherwise an `emptyDir` of `sizeLimit` — private per pod, so uploaded-file scans fail in the worker without a claim |
| `postgres.enabled`, `.image`, `.storage`, `.storageClassName` | `true`, the image of `deploy/compose.yaml`, `20Gi`, `""` | the bundled database; with `enabled: false` the Secret must carry `SAHIFA_DATABASE_URL` |
| `ingress.enabled`, `.className`, `.host`, `.tlsSecret` | `false`, `""`, `sahifa.example.com`, `""` | |
| `resources` | `{}` per component | passthrough |

The chart creates no Secret and no credentials of its own, holds no password in
`values.yaml`, and has no ServiceAccount, HPA, NetworkPolicy or PodDisruptionBudget (draft;
see Out of scope).

### A database password setting: `SAHIFA_DATABASE_PASSWORD`

`Settings.database_password: SecretStr | None = None` (environment `SAHIFA_DATABASE_PASSWORD`,
blank means unset). When set, the password of `SAHIFA_DATABASE_URL` is replaced by it at load,
percent-encoded by SQLAlchemy's URL builder (`make_url(...).set(password=...)`), so a value
with `@`, `/` or `%` is a valid URL. `migration_url` (which falls back to `database_url`)
carries the encoded password too. Without the setting nothing changes.

## Behaviour

1. `helm lint deploy/helm/sahifa` passes; `helm template` without `existingSecret` fails
   naming the key; without `api.tag`/`api.digest` (or `web.tag`/`web.digest`) it fails naming
   the missing key; with both, every template renders.
2. The chart's database image equals the image of `deploy/compose.yaml` (a test reads both);
   the chart creates no Secret; no rendered template holds a password, an access key or a
   token; `values.yaml` holds no password.
3. With `postgres.enabled`: the api and worker containers get `SAHIFA_DATABASE_URL` =
   `postgresql+psycopg://sahifa@<fullname>-postgres:5432/sahifa` (no password, no `$(...)` in
   the value) and `SAHIFA_DATABASE_PASSWORD` from the Secret key `POSTGRES_PASSWORD` (a named,
   non-optional `secretKeyRef`); the StatefulSet sets `POSTGRES_USER=POSTGRES_DB=sahifa`,
   `PGDATA=/var/lib/postgresql/data/pgdata` and `POSTGRES_PASSWORD` from the same key.
4. With `postgres.enabled=false` neither the StatefulSet nor the postgres Service renders, and
   the containers carry neither an explicit `SAHIFA_DATABASE_URL` entry nor
   `SAHIFA_DATABASE_PASSWORD`: the Secret supplies `SAHIFA_DATABASE_URL` through `envFrom`.
5. The api and worker containers take the environment from the ConfigMap and the Secret
   (`envFrom` both), so every `SAHIFA_*` setting, including the source connections
   `SAHIFA_CONN_<NAME>` (which cannot be listed by name), reaches both; explicit container
   `env` entries win: `SAHIFA_ENV=prod`, `SAHIFA_DATA_DIR=/data`,
   `SAHIFA_SCAN_EXECUTION=queue` (api and worker), `SAHIFA_ROLE=worker` (worker only). With
   `worker.enabled=false` the worker Deployment is absent and the api gets
   `SAHIFA_SCAN_EXECUTION=inline`.
6. The web container gets `SAHIFA_API_UPSTREAM=<fullname>-api:8000`, `SAHIFA_DOMAIN` only
   when `web.domain` is set, and the three password-gate keys as optional `secretKeyRef`
   entries; it never takes the whole Secret. Its readiness probe is a TCP check on port 80.
7. The uploads volume is mounted at `/data/uploads` on the api and the worker; with
   `uploads.existingClaim` both mount that PersistentVolumeClaim, otherwise an `emptyDir` of
   `uploads.sizeLimit`.
8. The Ingress renders only with `ingress.enabled` and routes `/` to the web Service port 80.
9. `SAHIFA_DATABASE_PASSWORD` replaces the password of `SAHIFA_DATABASE_URL` at load and
   percent-encodes it (a value with `@`, `/`, `%` and `#` parses back to the same password);
   `migration_url` carries it too; blank means unset; a weak password in `database_password`
   with a placeholder `database_url` passes the prod check, and a weak `database_password`
   alone still fails it (the URL check sees the replaced password).
10. `make lint` and `make test` pass.

## Acceptance criteria

- [ ] `deploy/helm/sahifa` lints and renders; without `existingSecret` it fails naming the
      key; without an image tag or digest it fails naming `api.tag`/`web.tag`; the database
      image matches `deploy/compose.yaml`; no Secret template exists.
- [ ] The worker Deployment appears only with `worker.enabled`, the database only with
      `postgres.enabled`, the Ingress only with `ingress.enabled`; `postgres.enabled=false`
      leaves the database URLs to the Secret.
- [ ] The api, worker and web containers carry the env, probes, ports and volumes of
      Behaviour 3 to 8.
- [ ] `SAHIFA_DATABASE_PASSWORD` is percent-encoded into the URL, blank is unset, and the
      prod check judges the password that actually goes into the URL.
- [ ] `deploy/README.md` links the chart and its README; `TASKS.md`, `docs/roadmap/sprints.md`
      and `CHANGELOG.md` name spec 048.
- [ ] `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_helm_chart.py`, the helm tests skip when `helm` is not on the runner;
the three file tests always run):
`test_chart_files_exist`, `test_database_image_matches_compose`,
`test_chart_has_no_secret_template_or_credentials`, `test_chart_lints`,
`test_chart_requires_existing_secret`, `test_chart_requires_an_image_tag_or_digest`,
`test_chart_renders_the_default_stack`,
`test_chart_renders_the_worker_only_when_enabled` (inline api without the worker),
`test_chart_without_the_bundled_database_leaves_the_urls_to_the_secret`,
`test_chart_renders_the_ingress_only_when_enabled`, `test_chart_digest_wins_over_tag`.

Unit (`api/tests/test_settings.py`): `test_database_password_is_encoded_into_the_url`,
`test_blank_database_password_is_unset`,
`test_prod_judges_the_database_password_it_puts_into_the_url`.

## Out of scope

- Uploads on S3 instead of a shared volume: the next spec of S12-2 (the multi-node install
  that does not need a ReadWriteMany claim).
- `helm test`, a backup CronJob, ServiceAccount/RBAC, NetworkPolicy, PodDisruptionBudget,
  HPA, node selector, tolerations and affinity, and publishing the chart to an OCI registry:
  follow-up work, not part of this draft.
- Changes to `deploy/compose.yaml`, `deploy/caprover.md` or the release pipeline.

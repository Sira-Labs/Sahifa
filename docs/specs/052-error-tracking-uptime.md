# Spec 052 — Error tracking and uptime alerts

Sprint 12, story S12-3 (second part: error tracking and uptime alerts, the rest of S12-3 after
spec 051). Depends on: spec 023 (the request reference and the last guard for unexpected
errors), spec 035 (webhook signing and the public-host rule), spec 008 (the maintenance jobs
of the worker and the inline loops of the api), ADR-0012, ADR-0016. Packages:
`api/src/sahifa/services/errors.py`, `api/src/sahifa/services/uptime.py`,
`api/src/sahifa/db/models.py`, `api/src/sahifa/db/migrations/versions/0023_*.py`,
`api/src/sahifa/routers/errors.py`, `api/src/sahifa/requests.py`, `api/src/sahifa/jobs.py`,
`api/src/sahifa/main.py`, `api/src/sahifa/settings.py`, `api/src/sahifa/schemas.py`,
`api/tests/`, `deploy/.env.example`, `docs/roadmap/sprints.md`, `TASKS.md`, `CHANGELOG.md`.

Status: written and implemented by the nightly run of 21 December 2026 (ADR-0016).

## Goal

An operator of a self-hosted install finds an error the API or a job raised, grouped by its
cause with a count and the last time it happened, under `GET /api/errors` — without an
account at an error-tracking service and without the data of a workspace in it. And the
install tells the operator through a webhook when its own health endpoint fails several
checks in a row, and once more when it answers again.

## User story

As an operator (persona 3) who runs Sahifa for real users (ADR-0012), I read
`GET /api/errors` after an incident to see which errors recurred and where they came from,
and I point `SAHIFA_OPS_WEBHOOK` at my alerting endpoint so that an install that stops
answering is known before a user says so.

## Interface

### Settings

| Setting | Default | Meaning |
|---|---|---|
| `SAHIFA_OPS_WEBHOOK` | `""` | an http(s) URL that receives the instance-level alerts (`uptime_down`, `uptime_recovered`) |
| `SAHIFA_OPS_SECRET` | unset (`SecretStr`) | when set, the webhook body is signed (same scheme as spec 035) |
| `SAHIFA_UPTIME_INTERVAL_MINUTES` | `5` | minutes between two health probes |
| `SAHIFA_UPTIME_FAILURES` | `3` | consecutive failed probes before `uptime_down` is sent |
| `SAHIFA_ERROR_KEEP` | `200` | how many distinct error events are kept; older ones (by last seen) are pruned |

- `SAHIFA_OPS_WEBHOOK` is checked like an alert webhook target (spec 035): one http(s) URL
  without credentials, not `localhost` or a private, loopback or reserved IP literal. A bad
  value fails validation with a message naming `SAHIFA_OPS_WEBHOOK`.
- In `prod`, a placeholder `SAHIFA_OPS_SECRET` (under 16 characters or a change-me word) is a
  reason `prod_problems` lists.
- Probing is on only when `SAHIFA_OPS_WEBHOOK` and `SAHIFA_PUBLIC_URL` are both set: the
  probe reads `<SAHIFA_PUBLIC_URL>/healthz`, the address users reach.
- Not on an install behind the basic-auth gate (`SAHIFA_ACCESS_GATE=basic-auth-at-proxy`, or
  `SAHIFA_AUTH_MODE=proxy`, spec 021): there the proxy asks for the password on every path,
  `/healthz` included, so an unauthenticated probe would answer 401 and alert a false down.
  The probe stays off on such installs and one `uptime.disabled` warning says why (ADR-0021).

### Table `error_events` — instance-wide, no workspace, no row-level security

One row per fingerprint: the error's cause. Columns: `id`, `source` (`api` or `job`),
`error_type` (the exception class name), `task` (the job's task name; null for `api`),
`location` (`<module file>:<line>` of the innermost frame in Sahifa's own code, e.g.
`services/scans.py:123` in the API or `core/checks/rules.py:45` in the core), `message` (first
line of the exception text, redacted, at most 300 characters), `frames` (the 20 innermost
frames, `<file>:<line>` each, innermost first), `method`,
`path` (the request path with UUIDs and long hex ids written as `{id}`; no query string),
`request_id`, `commit`, `count`, `first_seen_at`, `last_seen_at`, `created_at`.
`fingerprint` is unique: `sha256` over `source`, `error_type`, `location` and `task`.

What is never stored: a request body, a header, a cookie, a query string, a token, the SQL,
or a value from scanned data. The message is redacted for `token=`, `key=`, `secret=` and
`password=` values (quoted or not, including percent-encoded parameter names, as spec 046)
and every quoted value (e.g. the bad UUID a database driver quotes back) becomes `<redacted>`
before it is written; a message that is only masked values is stored as the class name. The
location is decided by the frame's module (`sahifa`, `sahifa_core`), not by its path, so a
checkout directory called `sahifa` does not make a library frame app code; the frames carry
file and line only, never source lines or local variables.

### Capturing errors

- **API:** the last guard of `RequestIdMiddleware` (spec 023) already answers an error no
  handler took with a 500 naming the request's reference. It now also hands the error to the
  app's recorder, which writes the event in a system session (row-level security does not
  apply to `error_events`). A failure to record is logged as `error.track_failed` and changes
  nothing in the answer: the caller still gets the 500 with its reference.
- **Jobs:** `run_scan`, `reap`, `clean_uploads`, `run_due_schedules`, `deliver_alerts` and
  `check_uptime` record an error they raise (`source` `job`, `task` the task name) and
  re-raise it, so Procrastinate still marks the job failed. In inline mode the api's own loops
  for `clean_uploads`, `run_due_schedules`, `deliver_alerts` and `check_uptime` record the
  same way before they log the failure and go on.
- A failure to record (the database is often the cause of the error itself) is logged as
  `error.track_failed` and never raises out of the recorder: `describe()` runs inside that
  guard too, and the API's guard waits at most `CAPTURE_TIMEOUT_S` (2 s) for the recorder
  before it answers the 500.
- Writing an event (both sources) is an upsert on `fingerprint`: a known cause increments
  `count` and moves `last_seen_at` (and the message, `request_id`, `commit` to the latest);
  a new cause inserts a row with `count` 1. After the write, rows beyond the newest
  `SAHIFA_ERROR_KEEP` (by `last_seen_at`) are deleted.

### Route `GET /api/errors`

- For a workspace admin only (`require_any("admin")`: 403 `forbidden_role` for a viewer or an
  editor; an API token is a viewer, spec 046). Reads the instance's events, not a workspace's.
- Query: `source` (`api` or `job`, optional), `limit` (default 50, 1 to 200). Newest
  `last_seen_at` first. `Items[ErrorEventOut]` with every stored field but the fingerprint.
- No web page: the route is the surface, as with the LLM gateway and the API tokens.

### Table `uptime_state` — one row (id 1), instance-wide

`consecutive_failures`, `down_since` (first failure of the current streak), `last_check_at`,
`last_ok_at`, `alerted_at` (when the `uptime_down` webhook was delivered; null while up or
not yet delivered), `detail` (the last failure's reason, at most 300 characters), `down_owed`
(a down alert is owed and not yet delivered) and `alert_failures` (the failure count to
report in the owed or delivered down alert, kept for the recovery payload).

### The probe and the alerts

`check_uptime(sessions, settings)` runs every minute from the worker (`check_uptime` periodic
task) and, in inline mode, from the api's own loop. Two processes never probe or alert at the
same time: a transaction-level advisory lock around the whole check serialises them, so the
second finds the state the first committed.
1. Off unless `SAHIFA_OPS_WEBHOOK` and `SAHIFA_PUBLIC_URL` are set and the public `/healthz`
   is not behind the basic-auth gate (ADR-0021; then nothing is probed, no state written and
   `uptime.disabled` is logged once). A check more than 30 seconds before
   `SAHIFA_UPTIME_INTERVAL_MINUTES` have passed since `last_check_at` does nothing (the minute
   tick can wake up to 30 s early; it cannot probe twice, ticks come once a minute).
2. Probes `GET <public_url>/healthz` with a 5 s timeout, no redirects and no proxy from the
   environment. Healthy when it answers 200 with JSON `status == "ok"` and
   `database == "ok"`; anything else (a non-200, another status, a timeout, a refused
   connection) is a failure whose reason becomes `detail` (no body or header is kept).
3. Healthy: `consecutive_failures` 0, `last_ok_at` and `last_check_at` now. If a down alert
   is owed (`down_owed`), it is sent first with `since`, `alert_failures` and `detail` —
   delivered sets `alerted_at`. If a down alert was delivered (`alerted_at` set), one
   `uptime_recovered` webhook is sent with `since` and the outage's failure count; delivered
   clears `down_since`, `alerted_at`, `detail`, `down_owed` and `alert_failures` — a send
   that fails keeps them and is retried at the next probe. A healthy probe with no alert owed
   clears `down_since`, `detail` and `alert_failures`.
4. Failed: `consecutive_failures` + 1 (`down_since` set at the first failure of the streak),
   `last_check_at` and `detail` now. At `SAHIFA_UPTIME_FAILURES` in a row `down_owed` is set,
   and while `alerted_at` is null one `uptime_down` webhook is sent; delivered sets
   `alerted_at` and clears `down_owed`. A failed send leaves `down_owed` set so the next
   probe, failed or healthy, tries again. Later failures do not alert again and update
   `alert_failures`.
5. The webhook is a JSON `POST` with `{"event": "uptime_down" | "uptime_recovered",
   "since": …, "failures": n, "detail": …, "link": "<public_url>"}`, `Content-Type:
   application/json`, `User-Agent: sahifa-ops/<commit>`, `X-Sahifa-Event`, and
   `X-Sahifa-Signature: sha256=<hmac>` (the body, with `SAHIFA_OPS_SECRET`) when the secret is
   set. It goes through the public-host rule of spec 035 (every resolved address global) and
   a non-2xx answer is a failed send. Logs: `uptime.down` and `uptime.recovered` (warning and
   info), `uptime.alert_failed` (warning, with the reason), `uptime.disabled` (warning, once,
   on a gated install). The `uptime_recovered` payload's `detail` is the outage's last failure
   reason (`state.detail`), not the healthy probe's `ok`.
- In inline mode the api probes itself: an api process that is gone cannot send its own
  `uptime_down`; a queue-mode install (the worker probes) alerts on an api that stopped. In
  both, an external monitor against `/healthz` remains the operator's backstop.

## Behaviour

1. An unexpected error in a request writes one `error_events` row: `source` `api`, the
   exception class, the message, the innermost Sahifa frame as `location`, `method`, the
   normalised `path`, the request's `request_id`; the caller still gets the 500 with the same
   reference, and a recorder that fails does not change the answer.
2. A second error with the same cause (source, class, location, task) increments `count` and
   moves `last_seen_at`; another error at another place is a second row. Past
   `SAHIFA_ERROR_KEEP` the row with the oldest `last_seen_at` is deleted.
3. A job task that raises records a `job` event with its task name and raises again.
4. Stored text holds no token, password, query string, header or body: `token=`, `key=`,
   `secret=` and `password=` values in the message are `<redacted>` (a percent-encoded name
   too), the path has its ids normalised and no query, and a frame is file and line only.
5. `GET /api/errors` answers an admin the events newest `last_seen_at` first, filtered by
   `source`, limited; a viewer and an editor get 403 `forbidden_role`, a non-member 403
   `no_access`, and an unauthenticated caller 401.
6. `SAHIFA_OPS_WEBHOOK` that is not an http(s) URL, carries credentials, or names localhost
   or a private address fails validation; a placeholder `SAHIFA_OPS_SECRET` is listed by
   `prod_problems` in prod; the four settings load with their defaults.
7. With a failing probe, no webhook leaves until `SAHIFA_UPTIME_FAILURES` consecutive
   failures; the next one sends exactly one `uptime_down` (signed when `SAHIFA_OPS_SECRET` is
   set), and further failures send nothing more.
8. A healthy probe after a delivered down alert sends one `uptime_recovered` and clears the
   state; another healthy probe sends nothing.
9. A webhook that fails to send (an exception or a non-2xx) leaves `down_owed` set (down) or
   `alerted_at` set with `alert_failures` (recovery), so the next probe after one interval
   tries again — the pending down alert goes out first, then the recovery; a healthy probe
   before the threshold clears `down_since` and `detail` so a later outage starts fresh.
10. A check within `SAHIFA_UPTIME_INTERVAL_MINUTES` of the last one probes nothing and sends
    nothing; without `SAHIFA_OPS_WEBHOOK` or `SAHIFA_PUBLIC_URL`, or behind the basic-auth
    gate (ADR-0021), the job does nothing and writes no state.
11. `make lint`, `make test` and CI pass; the settings test of the schema revision reads
    `0023`.

## Acceptance criteria

- [x] `error_events` (migration 0023) stores an API error and a job failure, upserts by
  fingerprint with `count` and `last_seen_at`, and prunes beyond `SAHIFA_ERROR_KEEP`.
- [x] What is stored carries no token, password, query, header, body or source line; the
  message is redacted and the path normalised.
- [x] `GET /api/errors` is admin-only, filters by `source` and `limit`, newest first.
- [x] `uptime_state` holds the streak and the alert state; `check_uptime` alerts once at the
  threshold, once on recovery, retries a failed send, and respects the interval. Behind the
  basic-auth gate the probe stays off and writes no state (ADR-0021); `probe()` itself is
  tested against a mock transport.
- [x] The webhook is signed with `SAHIFA_OPS_SECRET` when set and goes through the
  public-host rule; the settings validate and `prod_problems` names a placeholder secret.
- [x] The worker runs `check_uptime` every minute and the inline api's loop does in inline
  mode; job failures of every task are recorded.
- [x] `deploy/.env.example`, `TASKS.md`, `docs/roadmap/sprints.md` and `CHANGELOG.md`
  describe spec 052; `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_errors_unit.py`): `test_message_is_redacted` (token, key, secret and
password values including `?%74oken=`), `test_quoted_secret_values_are_redacted` (double and
single quotes, an unclosed quote), `test_bracket_parameter_names_are_redacted`
(`api[token]=…`), `test_path_is_normalised` (UUIDs and long hex ids become `{id}`, the query is
dropped), `test_location_and_frames_name_the_app_frames` (innermost first, no source line),
`test_frames_keep_the_innermost_twenty` (a deeper traceback keeps the raise site and drops the
outer frames), `test_core_frames_are_named_like_the_api_frames` (`core/...`),
`test_fingerprint_groups_one_cause` (same cause equal, another location or task different).

Unit (`api/tests/test_uptime_unit.py`): `test_the_ok_answer_is_the_only_healthy_one` (200 with
`status` and `database` `ok`), `test_everything_but_ok_is_a_failure` (a degraded database,
another status, a non-object JSON body, a non-JSON body, HTTP 503 and 401),
`test_a_redirect_is_not_followed` (302 is a failure and the target is not requested),
`test_an_unreachable_healthz_is_a_failure` (`ConnectTimeout`, `ConnectError`),
`test_a_basic_auth_gate_turns_the_probe_off` (`configured` is False behind the gate).

Integration (`api/tests/test_errors.py`, `@needs_db`): `test_an_api_error_is_recorded_once_per_cause`
(two recordings of the same cause: one row, count 2; the request's reference kept),
`test_errors_are_pruned_to_the_keep_setting`, `test_errors_route_is_admin_only` (org admin
sees them; a viewer gets 403; the source filter and order apply),
`test_a_job_failure_upserts_a_job_event`, `test_recording_failure_does_not_change_the_500`
(a recorder that raises: the answer is still the 500 with its reference),
`test_a_blocking_recorder_does_not_delay_the_500` (a recorder stuck past `CAPTURE_TIMEOUT_S`),
`test_a_tracked_job_failure_is_recorded_and_raised` (the `_tracked` wrapper),
`test_an_exception_that_cannot_be_described_still_records_nothing_breaks`.

Integration (`api/tests/test_uptime.py`, `@needs_db`):
`test_a_failing_probe_alerts_once_at_the_threshold`,
`test_recovery_alerts_once_and_clears` (the recovered payload keeps the outage's `detail`),
`test_a_failed_send_is_retried_at_the_next_probe`, `test_the_interval_skips_a_check`,
`test_no_webhook_or_no_public_url_does_nothing`,
`test_a_basic_auth_gated_install_probes_nothing`,
`test_the_webhook_is_unsigned_without_a_secret`,
`test_a_pending_down_is_sent_before_recovery_on_a_healthy_probe`,
`test_a_failed_recovery_keeps_the_failure_count`,
`test_a_healthy_probe_before_the_threshold_clears_the_streak`,
`test_concurrent_checks_probe_once_and_alert_once`.
Settings (`api/tests/test_settings.py`): the webhook validation, defaults, and the placeholder
secret in `prod_problems`.

## Out of scope

- An error-tracking service (Sentry or the like): needs an account and sends data out
  (spec 023).
- Web pages for the errors; the route is the surface.
- Alerts per workspace for errors (spec 035's channels are for findings and score drops);
  `SAHIFA_OPS_WEBHOOK` is the install's own.
- A backup CronJob in the Helm chart and WAL archiving (noted in `TASKS.md`, owner).

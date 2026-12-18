# Spec 035 — Alerts to email and webhooks

Sprint 8, story S8-2. Depends on specs 009 (findings across scans), 011 (score history), 018 (audit
log). Packages: `api/` (tables, routes, job, scan persistence).

## Goal

A workspace can register where its alerts go: email addresses and webhook URLs. When a scan opens
a finding, reopens a resolved finding, or finds the store's score below the previous score and
outside the new 95 % interval, every enabled channel of the workspace gets one alert for that
change — once per change, not once per scan, and not again when the same finding merely recurs.

## User story

As a data steward, I want an email or a webhook call when a new problem appears or the score drops
beyond its interval, so that I hear about changes without checking the report every morning.

## Interface

### Tables (migration 0017)

`alert_channels` (workspace-owned, row-level security, deleted with its workspace):

| Column | Type | Notes |
|---|---|---|
| `id` | uuid | primary key |
| `workspace_id` | uuid | `workspaces(id)` on delete cascade; set by the API |
| `kind` | varchar(20) | `email` or `webhook` |
| `target` | text | one email address or one http(s) URL |
| `secret_ref` | text, null | webhook only: name of a `SAHIFA_ALERT_*` variable holding the HMAC secret |
| `enabled` | bool | default true |
| `created_at` | timestamptz | default now() |
| `created_by` | text | email, `dev` or `proxy` |

Unique on (`workspace_id`, `kind`, `target`).

`alert_deliveries` (the outbox; workspace filled from the scan by trigger; row-level security):

| Column | Type | Notes |
|---|---|---|
| `id` | uuid | primary key |
| `workspace_id` | uuid | `workspaces(id)` on delete cascade; filled by trigger from `scan_id` |
| `channel_id` | uuid | `alert_channels(id)` on delete cascade |
| `scan_id` | uuid | `scans(id)` on delete cascade |
| `finding_id` | uuid, null | `findings(id)` on delete set null |
| `event` | varchar(30) | `finding_opened`, `finding_reopened`, `score_drop` |
| `dedupe_key` | text | names the change; unique per channel |
| `payload` | jsonb | the alert's facts (below) |
| `status` | varchar(20) | `pending`, `sent`, `failed` |
| `attempts` | int | default 0 |
| `last_attempt_at` | timestamptz, null | |
| `sent_at` | timestamptz, null | |
| `error` | text, null | the last failure's message |
| `created_at` | timestamptz | default now() |

Unique on (`channel_id`, `dedupe_key`); index on (`status`, `last_attempt_at`).

### Routes

All require a signed-in caller; the workspace is the caller's, by row-level security.

- `GET /api/alerts/channels[?workspace_id=]` — viewer. `{"items": [AlertChannelOut]}` ordered by
  creation. `AlertChannelOut`: `id, kind, target, secret_ref, enabled, created_at, created_by,
  workspace, role`.
- `POST /api/alerts/channels` — admin of the workspace. Body `AlertChannelIn`: `kind`
  (`email|webhook`), `target`, `secret_ref` (optional, webhook only), `enabled` (default true),
  `workspace_id` (when the caller is admin of several). 201 with the channel; 422 for a bad target
  or secret; 409 when the same target is already a channel of the workspace; 403 below admin;
  404 for a workspace the caller does not see.
- `PATCH /api/alerts/channels/{id}` — admin. Body `{"enabled": bool}`. 200 with the channel.
- `DELETE /api/alerts/channels/{id}` — admin. 204; its deliveries go with it.
- `GET /api/alerts/deliveries[?channel_id=&status_filter=]` — viewer. `{"items":
  [AlertDeliveryOut]}` newest first, at most 200: `id, channel_id, scan_id, finding_id, event,
  status, attempts, created_at, last_attempt_at, sent_at, error, workspace, role`. The payload is
  not repeated here.

Every create, change and delete writes an audit entry (`alert_channel.created`,
`alert_channel.updated`, `alert_channel.deleted`; `object_type` `alert_channel`; the target and
kind, never a secret).

### Settings (`SAHIFA_*`)

- `SAHIFA_SMTP_HOST`, `SAHIFA_SMTP_PORT` (587), `SAHIFA_SMTP_FROM`, `SAHIFA_SMTP_USER`,
  `SAHIFA_SMTP_PASSWORD`, `SAHIFA_SMTP_STARTTLS` (true), `SAHIFA_SMTP_TIMEOUT_S` (10). Without
  host and from, an email delivery fails with "email is not configured: set SAHIFA_SMTP_HOST and
  SAHIFA_SMTP_FROM".
- `SAHIFA_ALERT_RETRY_MINUTES` (5), `SAHIFA_ALERT_ATTEMPTS` (3): retry spacing and number of
  attempts before a delivery is marked `failed`.
- A webhook's secret is an environment variable `SAHIFA_ALERT_<NAME>`; its name is stored in
  `secret_ref`, the value never leaves the server.

### Payload (webhook JSON and the email's facts)

```json
{
  "event": "finding_opened",
  "connection": {"id": "…", "name": "shop", "kind": "duckdb"},
  "scan_id": "…",
  "finding": {
    "id": "…", "check": "sah.not_blank:orders:email", "title": "…",
    "asset": "orders", "column": "email", "severity": "high",
    "summary": "…", "failed": 3, "evaluated": 100
  },
  "link": "https://sahifa.example/findings/…"
}
```

For `score_drop`: `"score": {"before", "before_low", "before_high", "after", "low", "high"}` and
`link` to the scan. `link` is null when `SAHIFA_PUBLIC_URL` is unset. No example value, SQL or
other value from the data is ever in a payload.

Webhook request: `POST` with the JSON body (UTF-8, keys sorted, no spaces), headers
`Content-Type: application/json`, `User-Agent: sahifa-alerts/<commit>`, `X-Sahifa-Event`,
`X-Sahifa-Delivery` (the delivery id), and, when the channel has a `secret_ref`,
`X-Sahifa-Signature: sha256=<hex HMAC-SHA256 of the exact body with the secret>`. Any 2xx answer
is success; anything else (or a timeout) is a failed attempt.

## Behaviour

1. **Targets.** An email target is one plain address (no control characters, no second
   recipient). A webhook target is an `http` or `https` URL without a user name or password; a
   malformed URL (a missing bracket, a port over 65535) is refused like any other bad target. Its
   host is not `localhost`/`*.localhost` and not an IP literal outside the global ranges
   (loopback, private, link-local, reserved, multicast). A host name is resolved again before
   every POST: every address it answers with must be global, and the request goes to that
   checked address itself (the `Host` header and TLS's SNI and host name verification carry the
   name), so a second DNS answer cannot change the destination. A `secret_ref` must start with
   `SAHIFA_ALERT_` and be set in the environment. An email channel with a `secret_ref` is
   refused.
2. **What triggers an alert.** After a scan persists its findings (in the same transaction as the
   findings and scores):
   - a finding that **opened** in this scan (`finding_opened`, dedupe key
     `finding:<id>:opened:<version>`);
   - a finding that was resolved and **reopened** (`finding_reopened`, key
     `finding:<id>:reopened:<version>`);
   - the store's score dropped **beyond its interval**: the previous successful scan's `overall`
     is above the new scan's `high` (`score_drop`, key `score:<scan id>`). The previous scan is
     the latest succeeded scan of the same connection with a score and without the current one.
   A finding that merely recurs, a finding that resolves itself, and a scan with the same score
   produce no alert. A first scan has no previous score and produces no `score_drop`.
3. **One per change, one per channel.** For every change and every enabled channel of the
   workspace one `alert_deliveries` row is inserted; the unique (`channel_id`, `dedupe_key`)
   constraint makes writing the same change again a no-op. A disabled channel gets no rows; a
   channel added later gets no rows for changes before it existed. A channel switched off while
   alerts are still pending stops them: the next delivery run marks those rows failed instead of
   sending them.
4. **Delivery.** The worker runs `deliver_alerts` every minute (inline mode: the API starts the
   same loop at the start of each minute). It takes up to 20 `pending` deliveries that are due
   (never tried or last tried at least `SAHIFA_ALERT_RETRY_MINUTES` ago), locks them
   (`SKIP LOCKED`) and sends each:
   - email: plain-text message through SMTP, `Auto-Submitted: auto-generated`, subject
     `Sahifa: new finding on <connection>`, `… finding returned on …` or `… score drop on …`.
     STARTTLS verifies the server's certificate and host name (`ssl.create_default_context()`).
   - webhook: as in Interface.
   A success sets `status = sent`, `sent_at`, clears `error`. A failure increments `attempts`,
   records `error` (at most 500 characters) and keeps the row `pending` until the last attempt,
   which sets `status = failed`. A row whose channel disappeared or is disabled is marked failed
   without being sent, and so is a pending row already at the attempt limit when an operator
   lowers `SAHIFA_ALERT_ATTEMPTS`; neither counts as an attempt.
5. **Visibility.** A channel or delivery of another workspace is not visible (404 / not listed).
   Deleting a workspace or a channel deletes its deliveries.

## Acceptance criteria

- [ ] Migration 0017 creates `alert_channels` and `alert_deliveries` with row-level security, the
      trigger for the delivery's workspace, the unique constraints and indexes; `downgrade` drops
      both.
- [ ] A scan of the faulty shop with one email channel queues exactly one `finding_opened`
      delivery per finding; an unchanged rescan queues none; fixing a column resolves its finding
      without an alert; breaking it again queues exactly one `finding_reopened`.
- [ ] A `score_drop` is queued when the new interval's high is below the previous score and never
      when the interval reaches it; writing the same change twice inserts one row.
- [ ] The delivery job sends each pending alert once, retries a failure after
      `SAHIFA_ALERT_RETRY_MINUTES`, marks it failed after `SAHIFA_ALERT_ATTEMPTS`, and signs a
      webhook body so its `X-Sahifa-Signature` verifies with the secret.
- [ ] Channel routes follow the role matrix (viewer reads, admin creates, changes, deletes),
      validate targets and secrets (422), refuse duplicates (409) and write audit entries.
- [ ] No example value, SQL or data value is in a payload or an email text.

## Test cases

Unit (`api/tests/test_alerts_unit.py`): `test_email_targets`, `test_webhook_targets`,
`test_secret_ref_names_a_variable_that_is_set`, `test_score_drop_is_beyond_the_new_interval`,
`test_changes_of_one_alert_per_change_without_values`,
`test_changes_of_reopen_has_its_own_key_and_no_drop_no_score_alert`,
`test_email_text_holds_the_same_facts_and_no_examples`,
`test_webhook_body_is_stable_json_and_the_signature_covers_it`,
`test_resolve_public_refuses_any_non_global_answer`,
`test_post_webhook_pins_the_resolved_address_and_keeps_the_name`,
`test_post_webhook_treats_any_non_2xx_answer_as_a_failure`,
`test_email_needs_a_configured_server`, `test_email_is_sent_through_the_configured_smtp_server`.

Integration (`api/tests/test_alerts.py`, needs `SAHIFA_TEST_DATABASE_URL`):
`test_scan_alerts_once_per_change`, `test_score_drop_queues_one_alert_beyond_the_interval`,
`test_failed_delivery_is_retried_then_failed`, `test_webhook_delivery_is_signed_and_marked_sent`,
`test_channel_routes_validate_and_are_audited`, `test_alert_tables_are_scoped_by_workspace`,
`test_pending_delivery_of_a_disabled_channel_or_past_the_limit_is_failed`,
`test_deliveries_list_filters_by_channel`.
`api/tests/test_matrix.py` has the five routes
(`GET`/`POST /api/alerts/channels`, `PATCH`/`DELETE /api/alerts/channels/{channel_id}`,
`GET /api/alerts/deliveries`); `api/tests/tenancy.py` writes a channel and a delivery per tree.

## Out of scope

- A web page for channels and deliveries: the next sprint's web work (S8-2b); today the routes and
  the JSON payload are the surface.
- Per-channel event filters, a daily digest or quiet hours: later, when alerts have users.
- Email delivery by a mail server other than SMTP with STARTTLS and login, and bounce handling.
- Moving a connection's alert deliveries with it: deliveries stay in the workspace they were
  queued in.
- An alert for a finding that came back when a mute ended (`unmuted`): spec 009 treats that as the
  same open finding, not a new change.
- An egress allow-list or network policy for webhook destinations: a deployment control that
  supplements the code's name resolution and global-address check, not a replacement.

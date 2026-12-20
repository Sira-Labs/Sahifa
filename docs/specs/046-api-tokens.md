# Spec 046 — API tokens, report access and score badges

Sprint 12, story S12-1 (tokens and badges; scheduled email/PDF reports are deferred, see
Out of scope). Depends on specs 016 (workspaces and roles), 018 (audit log), 004 (scans and
reports). Packages: `api/` (migration, models, auth, routes, service). No `core/` or `web/`
change.

## Goal

A workspace admin creates a read-only API token for one workspace. With it, a script reads
what a viewer of that workspace reads — the scans, a scan's report and findings, a connection's
history — over `Authorization: Bearer <token>`, without a browser session, and gets 403
`forbidden_role` on anything that changes something. The same token addresses an SVG score
badge for a connection (`/api/badges/{connection_id}.svg?token=…`) that can be embedded in a
README or a dashboard. Tokens never grant more than the viewer role, are stored only as a
SHA-256 digest, can be revoked, and write an audit entry when created or revoked.

## User story

As a workspace admin, I want to create a read-only token for a workspace and embed a score
badge, so that a CI job, a status page or a README can read Sahifa's result without a person
signing in.

## Interface

### Table `api_tokens` (migration 0021, workspace-owned, forced row-level security)

| column | type | notes |
|---|---|---|
| `id` | uuid | primary key |
| `workspace_id` | uuid | FK `workspaces.id` on delete CASCADE, index |
| `name` | text | what the admin calls it, 1–100 characters after trimming |
| `prefix` | text | the first 12 characters of the token, shown in lists |
| `token_hash` | bytea | SHA-256 of the whole token, unique |
| `created_by` | text | the actor (email, or `dev` / `proxy`) |
| `created_at` | timestamptz | default now |
| `last_used_at` | timestamptz | null until first use; written at most once a minute |
| `revoked_at` | timestamptz | null while the token works |

`CREATE POLICY workspace_isolation` with `USING`/`WITH CHECK sahifa_visible(workspace_id)`,
`ENABLE` and `FORCE ROW LEVEL SECURITY`, as the other workspace-owned tables (spec 016).
Downgrade drops the table.

### Token format

`sfh_` followed by 32 random bytes, base64url without padding (43 characters). Only
`sha256(token)` is stored; the token itself appears in the creation answer once and never
again — not in a list, an audit entry or a log line.

### Routes (all under `/api`, `tokens` router behind `current_user`)

`GET /api/tokens[?workspace_id=<uuid>]` — admin only; lists the tokens of the workspaces the
caller administers (or of the one named; 404 when the caller is not in it). Newest first.
Each item: `id`, `workspace` (`{id, name}`), `role`, `name`, `prefix`, `created_at`,
`created_by`, `last_used_at`, `revoked_at` — **never** the token or its hash.

`POST /api/tokens` — admin only; body `{name, workspace_id?}`; 201 `ApiTokenCreated`: the
item above plus `token` (the only time it is shown). `workspace_id` is picked like the alert
channels of spec 035 (`caller.pick`): named and the caller is an admin there, else the only
workspace where they are admin, else 422 `workspace_required`, 403 `forbidden_role` or 404.

`DELETE /api/tokens/{token_id}` — admin only; 204. Sets `revoked_at` the first time; a
second call answers 204 as well and writes no second audit entry. Another workspace's token
is 404 under row-level security.

### Using a token

- `Authorization: Bearer <token>` on any route behind `current_user` authenticates the
  request as a **viewer of the token's workspace**: `signed_in` resolves the principal with
  `mode="token"`, and `load_access` gives it exactly that one workspace with role `viewer`.
  Every read route a viewer may call works (scans, `GET /api/scans/{id}/report`,
  `GET /api/scans/{id}/findings`, assets, connections, history, measures). Every route that
  needs `editor` or `admin` (the audit log and the members list among them) refuses with
  403 `forbidden_role`.
- A missing, malformed, unknown or revoked token is **401 `invalid_token`** (the existing
  `401 not_authenticated` stays for a request without any credential). Only an `Authorization`
  header whose scheme is `Bearer` is a token; any other scheme (`Basic` at the proxy's gate, or
  a header a cookie client sends along) keeps the existing sign-in path. The token is compared
  by its SHA-256 digest in a system-scoped lookup, may be used in every auth mode (`oidc`,
  `proxy`, `dev`), and is never written to a log. Behind an HTTP basic-auth gate at the edge
  (`SAHIFA_EDGE_AUTH=basic`, or `SAHIFA_AUTH_MODE=proxy` with the basic-auth access gate) the
  gate answers first: one request carries one `Authorization` header, so a `Bearer` request is
  refused with 401 and an `<img>` cannot answer the prompt. Tokens and badges there need
  `oidc` mode. An operator's exemption of `/api/badges/*` at the edge lets embedded badges
  through only: bearer requests to other paths (for example `GET /api/scans/{id}/report`)
  still meet the gate and are refused with 401.
- `last_used_at` is set on a successful authentication (at most once a minute per token).
- Cookie sessions are unaffected: a request without an `Authorization` header follows the
  existing path. The CSRF guard still applies to unsafe methods; a token cannot profit from
  it because it has only the viewer role.

### Score badge (public route, token in the query)

`GET /api/badges/{connection_id}.svg?token=<token>` — no cookie, no `Authorization` header
needed (an `<img>` cannot send headers).

- Missing `token` → 401 `token_required`; unknown or revoked token → 401 `invalid_token`.
- The token only addresses connections of its own workspace; anything else (including a
  connection in another workspace) → 404 `connection not found`.
- The score is `overall` of the connection's newest **succeeded** scan (`finished_at` desc,
  nulls last; then `created_at` desc). No succeeded scan → value `no scan`; a scan whose
  score has no overall → `no score`. Otherwise the score with one decimal (`87.5`), colour
  green at 80 and above, amber at 60 and above, red below, grey for the three empty cases.
- The answer is `image/svg+xml; charset=utf-8`, `Cache-Control: no-store`, a 130×20 badge with
  the label `sahifa` and the value; the connection name and the workspace are not in it. The
  `<title>` names the score for screen readers.
- The answer carries `Cross-Origin-Resource-Policy: cross-origin`: a badge is embedded from
  another origin (a README, a status page), and a browser refuses an `<img>` under the site's
  `same-origin` policy. The web image's Caddyfile sends its baseline
  `Cross-Origin-Resource-Policy: same-origin` as a default (`?Cross-Origin-Resource-Policy`), so
  this value survives the edge; every other answer keeps the site policy.
- A badge URL holds the same workspace read token `Authorization: Bearer` accepts. Whoever can
  see the page source of the README or dashboard can therefore read every scan, report and
  finding of that workspace with it. Create a dedicated token for a badge (and revoke it when
  the badge goes away).
- The token itself is not logged: `logging.TokenQueryFilter` (installed on `uvicorn.access` by
  `configure()`) replaces the value of every `token` query parameter in the request line with
  `<redacted>`, also when its name is percent-encoded (`?%74oken=…`, which FastAPI reads as
  `token`). The app's own request log writes the path only. (The Caddy edge of the web image
  enables no access log; a proxy the operator puts in front is outside Sahifa.)

### Audit

- `token.created` (`object_type` `api_token`, `after`: name and prefix) — never the token.
- `token.revoked` (`before`: name and prefix) — only when a token is revoked the first time.

## Behaviour

1. Admin creates a token: 201 with the token; the database holds only its SHA-256; an audit
   entry `token.created` exists in the same transaction.
2. Admin lists tokens: the item is there with name, prefix and `last_used_at` null; no key
   named `token` or `token_hash` in any answer.
3. Viewer, editor of the workspace, and a member of another workspace: `GET /api/tokens` is
   403 `forbidden_role`; create and delete likewise. The org admin sees and manages every
   workspace's tokens.
4. A bearer request to `GET /api/scans/{id}/report` in the token's workspace answers 200
   with the report; to a scan of another workspace 404 (row-level security, the token's one
   workspace is the request's scope).
5. A bearer request to a route that needs `editor` (start a scan, create a token) or
   `admin` (delete a token, the audit log) answers 403 `forbidden_role`.
6. `last_used_at` is set after a successful bearer request (a second request within a minute
   does not write again); `revoked_at` after a delete; a bearer request with the revoked
   token answers 401 `invalid_token`.
7. Badge with the token of the connection's workspace: 200 SVG carrying the newest succeeded
   scan's overall with one decimal and its colour; without a succeeded scan `no scan` in
   grey; with no overall `no score` in grey. Badge with a token of another workspace: 404.
   Badge without a token: 401 `token_required`; with a revoked token: 401 `invalid_token`.
8. Every new route is classified in the role matrix (`api/tests/test_matrix.py`): the three
   token routes in `OPS`, the badge in `PUBLIC`.

## Acceptance criteria

- [x] Migration 0021 creates `api_tokens` under forced row-level security;
      `test_tokens.py::test_the_token_table_is_scoped_by_workspace` shows it fails closed and
      sees only its session's workspace (as `test_alerts.py` does for the alert tables), and
      `tenancy.make_tree` writes a token row for the role matrix.
- [x] `POST /api/tokens` returns the token once; the table stores only its SHA-256.
- [x] `GET /api/tokens` never returns the token or the hash; an editor gets 403.
- [x] A bearer token reads a report of its workspace (200) and not of another (404); it
      cannot change anything (403 `forbidden_role`).
- [x] Revoking a token makes it 401 `invalid_token` at once; the audit log holds
      `token.created` and `token.revoked` (no secret).
- [x] `GET /api/badges/{id}.svg?token=…` answers the score SVG (200) with
      `Cross-Origin-Resource-Policy: cross-origin` and the edge's policy as a default, 401
      without a valid token, 404 for a connection outside the token's workspace.
- [x] `make lint` and `make test` clean; the role matrix test covers the new routes.

## Test cases

Unit (`api/tests/test_tokens_unit.py`): `new_api_token` has the `sfh_` prefix, a 12-character
prefix and a distinct token each call; `hash_token` is the SHA-256 of the token; `token_of`
reads `Bearer x` case-insensitively and rejects other schemes and empty values;
`badge_svg` escapes the value and picks the colour by threshold; `badge_value` formats one
decimal and the empty cases.

Integration (`api/tests/test_tokens.py`, with the database): create/list/revoke as admin and
as viewer; bearer read of a report, 404 across workspaces, 403 on writes; revoked and
unknown tokens 401; `last_used_at` (written at most once a minute); audit entries (the
revocation in `before`); the badge end to end for a scan with a score, without a succeeded
scan, across workspaces and with a revoked token; the badge's
`Cross-Origin-Resource-Policy: cross-origin` header; the newest succeeded scan winning over
an older one and over one without `finished_at`. The edge's default resource policy
(`test_security.py::test_caddyfile_sends_the_baseline_headers`) is a `?` default, not forced.

## Out of scope

- **Scheduled email or PDF reports**: a second story of S12-1 after SMTP is available (no
  mail account exists for Sahifa; `TASKS.md` carries the `Owner:` line). The report JSON is
  already readable with a token, which is what an external script needs.
- **A web page for tokens**: the routes are the surface, as with the LLM gateway (spec 039).
- **Write scopes, per-route scopes, expiry dates, token rotation with overlap**: not needed
  for read-only access; a token is revoked and a new one created.
- **Public badges without a token, or per-workspace badge settings**: S12-1 names embeddable
  badges only; sharing is the token's job.

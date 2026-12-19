# Spec 039 — LLM gateway

Sprint 9, story S9-1. Depends on specs 007 (assets and columns persisted), 009 (findings across
scans), 016 (workspaces and roles), 018 (audit log), 024 (column measures). Packages: `api/`
(settings, tables, service, routes). No `core/` or `web/` change.

## Goal

An install can connect its own OpenAI-compatible endpoint (`SAHIFA_LLM_BASE_URL`,
`SAHIFA_LLM_MODEL`, `SAHIFA_LLM_API_KEY`) and each workspace has a monthly token budget that its
admin sets. From then on Sahifa can ask the model about a table under one rule: only the table's
profile — column names, types, semantic types and statistical measures — and masked example
values leave the install; nothing else from the database does. This story delivers the gateway
itself (settings, budget, a ledger of requests, the prompt builder and a connection test); the
rule proposals that use it are S9-2.

## User story

As the owner of an install, I want to point Sahifa at the language-model endpoint I choose and
cap what each workspace may spend in tokens per month, so that later stories can propose rules
without a raw value from my data leaving the install.

## Interface

### Settings (`SAHIFA_*`)

- `SAHIFA_LLM_BASE_URL` — the URL the OpenAI-compatible API is under, for example
  `https://api.openai.com/v1`; the gateway posts to `<base>/chat/completions`. An `http` or
  `https` URL with a host, without a user name, password, query or fragment; a trailing slash is
  dropped. Unset means the gateway is off.
- `SAHIFA_LLM_MODEL` — the model name sent with every request (for example `gpt-4o-mini` or
  `llama3.1:8b`). Needed for the gateway to be on.
- `SAHIFA_LLM_API_KEY` — optional (a self-hosted endpoint may need none). When set it is sent as
  `Authorization: Bearer <key>`. Never stored, logged, returned in a response or written to an
  audit entry.
- `SAHIFA_LLM_TIMEOUT_S` (30, 1–300) and `SAHIFA_LLM_MAX_OUTPUT_TOKENS` (1024, 1–32768).
- The gateway is configured when base URL and model are both set.
- In `prod` the API refuses to start when the base URL is set without a model, or when the API
  key is a placeholder word (`changeme`, `change-me`, `placeholder`, …).

### Tables (migration 0018)

`llm_budgets` (workspace-owned, row-level security):

| Column | Type | Notes |
|---|---|---|
| `workspace_id` | uuid | primary key; `workspaces(id)` on delete cascade |
| `monthly_tokens` | bigint | not null, default 0, check `>= 0`; the API accepts up to 10^12 |
| `updated_at` | timestamptz | default now() |
| `updated_by` | text | email, `dev` or `proxy` |

No row means a budget of 0: no request is sent until an admin sets one.

`llm_requests` (the ledger; workspace-owned, row-level security):

| Column | Type | Notes |
|---|---|---|
| `id` | uuid | primary key |
| `workspace_id` | uuid | `workspaces(id)` on delete cascade; set by the API |
| `actor` | text | who asked for the request: email, `dev` or `proxy` |
| `purpose` | varchar(40) | `connection_test` today; later `rule_proposal` |
| `model` | text | the model that was asked |
| `tokens_in` | bigint | prompt tokens the endpoint reported, default 0; clamped to the column's range |
| `tokens_out` | bigint | completion tokens the endpoint reported, default 0; clamped too |
| `status` | varchar(20) | `ok` or `error` |
| `error` | text, null | the failure in one sentence; never the prompt, the answer or the key |
| `created_at` | timestamptz | default now() |

Indexes on (`workspace_id`, `created_at` DESC) and (`workspace_id`, `status`, `created_at`).

### Routes

All require a signed-in caller; `{workspace_id}` must be a workspace the caller sees (404
otherwise). Every answer carries `workspace` and `role`, like other workspace objects.

- `GET /api/workspaces/{workspace_id}/llm` — viewer. `LlmStatusOut`: `configured` (bool),
  `model` (str or null; the configured model), `monthly_tokens`, `tokens_used`,
  `tokens_remaining`, `resets_at`. `tokens_used` is the sum of `tokens_in + tokens_out` of the
  workspace's `ok` ledger rows since the first of the current UTC month; `tokens_remaining` is
  `max(monthly_tokens - tokens_used, 0)`; `resets_at` is the first of the next UTC month.
- `PUT /api/workspaces/{workspace_id}/llm/budget` — admin. Body `{"monthly_tokens": int}`
  (`0 <= n <= 10**12`). 200 with `LlmStatusOut`; 422 for a negative number or a missing field.
  Writes the audit entry `llm_budget.updated` (`object_type` `llm_budget`, `object_id` the
  workspace id; before and after `monthly_tokens`).
- `GET /api/workspaces/{workspace_id}/llm/requests` — viewer. `{"items": [LlmRequestOut]}`,
  newest first, at most 100: `id, actor, purpose, model, tokens_in, tokens_out, status, error,
  created_at, workspace, role`.
- `POST /api/workspaces/{workspace_id}/llm/test` — admin. Sends one request with a fixed prompt
  that holds no data, records it with purpose `connection_test` and answers 200 `LlmTestOut`:
  `ok` (true), `model`, `reply` (the answer's text, at most 200 characters), `tokens_in`,
  `tokens_out`, `tokens_used`, `tokens_remaining`. Errors: 503 `llm_not_configured` (base URL
  or model unset), 429 `llm_budget_exhausted`, 502 `llm_unavailable` (the endpoint did not
  answer in time, answered outside 2xx, or answered something that is not a chat completion) —
  that attempt is in the ledger with its `error`.
- `POST /api/workspaces/{workspace_id}/llm/describe` — admin. Body `{"asset_id": uuid}`. Sends
  that table's profile (below) with Sahifa's instruction to describe the table in three short
  sentences, records the request with purpose `asset_description` and answers 200
  `LlmDescribeOut`: `ok` (true), `model`, `asset_id`, `reply` (the answer's text, at most 4,000
  characters), `tokens_in`, `tokens_out`, `tokens_used`, `tokens_remaining`. 404 for an asset
  the caller does not see; 503, 429 and 502 as for the connection test. The answer is not
  stored.

### What leaves the install (the prompt)

`services/llm.py` is the only place a prompt with data is built (`asset_context` and
`asset_messages`); later stories call them and build no prompt of their own.

```json
{
  "connection": {"name": "shop", "kind": "duckdb"},
  "asset": {"namespace": "", "name": "customers", "kind": "table", "rows": 500},
  "columns": [
    {"name": "email", "position": 2, "declared_type": "VARCHAR", "type": "text",
     "semantic_type": "email", "role": "attribute",
     "measures": {"null_share": 0.02, "distinct_share": 0.97, "mean_length": 24.1}}
  ],
  "examples": [{"column": "email", "value": "an••••••••••rg", "count": 3}]
}
```

- **columns**: the asset's `columns` rows, by position, at most 200 (`"columns_truncated": true`
  when there are more), each with only these fields: `name`, `position`, `declared_type` (the
  `physical_type`), `type` (the `logical_type`), `semantic_type`, `role`.
- **measures**: only the non-value measures of that column's latest `column_measures` row (of the
  asset's `last_scan_id`, when there is one): `null_share`, `distinct_share`, `blank_share` and
  `mean_length`. `min`, `max`, `mean` and the quantiles are literal values from the data (a phone
  number can be the minimum, a salary the median) and stay in the install; a column of personal
  data is not described by its minimum. Only finite numbers are copied; anything else the JSON
  holds is dropped.
- **examples**: from `finding_occurrences.evidence.examples` of the same scan for the asset's
  label, at most 50. Each keeps `column`, `count` and a **masked** `value`: truncated to 200
  characters and passed through `sahifa_core.semantics.mask` (first and last two characters kept,
  `•` in between; four characters or fewer become only dots) whether or not the stored example
  was already marked masked. A value without text is left out. `sql`, `explanation`, the
  summary and every other field of an occurrence are not copied.
- **connection**, **asset**: name and kind of the connection; namespace, name, kind and
  `row_count` of the asset.

The messages are one system message with Sahifa's fixed instructions and one user message with
the task text (Sahifa's own words, never data) and that JSON. No other text is accepted from
outside.

### HTTP request

`POST <base>/chat/completions`, `Content-Type: application/json`, `Accept: application/json`,
`Authorization: Bearer <key>` when a key is set, and the body:

```json
{"model": "<SAHIFA_LLM_MODEL>", "messages": [...], "max_tokens": <SAHIFA_LLM_MAX_OUTPUT_TOKENS>,
 "stream": false}
```

The answer's text is `choices[0].message.content`; the usage is `usage.prompt_tokens` and
`usage.completion_tokens` (a missing number counts 0). Any status outside 2xx, any transport
error or timeout (`SAHIFA_LLM_TIMEOUT_S`) and any other shape is a failure.

## Behaviour

1. **Configured.** With no base URL or no model the gateway is off: the status shows
   `configured: false` with `model: null` and `POST …/llm/test` answers 503
   `llm_not_configured`, sending nothing and writing no ledger row.
2. **Budget.** The budget in force is the workspace's `llm_budgets.monthly_tokens`, 0 without a
   row. Before every request the gateway sums the workspace's `ok` ledger rows of the current
   UTC calendar month (`tokens_in + tokens_out`); when that sum is at or above the budget it
   refuses with `llm_budget_exhausted` (429), sends nothing and writes no ledger row. The check
   is before the call and the usage is counted after it: a request that crosses the limit is
   not cut off and is counted in full; the next one is refused. Two requests at the same moment
   can therefore both pass the check; the ledger still records both.
3. **A request.** On success the ledger gets one `ok` row (the endpoint's token numbers, the
   configured model, the caller as `actor`) and the caller gets the answer. On failure one row
   with `error` (at most 500 characters: `the endpoint answered HTTP 500`, `the endpoint did not
   answer within 30 s`, `the endpoint answered something that is not a chat completion`) and the
   caller gets 502 `llm_unavailable`. An error row does not count against the budget. The key,
   the prompt and the answer are never in `error`, a log line or an audit entry.
4. **The connection test.** `POST …/llm/test` sends Sahifa's fixed prompt ("Reply with the
   single word: ok.") with `max_tokens` `min(16, SAHIFA_LLM_MAX_OUTPUT_TOKENS)`; it holds no
   value from any table.
5. **Describing a table.** `POST …/llm/describe` builds the one prompt that carries data
   (`asset_messages`) and sends it with `SAHIFA_LLM_MAX_OUTPUT_TOKENS`. The asset must be one
   of that workspace — a caller who is admin of one workspace and only viewer of another does
   not reach the other workspace's table through the first workspace's route (404 otherwise);
   a table whose scan stored no measures goes out with empty measures.
6. **Visibility.** A workspace the caller does not see answers 404 on every route; a role below
   the route's minimum answers 403 `forbidden_role`; another workspace's budget or ledger rows
   are never listed. Deleting a workspace deletes its budget and its ledger rows.
7. **Audit.** Only `PUT …/llm/budget` writes an audit entry (`llm_budget.updated`) with the old
   and the new `monthly_tokens`. The gateway's requests are recorded in `llm_requests`, not in
   the audit log.

## Acceptance criteria

- [x] Migration 0018 creates `llm_budgets` and `llm_requests` with row-level security and their
      indexes; `downgrade` drops both.
- [x] Settings: `llm_configured` needs base URL and model; a base URL with credentials, query
      or another scheme is refused at start; in `prod` a set base URL without a model or a
      placeholder key is reported by `prod_problems`.
- [x] The five routes follow the role matrix (viewer reads, admin sets the budget, tests and
      describes); a workspace the caller does not see is 404; setting the budget writes the
      audit entry.
- [x] The budget check refuses at and above the limit, counts only `ok` rows of the current
      month and only the workspace's own rows; an error row does not count.
- [x] A successful test records `tokens_in`, `tokens_out` and the model; a failure records
      `error` and answers 502; an unconfigured gateway answers 503 and records nothing.
- [x] No unmasked value is ever in a prompt: `asset_messages` of a table holds only the
      whitelisted profile fields, its example values come out masked whether or not they were
      stored masked, and the data's SQL, summaries and other evidence are not in it (tested
      with the faulty shop's `customers` table).
- [x] The API key is in no response, ledger row, audit entry or log line.

## Test cases

Unit (`api/tests/test_llm_unit.py`): `test_settings_llm_configured`,
`test_prod_refuses_llm_without_model_or_with_placeholder_key`,
`test_column_context_keeps_only_profile_fields_and_numbers`,
`test_examples_are_masked_even_when_stored_unmasked`,
`test_asset_messages_hold_no_unmasked_value`, `test_asset_context_caps_columns_and_examples`,
`test_test_messages_hold_no_value`, `test_chat_request_body_and_headers`,
`test_parse_completion_reads_text_and_usage`,
`test_parse_completion_refuses_another_shape`, `test_post_completion_maps_failures`.

Integration (`api/tests/test_llm.py`, needs `SAHIFA_TEST_DATABASE_URL`):
`test_status_budget_and_audit`, `test_connection_test_records_usage_and_answers`,
`test_budget_refuses_at_the_limit_and_ignores_other_months_and_errors`,
`test_failed_request_is_recorded_and_answers_502`, `test_not_configured_answers_503`,
`test_describe_sends_only_the_profile_and_no_raw_value`,
`test_llm_tables_are_scoped_by_workspace`.
`api/tests/test_matrix.py` has the five routes; `api/tests/tenancy.py` writes a budget and a
ledger row per tree.

## Out of scope

- Rule proposals from profiles and column semantics: S9-2.
- The evaluation set and the precision target: S9-3.
- Embeddings, a second provider API or tool calling: one OpenAI-compatible chat completions
  endpoint; a later story decides whether more is needed.
- Streaming, per-user budgets, budgets in money instead of tokens, and a stored prompt or
  answer: the ledger keeps counts only.
- A web page for the gateway: the routes are the surface for now.
- An egress policy for the endpoint: a deployment control, not a replacement for the
  whitelist above.

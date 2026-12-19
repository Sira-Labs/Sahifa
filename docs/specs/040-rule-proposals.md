# Spec 040 — Rule proposals from profiles and column semantics

Sprint 9, story S9-2. Depends on specs 039 (LLM gateway), 007 (checks and their lifecycle),
016 (workspaces and roles), 018 (audit log), 034 (custom checks: how a person adds a rule).
Packages: `core/` (one row in `reconcile`), `api/` (migration 0019, `services/proposals.py`,
`routers/proposals.py`, models, schemas). No `web/` change.

## Goal

An editor asks Sahifa to propose data-quality rules for one table. The model sees only the
sanitized profile the gateway already sends (spec 039: column names, types, semantic types,
non-value measures and masked examples — never a raw value) and answers with a JSON list of
proposed checks. Sahifa validates every proposal against the catalogue and the table's
columns, stores the valid ones as `proposed` checks of origin `suggested`, each with the
model's reasoning in `rule_proposals`. A person then approves or rejects them through the
lifecycle route of spec 007; an approved check runs and scores like any other check on the
next scan.

The model never writes SQL: a proposal is one of a fixed set of catalogue checks with
validated parameters. `sah.custom_sql` and every check that refers to another table, needs
history or carries measured values is not proposable.

## User story

As an editor of a workspace, I want the model to suggest rules for a table from its profile
and column semantics (the LLMClean and ZeroED pattern), with the reasoning for each rule, so
that I can approve the sensible ones instead of writing every rule by hand — and no raw
value ever leaves the install to get them.

## Interface

### Proposable check types and their parameters

Each proposal is `{"column": str, "type": str, "params": {...}, "severity": str|null,
"reasoning": str}`. Only these catalogue types may be proposed; anything else is skipped.

| Type | Params | Accepted |
|---|---|---|
| `sah.not_null` | none | |
| `sah.not_blank` | none | |
| `sah.unique` | none | |
| `sah.whitespace` | none | |
| `sah.non_printing` | none | |
| `sah.future_dates` | none | |
| `sah.implausible_dates` | none | |
| `sah.range` | `min`, `max` | finite numbers (an integer must convert to a finite float), `min < max` |
| `sah.length` | `min`, `max` | integers, `0 <= min <= max <= 1,000,000` |
| `sah.accepted_values` | `values` | 1 to 50 non-empty strings, each at most 200 characters |
| `sah.pattern` | `patterns` | 1 to 5 value shapes, each at most 200 characters, each compilable by `pattern_regex` |

- For a type without parameters, `params` is dropped and stored as `{}`.
- A `sah.pattern` value is a **shape**, the profile's notation that the check evaluates with
  `profile.pattern_regex` (spec 004): `A` any letter, `9` any digit, `{5+}` after `A` or `9`
  five or more of it, every other character literal (`AAA-9999`, `A{5+}@A{5+}.AAA`). A
  regular expression is not a shape: its operators would be compared as literal characters.
- Every string in `params` is at most 200 characters, has no NUL character and is not blank
  (only spaces); it is kept as given, because an accepted value and a shape compare
  literally, spaces included. A proposal that breaks a rule of its type is skipped with
  `invalid_params`.
- `severity` is optional: one of `low`, `medium`, `high`, `critical`, or null/absent for the
  catalogue class's default severity. Any other value skips the proposal (`invalid_proposal`).
- `reasoning` is a non-empty string, truncated to 1,000 characters, NUL characters removed.
- `column` must be the name of a column of the table; the column's type is not checked
  against the type. A proposal that does not fit the column (a `sah.range` on a text column,
  a date check on a number) is stored all the same: the next scan evaluates it like a manual
  check whose parameters do not fit — listed as unevaluated (`cannot_run`) and costing only
  itself, never the table's other results; the person sees the rule before approving it.
- Dimension and kind are the catalogue class's (`sah.range`, `sah.length`,
  `sah.accepted_values` and `sah.pattern` are baselines; the rest are rules).
- A value check (`sah.accepted_values`, `sah.pattern`) on a personal column is skipped with
  `personal_column`: the column's semantic type is in the personal set (`semantics.PERSONAL`,
  e.g. `email`) or its name is a VAT or national-ID column (`europe.personal_column_names`),
  as the contract import refuses it. The scan never evaluates such a check (spec 033
  behaviour 4, spec 037 behaviour 4), so storing it would leave the editor with a proposal
  that cannot run; and counting rows against values the model wrote would answer whether a
  value is in the table before anyone approved the rule.

### What leaves the install

The prompt is the one `services/llm.py` builds (`asset_messages`): the sanitized profile and
masked examples of the latest scan, plus Sahifa's own task text (`PROPOSE_TASK` in
`services/proposals.py`, which lists the proposable types and their parameters). The table's
existing checks, their parameters, and every other finding field stay in the install;
duplicate proposals are dropped locally (below). The model's answer is parsed and never
stored whole: only a validated proposal's parameters and its reasoning text are kept.

### Table `rule_proposals` (migration 0019)

One row per stored proposal, workspace-owned through its asset (trigger on
`sahifa_fill_workspace('assets', 'asset_id')`, forced row-level security):

| Column | Type | Notes |
|---|---|---|
| `id` | uuid | primary key |
| `workspace_id` | uuid | `workspaces(id)` on delete cascade; set by trigger |
| `asset_id` | uuid | `assets(id)` on delete cascade |
| `check_id` | uuid | `checks(id)` on delete cascade, unique |
| `reasoning` | text | the model's reasoning, at most 1,000 characters, no NUL |
| `model` | text | the model that proposed it |
| `created_by` | text | the caller: email, `dev` or `proxy` |
| `created_at` | timestamptz | default now() |

Indexes on `workspace_id` and `asset_id`. Deleting the asset (or its connection) deletes its
proposals; deleting the check deletes its proposal.

### Core: a suggested check is kept (one row in `reconcile`)

`checks/lifecycle.py` `keeps_saved(saved)` is true for a locked check and for a check whose
origin is `manual` **or `suggested`**: a scan evaluates a `suggested` check (proposed, active
or locked) with its stored parameters, whatever the profile says now, and never a generated
spec with the same id. The scan's persistence (`persist_checks`) likewise does not regenerate
a `suggested` check. Proposed checks are evaluated and shown but do not score; once approved
(active) they score (spec 007). The scan's `personal_column` guard for value checks
(`missing_reason`) covers `suggested` like `manual`: a `sah.accepted_values` or `sah.pattern`
on a personal column is listed as unevaluated and never run, whatever the check's status.

### Routes

Both require a signed-in caller; `{asset_id}` must be an asset of a workspace the caller
sees (404 otherwise). Answers carry `workspace` and `role` like other workspace objects.

- `POST /api/assets/{asset_id}/proposals` — editor. Asks the model for rules for this table
  and stores the valid ones as proposed checks. No request body. Errors: 503
  `llm_not_configured`, 429 `llm_budget_exhausted`, 502 `llm_unavailable` as in spec 039
  (nothing is stored; a failed call is in the LLM ledger with purpose `rule_proposal`); 422
  `unreadable_proposals` when the answer is not JSON of the expected shape `{"proposals":
  [...]}` (a bare JSON array is accepted too), with `message`; nothing is stored then,
  though the call is in the ledger as `ok`. 200 `ProposalRunOut`:
  `ok` (true), `model`, `asset_id`, `proposals` (the proposals stored by this request, in
  the model's order), `skipped` (`[{"index", "reason"}]`), `tokens_in`, `tokens_out`,
  `tokens_used`, `tokens_remaining`.
- `GET /api/assets/{asset_id}/proposals` — viewer. `{"items": [ProposalOut]}`, newest first,
  at most 100: the stored proposals of the table with their check's current status.

`ProposalOut` (also the items of `proposals` in `ProposalRunOut`): `check_id`, `type`,
`title` (the catalogue title), `column`, `params`, `dimension`, `severity`, `kind`,
`status` (the check's status: `proposed`, `active`, `locked` or `retired`), `reasoning`,
`model`, `created_by`, `created_at`.

### Behaviour

1. **Validation and skips.** The answer holds at most 20 proposals; later entries are
   skipped with reason `too_many`. Each entry is checked in order; a skipped one stores
   nothing:
   - not an object, or `column`/`type`/`reasoning` missing or of the wrong kind →
     `invalid_proposal` (also an unknown `severity`);
   - `column` is not a column of the asset → `unknown_column`;
   - `type` is not in the table above → `not_proposable`;
   - `type` is a value check (`sah.accepted_values`, `sah.pattern`) and `column` is a
     personal column → `personal_column`;
   - `params` do not match the type's rule → `invalid_params`;
   - the asset already has a check of that `type` and column, in any status (including a
     retired one, and one stored earlier in the same answer) → `already_exists`.
2. **Stored proposal.** A valid proposal becomes one `checks` row: `key`
   `"{type}:{asset.label}:{column}"`, `status` `proposed`, `origin` `suggested`, `kind` and
   `dimension` from the catalogue class, `severity` from the proposal or the class,
   `params` normalized, `max_fail_ratio` 0, `columns` `[]`; one `check_events` row `created`
   by the caller (`from_status` null, `to_status` `proposed`, `params_after`); one
   `rule_proposals` row; and one audit entry `check.propose` (`object_type` `check`,
   `object_id` the check id, `after` `{"status": "proposed", "version": 1}`). The unique
   constraint `(asset_id, key)` is the last guard: a concurrent request that inserted the
   same key first makes this one skip with `already_exists`.
3. **Approval is spec 007.** `POST /api/checks/{id}/approve` (or reject) works unchanged; an
   approved suggested check is active, evaluated and scored from the next scan on.
4. **Budget and ledger.** The call goes through `llm.complete` with purpose
   `rule_proposal`; the workspace's budget and the `llm_requests` row behave as in spec 039.
   An unconfigured gateway sends nothing, stores nothing and answers 503.
5. **Visibility and the caller's role.** A workspace the caller does not see answers 404; a
   role below the route's minimum answers 403 `forbidden_role`; another workspace's proposals
   are never listed. The editor role is checked before the gateway call and again on the
   workspace that will hold the checks, after locking the asset so its connection cannot move
   before the commit: a table moved to another workspace while the model answered is refused
   (404 when the caller does not see it there, 403 when they may not edit it) and nothing is
   stored.
6. **No secrets, no raw values.** The prompt is built only by `services/llm.py`; the
   answer's unvalidated text is never stored, logged or returned; the reasoning is the only
   free text kept.

## Acceptance criteria

- [x] Migration 0019 creates `rule_proposals` with its trigger, row-level security, unique
      `check_id` and indexes; `downgrade` drops it; `alembic check` passes.
- [x] `POST …/proposals` stores a valid proposal as a `proposed` check with origin
      `suggested` and its reasoning, writes the `created` event and the `check.propose`
      audit entry; the model's source text is in no audit entry and no ledger row.
- [x] Skips: unknown column, non-proposable type (e.g. `sah.custom_sql`), bad params,
      an existing check (any status), a duplicate inside the same answer, more than 20
      entries, and a value check on a personal column (`personal_column`).
- [x] A non-JSON or wrongly shaped answer is 422 `unreadable_proposals` and stores no
      check; the ledger has the `ok` row.
- [x] Budget, configuration and failure mapping as in spec 039 (503, 429, 502), nothing
      stored on failure.
- [x] The prompt is the sanitized profile (no raw value, no existing check parameters).
- [x] Approving a proposed suggested check (`POST /api/checks/{id}/approve`) makes it run
      and score on the next scan with its stored parameters, even when the profile would
      generate a check with the same id; a retired suggested check stays out.
- [x] Role matrix: POST needs editor, GET viewer; another workspace's asset is 404.
- [x] `rule_proposals` is under forced row-level security (visible per workspace only).
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_proposals_unit.py`): `test_parse_answer_accepts_object_list_and_fences`,
`test_parse_answer_refuses_other_shapes`, `test_proposal_params_are_validated_per_type`,
`test_proposal_drops_unknown_columns_and_types`, `test_a_value_check_on_a_personal_column_is_skipped`,
`test_proposal_reasoning_is_bounded`.

Integration (`api/tests/test_proposals.py`, needs `SAHIFA_TEST_DATABASE_URL`):
`test_propose_stores_proposed_checks_with_reasoning`,
`test_propose_skips_bad_duplicate_and_extra_proposals`,
`test_unreadable_answer_stores_nothing_and_answers_422`,
`test_propose_respects_budget_and_configuration`,
`test_a_table_moved_during_the_call_is_refused`,
`test_approved_proposal_runs_and_scores_on_the_next_scan`,
`test_proposals_are_scoped_by_workspace`.

Core (`core/tests/test_lifecycle.py`): `test_suggested_check_is_kept_against_generated`.
`core/tests/test_eu_pack.py`: `test_a_suggested_value_check_on_a_personal_column_is_not_evaluated`.
`core/tests/test_contract.py`: `test_a_suggested_check_that_cannot_run_costs_only_itself`.
`api/tests/test_workspaces.py`: the move moves `rule_proposals` with the tree.
`api/tests/test_matrix.py`: both routes in `OPS`.

## Out of scope

- The evaluation set and the precision target for proposals: S9-3.
- Custom SQL or any generated SQL from the model: never proposable.
- A web page for proposals (the checks page of spec 007 already lists and approves proposed
  checks; the reasoning is read through the route): a later UI story.
- Proposing asset-level, cross-table or history-based checks, or check types whose
  parameters come from measured data.
- Re-running a proposal against an asset with retired checks of the same type and column:
  a retired check is never proposed again (skip `already_exists`).

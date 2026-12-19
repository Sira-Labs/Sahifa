# Spec 043 — Evaluation set and precision target for rule proposals

Sprint 9, story S9-3. Depends on: 040 (rule proposals), 039 (LLM gateway), 033 (how a scan
treats a saved check that cannot run). Packages: `api/` (`sahifa.evals`, one helper in
`services/proposals.py`), `Makefile`. No migration, no route, no `web/` change.

## Goal

Sahifa can say how good a model's rule proposals are, as one number: of the proposals it
would store for an editor, the share that are true rules of the data. The number is measured
in CI on a fixed evaluation set and has a target; anyone who runs Sahifa can measure their
own model against the same set with one command.

## User story

As the person who runs a Sahifa install, I want to know before I give editors the "propose
rules" button whether the model I configured proposes rules worth approving, and as a
maintainer I want CI to tell me when a change to the prompt, the validation or the scan makes
proposals worse.

## Interface

### The evaluation set

The synthetic shop (`sahifa_core.synth.write_shop`) in two twins of 600 rows, seed 11, written
for 2 Oct 2026: one clean, one with the planted faults. Its tables are those both twins have
(`customers`, `events`, `invoices`, `orders`, `products`). Nothing is labelled by hand.

### The judge (`sahifa.evals.proposals.judge`)

For each table the model is shown the profile of the **faulty** twin, as in real use: the
prompt is the route's (`llm.profile_messages` over `llm.asset_context`, task
`proposals.PROPOSE_TASK`), built from the twin's scan. Its answer is treated as the route
treats it: `parse_answer`, at most 20 entries, `validate` with the table's columns and
personal columns, and `already_exists` for a type and column the table already has after its
scan or that came earlier in the answer. Every draft that would be stored is run as a
`suggested`, `proposed` check on both twins:

| Verdict | Meaning |
|---|---|
| `correct` | it ran on the clean twin and no row failed |
| `wrong` | a clean row failed it, or it could not run on its column |
| a skip reason of spec 040 | the entry would not be stored; it is in neither count |

- **Precision** = correct / stored. With nothing stored there is no precision.
- **Caught** (reported, not part of the target): correct proposals that fail on the faulty
  twin, that is, true rules that found a planted fault.
- An answer that is not JSON of proposals (the route's 422) is listed as unreadable.

### The target

`TARGET = 0.8`: four of five stored proposals can be approved as they are. A result passes
when its precision is at least the target, every table of the set was answered and no
answer was unreadable.

### Recorded answers

`api/src/sahifa/evals/recorded/proposal_answers.json`: `{"model", "note", "answers": {table:
answer}}`, an answer being the text a model returned or the JSON it stands for. The shipped
file was **written for the set, not captured from a model**: answers in the shapes models
give, with the mistakes they make (a column the table lacks, a type that is not proposable, a
regular expression where a shape is asked, value checks on personal columns, a closed list
that is too short, a uniqueness that does not hold, rules the table already has, a Markdown
fence, a bare array). It pins the pipeline. How good a model is, is what `--live` measures.

### Command

`python -m sahifa.evals.proposals [--answers FILE | --live [--record FILE]] [--json]`, also
`make eval-proposals` (`ARGS="--live"`).

- Without arguments: judges the recorded answers.
- `--answers FILE`: judges a file of the same shape.
- `--live`: asks the gateway of `SAHIFA_LLM_BASE_URL` and `SAHIFA_LLM_MODEL` (spec 039), one
  request per table; `--record FILE` writes what it answered as an answers file.
- Output: a sentence with the precision, the target and the counts, then one table row per
  entry; `--json` prints the same as JSON.
- Exit code 0 when the result passes, 1 when it does not, 2 when the answers could not be
  had (gateway not configured or unreachable, unreadable file).

## Behaviour

1. The twins are written to a temporary directory and removed afterwards; the metadata
   database is not touched and need not exist.
2. A proposal that cannot run on its column (a date check on text) is `wrong`, with no count
   of failing rows. The scan lists it as unevaluated and it costs only itself (spec 040).
3. A value check on a personal column never reaches the judge: it is skipped as
   `personal_column`, as the route skips it.
4. A live run sends only what the route sends: Sahifa's instructions and the sanitized
   profile with masked examples of a synthetic table. Its requests are the operator's own:
   they are in no workspace's ledger and count against no workspace's budget. The key is
   only the `Authorization` header; neither prompt nor answer is logged.
5. A table of the set without an answer is listed as unanswered and the result does not
   pass: a part of the set is not the set. An answer for a table the set does not have (a
   misspelt name) stops the command with exit code 2.
6. `--live --record` writes the answers it got even when a later table fails (they were
   paid for) and checks before the first request that the file can be written. Settings
   that do not validate are reported by field name only: a rejected value can be a URL with
   a password in it.
7. `services/proposals.personal_columns` is the one place that says which columns of a table
   are personal for a proposal; the route and the judge both use it.

## Acceptance criteria

- [x] CI measures the precision of the recorded answers and fails below the target
      (`test_the_recorded_answers_meet_the_precision_target`, in the `python api` job).
- [x] The judge decides by the clean data: a true rule is `correct`, a rule a clean row
      fails or that cannot run is `wrong`, a skipped entry is in neither count.
- [x] The set's deliberate mistakes are each judged as what they are.
- [x] A correct rule that fails on the faulty twin is counted as a catch.
- [x] Nothing stored gives no precision and does not pass; an unreadable answer does not
      pass.
- [x] The prompt is the route's and holds no raw personal value of the twin.
- [x] The command judges the recorded set, a given file and a live gateway (faked in the
      test), records live answers, and exits 0, 1 or 2 as specified.
- [x] `make lint` and `make test` pass.

## Test cases

`api/tests/test_proposal_eval.py` (no database, no network):
`test_the_recorded_answers_meet_the_precision_target`,
`test_a_stored_proposal_is_judged_by_the_clean_data`,
`test_a_correct_proposal_that_finds_a_planted_fault_is_counted_as_a_catch`,
`test_nothing_stored_is_no_precision_and_an_unreadable_answer_fails`,
`test_the_prompt_is_the_routes_prompt_and_holds_no_raw_personal_value`,
`test_the_command_judges_the_recorded_set`,
`test_live_asks_the_gateway_once_per_table_and_records_the_answers`,
`test_the_recorded_answers_ship_with_the_package`.

## Out of scope

- A recorded answer set captured from a real model: it needs a model and a key. Whoever has
  one runs `make eval-proposals ARGS="--live --record FILE"`; a later run can ship such a file
  next to the authored one.
- Recall (which true rules a model did not propose) and a ranking of models.
- Whether a correct rule is *useful*. "No clean row fails" also holds for a rule that says
  little (a range from 1 to a billion on a key); the catch count is the only hint.
- More tables (the SAP and European samples) and a larger shop: the set grows by adding
  tables to the twins.
- Showing the precision in the console.

# Spec 028 — Schema drift against the locked baseline

Sprint 5, the first of the two checks left over from story S5-3 (check 24,
`sah.schema_drift`). Depends on: spec 003 (check contract), spec 007 and ADR-0005 (baselines
are proposed, then locked), spec 014 (accuracy benchmark, drift twin), ADR-0016. Packages:
`core/`, `api/` (a test), `docs/`.

Status: written and implemented by the nightly run of 30 November 2026 (ADR-0016).

## Goal

A table whose columns change breaks what reads it: a dropped column fails a report, a renamed
one silently empties a join, a number that became text sorts wrongly. Once the owner has
locked a table's schema baseline, every later scan says which columns are gone, which are new
and which have another type.

## User story

As a data owner, I lock the schema of `products` and learn from the next scan that `currency`
is gone and `currency_code` is new, before the price report that reads `currency` runs.

## Interface

Check `sah.schema_drift`:

| | |
|---|---|
| Dimension, level, kind | consistency, asset, baseline (proposed until locked) |
| Severity | high |
| Evaluation | profile (no query of its own) |
| Applies to | every table with at least one column |
| Key | `sah.schema_drift:<asset>:` (one per table) |
| Parameters | `{"columns": [{"name", "type"}, …]}`: the columns in the table's order, with the type the source reports |
| Measured (in the result's parameters) | `{"removed", "retyped", "added"}`: counts |

No new route, table or setting.

## Behaviour

1. **Baseline.** Each scan proposes the check with the table's columns and types as it read
   them. While proposed (or approved but not locked), each scan replaces the parameters (spec
   007), so the check compares the table with itself and passes. Locked, the parameters stay.
2. **Comparison.** By column name: a baseline column that is missing now is *removed*; one
   present under the same name with another type is *of another type*; a column the baseline
   does not have is *new*. A rename shows as one removed and one new: a scan cannot know it
   was a rename. The order of the columns is not compared; nothing that reads by name
   depends on it.
3. **Types** are compared as the source reports them (`physical_type`), so widening a
   `varchar(50)` to `varchar(100)` in a database that reports the length is a change, and for
   files the type is the one inferred from the values: a number column that now holds text is
   reported here as well as by type conformance.
4. **Counts.** `evaluated` is the number of columns in baseline and table together, `failed`
   the number that differ. Each difference is an example: `removed: currency (VARCHAR)`,
   `type: payload_size BIGINT → VARCHAR`, `added: currency_code (VARCHAR)`, removed first.
   Up to 50 are kept (other checks keep five examples, as a sample); the counts are complete.
5. **Explanation.** "The schema of products changed against its baseline: 1 removed, 1 new (2
   of 7 columns)." A passing check says how many columns match.
6. **Other checks on a changed column** behave as before: a saved check whose column is gone
   is listed as unevaluated (spec 007), which this finding now explains.

### Decisions

- **A baseline in the check's parameters, no history handed in.** The catalogue lists the
  check under "history", and `TASKS.md` expected it to need earlier scans' columns. It does
  not: the reference a person approved is exactly what the baseline lifecycle keeps, as for
  distribution shift (spec 026). A comparison with the previous scan would report a change
  once and accept it without anyone deciding.
- **High, consistency**, as the catalogue has it: a schema change is rarely an accident of
  the data and usually breaks a consumer.
- **No rename detection** (same type, similar values): a guess presented as a fact. Two lines
  next to each other say enough.
- **The drift twin renames `products.currency`** to `currency_code`: a column no other fault
  of the twin uses.

## Acceptance criteria

- [x] Every table gets one proposed schema check with its columns; none is scored.
- [x] On the drift twin against the clean twin's locked baselines, `products` has a finding
      with one removed and one new column; no other table has one.
- [x] A column of another type is reported with both types; the same schema, another column
      order and a sampled read stay silent.
- [x] Through the API: propose, lock, rename a column, finding for the table; the stored
      baseline is unchanged.
- [x] The accuracy benchmark's small run detects the fault in every seed and reports nothing
      unexpected; `make lint` and `make test` pass.

## Test cases

Core (`core/tests/test_schema_drift.py`): `test_changes_are_listed_removed_then_retyped_then_added`,
`test_proposed_once_per_table_with_its_columns`, `test_renamed_column_is_reported_as_gone_and_new`,
`test_another_type_is_reported`, `test_same_schema_and_another_column_order_stay_silent`,
`test_every_difference_is_kept_as_an_example`.
Benchmark (`core/tests/test_accuracy.py`): the fault is recounted from the files' headers;
`test_every_check_has_a_fault`, `test_benchmark_small_run`.
API (`api/tests/test_checks.py`): `test_locked_schema_baseline_reports_a_renamed_column`.

## Out of scope

- Check 29 (`sah.volume_trend`): rows per day against a seasonal baseline; open in `TASKS.md`.
- Tables that appear or disappear in a source: a scan lists what it found; a check for the
  set of tables would be a store-level check, which the catalogue does not have yet.
- Constraints, keys and nullability as part of the schema.

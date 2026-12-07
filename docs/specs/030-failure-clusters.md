# Spec 030 — Where a finding's failing rows cluster

Sprint 6, story S6-1. Depends on: spec 003 (check contract), spec 013 (query budget per
asset), ADR-0006 (sources are only read), ADR-0016. Packages: `core/`, `docs/`.

Status: written and implemented by the nightly run of 7 December 2026 (ADR-0016).

## Goal

A finding says how many rows fail. The next question is always where they come from. When
the failing rows of a check lie mostly in the rows with one value of another column, the
finding says so: "100 % of the failing rows (10 of 10) have country = FR; rows with it fail
6.8 times as often as the table as a whole." When they are spread like the rows are, it says
nothing.

## User story

As a data engineer, I read that the invalid IBANs are almost all French customers', and go to
the import that handles French bank details instead of reading the list of failing rows.

## Interface

### Core

- `sahifa_core.explain`: `Segment(column, value, failed, rows)`, `cluster(segments)` (the
  segment of one column that explains the failing rows, or None), `clearest(clusters)`,
  `binomial_tail(k, n, p)`. Marks: `MIN_SUPPORT = 0.5`, `MIN_LIFT = 2.0`, `MIN_FAILED = 5`,
  `ALPHA = 0.001`.
- `CheckResult.explanation` and `Finding.explanation` (optional): `column`, `value` (null for
  rows without a value), `failed_in_segment`, `failed`, `rows_in_segment`, `rows`, `support`,
  `lift`, `text`.
- `Check.failing_values(spec, values)`: for a check evaluated on grouped values, the values
  that fail.

The report gains the optional field; nothing else changes. Showing it in the finding view,
the stored findings and the API is S6-2.

## Behaviour

1. **Which findings.** After an asset's checks are evaluated, the scan looks at its findings
   (checks that score and fail), the most severe first, at most 10 per asset, whose failing
   rows can be found again in one pass over the sample: checks evaluated in SQL with a row
   predicate (missing values among them), and checks evaluated on grouped values that can
   name their failing values, when there are at most 500 distinct ones. With more, or when
   the values were read only in part, there is no explanation: a part of the failing values
   is the part that sorts first, and a segment that goes with the spelling would be named as
   the cause.
2. **Which segments.** The asset's columns with 2 to 20 distinct values, all known to the
   profile, text, integer or boolean, not personal data; the 8 with the fewest values. A check
   is not split by its own column.
3. **Counting.** One query per segment column, for all the asset's findings together: per
   value of the column, the rows each check evaluated and the rows that failed, on the same
   sample the checks ran on. An asset without findings to explain runs no query.
4. **The rule.** A segment explains a finding when it has at least 5 failing rows, at least
   half of all the failing rows (support), a failure rate at least twice the table's (lift),
   and more failing rows than chance puts there: the probability of that many or more, if the
   failing rows fell over the segments like all rows do, is below one in a thousand divided
   by the number of segments of the column.
5. **One explanation.** Per column the segment with the largest support; over the columns
   again the largest support, then the largest lift. Rows without a value in the segment
   column are a segment like any other ("no value").
   The segments of a column must add up to the failing rows the check counted; when they do
   not (the source changed between the two statements, which share no snapshot), that
   column explains nothing for that finding.
   A query that fails or runs into the statement timeout costs the explanations of that
   column and is logged (`scan.explanation_skipped`); the asset's checks and findings stand.
6. **The sentence** names the share and the counts, the column and the value, and both
   failure rates. The value is shown as it is: segment columns are not personal data.

### Decisions

- **One attribute at a time.** MacroBase DIFF also searches combinations (country = FR and
  channel = import). One column is one grouped query; pairs are a query per pair of columns,
  and their sentences are harder to read. Left for the day single columns explain too little.
- **Support first.** Data X-Ray prefers the fewest features that cover the errors. Naming
  the one segment with most of the failing rows is that preference with one feature; a
  segment with a huge lift and a tenth of the failures explains a tenth.
- **Significance as a guard, effect sizes to decide,** as in spec 026: with a million rows
  every difference is significant, and with ten failing rows a large lift is common by chance.
- **On the sample, with the counts of the sample.** The explanation describes the same rows
  the check judged. It costs at most 8 queries for an asset that has findings.
- **Not explained:** checks counted another way than row by row (duplicate rows), checks with
  a query of their own (foreign keys, uniqueness: their failure test is a subquery that would
  run per row here), and checks on the profile (freshness, the baselines of sprint 5).
- **An independent review before the merge** found four faults in the first version, all
  fixed: a wrong explanation from the first 500 of more failing values, a failing explanation
  query discarding the asset's results, missing values left unexplained, and a probability
  that took seconds on very large counts.
- **The faulty shop gets two faults that come from one place**: the customers with a broken
  IBAN are French, and the orders shipped before they were ordered are cancelled. Both are
  set after every random draw, so the other faults stay on the rows they were on.

## Acceptance criteria

- [x] In the faulty shop the invalid IBANs are explained by `country = FR` and the orders
      shipped before ordered by `status = cancelled`, each with its counts, support and lift;
      no other finding has an explanation, and the clean shop has none.
- [x] The rule: a segment with most failures and a higher rate explains; failures spread
      like the rows, fewer than five failing rows, a single segment, and a lift that chance
      produces do not.
- [x] A cluster is found through a sample, under a column name and a value that would break
      naive SQL, and for a check evaluated on values whose failing value holds a quote.
- [x] Missing values are explained; more than 500 distinct failing values get no
      explanation; a failing explanation query leaves the asset's findings as they were.
- [x] DuckDB and Postgres name the same segments with the same counts.
- [x] A scan without findings runs no more queries than before; `make lint` and `make test`
      pass.

## Test cases

Core (`core/tests/test_explain.py`): `test_binomial_tail`,
`test_a_segment_with_most_failures_and_a_higher_rate_explains`,
`test_failures_spread_like_the_rows_explain_nothing`, `test_too_little_evidence_explains_nothing`,
`test_a_segment_without_a_value_can_explain`, `test_the_clearest_of_several_columns_is_named`,
`test_the_faulty_shop_names_where_two_faults_come_from`, `test_the_clean_shop_explains_nothing`,
`test_only_findings_cost_queries`, `test_a_cluster_in_a_sample_and_under_hostile_names`,
`test_a_python_checks_failing_values_are_found_again`, `test_missing_values_are_explained`,
`test_more_failing_values_than_are_looked_up_get_no_explanation`,
`test_a_failing_explanation_query_costs_only_the_explanation`,
`test_counts_that_differ_from_the_checks_get_no_explanation`.
Postgres (`core/tests/test_postgres.py`): `test_failures_cluster_alike`.

## Out of scope

- The explanation in the finding view, the stored findings and the API: S6-2.
- Combinations of columns; numeric and date columns as segments (ranges, "since date Y").
- Explanations for foreign-key, uniqueness and baseline findings.

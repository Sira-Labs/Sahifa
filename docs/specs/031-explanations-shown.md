# Spec 031 — The explanation where findings are read

Sprint 6, story S6-2. Depends on: spec 030 (where failing rows cluster), spec 009 (findings
across scans, occurrences with their evidence), spec 004 (findings of a scan), ADR-0016.
Packages: `api/`, `web/`, `core/` (the command line's summary), `docs/`.

Status: written and implemented by the nightly run of 9 December 2026 (ADR-0016).

## Goal

Spec 030 put the explanation into the scan report. This spec carries it to every place a
finding is read: the findings of a scan, the finding across scans with each of its
occurrences, the routes behind them, and the summary the command line prints. Each shows the
segment with its support (the share of the failing rows in it) and its lift (how much more
often its rows fail than the table's).

## User story

As a data engineer, I open a finding and read under its summary that 92 % of the failing rows
have `country = FR` and that those rows fail six times as often as the table, without opening
the report's JSON.

## Interface

### API

`explanation` (object or null) on:

| Route | Where |
|---|---|
| `GET /api/scans/{id}/findings` | each item |
| `GET /api/findings`, `GET /api/findings/{id}` | `latest.explanation` |
| `GET /api/findings/{id}` | each of `occurrences_list` |
| `GET /api/scans/{id}/report` | each finding and check result, since spec 030 |

Fields: `column`, `value` (null for the rows without a value), `value_truncated` (the scan
kept the first 200 characters of a longer value), `failed_in_segment`, `failed`,
`rows_in_segment`, `rows`, `support`, `lift`, `text`. Stored in the occurrence's `evidence`
under `explanation`, when the scan found one. No migration.

### Web

`ExplanationNote`, on the scan's finding card, the stored finding card and each occurrence in
its history: the heading "Where the failing rows are", the sentence "92.0 % of the failing
rows have `country = FR`.", and two facts: **Support** "92.0 % · 23 of 25 failing rows" and
**Lift** "6.1× · 15.3 % of these rows fail, 2.5 % of all".

### Command line

`sahifa scan` prints the explanation's sentence on a line of its own under its finding.

## Behaviour

1. **Stored with the occurrence.** A scan's finding that carries an explanation stores it in
   the occurrence's evidence, as the examples and the SQL are. A finding without one stores
   nothing; the routes answer `null`.
2. **Each occurrence has its own.** A finding across scans shows the explanation of its
   latest occurrence on the card and each occurrence's own in the history: the cluster of
   last week's failing rows need not be this week's.
3. **Older occurrences** (from before this change) have none and show none. A stored object
   that is not a whole explanation (a field missing or of another type, a count of zero
   where there must be rows) is treated as none on every route: nothing is shown in part,
   and no stored row can fail the route that lists it.
4. **Rendering.** The value is text from a column that is not personal data (spec 030); it is
   rendered as text, never as HTML, and breaks anywhere so a long value does not widen the
   card. Lift has one decimal below ten and none from ten on.
   The scan keeps the first 200 characters of a segment's value; its sentence shows the
   value without line breaks and control characters, marks a value that was cut with "…" (as the page does, from `value_truncated`),
   and names empty text as such.
5. **Access** is the finding's: whoever may read the finding reads its explanation. Evidence
   is not logged (spec 009), and the explanation is part of it.

### Decisions

- **In the evidence, not in columns of its own.** It belongs to one occurrence, is read with
  it and never filtered by; a JSON field needs no migration and old rows simply lack it.
- **Facts rebuilt from the numbers, not the stored sentence.** The page formats numbers as
  everywhere else and can set the value apart; the sentence stays in the API for the command
  line and for whoever reads the JSON.
- **No filter "findings with an explanation"** and nothing in the lists' rows: it is a detail
  of one finding.

## Acceptance criteria

- [x] Through the API, the faulty shop's IBAN finding has the explanation `country = FR` with
      its counts on the scan's findings, on the stored finding's `latest` and on its
      occurrence; a finding whose failing rows are spread has `null`.
- [x] An occurrence without a stored explanation, or with one that lacks a field, answers
      `null` on all three routes.
- [x] The web shows segment, support and lift on a scan's finding, on a stored finding and on
      the occurrence that has one; nothing where there is none; a value with markup is text.
- [x] `sahifa scan` prints the sentence under its finding.
- [x] `make lint` and `make test` pass.

## Test cases

API (`api/tests/test_explanations.py`): `test_the_explanation_is_stored_with_the_occurrence_when_there_is_one`,
`test_a_stored_explanation_that_is_not_whole_is_left_out`,
`test_a_stored_explanation_of_the_wrong_kind_is_left_out`, `test_explanations_through_the_api`.
Web (`web/src/__tests__/Explanation.test.tsx`): the lift's format, the note's sentence and
facts, the segment without a value and a value with markup, nothing without an explanation,
both shapes of a finding row, the scan's findings page, the stored finding with its history.
Core (`core/tests/test_cli.py`): `test_pretty_names_where_failing_rows_cluster`;
(`core/tests/test_explain.py`): `test_a_long_or_unprintable_value_is_kept_short_and_on_one_line`.

## Out of scope

- Explanations for more kinds of findings and for combinations of columns: spec 030 lists them.
- A link from the explanation to the rows of the segment.

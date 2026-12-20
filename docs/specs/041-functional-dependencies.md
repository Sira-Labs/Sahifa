# Spec 041 — Approximate functional dependencies (check 22)

Sprint 10, story S10-1. Depends on: spec 007 (check lifecycle), spec 014 (accuracy benchmark).
Packages: `core`.

## Goal

A scan of a table proposes the approximate functional dependencies it mines from the table's
own rows, ranked by how well they hold (`sah.functional_dependency`, check 22). A dependency a
person keeps (locked) reports the rows that break it as a finding.

## User story

As a data owner, I want Sahifa to tell me which columns of my table determine which other
columns (like `city → country`), with the rows that disagree, so I can confirm the rule or
find the load that broke it.

## Interface

Nothing outside the existing scan report: check `sah.functional_dependency`, dimension
`consistency`, level `asset`, kind `baseline`, severity `medium`, evaluation `sql`, release
`R3`.

- Spec id: `sah.functional_dependency:<asset label>:<det,dep>`.
- `columns`: the determinant columns followed by the dependent column. A contract imports a
  dependency only when its `columns` are exactly the determinant columns followed by the
  dependent, in that order; the unknown-column and personal-column rules of spec 033 then
  apply to those names, never to a different list the rule may carry.
- `params`: `{"determinant": ["city"], "dependent": "country", "confidence": 0.99}` (rounded
  to four places, measured on the search sample).
- The scan's first evaluation of a proposal carries the exact `evaluated` (rows that carry the
  dependency: no null in any of its columns) and `failed` (rows whose non-null dependent value
  is not the most frequent dependent value of their determinant group; ties keep the
  lexicographically first value, in the evaluation as in the search). A proposed check does
  not score.
- One table proposes at most five dependencies, strongest first.

## Behaviour

1. **Columns the search may use** (`sahifa_core.functional.dependency_columns`): a column is
   eligible when its profile has 2 to 500 distinct values on at least 30 non-null rows, is
   not unique (`distinct < non_null`), and is not personal — neither by name
   (`europe.is_personal_column`: VAT or national identification number) nor by inferred
   semantic type (`semantics.PERSONAL`: email, IBAN, phone). At most 8 columns are used,
   ordered by (distinct values, name), so a wide table is searched on its coarsest columns
   and the choice does not depend on column order.
2. **Sample.** When at least two columns are eligible, the scan reads
   `SELECT <columns> FROM <table> LIMIT 1000` (the table as the scan sees it; the first rows
   the source returns, no ORDER BY, so a fixed table or file is reproducible and a replanned
   table may return other rows). A source that cannot run this query fails the scan like the
   profile it already read; the query is the table's normal read, no new engine is needed.
3. **Candidate search** (`sahifa_core.functional.discover`) is HyFD-style: determinants of one
   column, then of two columns, are built from the sample's rows. A determinant must repeat
   (its distinct values are at most half the rows counted), have at least two distinct values,
   and a dependent must have at least two distinct values. Rows with a null in a determinant
   column or in the dependent are outside the candidate (null equals nothing). A row breaks a
   candidate when its dependent value is not the most frequent dependent value of its
   determinant group (G1 error: the rows to drop to satisfy the dependency); ties keep the
   lexicographically first value. A candidate is kept when the rows breaking it are at most
   2 % of the rows it applies to, and at least 30 rows apply. A two-column determinant is
   skipped for a dependent already determined by one of its columns. Wider determinants are
   out of scope.
4. **Ranking.** Kept candidates are ordered by confidence (1 − breaking rows / rows, higher
   first), then by fewer determinant columns, then by fewer breaking rows, then by column
   names; the first five become proposals, in that order.
5. **Evaluation** (locked or proposed) counts in a query of its own: rows where all its
   columns are non-null (`evaluated`), and the rows that do not carry their determinant
   group's most frequent dependent value (`failed`; a tie keeps the lexicographically first
   value). A locked dependency fails (finding) when any row breaks it (`max_fail_ratio` 0).
6. **Examples** of a failing check: one per (determinant → dependent) pair breaking the rule,
   most frequent first, at most five: the determinant's value (its values joined with `", "`
   when the determinant has two columns), an arrow and one of the differing dependent values.
   Values of a personal column are not proposed at all (step 1),
   and an example is masked when the result's columns include one the scan considers personal.
7. Unchanged checks: the accuracy benchmark leaves this check out (`generated = False`, like
   `sah.custom_sql`): mined proposals are ranked against each other and the benchmark's shop
   has no single fault of this type to plant. `test_functional_dependency.py` holds the
   planted-dependency test instead.
8. A contract exports a scoring (locked or active) dependency like any table rule naming its
   columns (`SHAPE` "columns", 2 or 3 columns); `contract.PARAMS` holds its three parameters.
   Importing one names no personal column (as for value checks); the rest round-trips as a
   manual check.
9. The shop's customers now carry a planted dependency: `city → country` (Wien → AT,
   Zürich → CH, the German cities → DE). The broken-IBAN fault of the faulty shop still sets
   those customers' country to FR, which is the row set that breaks it. The random draw of
   the former country column is kept in the same order, so every other value of the shop is
   unchanged.

## Acceptance criteria

- [x] A scan of the clean shop's `customers` proposes `city → country` as its strongest
      dependency, with confidence 1.0; no other `customers` dependency ranks above it.
- [x] A scan of the faulty shop proposes `city → country` (about 1 % of its rows break it) and
      does not score it; after it is locked, the next scan reports the breaking customers as a
      finding with examples `city → country` pairs.
- [x] A locked `city → country` on the clean shop has no finding.
- [x] A table with fewer than 30 rows, unique columns, or constant columns proposes nothing.
- [x] A personal column (e.g. `steuer_id`, `email`) is never a determinant or dependent.
- [x] Null determinant or dependent values are outside the count, not violations.
- [x] At most five proposals per table, ordered by confidence.
- [x] A two-column determinant is found, proposed as `["a", "b", "c"]` with `determinant: ["a",
      "b"]`, locked and evaluated (`evaluated`/`failed`, example `"a0, b0 → cX"`), and imports
      through a contract.

## Test cases

Unit (`core/tests/test_functional_dependency.py`): `discover` on small in-memory rows —
ranking, minimality (a pair whose column alone determines the dependent is skipped),
two-column determinants (found, and ranked after a one-column determinant of equal
confidence), 2 % violation threshold, null handling, repeat and distinct rules;
`dependency_columns` — eligibility, ordering, cap. Integration (`core/tests`): scans of
`shop_tables` (clean, faulty, drift) and of tables with a two-column determinant or seven
dependencies — proposal order and cap, locking and findings, examples, nothing on a table
without eligible columns; the contract round trip of a two-column dependency.

## Out of scope

- Determinants of three or more columns, and exact discovery (HyFD's PLI validation): a later
  story if the need shows.
- Approving a proposal from the API or the web console: the generic check routes already
  accept a proposed baseline; a dedicated view is not part of this story.
- Entity resolution (S10-2, spec 042).

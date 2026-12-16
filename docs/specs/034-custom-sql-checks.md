# Spec 034 — Custom checks

Sprint 8, story S8-1. Depends on: 007 (check lifecycle), 030 (failure clusters), 033 (manual
checks in scans), ADR-0005, ADR-0006, ADR-0018. Packages: `core/`, `api/`, `web/`.

## Goal

A person writes a rule of their own for a table: a condition that is true for a failing row.
The rule is a check like any other. It scores, becomes a finding, says where its failing rows
cluster, has a history of versions, and is locked and retired like a generated check. The text
a person typed never reaches a source: Sahifa parses it, accepts only what is on a list, and
sends SQL it renders itself (ADR-0018).

## User story

As a data steward, I write the rule my domain has and no profile shows ("a paid order has a
shipping date", "every order belongs to a customer of the same country") so that Sahifa
watches it with every scan.

## Interface

### The condition

What would follow `WHERE` to select the failing rows of the table, at most 2,000 characters.

- Columns of the table by name, bare or as `s.column` (`s` is the row under test). An unquoted
  name matches whatever its capitals; a name in "double quotes" matches exactly.
- Values: numbers, text in single quotes, `TRUE`, `FALSE`, `NULL`, `CURRENT_DATE`,
  `CURRENT_TIMESTAMP`, `INTERVAL '30 days'`.
- Logic and comparison: `AND`, `OR`, `NOT`, brackets, `=`, `<>`, `<`, `<=`, `>`, `>=`,
  `IS [NOT] NULL`, `IS [NOT] DISTINCT FROM`, `BETWEEN`, `IN (…)`, `LIKE`, `ILIKE`, a regular
  expression match (`~` on Postgres, `regexp_matches` on DuckDB), `CASE`.
- Arithmetic: `+ - * / %`, `abs`, `round`, `floor`, `ceil`, `sign`, `greatest`, `least`.
- Text: `lower`, `upper`, `length`, `trim`, `ltrim`, `rtrim`, `substring`, `left`, `right`,
  `position`, `starts_with`, `||`, `concat`, `coalesce`, `nullif`.
- Types and dates: `CAST` (and `TRY_CAST` on DuckDB) to text, whole and decimal numbers, boolean, date,
  time and timestamp; `EXTRACT`, `date_trunc`.
- Other tables of the same source, by the name the source lists them under (with the schema
  where two schemas have the name): `EXISTS (SELECT …)`, `IN (SELECT …)` and a `SELECT` in
  brackets as a value, with `FROM`, `JOIN … ON/USING`, `WHERE`, `GROUP BY`, `HAVING`,
  `DISTINCT`, `count`, `sum`, `avg`, `min`, `max`.

Everything else is refused with a sentence that names it: any other function, a statement,
`UNION`, `WITH`, window functions, `ORDER BY`, `LIMIT`, a `SELECT` after `FROM`, a file or a
table that is not an asset of the source, parameters, any other type. `replace` is not on the
list: nested, it grows a value without bound. `count`, `sum` and the like stand only inside a
`SELECT` in brackets; the condition itself is about one row.

A table read in a `SELECT` may be given another name (`customers c`). Sahifa binds every
column to its table as SQL does (the innermost `SELECT` that has it, else the row under
test), then writes aliases of its own (`t1`, `t2`) and qualifies every column with them, so
that no name is left for an engine to bind in its own way. Typed aliases are compared without
regard to capitals, are at most 63 characters, and cannot be `s`. A column that two tables of
one `SELECT` have is written with its table's name.

A column the scan recognises as personal data passes only in these uses: `IS [NOT] NULL`
directly on it, `length(column)`, a comparison whose two sides are columns (in brackets, or
in `lower`/`upper`), `column IN (SELECT column …)`, `count` and `GROUP BY`. Anything else is
refused: a fixed value could hide in it, and the count of failing rows would then say whether
that value is in the data.

### Core

- `sahifa_core.custom_sql.compile_condition(text, dialect, asset, tables) -> Compiled(sql,
  columns, tables)`; raises `UsageError` (`PersonalColumnError` for the rule above).
- Check type `sah.custom_sql` (catalogue 30): never generated, origin `manual`, parameters
  `{"name", "sql"}`, key `sah.custom_sql:<asset label>:<name>`, `column` (optional) the column
  whose values are shown as examples, `columns` the columns of the table the condition reads.
- Evaluated rows: every row of the sample. Failing rows: those for which the condition is
  true (`NULL` is not a failure).

### API

- `POST /api/assets/{asset_id}/checks`, editor. Body `{"name", "sql", "column": null,
  "dimension": "validity", "severity": "medium", "max_fail_ratio": 0}`. `201` with the check
  (status `active`, origin `manual`, version 1, a `created` event by the person).
- `PATCH /api/checks/{check_id}`, editor. Body `{"version", "sql"?, "column"?, "dimension"?,
  "severity"?, "max_fail_ratio"?}`. `200` with the check, version + 1 and an `edited` event
  with the parameters before and after.
- `CheckOut.title` and a finding's check title are the rule's name.
- Check events gain the action `edited` (migration `0016`).
- Audit actions `check.create` and `check.edit`.

### Web

The checks panel of a table has "Add a custom rule" for editors and owners: name, condition,
example column, dimension, severity, tolerance. A custom rule shows its condition and an
"Edit" button. A refusal is shown under the condition in the API's words.

## Behaviour

1. Create: the name is 1 to 80 characters on one line, without control or formatting
   characters; a second rule of that name on the table is `409` (`name_taken`). A table has
   at most 25 custom rules that are not retired (`422`). The condition is compiled against the columns the last scan stored
   for the tables of the connection, in the dialect of the connection (`postgres`, otherwise
   DuckDB). A refusal is `422` with the reason. `column`, when given, is a column of the
   table (`422`). `max_fail_ratio` is 0 to 1, `dimension` and `severity` are the known ones.
   A viewer gets `403`, an unknown asset `404`.
2. Edit: only a `sah.custom_sql` check (`422` otherwise), not a retired one (`409`
   `invalid_transition`; restore it first). A stale `version` is `409` (`stale_version`). The
   name does not change (it is the check's key). A body that changes nothing is `200` without
   a new version.
3. Scan: the stored text is compiled again against the columns the scan sees and the SQL
   Sahifa rendered is counted with the table's other checks, in the read-only session and
   within its statement timeout (ADR-0006). On a sample the count is scaled to the table.
   Each custom rule is counted in a statement of its own, so that it cannot cost the
   table's other checks their query. DuckDB (files, uploads, `.duckdb`) has no statement
   timeout of its own: Sahifa interrupts a custom rule's statement that runs longer than
   `SAHIFA_STATEMENT_TIMEOUT_S` (DuckDB stops at its next checkpoint, which can be seconds
   later). Other statements are read as before.
4. A condition that no longer compiles or that the source refuses (a column or table is gone,
   a text is compared with a number, the timeout) is listed as unevaluated with the reason
   `cannot_run`; one that now compares a personal column with a fixed value with
   `personal_column`; a column of `columns` that is gone with `column_missing`. The table's
   other checks keep their results.
5. A failing custom rule is a finding with its summary ("12 of 600 rows of customers fail the
   custom rule “An address to write to” (2.0 %)."), the SQL that counted it and, with an
   example column, up to five example values (masked when the column is personal). Its
   failing rows are explained by segment like those of a generated check (spec 030).
6. Lifecycle: `lock`, `unlock`, `retire` and `restore` as for any check. A scan never changes
   its parameters.
7. Contracts (spec 033): an exported contract shows a custom rule as a `custom` rule of the
   engine `sahifa` under its name. An import lists such a rule as skipped ("a custom rule is
   not imported from a contract; write it in Sahifa"): a contract does not say which source
   and dialect its condition is for.

## Acceptance criteria

- [x] A condition is accepted only when every construct in it is on the list; the refusal
      names what is not (`test_what_is_not_on_the_list_is_refused`, both dialects).
- [x] The SQL sent is rendered by Sahifa with every identifier quoted; the typed text is not
      in any statement (`test_the_stored_text_never_reaches_the_source`).
- [x] Tables resolve to assets of the source only; files, catalogs and table functions are
      refused.
- [x] A personal column is not compared with a fixed value, at creation and at scan time.
- [x] Custom rules fire on the faulty shop and are silent on the clean shop; the same rules
      count the same rows on Postgres and DuckDB.
- [x] A custom finding scores, has summary, SQL, examples (masked when personal) and a
      segment explanation; a sampled count is scaled.
- [x] A rule that cannot run costs only itself; one that runs too long is stopped, on
      DuckDB sources too (`test_a_condition_that_runs_too_long_is_stopped_on_files_too`).
- [x] Create and edit through the API with roles, versions, events and audit entries; a scan
      runs the created rule and keeps its parameters.
- [x] The web panel creates and edits a custom rule and shows a refusal.

## Test cases

Unit (`core/tests/test_custom_sql.py`): the list (`test_every_construct_on_the_list_survives_both_engines`),
refusals, table and column resolution, the personal-column rule, fault and clean shop,
sampling, the explanation, `cannot_run`, the text never sent. `core/tests/test_postgres.py`:
`test_custom_checks_count_the_same_as_on_duckdb`, `test_every_construct_on_the_list_runs_on_postgres`. `core/tests/test_contract.py`:
`test_a_custom_rule_is_shown_in_a_contract_and_not_imported_from_one`.

Integration (`api/tests/test_custom_checks.py`): create (201, event, audit), refusals (422),
duplicate name (409), viewer (403), edit (version, event, stale version, other type, retired),
a scan that runs the rule and reports its finding under the rule's name; role matrix entries.

Web (`web/src/__tests__/CustomRule.test.tsx`): the form posts, a refusal is shown, edit sends
the version, a viewer's buttons are disabled.

## Out of scope

- A whole query that returns failing rows (`SELECT … FROM …` as the rule): ADR-0018 explains
  why the rule is a condition; cross-table rules are written with `EXISTS`.
- Running a rule on demand before the next scan, and showing the source's own error for a
  rule that cannot run (its text can hold values from the data): a later story.
- Custom rules from the command line and from contracts (ODCS `sql` rules): with a source
  named in the contract, later.
- Snowflake and BigQuery dialects: with their connectors (S7-1, S7-2).
- Closing the DuckDB session to files it was not opened for (`allowed_directories`, a locked
  configuration) as a second barrier behind the list: a later story; the views a scan reads
  are files themselves.
- "Compare with another column" stays possible for personal columns. Whoever can write a
  chosen value into another column of the source can use it as a fixed value.

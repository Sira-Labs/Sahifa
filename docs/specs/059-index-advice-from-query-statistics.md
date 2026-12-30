# Spec 059 — Index advice from the query statistics

Sprint 11, follow-up of story S11-2, opened by ADR-0022 (decision 5). Depends on: spec 045
(the store health report), spec 058 (the index catalog it reads), ADR-0006 (Sahifa never
writes to a source), ADR-0022 (read statistics that name the reader), ADR-0016.
Packages: `core/`, `docs/`, `.github/workflows/ci.yml` (the extension preloaded for the core
tests).

Status: written and implemented by the nightly run of 31 December 2026 (ADR-0016).

## Goal

Where a Postgres source has the `pg_stat_statements` extension and Sahifa's login may read it,
the store health report names the columns that frequent statements of *other* logins filter a
large table on and that no index starts with. Sahifa's own statements are left out by the
user that ran them, and statements run inside functions are left out too, so the item does
not report Sahifa's own reads (the one case left is named under *Out of scope*).

## User story

As a platform owner, I see which column of which large table my applications keep filtering
on without an index, with how often and how long, so that I can look at the statement and add
the index.

## Interface

One new store health item type, Postgres only. It changes no score, finding or check.

### `store.unindexed_filter` — a column statements filter on, without an index

- **Whose statements.** The rows of `pg_stat_statements` of the current database whose
  `userid` is not the login Sahifa scans with, the 1,000 most called (`FILTER_STATEMENTS`;
  when that many come back, the log says that the rest was not read). Statements run inside
  a function are left out (`toplevel`, Postgres 14 and later; they are recorded only with
  `pg_stat_statements.track = all`): a `SECURITY DEFINER` function behind a view that Sahifa
  profiles runs them under its owner's name, and they would count as another login's. The
  same text under two logins is one statement with the calls of both, added up in the query,
  so that the limit of 1,000 counts texts and not logins.
- **What counts as filtering on a column.** In a `SELECT`, `UPDATE` or `DELETE` (also inside
  a larger statement), a condition of the `WHERE` or of a `JOIN … ON` that has to hold (an
  operand of the top-level `AND`s) and compares a bare column with a value: `column = $1`,
  `<`, `<=`, `>`, `>=`, `BETWEEN`, `IN (values)`. Not counted, because one index on the
  column would not serve them: a condition under `OR` or `NOT`, a column inside a function or
  a cast, `LIKE`, a comparison of two columns, `IN (SELECT …)`, `= ALL (…)`, a comparison
  with a value that changes from row to row (`random()`, `clock_timestamp()`, `nextval()`,
  `gen_random_uuid()`), and a condition in the `ON` of a `LEFT`, `RIGHT` or `FULL` join,
  which does not narrow the rows of the side the join keeps.
- **Whose column.** The column is taken when the statement says which table it belongs to:
  by its qualifier (the alias, or the table's name), or because exactly one table of that
  `FROM` has a column of that name and every source of the `FROM` is a table of the scan. A
  table named without a schema is taken when one table of the scan has that name and no
  other table, view or foreign table of the database does, in any schema, temporary ones
  included (`SHARED_NAMES_SQL`): the statement's search path is not known, and with tenant
  schemas or a temporary table of the same name the statement ran against another relation.
  The evidence then says that the table was named without its schema.
  A name defined by `WITH` is not a table, and a
  table whose columns the statement renames (`orders AS o(a, b)`) places no column. Names
  are folded as Postgres folds them: as written when quoted, else A to Z in lower case.
- **Reported when** the statements that filter on the column ran at least 100 times together
  (`FILTER_CALLS`), the table has at least 10,000 rows (`FILTER_ROWS`), the column holds at
  least 100 different values in the profile (`FILTER_DISTINCT`; a column the profile did not
  count passes; in a sample of fewer than 200 rows, half the sampled rows being different is
  enough), and no valid index of the table that is not partial has the column as its
  first key column. An index of any method counts, and so does a partitioned table's index.
- **Summary:** `<table> is filtered on <column> by frequent statements, and no index starts
  with that column.` The item's `column` is the column.
  **Evidence:** `<n> statements of other logins filter <table> on <column>: <calls> calls
  taking <time> in all since <date>. The table has <rows> rows.` (`about <rows> rows` where
  the profile holds the planner's estimate in place of a count) followed, where a statement
  named the table without its schema, by `The statements name the table without its schema;
  no other table or view in this database has that name today.` The date is the last reset
  of the statement statistics, left out where the server does not give it (before Postgres
  14). Time reads as `ms`, `s`, `min` or `h`.
  **Next step:** `Look at one of the statements with EXPLAIN (pg_stat_statements lists them);
  if it reads the whole table: CREATE INDEX ON <schema>.<table> (<column>);` with the
  identifiers quoted as the source needs.

### Statement texts

A text is read only to be parsed (`sahifa_core/query_stats.py`). The server replaces the
constants of most statements by `$n`, but not of all, so a text can hold values. No text is
stored in the report, logged, shown, or put into an error message; what leaves the parser is
table names, column names and counts. Two things keep SQLGlot from repeating a text: only a
statement that starts with `SELECT`, `WITH`, `UPDATE`, `DELETE`, `INSERT` or `MERGE` (after
comments) is handed to it, and it is called with `error_message_context=0`, without which it
puts part of the text into its errors and into the warning it logs for syntax it does not
know (`ALTER ROLE … PASSWORD '…'` was logged that way before the review).

## Behaviour

1. A source that is not Postgres, a Postgres source without the extension, and a scan with
   no table of 10,000 rows or more get no item and cost at most one query.
2. The extension's views are addressed in the schema the extension was created in
   (`pg_extension.extnamespace`), whatever the session's search path.
3. A login that may not read other logins' statements sees `<insufficient privilege>` in
   place of each text. When every text is hidden, there is no item and one warning is logged
   that names the role that allows the read (`pg_read_all_stats`). When Sahifa scans with the
   application's own login, every statement is Sahifa's by user and there is no item.
4. A statement that does not parse, one longer than 20,000 characters, and one whose syntax
   tree has a shape the parser does not expect (found by fuzzing in the review: such a tree
   raised `AttributeError`, which would have failed the scan) is skipped; the number of
   skipped statements is logged, never a text. A statement of another kind (`SET`,
   `VACUUM`, `COPY`) filters nothing and is not counted as skipped.
5. A query that fails with `SourceError` (the extension is installed but not loaded, a
   server before Postgres 13 without `total_exec_time`) is logged and costs this item only
   (spec 045's rule).
6. One item per table and column, ordered by table and column. A statement counts once per
   column, however often it names it.
7. Table and column names reach the `CREATE INDEX` statement only as identifiers quoted by
   `sql.py`; in the summary and evidence a name that is not a plain word is shown in double
   quotes and on one line (spec 058).
8. The queries are counted in `scan.stats.queries`.

## Acceptance criteria

- [x] Statements of another login that filter a large table on a column without an index give
      one item with the statements, calls, time, rows and a `CREATE INDEX` statement that runs.
- [x] The item is gone once an index starts with the column; a partial index and an index
      with the column in second place do not count.
- [x] Statements of Sahifa's own login give no item, however many.
- [x] Below 100 calls, below 10,000 rows and below 100 different values there is no item.
- [x] A source without the extension, and a login that may not read the texts, give no item
      and do not fail the scan; the second logs the reason.
- [x] The parser takes `=`, `<`, `>`, `BETWEEN`, `IN (values)` on a bare column in `WHERE`
      and `JOIN … ON`, in `SELECT`, `UPDATE`, `DELETE`, subqueries and CTE bodies; it leaves
      out `OR`, `NOT`, functions, casts, `LIKE`, column-to-column comparisons, `IN (SELECT)`,
      columns it cannot place, CTE names and tables outside the scan.
- [x] No statement text and no value from one appears in an item, a log line or an error.
- [x] The catalogue lists the type.
- [x] A table named without its schema is not taken when another relation of the database
      has that name; where it is taken, the evidence says so.
- [x] Statements a function runs while Sahifa reads a view give no item (Postgres 14+).
- [x] No statement makes the parser raise: an unexpected tree counts as not parsed.

## Test cases

Unit (`core/tests/test_query_stats.py`): `test_a_filter_is_a_bare_column_compared_with_a_value`
(parametrised over statements and what they filter on), `test_statements_that_filter_nothing_here`,
`test_columns_are_placed_by_qualifier_or_by_the_only_table_that_has_them`,
`test_names_are_folded_as_postgres_reads_them`, `test_only_a_to_z_is_folded_in_an_unquoted_name`,
`test_what_cannot_be_parsed_is_counted_not_raised`,
`test_no_statement_text_reaches_a_log_or_an_error`,
`test_comments_and_brackets_before_the_keyword`, `test_calls_and_time_add_up_per_column`,
`test_the_same_text_under_two_logins_is_one_statement`,
`test_a_name_other_relations_share_needs_its_schema`,
`test_conditions_an_index_lookup_does_not_answer`,
`test_an_inner_join_and_stable_values_still_count`,
`test_a_tree_in_an_unexpected_shape_is_not_parsed_instead_of_failing`.

Unit (`core/tests/test_store_health.py`, rows handed in): `test_unindexed_filter_thresholds`,
`test_unindexed_filter_needs_readable_statements`, `test_durations_are_shown_in_readable_units`.

Integration (`core/tests/test_postgres_health.py`, a live Postgres with the extension
preloaded; skipped where it is not, and a failure where `SAHIFA_TEST_PG_STAT_STATEMENTS=1`
says it must be there, as in CI):
`test_another_logins_frequent_filter_without_an_index_is_reported`,
`test_an_index_counts_whatever_its_kind_and_a_partial_one_does_not` (a partitioned table's
index, a hash index, a partial index, the column in second place),
`test_sahifas_own_statements_are_left_out`,
`test_a_login_that_may_not_read_statements_gets_no_item`,
`test_a_bare_name_another_schema_has_too_is_not_pinned_on_the_scanned_table`,
`test_statements_a_function_runs_for_sahifas_own_reads_are_left_out` (with
`pg_stat_statements.track = all` set for the scanning login),
`test_the_calls_of_two_logins_for_one_text_are_added`.

## Out of scope

- Indexes over several columns, expression indexes and `LIKE` prefixes: the item names single
  columns compared with values.
- Whether a statement really reads the whole table: that is in its plan, which Sahifa does
  not ask for; the next step sends the reader to `EXPLAIN`.
- The planner's own verdict (`pg_stat_statements` has no plans; `auto_explain` writes to the
  server log).
- Statements cut off by `track_activity_query_size` or evicted from the view
  (`pg_stat_statements.max`): they are missing or do not parse.
- What cannot be told from the statistics, and is left as it is: a table that existed under
  the same name when the statement ran and is gone today (a dropped temporary table); nested
  statements on Postgres 13 with `track = all`, where there is no `toplevel` column; a
  statement inside PL/pgSQL that compares a column with a variable (`WHERE k = x` reads as
  two columns and is not counted); a hash index under a range filter and a BRIN index under
  an equality filter, which count as an index although they do not serve that filter (the
  item is then missing, not wrong); filters beyond the 1,000 most called statements.
- Query statistics of other engines (warehouse query logs arrive with S7-1 and S7-2).

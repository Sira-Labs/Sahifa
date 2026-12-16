# ADR-0018: A custom check is a condition Sahifa renders, not a query it forwards

- **Status:** Accepted
- **Date:** 2026-12-16
- **Deciders:** nightly run (ADR-0016)
- **Amends:** sprint story S8-1 ("a person writes the failing-rows query") and catalogue entry
  30 ("a fail predicate or a query returning failing rows")

## Context

Story S8-1 lets a person write a check of their own in SQL. The plan allowed two forms: a
predicate, or a whole query that returns the failing rows.

Sahifa sends SQL to sources it does not own, in sessions that are read-only and time-limited
(ADR-0006), and its rule so far is that every statement is built by `sql.py` (ADR-0001). SQL
typed by a person and forwarded as it is would break that rule in ways a read-only session does
not stop:

- **DuckDB reads files.** `read_csv('/…')`, `read_text`, a quoted path as a table name, `ATTACH`,
  `COPY … TO`. In a self-hosted install, the worker's DuckDB can see the uploads of every
  workspace and the container's files.
- **Postgres has functions with effects and reach** that a read-only transaction allows:
  `pg_sleep`, `pg_read_file` and `lo_*` for privileged logins, `dblink`, `query_to_xml`
  (which runs SQL given as text), `set_config`, `current_setting`.
- **Counts answer questions.** `email = 'ada@example.org'` on a personal column tells, through
  the number of failing rows, whether a person is in the data. Examples are masked to prevent
  exactly this (spec 033 already refuses value checks on personal columns).
- An editor of a workspace is not an administrator of the source or of the install.

A deny-list of dangerous functions cannot be complete across engines and versions.

## Decision

1. **A custom check is a condition**: the expression that would follow `WHERE` to select the
   failing rows of one table. Not a statement.
2. **Allow-list, by construct.** The text is parsed with SQLGlot in the dialect of the source.
   Every node of the tree must be one of the constructs in `custom_sql.SHAPES`, carrying only
   the arguments listed for it. Functions are accepted by their parsed class; a function
   SQLGlot does not know by class is refused. The list is in spec 034 and the catalogue.
3. **Sahifa renders what it sends.** The SQL sent is rendered from the tree, with every
   identifier quoted. The typed text, its comments included, is stored and shown, never sent.
   The stored text is compiled again at every scan: nothing trusts an earlier check of it.
4. **Tables are assets.** A table name in a subquery must be an asset of the same source (the
   scan's scope). It is replaced by that asset's reference. A file, a catalog, a table
   function or a table outside the scope is refused.
5. **Cross-table rules are subqueries of the condition** (`EXISTS`, `IN`, a scalar `SELECT`),
   which covers what the whole-query form was for (joins against other tables) while the rule
   stays a statement about one row of one table. That keeps the result shape of every other
   check: evaluated rows, failing rows, examples, sampling and segment explanations.
6. **Personal columns**: a list of the uses that pass (tested for presence, measured by
   length, compared with columns), not a search for the uses that fail. Checked at creation and again at scan time, because a column
   can be recognised as personal later.
7. **No name is left to the engine.** Sahifa binds every column to its table itself, writes
   table aliases of its own and qualifies every column. DuckDB compares quoted names without
   regard to capitals and Postgres cuts names at 63 bytes: a typed alias could otherwise be
   checked as one table and bound as another.
8. **Bounded cost.** Constructs that grow a value without bound (`replace`) are not on the
   list; a rule is counted in a statement of its own within the statement timeout, which
   Sahifa enforces on DuckDB itself; a table has a limit of rules.
9. **Fail closed on parser changes.** A SQLGlot release that parses a construct into a new
   class or argument makes conditions fail (and a test fail), not pass. `sqlglot>=30.40`.

## Consequences

- Some legitimate SQL is refused (window functions, `WITH`, engine-specific functions). The
  refusal names the construct; the list grows by adding a class and a test.
- A rule that needs an aggregate over the whole table ("at most 5 % of orders are refunds")
  is written as a condition with a tolerance, or waits for a table-level form.
- The query form of the plan is not built. If it is wanted later it needs the same allow-list
  for statements, and a new ADR.
- Snowflake and BigQuery get the same compiler with their SQLGlot dialects (S7-1, S7-2).

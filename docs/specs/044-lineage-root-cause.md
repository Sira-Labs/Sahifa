# Spec 044 — Column lineage, and a finding's root cause followed upstream

Sprint 11, story S11-1. Depends on: specs 002 (connectors), 004 (assets), 009 (findings), 033
(contracts). Packages: `core/`, `api/`.

## Goal

A finding on a view says which base table and column its values come from. A scan reads the
SQL of every view of the source (SQLGlot), works out for each view column the upstream columns
it derives from, and stores those edges per connection. dbt model SQL and OpenLineage
`columnLineage` events are accepted for models a source cannot show. For a finding, Sahifa
follows the edges upstream to the columns at the source of the chain (the roots) and names any
open finding on an upstream column — the probable root cause.

## User story

As a data engineer who sees a failed check on a reporting view, I get the base table and
column the view takes its values from, so I fix the data where it comes from instead of the
view.

## Interface

### Core: `sahifa_core.lineage`

Models (Pydantic, in `ScanReport` JSON like the rest of the core; defined in `sahifa_core.models`
and re-exported by `sahifa_core.lineage`):

- `ColumnRef(namespace: str = "", asset: str, column: str)`, with property `label` =
  `label_of(namespace, asset) + "." + column`.
- `LineageEdge(upstream: ColumnRef, downstream: ColumnRef, expression: str | None = None,
  source: Literal["view", "dbt", "openlineage"] = "view")`. `expression` is the SQL
  projection the downstream column is computed by (at most 300 characters), `None` when the
  column is copied unchanged.
- `AssetLineage(asset: AssetRef, edges: list[LineageEdge], references: list[AssetRef],
  source: Literal["view", "dbt"], error: str | None = None)`.
- `UpstreamColumn(column: ColumnRef, depth: int, path: list[str], root: bool)`.
- `LineageError(SahifaError)`: SQL, Jinja or an event the parser cannot turn into edges.

Functions:

- `parse_view(asset, sql, *, dialect="", columns=None, known=None) -> AssetLineage` — parses a
  `SELECT`, a `CREATE VIEW … AS SELECT` (as DuckDB reports it) or a `UNION`; `dialect` is a
  SQLGlot dialect name (`"postgres"`, `"duckdb"`); `columns` are the view's columns in order
  when the source knows them (then projections are named by position, as the selected
  expressions may have no name); `known` maps an asset label to its column names for expanding
  `*` and `alias.*`.
- `parse_dbt(model, sql, *, namespace="", dialect="", columns=None, known=None) -> AssetLineage`
  — preprocesses dbt Jinja (`ref`, `source`, `this`, `config`; comments and `{% … %}` blocks
  are removed) and parses the result as a view. Any other `{{ … }}` expression is a
  `LineageError`, and so is an argument of `ref`/`source` that is not a quoted string
  literal (`ref(var('x'))`).
- `openlineage_edges(events) -> list[LineageEdge]` — one RunEvent (a dict) or a list of them;
  reads `outputs[].facets.columnLineage.fields.<out>.inputFields[]`.
  `openlineage_datasets(events) -> list[tuple[str, str]]` — the (namespace, asset) of every
  output dataset carrying the facet, also one with empty `fields` (its import target).
- `upstream_of(columns, edges, *, max_hops=8) -> list[UpstreamColumn]` — follows edges
  upstream from `(asset, column)` starts (each a `ColumnRef`), cycle-safe, at most `max_hops`
  steps; `path` lists the column labels from the start to the column, `root` is true when no
  edge leaves the column (or it is a `*`), `depth` is the number of edges from the start.

### Connector

`Connector.view_definition(ref) -> str | None`: the view's SQL, or `None` when the source
cannot tell. DuckDB answers for a `.duckdb` database only (`duckdb_views().sql`; a file's
generated view is not a view of the source); Postgres through `pg_get_viewdef(oid, true)`
for `relkind = 'v'`, deparsed in a transaction with `SET LOCAL search_path = pg_catalog` so
that every relation comes back qualified with its schema (a view in `analytics` reading
`public.orders` must not come back as `orders`).

### Scan report

`ScanReport.lineage: list[AssetLineage]` (report version 3; older reports still load). One
entry per view the source defines (`source="view"`), with `error` set when its SQL could not
be read or parsed. Reading view definitions never fails the scan.

### API

Table `lineage_edges` (migration 0020): `id`, `workspace_id` (filled by trigger from the
connection, forced row-level security), `connection_id` (cascade), `source`
(`view` | `dbt` | `openlineage`), `downstream_namespace`, `downstream_asset`,
`downstream_column`, `upstream_namespace`, `upstream_asset`, `upstream_column`,
`expression`, `scan_id` (set null), `created_at`. Unique per connection, source and both ends
of the edge (the prefix serves lookups by downstream column); indexed on `workspace_id` and
`connection_id`.

- `GET /api/connections/{connection_id}/lineage` → `LineageOut {connection_id, edges[]}`;
  viewer. Each edge carries `source`, both ends (`namespace`, `asset`, `column`, `label`),
  `expression`, `scan_id`.
- `POST /api/connections/{connection_id}/lineage/dbt` (editor) →
  body `DbtLineageIn {namespace="", dialect="postgres"|"duckdb", models: [{name, sql}]}` (1 to
  200 models, SQL up to 200,000 characters); answer
  `LineageIngestOut {edges: int, models: [{model, edges, error}]}`. Replaces the `dbt` edges
  of each named downstream model. Audit `lineage.imported` (`source: "dbt"`).
- `POST /api/connections/{connection_id}/lineage/openlineage` (editor) → body one RunEvent
  or a list (at most 1,000); answer `LineageIngestOut`. Replaces the `openlineage` edges of
  every output dataset that carries a `columnLineage` facet, also one whose fields are empty.
  Audit `lineage.imported` (`source: "openlineage"`).
- `GET /api/findings/{finding_id}/lineage` → `FindingLineageOut {finding_id, connection_id,
  asset, columns, upstream: [...], message}`; viewer. Each upstream column: `namespace`,
  `asset`, `column`, `label`, `depth`, `root`, `path`, and `finding_id` / `finding_severity`
  of an open, acknowledged or muted finding on that column (most severe, if several).

## Behaviour

1. **Views in a scan.** After the profiling phase the scan asks `view_definition` for every
   asset of kind `view` the scan covers, parses it with the connection's dialect and the
   columns `describe` gave the asset, and stores the result in `ScanReport.lineage`.
   `star` expands to the columns the scan profiled of the referenced table (`known`); a table
   the scan does not know gives one `*` upstream for every column the view's catalog knows
   (or a `*` ← `*` edge when the view's columns are unknown too). A view whose definition
   the source cannot give or whose SQL cannot be parsed is recorded with `error` and no
   edges; the rest of the scan is unaffected. SQL that nests too deeply to walk is recorded
   as that error too (`RecursionError` never leaves the parser). References to the view
   itself are dropped, regardless of case.
2. **Projections.** Each output column maps to every source column its expression reads:
   a plain column to that column, `lower(email)` or `coalesce(a, b)` to `email` or `a` and `b`,
   with the expression text kept. CTEs, subqueries in `FROM`, joins, aliases and `UNION`
   branches are resolved to base tables; an alias column list (`WITH x(y) AS (…)`,
   `(SELECT …) AS x(y)`) renames the output by position; a `UNION` takes its columns by
   position and keeps, per edge, the expression of the branch it comes from, while a branch
   of unknown width (`SELECT *` over an unknown table) applies to every column. A view that
   reads another view keeps the immediate upstream (`v_orders.email` ← `v_customers.mail`),
   and the chain is followed at query time. `WITH RECURSIVE r AS (… FROM r)` does not read
   itself as an asset; a CTE named like the table it reads keeps the real table's edge.
   A name two tables could provide resolves to the first source that has the column, else to
   every source (no guess is silently dropped); a table-qualified name matches the visible
   alias (`FROM backup orders` makes `orders.id` the backup's, not a table called `orders`).
   A scalar subquery in a projection resolves against its own `FROM`, and a correlated name
   its own sources do not have falls back to the enclosing query's sources (`paid` ←
   `payments.amount`, not `orders.amount`). A table function in `FROM` (`generate_series`,
   `read_csv`, `unnest`) has no asset behind it and contributes no source, so it gives no
   edge.
3. **Table names.** A table without a namespace resolves to the view's own namespace when
   that table is a known asset, else to `""`. `main` in DuckDB is `""`, as the assets are,
   and an explicit `main.orders` is the empty namespace's table, not the view's schema. A
   three-part name (`db.schema.table`) becomes namespace `db.schema`.
4. **dbt models.** `ref('m')` becomes `"m"` in the model's namespace (a dbt project's models
   share their schema), `source('s', 't')` becomes `"s"."t"`, `this` the model itself in its
   namespace, `config(...)`, comments and `{% if %}`/`{% endif %}` control blocks disappear.
   The Jinja pass is one left-to-right scan over the SQL (linear in its length); an opener
   with no closer is a `LineageError` at once. A block that branches or loops (`{% else %}`,
   `{% elif %}`, `{% for %}`) is a `LineageError` too: both branches would otherwise stay in
   the SQL and give a guessed edge. The
   model is the downstream asset (`namespace` of the request, `name`); the answer lists its
   edges or its error; a model with an error stores nothing and its earlier `dbt` edges stay.
5. **OpenLineage.** For every output dataset with a `columnLineage` facet and every field
   with `inputFields`, one edge per input field; datasets without the facet are ignored. A
   dataset name `a.b.table` maps to namespace `b`, asset `table` (one part: namespace `""`),
   because Sahifa's assets are schema and table. `transformationDescription` is the
   expression. An event that is not an object with a list `outputs` is 422 (`outputs: null`
   too; `[]` is valid).
6. **Replacing edges.** A scan replaces all `view` edges of its connection in the same
   transaction as the report (the view SQL may have changed). An import replaces only the
   `dbt` or `openlineage` edges of the downstream models/datasets it names; the three sources
   coexist. An import holds the connection's row locked (`FOR UPDATE`) from before it reads
   the workspace for the role check until its commit: a concurrent `move_connection` waits,
   so every edge gets the moved workspace, and two imports of one connection run one after
   the other. `GET` returns at most 20,000 edges, ordered by downstream asset and column
   then upstream; following a finding reads every edge.
7. **Following upstream.** For a finding, every column of its check (one column, or the
   columns of a composite check) starts a walk over the connection's edges. The answer lists
   every upstream column reached, a column visited once however many paths lead to it (the
   shortest path is kept). `root` is true when no edge leaves the column at all — not
   whether an edge to an already visited column was skipped — so the flag does not depend
   on edge order. An asset-level check (no column) returns `upstream: []` and a `message`;
   so does a column without edges. The walk stops after 8 steps; a cycle ends the path.
8. **Root cause.** Any non-resolved finding of the same connection (open, acknowledged or
   muted) whose check names an upstream column on the same asset is named on that upstream
   column; the most severe when several do. The finding asked for is not its own root cause.
9. **Roles and errors.** Reading needs a workspace role (any member); importing needs
   `editor` (403 `forbidden_role` otherwise). A connection that does not exist, is an upload,
   or lies in another workspace is 404. More than 1,000 OpenLineage events, or an empty or
   oversized model list, is 422. Jinja or SQL the parser cannot read is reported per model
   (`error`), not as a 5xx.
10. **Workspace moves.** `move_connection` moves the connection's `lineage_edges` with it.

## Acceptance criteria

- [x] A finding on a view's column, after a scan of a `.duckdb` database with that view,
      answers with the base table and column of the view's `FROM` table (`root` true).
- [x] A view over a view returns the whole chain and marks only the base column as root.
- [x] `SELECT *` and `alias.*` expand to the columns the scan profiled; an unknown table
      yields `*` edges.
- [x] A CTE, a join, an alias, an expression (`lower(email)`) and a `UNION` each give the
      expected edges; unit tests in `core/tests/test_lineage.py`.
- [x] `parse_dbt` handles `ref`, `source`, `config` and blocks, and rejects unknown Jinja.
- [x] `POST …/lineage/dbt` and `POST …/lineage/openlineage` store edges the finding's lineage
      answers with; a second import replaces only its own source.
- [x] `GET /api/findings/{id}/lineage` names an open finding on an upstream column with its id
      and severity; a viewer may read, a viewer may not import; another workspace's finding
      is 404.
- [x] The scan replaces the connection's view edges; a broken view SQL shows `error` in the
      report and leaves the scan succeeded.
- [x] `make lint` and `make test` clean; DB tests run against Postgres 16.

## Test cases

Unit (`core/tests/test_lineage.py`):

- `test_projection_aliases_and_expressions`, `test_star_expands_known_columns`,
  `test_star_unknown_table_is_a_wildcard`, `test_cte_and_subquery`, `test_union_by_position`,
  `test_union_keeps_each_branch_expression`, `test_union_with_a_branch_of_unknown_width`,
  `test_cte_and_subquery_column_lists_rename_outputs`, `test_cte_named_like_the_table_it_reads`,
  `test_view_columns_are_named_by_position`, `test_dbt_ref_source_config`,
  `test_dbt_dynamic_arguments_are_an_error`, `test_dbt_unknown_jinja_is_an_error`,
  `test_openlineage_run_event`, `test_openlineage_missing_facets_is_empty`,
  `test_upstream_of_chain_and_roots`, `test_upstream_of_cycle_and_hop_limit`,
  `test_root_does_not_depend_on_edge_order`, `test_explicit_duckdb_main_is_the_empty_namespace`,
  `test_qualified_column_resolves_by_the_visible_alias`, `test_bad_sql_is_a_lineage_error`.

Unit and integration (`core/tests/test_scan.py`, `core/tests/test_postgres.py`):

- `test_scan_reports_view_lineage` — a `.duckdb` file with a view over two tables.
- `test_scan_records_a_view_it_cannot_parse`, `test_scan_records_a_view_without_a_definition`
  — a view the parser rejects or the source no longer describes does not fail the scan.
- Postgres (when `SAHIFA_TEST_SOURCE_URL` is set): `test_postgres_view_lineage`,
  `test_postgres_view_definition_qualifies_its_relations`.

Integration (`api/tests/test_lineage.py`, needs the test database):

- `test_scan_stores_view_lineage_and_a_finding_answers_upstream`
- `test_finding_lineage_names_an_upstream_finding`
- `test_dbt_import_replaces_only_dbt_edges`
- `test_openlineage_import_and_replacement`
- `test_bad_lineage_requests_are_422`
- `test_asset_level_check_and_missing_lineage_say_so`
- `test_unknown_and_upload_connections_are_404`
- `test_lineage_roles_and_other_workspaces`

## Out of scope

- The console view of lineage (a later web story; the API is the surface for now).
- dbt `manifest.json` ingestion, and mapping `ref()` to a target schema from a dbt project:
  the request names the model's namespace.
- Column-level lineage through SQL UDFs, stored procedures, `INSERT … SELECT` statements, or
  wildcard columns the source cannot describe.
- Identifiers that differ only by case (quoted `"Code"` and `"code"` in one table): column
  and asset names compare without case, as unquoted SQL names do, so these fold together.
- Lineage across connections: edges live in one connection.

# Spec 053 — Lineage in the console: a finding's root cause upstream, and where a view takes its columns from

Sprint 11, story S11-1b (the console view that spec 044 left open: "the routes are the surface
until a console story"). Depends on spec 044 (the lineage routes and their models), spec 009
(the finding page `/findings/{id}`), spec 004 (the table report `/scans/{scanId}/assets/{asset}`).
Packages: `web/`, `docs/`. No API change, no migration.

Status: written and implemented by the nightly run of 21 December 2026 (ADR-0016).

## Goal

A person who sees a failed check in the app learns where the column's values come from: the
finding page follows the stored lineage upstream and lists the columns of the chain, marks the
ones at the source (the roots) and links any open finding on an upstream column. A view's table
report shows how each of its columns is computed: the upstream column, the SQL expression and
whether the edge came from a scanned view, a dbt import or an OpenLineage event.

## User story

As a data engineer who sees a finding on a reporting view, I open it in the console, see that
its `email` column comes through `v_customers.mail` from `customers.email`, and that there is an
open critical finding on `customers.email` — so I fix the data where it comes from instead of
the view, without calling the API by hand.

## Interface

### API client (`web/src/api.ts`, `web/src/types.ts`)

Two reads of spec 044's routes; nothing new on the server.

- `api.getFindingLineage(findingId) -> FindingLineage`: `GET /api/findings/{id}/lineage` with
  `finding_id`, `connection_id`, `asset`, `columns`, `upstream[]` (`namespace`, `asset`,
  `column`, `label`, `depth`, `root`, `path`, `finding_id`, `finding_severity`) and `message`.
- `api.connectionLineage(connectionId) -> ConnectionLineage | null`:
  `GET /api/connections/{id}/lineage` with `connection_id` and `edges[]` (`source`, `upstream`
  and `downstream` as `{namespace, asset, column, label}`, `expression`, `scan_id`). An upload
  connection answers 404; that is `null`, not an error (an upload has no lineage).

### Finding page: "Root cause upstream" (`web/src/components/LineagePanel.tsx`)

`FindingLineagePanel` sits under the finding card on `/findings/{findingId}` and queries the
finding's lineage on its own (key `["finding-lineage", findingId]`).

- While loading: `Loading the lineage…` as a status line.
- On error: an `ErrorPanel` titled `Could not load the lineage` with Retry.
- When the API sets `message` (a whole-table check, or no lineage recorded): the message as a
  muted paragraph, no table.
- Otherwise a section `Root cause upstream` with a table, one row per upstream column in API
  order: the column's `label`, its `depth`, the `path` joined with ` → `, a `root` tag when it
  is at the source, and — when `finding_id` is set — a link `Open {severity} finding` to
  `/findings/{finding_id}` with the severity chip. At most 200 rows are shown; the rest is
  summarised in one line (`+ N more`) instead of an unbounded table.

### Table report of a view: "Where the columns come from"

`AssetLineageSection` appears on `/scans/{scanId}/assets/{asset}` only when the asset is a view
(`ref.kind === "view"`); a table or file report makes no request. It queries
`api.connectionLineage(connectionId)` (key `["lineage", connectionId]`) and keeps the edges
whose downstream asset label equals the page's asset label (`namespace.name`).

- While loading: `Loading the lineage…`; on error an `ErrorPanel` titled
  `Could not load the lineage` with Retry.
- No edges for this view (or the connection has none): `No column lineage recorded for this view.`
- Otherwise a section `Where the columns come from` with a table, edges ordered by downstream
  column and then upstream label: downstream column, upstream `label`, the `expression` in a
  code block or `copied unchanged` in muted text when it is null, and the `source`
  (`view`, `dbt`, `openlineage`) as a tag. At most 200 rows are shown with a `+ N more` line.

## Behaviour

1. Lineage is read on the pages where a person asks a lineage question; no scan report or
   finding list loads it.
2. A failed lineage read never hides the finding or the table report: the panel shows its
   error and its own Retry, the rest of the page stays.
3. The console reads only: no import button here (dbt and OpenLineage imports stay API calls,
   spec 044).
4. A finding's own column is not marked as a root unless no edge leaves it (the API's
   `root` flag decides, not the view).

## Tests

`web/src/__tests__/Lineage.test.tsx`: the finding page renders the upstream chain with the root
tag and the link to the open finding, the message case, and the error with Retry;
`web/src/__tests__/Report.test.tsx`: a view's table report lists its edges with expression and
source, shows "copied unchanged" for a null expression, the empty case, and a file report
fetches no lineage. `web/src/__tests__/api.test.ts`: both URL builders and the 404-as-null of
an upload connection.

## Out of scope

- Importing dbt models or OpenLineage events from the console.
- A graph view of the edges; the tables are the view.
- Walking lineage across connections (edges are stored per connection, spec 044).

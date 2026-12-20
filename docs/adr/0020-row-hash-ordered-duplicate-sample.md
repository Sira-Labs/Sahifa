# ADR-0020: The duplicate sample reads a table once, up to a row bound

- **Status:** Accepted
- **Date:** 2026-12-20
- **Deciders:** nightly run (ADR-0016)
- **Amends:** the sampling rule of ADR-0006 ("Sampling by default (100,000 rows per asset),
  full reads opt-in") for `store.duplicate_tables` (spec 047)

## Context

`store.duplicate_tables` compares up to 200 rows of each pair of tables with the same column
signature (spec 045). Spec 047 replaced the unordered `LIMIT 200` with the 200 rows of the
lowest row hash, so that two tables holding the same rows in another physical order read the
same rows. Picking the lowest hashes means the engine hashes every row of the table and keeps
the 200 smallest: the query reads the whole table once, even though it returns at most 200
rows. A content-hash bucket `WHERE hash % step = 0` is not an alternative: its step would have
to come from the row count, and two tables whose row count differs (or whose planner
estimate differs) read barely intersecting buckets and the duplicate is missed — both reviews
of the first version of spec 047 found this.

ADR-0006 says sampling by default (100,000 rows per asset) and full reads opt-in. A health
detector that reads every row of each candidate table on every scan is a deviation from that
rule and needs a decision of its own (CLAUDE.md). Postgres source sessions run with a
`statement_timeout` of 60 s (ADR-0006), so the pass also has to be bounded.

## Decision

`store.duplicate_tables` sorts each candidate table by its row hash and reads the first 200
rows (spec 047), for a table with at most `DUPLICATE_ORDERED_ROWS` = 2,000,000 rows. That
one full pass per candidate table and scan is accepted as the price of an order-independent
sample.

- **Bound:** above 2,000,000 rows the detector falls back to the plain `LIMIT 200` of spec
  045 — no full pass, and the sample is in physical order again (a copy in another order may
  be missed; the old limitation stands for such tables).
- **Measured cost:** on this host's PostgreSQL 16, `ORDER BY hashtextextended(ROW(...)::text, 0)
  LIMIT 200` over 3 million narrow rows took 0.44 s and over 5 million wide rows (about 130
  bytes each) 1.75 s; the limit is a top-N heap sort, so memory stays small.
- **Failure isolation:** a table whose sample query fails (`SourceError`, e.g. the statement
  timeout, or a low stale estimate on a far larger table) loses its own pairs only; the
  other tables keep their duplicate items.
- **The population is not used** for the sample: the query is the same whatever the row
  count says.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Per-table hash bucket `hash % step = 0` with `step` from the population | Returns ~160 rows after a full pass | Step differs with the row count or estimate; buckets barely overlap; duplicates missed | Both reviews of spec 047 blocked it |
| Bucket with a power-of-two step and nested buckets | Bounded bucket sizes | Still depends on the count; pair-wise re-filtering adds code | More moving parts for the same read |
| Plain `LIMIT 200` everywhere (spec 045) | No full pass | Order-dependent; a copy loaded in another order is missed | The follow-up spec 047 exists for this |
| `TABLESAMPLE` with a fixed seed | Bounded read | Not comparable between two tables: each table samples its own blocks | Defeats the purpose |
| Streaming MinHash over every row | Exact estimate | Reads and hashes every row of both tables, no bound | A later spec, if the 200-row estimate proves too coarse |

## Consequences

- A health item that reaches back to the scan's sample: the query count (`scan.stats.queries`)
  includes one more reading query per candidate table.
- Tables above 2,000,000 rows keep the physical-order sample of spec 045; raising the bound
  is a one-line change in `health.DUPLICATE_ORDERED_ROWS` once a faster probe is available.
- The full pass uses the existing `statement_timeout` of the source session (ADR-0006); a
  slow table no longer drops the whole `store.duplicate_tables` group (spec 047 behaviour 6).

# ADR-0022: Table read statistics cannot be attributed to a reader

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** nightly run (ADR-0016), after the review of spec 058
- **Closes:** the TASKS.md line "`store.sequential_scans` and a `store.unused_table` that
  survives Sahifa's own scans: both need the statistics counters kept between scans"
- **Amends:** spec 058 (*Out of scope*, which named counters kept between scans as the way)

## Context

Two store health items rest on how often a Postgres table was read
(`pg_stat_user_tables`: `seq_scan`, `seq_tup_read`, `idx_scan`):

- `store.unused_table` (spec 045) reports a table with no reads in the statistics window.
- `store.sequential_scans` (written and removed in the PR of spec 058) reported a large table
  read mostly by sequential scans.

Sahifa's own scans read every table they assess, so both are disturbed by Sahifa itself. The
review of spec 058 measured one scan adding 1 to 11 full sequential scans per table. A scan
snapshots the counters before it reads, which protects that scan's items and no later one.
Once the statistics hold a scan's read of a table, `store.unused_table` is silent for it, and
`store.sequential_scans` would in time have reported every large idle table. For
`store.unused_table` that means: a scan reports a table only when no earlier scan in the
statistics window has read it. With a threshold of `unused_days` (90 by default), an install
that scans a table regularly never reports it, because its first scan reads the table long
before the window is that old. The item can appear, for a table nobody else has read, when
its first scan comes on a server whose statistics already cover the threshold, and for scans
that overlap (two scans of one connection running at once both take their snapshot before
either has read).

Spec 058 put down the remedy as: keep the counters between scans in the API's database and
take Sahifa's reads out. This run tried to design that and measured the two ways Sahifa could
learn how much it read itself. The statistics are per table and per server; they do not say
who read.

**1. The session's own counters (`pg_stat_xact_user_tables`).** Inside a transaction they
show what that transaction read, so a statement wrapped in one could report its own reads
exactly. They count the leader only. Measured on Postgres 16, one `count(*)` over 600,000
rows with two parallel workers:

| Counter | The transaction's own view | The server's statistics |
|---|---|---|
| `seq_scan` | 1 | 3 |
| `seq_tup_read` | 203,886 | 600,000 |

The server chose a parallel plan on its default settings. Sahifa's reads would be
under-counted by an unknown factor on exactly the large tables the items are about. Turning
parallel plans off in Sahifa's sessions would make the count exact and every profile of a
large table slower; a health hint does not justify that.

**2. The difference of the server's counters across the scan** (a second snapshot when the
scan ends). It contains Sahifa's reads and every other reader's reads in that time. A nightly
job that runs while the nightly scan runs is counted as Sahifa, each night. Postgres also
reports a session's counts with a delay, so the second snapshot misses some of Sahifa's last
reads.

The two errors point in opposite directions, and each item needs the direction the method
does not have:

- `store.unused_table` says "nobody reads this; consider dropping it". It must never count a
  foreign read as Sahifa's. Method 2 does, for a co-scheduled job; method 1 under-counts
  Sahifa, so the table reads as used, which is where the item already is.
- `store.sequential_scans` says "somebody reads this without an index". It must never count
  Sahifa's reads as foreign. Method 1 does, by the parallel workers; method 2 does for the
  delayed counts, for a scan that failed before its second snapshot, for a second connection
  to the same database, and for a `sahifa scan` from a terminal.

No combination of the two gives a number that is exact in the direction each item needs.

## Decision

1. Sahifa keeps no read counters between scans, and builds no advice on a difference of
   `pg_stat_user_tables` counters. The TASKS.md line is closed without code.
2. `store.sequential_scans` is not built on table statistics.
3. `store.unused_table` stays as it is: reported from the snapshot of a scan's start, so only
   while no earlier scan's read of the table is in the statistics. Spec 045 and the catalogue
   now say when that is, and that a regularly scanned table is not reported at all. The
   item's next step already asks the reader to confirm that nothing reads the table.
4. `store.unused_index` (spec 058) is unchanged: Sahifa's reads can only hide an unused
   index, never produce one.
5. Advice about *how a table is read* comes from a source that names the reader:
   `pg_stat_statements`, where the source has it and the login may read it. Each row carries
   the user that ran the statement, so the statements of Sahifa's own login are left out
   exactly. The server replaces constants in most statement texts by `$n`, but not in all
   (utility statements, and entries it could not normalise), so a text can hold values, and
   personal ones. Sahifa therefore reads a text only to parse it, keeps the tables and
   columns a statement filters on, and stores, logs and shows no text. That is a spec of its
   own (index advice from the query statistics: the columns frequent statements filter on
   that no index starts with). It needs nothing installed by Sahifa: where the view is missing the item is
   absent.

## Consequences

- A table nothing but Sahifa reads is reported as unused at most by the first scan that
  covers it in a statistics window, and only if the window already covers `unused_days` (90
  by default) then. On an
  install with a schedule the item is in practice absent. A report that does show it should
  be acted on or noted then.
- No item says "read by sequential scans". The question it answered (which large table
  lacks an index for its queries) moves to the spec on query statistics, which can also name
  the column.
- The spec on query statistics depends on the login's rights: without `pg_read_all_stats` a
  login sees only its own statements' texts, which for Sahifa's login are the ones to leave
  out. The item will then be absent, with a reason.
- Sahifa must be given a login of its own for the exclusion to be exact, which the quick
  start already recommends (a read-only login).

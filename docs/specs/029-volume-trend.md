# Spec 029 — Volume trend: a day with rows missing

Sprint 5, the second of the two checks left over from story S5-3 (check 29,
`sah.volume_trend`). Depends on: spec 003 (check contract), spec 025 and ADR-0017 (baseline
with a weekly cycle, conformal interval), spec 007 and ADR-0005 (check lifecycle), spec 014
(accuracy benchmark, drift twin), ADR-0006 (sources are only read), ADR-0016. Packages: `core/`,
`docs/`.

Status: written and implemented by the nightly run of 2 December 2026 (ADR-0016).

## Goal

A load that ran in part leaves a table that looks alive: its newest row is recent, so
freshness passes, and every row in it is valid. What is wrong is how many there are. For a
table that is a feed, Sahifa counts the rows per day of its timestamp and says when the last
complete day has far fewer than the days before it make ordinary.

## User story

As a data engineer, I learn from a scan that `events` has 5 rows for yesterday where about 30
were expected, before the daily report is read as "a quiet day".

## Interface

Check `sah.volume_trend`:

| | |
|---|---|
| Dimension, level, kind | currentness, asset, baseline (proposed until approved) |
| Severity | high |
| Evaluation | profile, with one query on the whole table |
| Applies to | a table with a feed timestamp (the column freshness uses) that spans at least 35 days, with at least 700 rows in the table |
| Key, column | `sah.volume_trend:<asset>:<timestamp column>` |
| Parameters | `{"rate": 0.05, "days": 56}` |
| Measured (in the result's parameters) | `day`, `rows`, `days` (of history) and, when judged, `expected`, `low`, `high` |

The query, with identifier and time literal rendered by `sql.py`:
`SELECT CAST(<ts> AS DATE) AS d, count(*) FROM <table> WHERE <ts> >= <start> AND <ts> < <end of the scan's day> GROUP BY 1`.

## Behaviour

1. **History from the table.** The check reads the rows per day of the timestamp for the last
   `days` + 2 days before the newest value the profile saw, on the whole table, not the
   sample. Nothing is stored: every scan reads the history again, so late rows correct it.
2. **The day judged** is the day before the newest day that has rows. The newest day may
   still be filling (a feed that arrives through the day, or a day behind), so it is never
   judged. Days without rows inside the history count as 0.
   Days after the scan's own day are left out of the query: one row dated ahead, or a
   column such as a delivery date that runs ahead of today, would otherwise make an empty or
   thinning day the one judged. The window ends at the scan, wherever the newest value lies.
3. **Verdict.** The expected rows and their interval come from the days before the judged
   day (at most 56, from the first day with rows): the median of the same weekday in the last
   four weeks, and the conformal interval at 5 % (spec 025). A verdict takes 33 days of
   history and an expected 20 rows or more; below that a short day cannot be told from
   chance, and the check evaluates nothing (which does not count in a score, spec 027).
4. **Reported is a drop:** the day has fewer rows than the interval's lower end **and** at
   most half of the expected rows. A day without any row is reported whatever the interval:
   on an uneven feed the interval reaches down to zero, and no count could fall below it. A
   day with more rows than usual is not reported here, nor is a dip that stays above half.
5. **Counts and explanation.** 1 evaluated, 1 failed. "events has 5 rows for 2026-11-01 (by
   occurred_at); the 41 days before it make 10 to 50 ordinary, and about 30 were expected."
   The example is the day with its rows and the interval.
6. **Lifecycle.** Proposed with its verdict visible; approved (`active` or `locked`, which
   behave the same: the baseline is the table's own history, not a parameter) it scores and
   is a finding. The next scan in which that day is ordinary, or a later day is judged and
   ordinary, resolves it.

### Decisions

- **The history is the table's, not Sahifa's.** The backlog expected this check to need what
  earlier scans measured. Rows per day of the timestamp are in the table for as far back as
  it goes, on the first scan, whatever the scan schedule; stored row counts per scan would
  say how many rows the table had when it was scanned, not how many each day brought.
- **Against freshness:** freshness asks whether anything arrived recently; this check asks
  whether a day is complete. A feed that stopped has no newer day, so nothing is judged
  beyond the last day before it stopped: that is freshness' finding, not a second one here.
- **A drop only, and only a large one.** "Late or missing loads" is the catalogue's subject.
  With the interval alone, a table scanned daily would be reported about one day in twenty
  by chance; requiring half the expected rows as well makes a false report on a feed of 30
  rows a day rarer than one in a thousand.
- **One query on the whole table per scan**, as freshness has: a count per day cannot come
  from a sample of rows. It is bounded by the time filter and the statement timeout.
- **An earlier outage widens the interval** for the weeks it stays in the history, so a
  second short day soon after a first can pass. That is the method (ADR-0017); the first one
  was reported.
- **A table loaded once a night is judged a day later.** After the nightly load the newest day
  with rows is yesterday, which this check takes as possibly still filling; yesterday is
  judged once today has rows. Judging "yesterday by the scan's clock" instead would report a
  feed that stopped a second time next to freshness, and would be a day off for a source
  whose timestamps are in another time zone than the scan. A setting per table ("loaded in
  nightly batches") can close this with the check editor.
- **The table's rows decide whether the check applies**, not the sample's: with a sample
  of 500 rows the check would otherwise disappear, and an approved one with it. For the same
  reason a sampled table is not turned away for the span of its sample; too few days then
  show in the query and give no verdict.
- **An independent review before the merge** found the four things above that the first
  version got wrong (dates ahead of the scan, the empty day on an uneven feed, the sample in
  the gate, a saved check without its settings).
- **Days are the source's calendar days** as `CAST(... AS DATE)` gives them; no time zone is
  applied.
- **The shop's events now cover 42 days** (were 7), so the check has a feed to judge; the
  drift twin leaves the events' last complete day without rows and spreads its rows over the
  five weeks before it. A day that kept a fifth of its rows (about 6 in the smallest shop)
  sat below the interval's lower end (the largest of 27 errors at 41 days of history) only in
  some of the shops the benchmark draws, so `test_benchmark_small_run` found the fault or not
  depending on the hour the run started; a day without rows is short whatever the interval
  (behaviour 4) and is found in all of them.

## Acceptance criteria

- [x] A feed with a weekly cycle passes on each day of the week; a weekday with a fifth of its
      rows, and a day without rows, are findings with day, rows and interval.
- [x] Rows dated after the scan (two days ahead, year 9999) and a date column that runs ahead
      of today change neither the day judged nor the verdict; a day without rows is a finding
      on an uneven feed too; a sample of 300 rows keeps the check; a saved check without its
      settings uses the defaults.
- [x] A day with twice the rows, a dip above half, and a gap three weeks back are not
      reported; too few days give no check, too few rows a day give no verdict.
- [x] The clean shop's events feed is judged and ordinary; in the drift twin its last complete
      day is a finding, also with the feed stopped a month ago; three other clean shops stay
      silent.
- [x] `sahifa bench-accuracy --seeds 20 --rows 5000 --sample-rows 500`: 20 of 20 days without
      rows detected, 0 unexpected results, 0 findings of 80 locked baselines on new clean data.
- [x] `make lint` and `make test` pass, with the Postgres source.

## Test cases

Core (`core/tests/test_volume_trend.py`): `test_an_ordinary_day_passes_with_its_weekly_cycle`,
`test_a_short_weekday_is_a_finding`, `test_a_day_without_rows_is_a_finding`,
`test_more_rows_and_a_small_dip_are_not_reported`, `test_an_earlier_gap_is_history_not_a_finding`,
`test_too_few_days_or_rows_get_no_check_or_no_verdict`, `test_the_shop`,
`test_new_clean_data_stays_silent`, `test_dates_after_the_scan_are_left_out`,
`test_a_date_column_that_runs_ahead_is_judged_up_to_the_scan`,
`test_a_day_without_rows_is_reported_on_an_uneven_feed`, `test_a_small_sample_keeps_the_check`,
`test_a_saved_check_without_its_settings_uses_the_defaults`,
`test_a_sample_that_misses_the_old_days_keeps_the_check`.
Benchmark (`core/tests/test_accuracy.py`): the short day is recounted from the files;
`test_every_check_has_a_fault`, `test_benchmark_small_run`.

## Out of scope

- More rows than usual (a double load): duplicate rows and uniqueness report what a double
  load does to the data.
- Hourly feeds and other cycles than the week.
- A chart of rows per day in the web app.

# Spec 027 — Anomalies as findings, thresholds on the charts

Sprint 5, story S5-4 (check 17, `sah.metric_anomaly`: the check and its place in the web
app). Depends on: spec 024 (measure history), spec 025 and ADR-0017 (thresholds), spec 007 and
ADR-0005 (check lifecycle), spec 009 (findings across scans), ADR-0016. Packages: `core/`,
`api/`, `web/`, `docs/`.

Status: written and implemented by the nightly run of 28 November 2026 (ADR-0016).

## Goal

A column's page shows, for every measure, where the scans before put the newest scan, and
whether it is there. A person who wants to hear about it approves the column's *Unusual
measure* check; from then on an unusual reading is a finding like any other: it scores, it is
tracked across scans, it resolves itself when the measure is ordinary again, and it links to
the chart that shows why.

## User story

As a data engineer, I approve the anomaly check on `orders.amount`'s mean, and when a load
writes cents instead of euros I find "the mean of orders.amount was 41,200, outside the 390
to 430 that the 30 scans before it make ordinary" among the findings, one click from its chart.

## Interface

### Core

- `run_scan(..., history=...)`: per asset label, column and measure
  `{"period": 7 | None, "values": [readings, oldest first]}`.
- Check `sah.metric_anomaly`: accuracy, column, baseline (proposed until approved), medium,
  evaluated on the profile. One check per column and measure, key
  `sah.metric_anomaly:<asset>:<column>:<measure>`, parameters `{"measure", "rate": 0.05}`.
  The result's parameters carry `measured`: `value`, `readings`, `readings_needed` and, when
  judged, `expected`, `low`, `high`.
- `Check.needs_history`: true for this check; the accuracy benchmark leaves such checks out.
- `anomaly.within_share(threshold)`: a share's interval, kept in 0 to 1.

### API

No new route. `execute_scan` loads the history of the connection's approved anomaly checks
(`services.measures.scan_history`) and hands it to the scan.

### Web

- `/assets/$assetId/columns/$column`: each measure's chart has the id `measure-<name>`, a band
  for the interval the newest scan was judged by, a sentence with the verdict, and the next
  scan's interval (`GET /api/assets/{id}/measures/thresholds`).
- A stored finding of `sah.metric_anomaly` shows the link *Chart of this measure* to
  `/assets/<asset>/columns/<column>#measure-<name>`.

## Behaviour

1. **Proposed.** Every scan proposes one check per measure for each column with at least 100
   rows: the share of empty values for every column, the mean for number columns that are not
   keys or foreign keys. A proposal gets no verdict (0 evaluated, passes): its summary says
   how many scans a verdict takes.
2. **History.** When a scan starts, the API reads the stored measures (spec 024) of the columns
   whose anomaly check is `active` or `locked`, the 119 scans before it per column (the
   thresholds route reads 120 with the scan it judges), in one query. A scan that continues
   an unbroken daily series is judged with the weekly cycle and by that series only, as the
   thresholds route reads a history, once that series alone is long enough for a verdict;
   until then, and for any other scan, by every reading without a cycle. Stored times are
   finish times and a scan is judged when it starts, so "continues" allows for the scan's
   duration: half a day to a day and three hours after the last scan finished.
3. **Verdict.** The check takes the measure from this scan's profile, computed as spec 024
   stores it, and the interval from the readings before (spec 025: median baseline, conformal
   width, rate 5 %). Too few readings (22 at 5 %, 33 with a weekly cycle): no verdict, as for a
   proposal. Otherwise 1 evaluated, and 1 failed when the value is outside the interval. A
   share's interval is kept in 0 to 1.
   No verdict is not a pass: an open finding of the check stays open through a scan that
   judged nothing (too few scans, a column without values).
4. **Finding.** An unusual reading of an approved check is a finding with the value, the
   interval and the number of scans behind it in its summary and its example. It follows spec
   009: the next ordinary reading resolves it. The unusual reading becomes history too, so a
   level that stays is ordinary after a few scans; that is the method (ADR-0017), and the
   next step says so.
5. **Chart.** The column page asks for the thresholds next to the history. Where the newest
   scan was judged, the chart scales over values and interval, draws the interval as a band
   and says "Ordinary" or "Unusual" with the range; an unusual scan's mark and sentence are
   set off in colour and in words. Without enough scans it says how many are missing. If the
   thresholds cannot be loaded the page shows the history alone.
6. **Link.** The finding's link opens the column page at the measure's chart, which is
   outlined as the target.

### Decisions

- **A core check, with the history handed in**, not a step in the API after the scan: the
  finding then has a check with a lifecycle, counts in the score the core computes and needs
  no second way into the report. The core stays free of storage: it gets plain lists.
- **One check per column and measure.** A person approves what they want to hear about, each
  finding names one measure and links to one chart, and the false-alarm rate of 5 % is that
  check's own. One check for all measures of a column would report about one scan in seven
  for three measures, or need 60 scans of history to correct for it.
- **Empty values and mean only.** These are the two measures the catalogue names that a
  single column owns. Distinct share moves with sampling and is covered by the distribution
  check (spec 026) for columns with few values; the row count belongs to the table (check 29).
  Their charts show thresholds all the same.
- **History only for approved checks.** A store has tens of thousands of columns; loading 120
  scans for each to give proposals a verdict nobody asked for would cost a scan's start
  hundreds of megabytes.
- **Nothing to lock.** The baseline is the history, not a parameter; `active` and `locked`
  behave the same.
- **An approved check keeps judging when a daily series breaks.** An extra scan ends the
  series the weekly cycle is read from; the new series is too short for a verdict with the
  cycle for a month. In that time the check judges by every reading without the cycle rather
  than not at all. The chart's band (spec 025) is absent in that window: the thresholds route
  keeps its rule. An independent review of this change found this, and that a scan without a
  verdict would have resolved an open finding.
- **A check that evaluated nothing does not count in a score** (review finding). Until now a
  scoring check with 0 evaluated rows entered its dimension as a perfect result; for a column
  with no other accuracy check, an approved but unjudged anomaly check would have given it an
  accuracy of 100 %. Such a result is listed and adds no dimension, score or check count.
  This holds for every check (a range baseline on a column that is all empty, for one), and
  no stored score of the test shops changes by it.
- **A proposal is never judged**, also when a caller of `run_scan` hands history for it.
- **No smallest effect.** A column that never had an empty value and now has one is reported:
  the interval of a constant history has no width. It is an approved check on a measure
  somebody chose.

## Acceptance criteria

- [x] A scan proposes the anomaly checks of behaviour 1; none is judged or scored.
- [x] With history handed in, an approved check passes on an ordinary reading and is a
      finding on an unusual one, with value, interval and scans in the summary; too little
      history judges nothing; a weekly cycle in the history is used.
- [x] Through the API: propose, approve, ordinary scan passes, changed data gives an open
      finding of `sah.metric_anomaly`, restored data resolves it.
- [x] The check reads a measure exactly as the API stores it (a test compares both sides).
- [x] The column page shows band, verdict and next interval per measure, and still works
      without thresholds.
- [x] An anomaly finding links to `…/columns/<column>#measure-<name>`; other findings do not.
- [x] `make lint` and `make test` pass.

## Test cases

Core (`core/tests/test_metric_anomaly.py`): `test_proposed_per_column_and_measure_without_a_verdict`,
`test_ordinary_reading_passes`, `test_unusual_mean_is_a_finding`,
`test_first_empty_values_are_unusual`, `test_too_little_history_judges_nothing`,
`test_weekly_history_is_read_with_its_cycle`, `test_measures_are_the_stored_ones`,
`test_readings_too_large_to_compute_with_judge_nothing`;
`core/tests/test_accuracy.py::test_every_check_has_a_fault` (history checks are outside the
benchmark).

API (`api/tests/test_anomaly_findings.py`): `test_approved_anomaly_check_reports_and_resolves`,
`test_the_check_reads_measures_as_they_are_stored`, `test_readings_before_a_scan_follow_the_series`,
`test_a_broken_series_keeps_an_approved_check_judging`, `test_an_unjudged_anomaly_check_is_not_a_pass`.

Web (`web/src/__tests__/ColumnMeasures.test.tsx`, `FindingsAcross.test.tsx`): the sentence per
verdict, the chart's scale over the interval, the measure of a finding, band and mark on the
page, the page without thresholds, the finding's link.

## Out of scope

- A setting for the rate per check, and creating a check from the chart: with the check editor.
- Anomalies of the row count and late loads: check 29 (`sah.volume_trend`), open in `TASKS.md`.
- A chart of the interval over time (it is drawn for the newest scan only).
- One scan in which check and chart can disagree: the scan that itself ends a daily series
  (it finishes more than 27 hours after the one before). The check judged it when it started,
  as the series' next scan and with the weekly cycle; the chart reads the stored history
  afterwards, without the cycle. Storing the interval a scan was judged by next to its
  measures closes this, and is what the chart of the interval over time needs anyway.

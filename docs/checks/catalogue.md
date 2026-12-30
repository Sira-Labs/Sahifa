# Check catalogue — the first 30

Thirty checks in six dimensions, plus store-health items that are reported but not scored.
**R1** checks ship in release 0.1; **R2** and **R3** checks need the profile history, the UI
for custom rules, or mining that is not built yet. Sources for the methods are in
`docs/research/03-research-methods.md`; the reference implementation we compared against is
DataKitchen TestGen (research 01).

Column roles used below are inferred per column (spec 002): **key** (declared primary key or
unique constraint, a column named `id`, or `<asset>_id` with ≥ 99 % distinct values),
**foreign_key** (declared, or `<name>_id` that is not a key), **timestamp** (date or
timestamp type), **measure** (other numbers), **description** (text with mean length > 50),
**attribute** (everything else).

## Overview

| # | Check | Dimension | Level | Kind | Severity | Evaluation | Release |
|---|---|---|---|---|---|---|---|
| 1 | `sah.not_null` | completeness | column | rule | critical for key and foreign_key, high for timestamp, low otherwise | sql | R1 |
| 2 | `sah.not_blank` | completeness | column | rule | medium | sql | R1 |
| 3 | `sah.row_count` | completeness | asset | rule | critical | sql | R1 |
| 4 | `sah.type_conformance` | validity | column | rule | medium | sql | R1 |
| 5 | `sah.semantic_format` | validity | column | rule | high | python | R1 |
| 6 | `sah.pattern` | validity | column | baseline | medium | sql | R1 |
| 7 | `sah.accepted_values` | validity | column | baseline | high | sql | R1 |
| 8 | `sah.length` | validity | column | baseline | low | sql | R1 |
| 9 | `sah.whitespace` | validity | column | rule | low | sql | R1 |
| 10 | `sah.non_printing` | validity | column | rule | medium | sql | R1 |
| 11 | `sah.code_list` | validity | column | manual | high | sql | R2 |
| 12 | `sah.range` | accuracy | column | baseline | high | sql | R1 |
| 13 | `sah.outliers` | accuracy | column | rule | low | sql | R1 |
| 14 | `sah.future_dates` | accuracy | column | rule | high | sql | R1 |
| 15 | `sah.implausible_dates` | accuracy | column | rule | medium | sql | R1 |
| 16 | `sah.distribution_shift` | accuracy | column | baseline | medium | profile | R2 ✅ |
| 17 | `sah.metric_anomaly` | accuracy | column | baseline | medium | profile and history | R2 ✅ |
| 18 | `sah.foreign_key` | consistency | column | rule | critical | sql | R1 |
| 19 | `sah.column_order` | consistency | asset | rule | high | sql | R1 |
| 20 | `sah.casing_variants` | consistency | column | rule | low | python | R1 |
| 21 | `sah.mixed_types` | consistency | column | rule | medium | sql | R2 |
| 22 | `sah.functional_dependency` | consistency | asset | baseline | medium | sql | R3 ✅ |
| 23 | `sah.aggregate_balance` | consistency | asset | manual | high | sql | R2 |
| 24 | `sah.schema_drift` | consistency | asset | baseline | high | profile | R2 ✅ |
| 25 | `sah.unique` | uniqueness | column | rule | critical | sql | R1 |
| 26 | `sah.duplicate_rows` | uniqueness | asset | rule | high | sql | R1 |
| 27 | `sah.near_duplicates` | uniqueness | asset | rule | medium | records | R3 ✅ |
| 28 | `sah.freshness` | currentness | asset | baseline | high | sql | R1 |
| 29 | `sah.volume_trend` | currentness | asset | baseline | high | profile and a query | R2 ✅ |
| 30 | `sah.custom_sql` | any | asset | manual | as set | sql | R2 ✅ |

R1 ships 20 checks (1–10, 12–15, 18–20, 25, 26, 28). Of R2, checks 16 (spec 026), 17 (spec 027),
24 (spec 028), 29 (spec 029) and 30 (spec 034) exist; checks 11, 21 and 23 are open. Of R3,
check 22 exists (spec 041) and check 27 as R3's record linkage (spec 042).
The rule packs of R2 (`sap.`, spec 036; `eu.`, spec 037) are listed below the thirty.

## Completeness

### 1. `sah.not_null` — Missing values

- **Applies to:** every column.
- **Fails:** `column IS NULL`.
- **Parameters:** `max_fail_ratio`: 0 for key, foreign_key and timestamp roles and for columns
  declared `NOT NULL`; 1.0 otherwise, which means the column's null share lowers the
  completeness score but raises no finding until the owner tightens it. Retiring the check
  marks a column as optional and removes it from the score.
- **Why this way:** a column that is 40 % empty is a completeness fact (ISO 25012 measures
  it this way) but often a legitimate optional field. Scoring it at low weight keeps the
  score honest without flooding the inbox.
- **Explain:** "{failed} of {evaluated} rows have no value in {column} ({fail_pct})."

### 2. `sah.not_blank` — Blank and placeholder values

- **Applies to:** text columns.
- **Fails:** the trimmed value is empty, or its lower-case form is one of `n/a`, `na`, `null`,
  `none`, `nil`, `-`, `--`, `?`, `unknown`, `undefined`, `#n/a`.
- **Parameters:** `max_fail_ratio` 0; `tokens` (the list above, editable).
- **Why:** placeholders hide missing values from `IS NULL` checks (TestGen's "non-standard
  blanks").
- **Explain:** "{failed} values in {column} are blank or a placeholder such as 'N/A'."

### 3. `sah.row_count` — Empty table

- **Applies to:** every asset. **Fails:** the asset has no rows.
- **Baseline (R2):** a row-count band from the history (`sah.volume_trend` covers growth).
- **Explain:** "{asset} has no rows."

## Validity

### 4. `sah.type_conformance` — Values of the wrong type

- **Applies to:** text columns where at least 90 % of non-null values look like numbers or at
  least 90 % look like dates (ISO `YYYY-MM-DD[ T]…`, `DD.MM.YYYY`, `DD/MM/YYYY`,
  `MM/DD/YYYY`). Columns whose numeric-looking values have leading zeros are codes, not
  numbers, and are skipped.
- **Fails:** a non-null value that does not look like the majority type.
- **Explain:** "{failed} values in {column} are not {expected_type}s, although {majority_pct}
  of the column is."

### 5. `sah.semantic_format` — Invalid email, IBAN, VAT ID, …

- **Applies to:** text columns whose semantic type was inferred (at least 80 % of sampled
  values pass one validator).
- **Validators (R1):** `email` (RFC 5322 simplified: one `@`, a dotted domain), `url`
  (`http(s)://host…`), `uuid` (8-4-4-4-12 hex), `iban` (ISO 13616: country, length per
  country, mod-97 = 1), `eu_vat` (the 27 EU formats plus `XI`; format only, no VIES lookup),
  `iso_country` (ISO 3166-1 alpha-2 and alpha-3), `iso_currency` (ISO 4217 alpha-3),
  `phone_e164` (`+` and 8–15 digits after removing spaces, dashes and brackets),
  `postcode_de` (five digits, `01001`–`99998`).
- **Fails:** a non-null value that does not pass the column's validator.
- **Evaluation:** Python over `(value, count)` groups (the checksum cannot be pushed down
  portably).
- **Explain:** "{failed} of {evaluated} values in {column} are not valid {semantic_label}s."

### 6. `sah.pattern` — Value shape changed (baseline)

- **Applies to:** text columns whose top three pattern classes (`A` for letters, `9` for
  digits, punctuation kept) cover at least 99 % of non-null values, with at least 50 values.
- **Fails:** a value whose pattern class is not among them.
- **Explain:** "{failed} values in {column} do not have the usual shape ({patterns})."

### 7. `sah.accepted_values` — Unexpected category (baseline)

- **Applies to:** columns with 2–20 distinct values, at least 50 non-null values and a
  distinct ratio at or below 20 %.
- **Fails:** a value outside the observed set.
- **Explain:** "{failed} rows in {column} have a value outside {values}."

### 8. `sah.length` — Text too short or too long (baseline)

- **Applies to:** text columns with at least 50 values. **Parameters:** observed min and max
  length. **Fails:** a value outside them.

### 9. `sah.whitespace` — Leading or trailing spaces

- **Applies to:** text columns. **Fails:** `value <> trim(value)`.
- **Why:** breaks joins and equality filters silently.

### 10. `sah.non_printing` — Control and invisible characters

- **Applies to:** text columns. **Fails:** the value contains a control character (U+0001–
  U+0008, U+000B, U+000C, U+000E–U+001F, U+007F), a no-break space (U+00A0), a zero-width
  space (U+200B) or a byte-order mark (U+FEFF).

### 11. `sah.code_list` — Value in a reference list (R2)

A manual check against a list the owner uploads or a built-in code list (ISO 3166-2
subdivisions, NUTS regions, ICD-10).

## Accuracy

### 12. `sah.range` — Outside the observed range (baseline)

- **Applies to:** numeric, date and timestamp columns with at least 50 values.
- **Parameters:** `min`, `max` as observed. **Fails:** a value outside them.
- **R2:** the bounds come from the history with a chosen false-alarm rate.

### 13. `sah.outliers` — Extreme values

- **Applies to:** numeric columns (role measure) with at least 30 values and a non-zero MAD.
- **Fails:** `|x − median| / (1.4826 · MAD) > 6`.
- **Parameters:** `max_fail_ratio` 0.01 (heavy tails are normal for amounts).

### 14. `sah.future_dates` — Dates in the future

- **Applies to:** date and timestamp columns, except names containing `due`, `expir`,
  `valid_to`, `valid_until`, `end`, `until`, `planned`, `scheduled`, `deadline`, `forecast`.
- **Fails:** value later than scan time plus one day.

### 15. `sah.implausible_dates` — Dates before 1900 or after 2200

- **Applies to:** date and timestamp columns.
- **Fails:** value before 1900-01-01 or after 2200-01-01 (catches 0001-01-01 and
  9999-12-31 sentinels).

### 16. `sah.distribution_shift` — Distribution changed (baseline, R2, spec 026)

- **Applies to:** columns with at least 100 values that are not keys, foreign keys, timestamps
  or personal data: number columns, and text or integer columns with 2 to 20 distinct values.
- **Baseline:** the distribution in the scan that proposed the check, as the profile has it:
  minimum, five quantiles and maximum for numbers; the count per value for few values. Later
  scans are compared with the locked baseline (not with the previous scan: a slow drift would
  never show, and a change would be accepted without anyone deciding).
- **Fails, numbers:** the Kolmogorov–Smirnov distance is at least 0.1 and above what two
  samples of that size differ by chance (one in a thousand). The Wasserstein distance in
  interquartile ranges says how far the values moved.
- **Fails, few values:** the Jensen–Shannon distance is at least 0.1 and PSI is above its
  critical value (a chi-square quantile scaled by the two sample sizes), instead of the
  0.1/0.25 rule of thumb.
- **Counts:** the smallest number of rows that must have changed. Thresholds are on effect
  size: large tables make every test significant.
- **Benchmark** (23 Nov 2026, `sahifa bench-accuracy --seeds 20 --rows 5000 --sample-rows 500`):
  40 of 40 shifted columns detected, 0 unexpected results, 0 findings of 200 locked baselines
  on a clean shop of another seed. The count is exact for the value mix (52 % of the groups);
  for numbers it is a lower bound from seven points of the distribution.

### 17. `sah.metric_anomaly` — Unusual measure (baseline, R2, specs 025 and 027)

- **Applies to:** columns with at least 100 rows; one check per measure: the share of empty
  values for every column, the mean for number columns that are not keys.
- **Baseline:** the measure in the scans before (spec 024), not a parameter: a median
  baseline (with a weekly cycle for an unbroken series of daily scans) and a conformal
  interval at a false-alarm rate of 5 % (Auto-Validate-by-History; spec 025, ADR-0017: medians
  instead of STL).
- **Fails:** the scan's value is outside the interval. A verdict takes an approved check and
  22 earlier scans (33 with the weekly cycle); proposals and short histories judge nothing.
- **Explain:** "The mean of {asset}.{column} was {value} in this scan, outside the {low} to
  {high} that the {n} scans before it make ordinary." The finding links to the measure's chart.
- Distinct share and row count have thresholds on their charts
  (`GET /api/assets/{id}/measures/thresholds`) and no check: see spec 027.

## Consistency

### 18. `sah.foreign_key` — Orphan references

- **Applies to:** declared foreign keys, and inferred ones: a column `<name>_id` where the
  scan contains an asset named `<name>`, `<name>s` or `<name>es` with a unique key column
  `id` or `<name>_id`, and at least 90 % of the sampled values are found there.
- **Fails:** a non-null value not found in the parent's key column (the full parent, not its
  sample).
- **Explain:** "{failed} rows in {asset}.{column} refer to {parent} rows that do not exist."

### 19. `sah.column_order` — Start after end

- **Applies to:** pairs of date, timestamp or numeric columns in one asset named
  `X_start`/`X_end`, `start_X`/`end_X`, `X_from`/`X_to`, `valid_from`/`valid_to`,
  `created_at`/`updated_at`, `min_X`/`max_X`.
- **Fails:** both values present and the first is greater than the second.

### 20. `sah.casing_variants` — Same value, different spelling

- **Applies to:** text columns with 2–10,000 distinct values.
- **Fails:** a row whose value has the same lower-case, trimmed form as a more frequent
  different value (`Berlin`, `berlin `, `BERLIN`).
- **Evaluation:** Python over `(value, count)` groups.

### 21, 23 (R2)

`sah.mixed_types` (a text column with a mix of numbers and words between 30 % and 90 %) and
`sah.aggregate_balance` (a child sum equals a parent total) are open.

### 22. `sah.functional_dependency` — One column determines another (baseline, R3, spec 041)

- **Applies to:** every table with at least two eligible columns: not personal (by name or
  inferred semantic type), 2 to 500 distinct values, at least 30 non-null rows, not unique.
  At most the 8 coarsest are searched, on a sample of up to 1,000 rows.
- **Proposes:** determinants of one or two columns, mined HyFD-style and ranked by confidence
  (1 − rows breaking them / rows they apply to; at most 2 % breaking rows); at most five
  proposals per table, strongest first. A row breaks a dependency when its dependent value is
  not the most frequent one of its determinant group (G1 error). Mined constraints are mostly
  false, so they are always proposed, never active on their own (research 03).
- **Baseline:** the column names and the confidence are recorded in the parameters; the
  columns are the determinant's followed by the dependent. Once locked, every scan reports the
  rows that break it.
- **Explain:** "{k} of {n} rows of {asset} break city → country ({pct})." Examples are the
  differing (determinant → dependent) pairs, most frequent first; a two-column determinant
  joins its values with `", "` (`a0, b0 → cX`).

### 24. `sah.schema_drift` — Schema changed (baseline, R2, spec 028)

- **Applies to:** every table.
- **Baseline:** the table's columns and the types the source reports, in the scan that
  proposed the check; later scans are compared with the locked baseline.
- **Fails:** a baseline column is gone, has another type, or a column is new. A rename shows
  as one gone and one new; the order of columns is not compared.
- **Explain:** "The schema of {asset} changed against its baseline: 1 removed, 1 new (2 of 7
  columns)." Each difference is an example (up to 50; the counts are always complete).

## Uniqueness

### 25. `sah.unique` — Duplicate keys

- **Applies to:** key-role columns and declared unique constraints.
- **Fails:** rows beyond the first occurrence of each value, `count(col) − count(distinct
  col)` on the sample.

### 26. `sah.duplicate_rows` — Identical rows

- **Applies to:** every asset with at least two scalar columns. JSON and binary columns are
  left out of the comparison.
- **Fails:** rows beyond the first occurrence of an identical row.

### 27. `sah.near_duplicates` — Probable duplicate records (rule, R3, spec 042)

- **Applies to:** every table whose profile has at least two suitable text columns: the
  `MAX_COLUMNS` (5) text columns with the most distinct values, at least two each
  (`entity.matching_columns`).
- **Linkage:** up to `MATCH_ROWS` (2,000) rows are linked with Splink's Fellegi–Sunter model
  on DuckDB. When the sample is larger, the read is a consistent sample by the content of
  the compared columns: every row whose normalised record (lower case, runs of Python's
  whitespace — `\s` in RE2 is ASCII-only, the no-break space counts too — as one space, the
  values joined with `chr(31)`) hashes — `md5` of the record, its first 15 hex digits — to
  one bucket of `step = ceil(sample rows / (0.9 × 2,000))`. Identical records share a hash
  and are read together, so a copy written right after its original is never skipped (a
  stride over row numbers missed every adjacent pair), and the `LIMIT` never splits a group:
  when the row one past the limit carries the same record, that record's rows before the
  limit are dropped from the read; **above `MATCH_ROWS`
  the model is not fitted**: the check compares the rows identical after normalisation
  (`entity.exact_duplicates`), for which both rows of a pair are in the sample or neither.
  A pair that differs in a compared value (a typo) is not claimed above the limit — the
  summary says so, and a table with only such pairs gets no check. Row ids come from
  `row_number() OVER (ORDER BY <hash>, <columns>)`, so they follow the records' values
  rather than the engine's scan order (rows identical in the compared columns tie). Every
  compared column is a Jaro-Winkler comparison (exact, ≥ 0.9, ≥ 0.7, else) on its value
  lower-cased with runs of whitespace as one space; the candidate pairs come from blocking
  rules on the first `BLOCK_CHARS` (3) characters of a column's value (a column whose
  largest block would have more than `MAX_BLOCK` (250) rows is no blocking key). The model
  is fitted unsupervised on those rows: u by random sampling with a fixed seed, m by
  expectation-maximisation on a blocking key, tried from the most distinct prefixes (the
  finest blocks) in turn — when every pass fails, the default m values are kept with the
  estimated u — so the same sample gives the same links.
- **Proposed:** the check exists when the comparison finds at least one pair (match
  probability of at least `THRESHOLD` (0.9) from the model, or a group identical after
  normalisation above `MATCH_ROWS`). **Columns:** the compared columns.
- **Fails:** every row of a linked cluster but its first (the rows one entity is written as).
  An example names two such rows (each its compared values, cut at 40 characters) and the
  match weight of the link that joined them — or `(identical after normalisation)` above
  `MATCH_ROWS`; it is masked when a compared column is a personal type, as every example of
  such a check.
- **Summary:** "10 of the 1,010 rows compared in customers are probable duplicates of another row (0.99 %)." Above `MATCH_ROWS`: "… are identical duplicates of another row after normalisation (…); above 2,000 rows the check compares records identical after normalisation, not probable duplicates." The 95 % interval uses the table's row count as the population, also when the read is a content sample above `MATCH_ROWS`; when the scan sampled the table, the count is scaled by `population/sample_rows` (both rows of a pair must survive that sample). A `records` finding carries its read query in `sql`, through the relation's prefix (the sample CTE on Postgres).
- **Not in the accuracy benchmark:** mined from the rows as records (`generated = False`),
  like `sah.custom_sql`; `test_entity_resolution.py` holds the planted-duplicate tests.
  The shop's faulty twin writes `max(2, customers // 100)` customers twice (doubled spaces
  in the name, the e-mail in capitals, the same phone, IBAN, city and country).

## Currentness

### 28. `sah.freshness` — Data not updated (baseline)

- **Applies to:** assets with a timestamp-role column named `*_at`, `*_time`, `*_date`,
  `ts`, `timestamp`, `loaded_at`, `updated` or `created`; the newest such column is used.
- **Parameters:** `max_age`: twice the current age of the newest value, at least one day,
  rounded up to whole hours. **Fails:** newest value older than `max_age` at scan time.
- **R2:** `max_age` from the observed arrival cadence (`sah.volume_trend`).

### 29. `sah.volume_trend` — Rows missing for a day (baseline, R2, spec 029)

- **Applies to:** tables with a feed timestamp (the column freshness uses) that spans at
  least 35 days.
- **Baseline:** the rows per day of that timestamp in the table itself, the last 56 days,
  read with one query on the whole table: the median of the same weekday in the last four
  weeks and a conformal interval at 5 % (spec 025).
- **Fails:** the day before the newest day with rows has fewer rows than the interval's lower
  end and at most half of the expected rows. A verdict takes 33 days of history and an
  expected 20 rows a day.
- **Explain:** "{asset} has {rows} rows for {day} (by {column}); the {n} days before it make
  {low} to {high} ordinary, and about {expected} were expected."
- **Benchmark** (19 Dec 2026, 20 seeds): 20 of 20 days without rows detected, 0 unexpected
  results, 0 findings of 80 locked baselines on new clean data.

### 30. `sah.custom_sql` (R2)

A rule a person writes for one table (spec 034, ADR-0018): the condition that is true for a
failing row, as it would follow `WHERE`. Never generated; active from the moment it is written.

- **Evaluated:** every row of the sample. **Fails:** the rows for which the condition is true.
- **What a condition may use:** the table's columns (bare or as `s.column`); numbers, text,
  `TRUE`, `FALSE`, `NULL`, `CURRENT_DATE`, `CURRENT_TIMESTAMP`, `INTERVAL`; `AND`, `OR`, `NOT`,
  comparisons, `IS [NOT] NULL`, `IS [NOT] DISTINCT FROM`, `BETWEEN`, `IN`, `LIKE`, `ILIKE`,
  regular expressions, `CASE`; `+ - * / %`, `abs`, `round`, `floor`, `ceil`, `sign`,
  `greatest`, `least`; `lower`, `upper`, `length`, `trim`, `substring`, `left`, `right`,
  `position`, `starts_with`, `||`, `concat`, `coalesce`, `nullif`; `CAST` and
  `TRY_CAST` (DuckDB) to text, numbers, boolean, date, time and timestamp; `EXTRACT`, `date_trunc`;
  and other tables of the same source in `EXISTS (SELECT …)`, `IN (SELECT …)` or a `SELECT`
  in brackets, with joins, `GROUP BY`, `HAVING` and `count`, `sum`, `avg`, `min`, `max`.
- **Refused, by name:** everything else: any other function, statements, `UNION`, `WITH`,
  window functions, `ORDER BY`, `LIMIT`, files, tables that are not assets of the source.
- **Never sent as typed:** Sahifa parses the condition and sends SQL it renders itself, with
  every identifier quoted. The stored text is checked again at every scan.
- **Personal data:** a column recognised as personal is tested with `IS [NOT] NULL`, measured
  with `length` or compared with other columns, and nothing else: a fixed value could hide
  in any other use.
- **Limits:** 25 rules per table; each is counted in a statement of its own within the
  statement timeout, on DuckDB too.
- **Explain:** "{failed} of {rows} rows of {asset} fail the custom rule “{name}” ({share})."
  With an example column, up to five of its values (masked when personal); the segment the
  failing rows cluster in, as for generated checks.
- **Cannot run:** a condition the source refuses (a text compared with a number, a table that
  is gone, the timeout) is listed as unevaluated; the table's other checks keep their results.

## SAP pack (R2, ADR-0014, spec 036)

Generated when a profile looks like SAP data: a `MANDT` column, or three columns named like SAP
fields (`MATNR`, `KUNNR`, `ERSDA`, `WAERS`, ...). Same manifest, result and scoring as the
generic checks. Detection and checks: `core/src/sahifa_core/sap.py`, `checks/sap_pack.py`; the
anonymised sample: `sap_sample.py`.

| Check | Dimension | What it catches |
|---|---|---|
| `sap.dats_valid` | validity | `CHAR(8)` dates that are not valid `YYYYMMDD`; `00000000` counts as missing, not invalid |
| `sap.alpha_conversion` | consistency | keys (`MATNR`, `KUNNR`, `LIFNR`) zero-padded in some rows and not in others |
| `sap.currency_reference` | consistency | non-zero amounts without a currency key, or with an unknown one (`TCURC`) |
| `sap.unit_reference` | consistency | non-zero quantities without a unit of measure (`T006`) |
| `sap.client_consistency` | consistency | rows or references crossing clients (`MANDT`) |
| `sap.deletion_flag_share` | store health | share of rows flagged for deletion (`LOEKZ`, `LOEVM`, `LVORM`; any non-blank value) |

- **`sap.dats_valid`:** evaluated are the non-null values other than `00000000`; fails a value
  that is not a valid calendar date in `YYYYMMDD`. A DATS field read as a whole number (no
  quotes) is found too; `00000000` keeps the column text. A column with no real `YYYYMMDD`
  date among its top values (a 0/1 flag column, an all-zero counter) is no DATS column.
- **`sap.alpha_conversion`:** parameter `width` (the most frequent value length); fails a value
  of another length that is not all zeros. All digits only: signs, decimal points and
  exponents are no ALPHA key.
- **`sap.currency_reference`:** one check per amount column of an asset with a currency key
  column (`WAERS`, `HWAER`, `KWAER`, `RWAER`); evaluated are the non-zero amounts; fails a
  missing, blank or unknown key. Known keys are ISO 4217 and SAP's legacy currencies, plus the
  keys of a `TCURC` asset of the scan when the source has one. One key column qualifies every
  amount of the asset: `WAERS` when the asset has it, else the first key column; a second
  currency key is not paired per amount.
- **`sap.unit_reference`:** likewise for quantities (`MENGE`, ...) and unit columns (`MEINS`,
  `MSEHI`, `GEWEI`, `VOLEH`); known units are the common SAP units, plus the units of a
  `T006` asset of the scan when the source has one.
- **`sap.client_consistency`:** on the `MANDT` column, `clients` are the values holding at least
  a tenth of the rows; a row of another client fails. On an SAP key column (`MATNR`, `KUNNR`,
  `LIFNR`, `WERKS`, `BUKRS`, `EBELN`, `VBELN`, `SAKNR`, `KOSTL`, `AUFNR`, `VKORG`) whose column
  exists in another asset with distinct values and a `MANDT` column, the parent row must exist
  in the same client; blank and all-zero (initial) values are no reference, and a candidate is
  kept only when nine of ten references match. The parent is a name-based guess (`MATNR` in
  `MARA`, `KUNNR` in `KNA1`, ...) until the data dictionary is read (`DD03L`/`DD08L`, later).
- **`sap.deletion_flag_share`:** a store health item, not a check: an SAP table's `LOEKZ`,
  `LOEVM` or `LVORM` column with non-blank values reports how many rows and the share.

## European pack (R2, ADR-0019, spec 037)

Three rule checks on columns that name a European postcode, a VAT identification number or a
national identification number; same manifest, result and scoring as the generic checks.
Values are judged by the rules of their country: `core/src/sahifa_core/europe.py`,
`checks/eu_pack.py`; the anonymised sample: `europe_sample.py`. No VIES or registry lookup.

| Check | Dimension | What it catches |
|---|---|---|
| `eu.postcode` | validity | postcodes that are not of the country the column name or the asset's country column names (16 countries) |
| `eu.vat_id` | validity | VAT identification numbers of a known prefix whose format or check digit is wrong (check digit: AT, BE, DE, DK, ES, FI, FR, IT, LU, PL, PT, SE) |
| `eu.national_id` | validity | German Steuer-ID, Dutch BSN or Belgian national number with a wrong check digit |

- **`eu.postcode`:** parameter `country`. The country is the strongest evidence first: a
  country code as the name's last word (`postcode_pl`, `code_postal_be`; never a code inside
  the name, so `zip_at_checkout` names no country), else the asset's country column when it
  holds one country (alpha-2 or alpha-3; a country outside the pack's rules such as `US`
  means no check), else the name's own word for the postcode (`plz`, `code_postal`,
  `codice_postale`, ...), else — only for a table without a country column — the inferred
  type `postcode_de` (`sah.semantic_format`'s guess). Without a country named there is no
  check (digits alone do not say which country). A postcode-named column whose values do not
  look like a postcode of any known country gets no check either (counted over all its
  values, not only the shown ones): a name alone is not evidence (`cap` holding words, a
  `postal_address` column of addresses). A whole-number
  column is checked with its digits as stored. Spaces and dashes are ignored. Known: AT, BE,
  CH, CZ, DE, DK, ES, FI, FR, IT, LU, NL, NO, PL, PT, SE, each with its format and range (DE
  `01001`–`99998`, NL four digits and two letters, FR five digits `01000`–`99999` or
  `2A`/`2B` and three, PL with or without the dash). Not personal: examples are shown.
- **`eu.vat_id`:** the format of `semantics.EU_VAT` for the value's two-letter prefix (incl.
  `EL`, `XI`) and, where the country's number has one, the check digit. The Netherlands is
  format only (a one-person business's number need not pass the 11-test since 2020; ADR-0019).
  The check is that of an `eu_vat` column or of a name that is a VAT identifier (`vat_id`,
  `ust_idnr`, `tva_intra`, `partita_iva`, ...) — a known one-word name, or every word a VAT
  word or an identifier word; `vat_status`, `vat_rate`, `tva_rate`, `iva_amount`,
  `vatican_city` and `derivative` are ordinary columns. Kept only when at least four in five
  values pass (evidence rule), so a column of digits that only has the format is dropped.
  Personal: examples masked, and the column's profile is masked with them.
- **`eu.national_id`:** parameter `kind`: `de_steuer_id` (11 digits, ISO 7064 MOD 11,10 and the
  repeat rule), `nl_bsn` (9 digits, 11-test), `be_national_number` (11 digits, mod 97, leading
  2 for numbers from 2000 on; month 0–12, or 20–32 and 40–52 for BIS numbers, including 20
  and 40 for month 00). Found by the column name as the whole flattened name (`steuer_id`,
  `steuerid`) or a whole word (`steuer_idnr`, `bsn`), never as a substring (`kunden_id_nr`,
  `obs_num`, `insza`); a whole-number column is checked with its digits as stored (a lost
  leading zero fails). Evidence rule as for `eu.vat_id`. Personal: examples masked; the
  column is judged personal by its name before any check is generated, so the profile stays
  masked when the check is dropped or retired, every check on it masks its examples, and no
  generic candidate that would repeat its values in its parameters (`sah.range`,
  `sah.outliers`, `sah.distribution_shift`, `sah.accepted_values`, the `mean` anomaly) is
  generated. Other national numbers (France's NIR, ...) are out of scope until the owner
  decides on their lawful basis.

## Store health (reported, not scored)

Each item carries its evidence and a next step (spec 045).

| Item | What it reports | Release |
|---|---|---|
| `store.empty_table` | assets with no rows | R1 |
| `store.no_primary_key` | Postgres tables without a declared primary key | R1 |
| `store.numbers_as_text` | text columns whose every value is a number without leading zeros | R1 |
| `sap.deletion_flag_share` | rows flagged for deletion in an SAP table's `LOEKZ`/`LOEVM`/`LVORM` column (spec 036) | R2 |
| `store.unused_table` | Postgres tables with no reads in a statistics window of at least 90 days (`pg_stat_user_tables`, snapshot taken before the scan reads; a scan's own reads count for every later scan, so the item shows only for a table no earlier scan in the window has read, and not for a regularly scanned one; spec 045, ADR-0022) | R3 |
| `store.duplicate_tables` | tables with the same columns whose sampled rows overlap (MinHash, spec 045) | R3 |
| `store.small_files` | Iceberg and Delta partitions with more than four data files (spec 045, Delta: spec 057) | R3 |
| `store.missing_index` | Postgres foreign keys without an index (spec 045) | R3 |
| `store.unused_index` | Postgres indexes without a scan in a statistics window of at least 90 days; unique, clustered and constraint indexes, indexes under a foreign key and members of a duplicate group are left out (spec 058) | R3 |
| `store.duplicate_index` | Postgres indexes of one table with the same definition; the one a constraint needs or the planner uses is kept (spec 058; Dexter and HypoPG are ruled out by ADR-0006) | R3 |
| `store.unindexed_filter` | Postgres with `pg_stat_statements`: a column of a table of 10,000 rows or more that statements of other logins filter on at least 100 times and that no index starts with; Sahifa's own statements are left out by login, statements inside functions too, and a table named without its schema counts only when no other relation of the database has that name (spec 059, ADR-0022) | R3 |

## Accuracy benchmark (release 0.1)

How well each R1 check finds faults that are known to be in the data, and how often it flags
data nobody broke (spec 014). Measured on 2026-10-07 at commit `7ead9e9`, pinned to 2 CPUs, in
2 min 49 s:

```
sahifa bench-accuracy --seeds 20 --rows 5000 --sample-rows 500
```

**How it is measured.** The benchmark uses the synthetic shop and its fault list, which is
counted from the final rows. For each of 20 seeds it runs five scans:
- the faulty shop;
- its clean twin;
- the drift twin, against the baselines the clean twin proposed, locked;
- a clean shop of another seed, against the same locked baselines;
- the faulty shop again, sampled at 500 rows.

The measures are counts per check, asset and column, whether or not a finding is raised. A
fault group is one seed × asset × column. "Unexpected" counts checks that flagged rows where no
fault was put in. Interval coverage is the share of fault groups on sampled assets where the
95 % interval holds the full-read pass ratio.

| Check | Kind | Fault groups (rows) | Detected | Count exact | Unexpected | Clean twin: findings, failing rows | Locked baseline on new data: findings | Sampled: detected | Sampled: interval coverage |
|---|---|---|---|---|---|---|---|---|---|
| `sah.not_null` | rule | 40 (480) | 100 % | 100 % | 0 | 0, 0 of 1,572,000 | – | 82 % | 92 % |
| `sah.not_blank` | rule | 20 (100) | 100 % | 100 % | 0 | 0, 0 of 358,000 | – | 90 % | 85 % |
| `sah.row_count` | rule | 20 (20) | 100 % | 100 % | 0 | 0, 0 of 100 | – | 100 % | – |
| `sah.type_conformance` | rule | 20 (120) | 100 % | 100 % | 0 | 0, 0 of 0 | – | 70 % | 100 % |
| `sah.semantic_format` | rule | 60 (378) | 100 % | 100 % | 0 | 0, 0 of 162,000 | – | 77 % | 90 % |
| `sah.pattern` | baseline | 20 (100) | 100 % | 100 % | 0 | – | 0 of 120 | – | – |
| `sah.accepted_values` | baseline | 20 (400) | 100 % | 100 % | 0 | – | 0 of 120 | – | – |
| `sah.length` | baseline | 20 (100) | 100 % | 100 % | 0 | – | 9 of 260 | – | – |
| `sah.whitespace` | rule | 20 (157) | 100 % | 100 % | 0 | 0, 0 of 358,000 | – | 100 % | 95 % |
| `sah.non_printing` | rule | 20 (60) | 100 % | 100 % | 0 | 0, 0 of 358,000 | – | 90 % | 100 % |
| `sah.range` | baseline | 40 (50,200) | 100 % | 100 % | 0 | – | 122 of 200 | – | – |
| `sah.outliers` | rule | 20 (2,000) | 100 % | 100 % | 0 | 0, 0 of 332,000 | – | 100 % | 90 % |
| `sah.future_dates` | rule | 20 (20) | 100 % | 100 % | 0 | 0, 0 of 350,000 | – | 65 % | 100 % |
| `sah.implausible_dates` | rule | 20 (20) | 100 % | 100 % | 0 | 0, 0 of 350,000 | – | 50 % | 100 % |
| `sah.foreign_key` | rule | 40 (602) | 100 % | 100 % | 0 | 0, 0 of 280,000 | – | 70 % | 100 % |
| `sah.column_order` | rule | 20 (300) | 100 % | 100 % | 0 | 0, 0 of 100,000 | – | 70 % | 95 % |
| `sah.casing_variants` | rule | 20 (397) | 100 % | 100 % | 0 | 0, 0 of 216,000 | – | 100 % | 100 % |
| `sah.unique` | rule | 20 (320) | 100 % | 100 % | 0 | 0, 0 of 252,000 | – | 20 % | 100 % |
| `sah.duplicate_rows` | rule | 20 (195) | 100 % | 100 % | 0 | 0, 0 of 252,000 | – | 15 % | 100 % |
| `sah.freshness` | baseline | 20 (20) | 100 % | 100 % | 0 | – | 0 of 80 | – | – |

**Reading the table.**

- **Full read.**
  - Every R1 check finds every fault it was given, with the exact number of rows, and flags
    nothing else.
  - The clean twin has no findings and not one failing row.
  - `type_conformance` evaluates no rows on the clean twin: there, `invoices.total` is a
    number column, and the check applies only to text that should be numbers.
- **Locked baselines on legitimate new data.**
  - A locked `range` baseline is the minimum and maximum of one scan. On a clean shop with
    other random values, it raises a finding in 122 of 200 cases. This happens in 7 to 9 of 10
    runs for continuous columns (amounts, prices, payload sizes, timestamps) and never for
    `orders.quantity` (1–4). For timestamps it also means every new load past the locked
    maximum raises a finding.
  - `length` fires 9 times in 260, all on `customers.email`, whose longest address varies
    by seed.
  - Until baselines are learnt from several scans (R2, sprint 5), lock a `range` baseline
    only on columns with fixed limits.
- **Sampled scans.** These are rows read, not tables chosen; each shop has 5,000 orders and
  1,000 customers.
  - A fault in only a few rows is often outside a 500-row sample: one future date among
    1,000 customers is found in 65 % of seeds, one default date in 50 %.
  - `unique` and `duplicate_rows` need both copies of a row in the sample, so they rarely see
    duplicates there (20 % and 15 %). Their intervals still hold the full-read share.
- **Interval coverage.**
  - Coverage is 85–100 % against the nominal 95 %, over 20 groups per check.
  - `not_blank`, at 85 % (17 of 20), is below the 90 % this spec asks for. Its five
    placeholders sit among 1,000 customers, half of whom are in the sample. The Wilson
    interval with the finite-population correction may be too narrow for such rare faults;
    see `TASKS.md`.

## Suggested next step per check

Each finding carries one plain sentence of advice, from this table:

| Check | Suggested next step |
|---|---|
| not_null | Find the load that leaves the column empty, or retire the check if the column is optional. |
| not_blank | Convert placeholders to NULL in the pipeline; decide whether the column is optional. |
| row_count | Check the last load of the table. |
| type_conformance | Cast the column in the pipeline and route rows that fail the cast to a reject table. |
| semantic_format | Validate at entry; for IBAN and VAT IDs, check the source system's input mask. |
| pattern, length, accepted_values, range | If the new values are legitimate, approve the new baseline; otherwise trace the source. |
| whitespace, non_printing | Trim and clean in the pipeline; check the export's encoding. |
| outliers | Look at the example values; a unit or decimal-separator error often shows as a factor of 100 or 1,000. |
| future_dates, implausible_dates | Check time zones and default dates in the source application. |
| foreign_key | Load parents before children, or find where the parent rows were deleted. |
| column_order | Check whether the two columns are swapped in the load. |
| casing_variants | Normalise case in the pipeline or map variants to one code. |
| unique, duplicate_rows | Find the double load; add a unique constraint where the store allows it. |
| freshness | Check the scheduler of the load that writes this table. |

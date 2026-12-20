# Spec 042 — Entity resolution with Splink (check 27)

Sprint 10, story S10-2. Depends on: spec 007 (check lifecycle), spec 014 (accuracy benchmark),
ADR-0008 (licence policy: Splink is MIT). Packages: `core`.

## Goal

A scan of a table whose rows are records of entities (customers, suppliers, contacts) links
the records with Splink's Fellegi–Sunter model and reports the probable duplicates as a
finding (`sah.near_duplicates`, check 27): the rows one entity is written as, with the match
weight of the link that joined them.

## User story

As a data owner, I want Sahifa to tell me which rows of my customer table are the same person
or company written twice — across a different spelling of the name or the e-mail — so I can
merge them or find the import that wrote them twice.

## Interface

- Check `sah.near_duplicates`, dimension `uniqueness`, level `asset`, kind `rule`, severity
  `medium`, evaluation `records` (new: a check evaluated on the sample's rows as records),
  release `R3`.
- Spec id: `sah.near_duplicates:<asset label>:<columns>`, the compared columns joined by
  commas in the order `entity.matching_columns` returns them.
- `columns`: the compared text columns; `params`: `{}`; `column`: none.
- A contract carries the check as a `custom` rule with `columns` (2 to 5 names) and imports
  it like `sah.duplicate_rows`: `SHAPE` "columns", `COLUMNS_NEEDED` `n >= 2`; the
  personal-column gate of spec 037 does not apply (the linkage compares the columns, it does
  not count their values).
- Summary: "10 of the 1,010 rows compared in customers are probable duplicates of another row (0.99 %)."
  Above `MATCH_ROWS` the comparison is exact after normalisation and the summary says so:
  "10 of the 1,010 rows compared in customers are identical duplicates of another row after
  normalisation (0.99 %); above 2,000 rows the check compares records identical after
  normalisation, not probable duplicates."
  Examples: "Anna  Schmidt | ANNA.SCHMIDT1@EXAMPLE.ORG | +49 30 1000001 ≈ … (match weight
  13.0)" — the two linked rows' compared values (each cut at 40 characters) and the weight,
  masked as a whole when a compared column is a personal type (`semantics.mask`, ADR-0006).
  Above `MATCH_ROWS` the examples read `(identical after normalisation)` instead of a weight.

## Behaviour

1. **Matching columns** (`sahifa_core.entity.matching_columns`): the asset's text columns
   (`LogicalType.TEXT`) with at least two distinct values and at least two non-null values,
   ordered by distinct values descending and name, at most `MAX_COLUMNS` (5). A column that
   is constant is no identifier; the most distinct columns tell rows apart best (for the
   shop's customers: IBAN, phone, e-mail, name, city). Fewer than two columns: no check.
2. **Rows read** (`NearDuplicates._read_sql`): one query per asset and scan reads up to
   `MATCH_ROWS` (2,000) rows. When the sample has at most `MATCH_ROWS` rows, all of them;
   above that a **consistent sample by the content of the compared columns**: every row
   whose normalised record — the compared columns, lower case with runs of whitespace as one
   space (`entity.normalise`), joined with `chr(31)` — hashes to one bucket of `step`,
   `step = ceil(sample rows / (0.9 × MATCH_ROWS))`, the hash being
   `md5(<record>)` taken as the first 15 hex digits (a 60-bit integer, the same value in
   DuckDB and Postgres). Identical records have the same hash and are therefore read
   together: a copy written right after its original (a doubled import) is never skipped,
   which a stride over row numbers missed for every pair; the tenth of `MATCH_ROWS` left
   free keeps the sampling noise under the `LIMIT`. The whitespace class is
   `sql.WHITESPACE_CLASS` — Python's `str.split` whitespace, the no-break space included
   (RE2's `\s` is ASCII-only and would not collapse it) — so two spellings that
   `entity.normalise` treats as equal share their bucket; the hash cast
   `('x' || 15 hex digits) AS BIT(60)` needs DuckDB 2.0 (`duckdb>=2.0`). `_rows` reads
   `MATCH_ROWS + 1` rows and the `LIMIT` never splits a group: when the extra row carries the
   same normalised record as the row at the limit, the rows of that record before the limit
   are dropped — every group read is whole, so a record repeated more often than the limit is
   never counted from a prefix of it (and a record whose group alone exceeds `MATCH_ROWS` is
   left out of the read). The rows are numbered by
   `row_number() OVER (ORDER BY <hash>, <columns>)` as their id (`sahifa_uid`, or a name no
   source column has — the comparison is case-insensitive, as SQL identifiers are), so the
   ids follow the records' values rather than the engine's scan order (rows identical in the
   compared columns tie and may swap ids; the counts do not depend on that). The generation
   and the evaluation share that read (`Context.extra["near_duplicates"]`, keyed by the
   columns in name order), so the check costs one query and a contract listing the columns in
   another order reads the same rows. A pair of records that differ in a compared value (a
   typo, another spelling) has two hashes and would be read independently on each side
   (probability 1/step²): a content sample cannot keep such a pair together, so above
   `MATCH_ROWS` the check does not claim probable duplicates — it compares the rows
   identical after normalisation (behaviour 5b), whose two rows share their hash and are in
   the sample or neither, without bias.
3. **Normalised values** (`entity.normalise`): lower case with runs of whitespace as one
   space; NULL stays NULL. The model compares the normalised values, so `"Anna  Schmidt"`
   meets `"Anna Schmidt"` and an e-mail in capitals its lowercase form.
4. **Blocking** (`entity.blocking_columns`): a column is a blocking key when the first
   `BLOCK_CHARS` (3) characters of its normalised value give no block of more than
   `MAX_BLOCK` (250) rows and at least one block of two rows or more; at most `MAX_BLOCKING`
   (4) columns, in the columns' order. No usable column: nothing is linked ("+49" for every
   phone gives one block of every row, so the phone is no blocking key). The check exists
   only when a blocking rule does.
5. **Model** (`entity.resolve`): fewer than two columns or fewer than `MIN_ROWS` (30) rows
   link nothing. Otherwise Splink (5.0, DuckDB) is fitted as a `dedupe_only` model:
   - comparisons: every compared column as `JaroWinklerAtThresholds(col, [0.9, 0.7])`
     (exact, ≥ 0.9, ≥ 0.7, all other) on the normalised value;
   - blocking rules: `block_on` the prefix column of each blocking key;
   - u: `estimate_u_using_random_sampling(max_pairs=min(999_999, n·(n−1)/2), seed=1)` — the
     fixed seed makes the same sample give the same model;
   - m: one `estimate_parameters_using_expectation_maximisation(block_on(<key>))` pass on a
     blocking key, tried in turn from the key with the most distinct prefixes (the finest
     blocks), each in a fresh linker that already has the u estimate. A rule whose prefix is
     almost constant ("+49" for a phone column, "DE…" for an IBAN) pairs rows that share no
     other evidence, and its pass can drive a level's m below what a double holds
     (`ValueError: m_probability … below the minimum allowed value of 1e-300`); the next rule
     is then tried, and when every pass fails the comparison levels keep Splink's default m
     values with the estimated u (`near_duplicates.em_fallback` in the log);
   - predictions: the pairs with a match probability of at least `THRESHOLD` (0.9), each
     with its `match_weight`.
   A model that raises costs that check only: `generate` logs `near_duplicates.failed` and
   proposes nothing; an evaluation that raises marks the check unevaluated (`cannot_run`),
   never the asset's failure.
   - **Above `MATCH_ROWS`** the model is not fitted: `entity.exact_duplicates` groups the
     rows read that are identical after normalisation (all compared values equal after
     `entity.normalise`; a row whose compared values are all NULL or empty identifies no
     record and is no duplicate). Both rows of such a pair share the record hash of the read
     and are in the sample or neither, so the count estimates the table without bias; the
     check's summary says the comparison is exact, and a pair that differs in a compared
     value (a typo) is not claimed. `generate` proposes the check only when a group exists.
6. **Clusters and failing rows**: the linked pairs joined (connected components); a cluster
   of m rows is one entity written m times. `failed` = every row of a cluster but the first
   (its smallest id): for the faulty shop's customers 10 of 1,010 rows. `evaluated` = rows
   read. A row-level check: the population for the 95 % interval is the table's own row count
   (the content sample of the read estimates the table's share; not the rows read and not
   `n * population / sample_rows`), and tolerance is 0 (a rule): one probable duplicate
   pair is a finding. When the scan sampled the table, both rows of a pair must survive the
   connector's sample (probability `(sample_rows/population)²`), so the read shows a share
   smaller by `sample_rows/population`: `failed` is scaled by `population/sample_rows` (never
   above the rows read) and the interval follows. The read query is kept in the finding's
   `sql` (`records_sql`, through the relation's prefix so a Postgres finding carries its
   sample CTE) — the query `_rows` runs, `LIMIT MATCH_ROWS + 1` included.
7. **Examples**: the strongest link of each of at most five clusters, strongest first, as the
   two rows' compared values and `(match weight w)` — or `(identical after normalisation)`
   above `MATCH_ROWS`; the example's count is the cluster's number of rows. Because the
   compared columns of the shop include e-mail, IBAN and phone, the examples are masked
   (`ValueCount.masked`).
8. **Not in the accuracy benchmark**: mined from the rows as records, not proposed column by
   column (`generated = False`, like `sah.custom_sql`); `test_accuracy.py` lists
   `sah.near_duplicates` with the checks outside `CHECKS`. No explanation segment (spec 030)
   is searched for a record check.
9. **The shop** (`synth.shop_tables`, faulty twin only): `max(2, n_customers // 100)`
   customers are written twice — the name with its spaces doubled, the e-mail in capitals,
   the same IBAN, phone, city, country and date, the id `n_customers + 500 + k` (above the
   orphan customer ids orders refer to). No other fault's count changes: a double space
   inside a value is no leading or trailing whitespace, an e-mail in capitals is an e-mail,
   and no rule check folds the case of names. The clean and drift twins keep their rows.
   `test_accuracy.py`'s `rows == 1000` of the customers' explanation becomes 1,010.
10. **The query budget**: a record check adds one query to an asset with two matching
    columns (the shared row read); `test_performance.py`'s `budget` adds it.

## Acceptance criteria

- [x] A scan of the faulty shop reports `sah.near_duplicates` on `customers` only, active,
      with the 5 compared columns (name, e-mail, IBAN, phone, city), `evaluated` 1,010,
      `failed` 10, the summary above and masked examples; the finding carries the check's id.
- [x] A scan of the clean shop proposes no `sah.near_duplicates` check and has no finding of
      it.
- [x] `entity.resolve` on 40 distinct people with two rewritten copies links exactly those
      two pairs, with a positive match weight in each example; on the 40 distinct alone it
      links nothing.
- [x] Fewer than two columns or fewer than 30 rows link nothing; a table whose every value
      shares the same three-character prefix links nothing.
- [x] The same rows give the same links and clusters twice.
- [x] A near-duplicate check round-trips through an ODCS contract and imports to the same
      check.
- [x] A table above `MATCH_ROWS` (2,200 customers) with 44 copies written right after their
      originals gets its copies found — the content sample reads both rows of a copy or
      neither — the ratio is estimated against the table's rows and the 95 % interval has
      width; a contract listing the compared columns in another order reads the same rows.
- [x] Above `MATCH_ROWS` a copy identical after normalisation is found and a copy that
      differs in one compared value (a typo in the phone) is not claimed: a table with only
      typo duplicates gets no check, and a table with both reports the summary "identical
      duplicates of another row after normalisation … not probable duplicates". `entity.exact_duplicates`
      groups rows equal after normalisation and ignores a row of only NULL/empty values.
- [x] In a sampled table (above `MATCH_ROWS`) a pair that differs only in a no-break space is
      read together and counted — the read's whitespace class is `entity.normalise`'s; and a
      record repeated more often than `MATCH_ROWS` is never counted from the prefix the
      `LIMIT` cuts: the cut group is dropped from the read, so every group read is whole
      (`test_a_no_break_space_meets_a_space_in_a_sampled_table`,
      `test_the_read_never_holds_a_record_group_cut_by_the_limit`).
- [x] A `records` finding's `sql` is wrapped in the relation's prefix (the sample CTE on
      Postgres); a sampled table's duplicate count is scaled by `population/sample_rows` and
      never exceeds the rows read.
- [x] A model error during generation proposes no check and keeps the table's other results;
      a saved check whose evaluation raises is listed as `cannot_run`, not the asset's error.
- [x] A source column called `sahifa_uid` or `SAHIFA_UID` keeps its own values (the alias is
      renamed case-insensitively); a `records` finding carries its read query in `sql`.

## Test cases

Unit (`core/tests/test_entity_resolution.py`): `matching_columns` — the five most distinct
text columns, the cap, fewer than two; `normalise`; `blocking_columns` — a block larger than
`MAX_BLOCK` is no key; `resolve` — the planted pairs with their match weight, no link without
duplicates, determinism, the column/row minimums, no blocking key. Integration (`core/tests`,
the session `shop_report` and `clean_report` fixtures): the faulty shop's check on
`customers` with its count, summary and masked examples; the clean shop's silence.
`test_accuracy.py` and `test_performance.py` carry the benchmark and budget changes.

## Out of scope

- The R2 variant the catalogue listed first — near duplicates inside one column after
  normalising case, whitespace and punctuation; R3's record linkage replaces it and the
  catalogue's row now says level `asset`, evaluation `records`, R3 ✅.
- Link-only linkage across two tables, stored match clusters or merging the duplicates, and
  any console view: a later story if the need shows.
- A learned threshold from labels (Splink's evaluation helpers) and field-specific
  comparisons (name, e-mail, dates): the generic Jaro-Winkler comparison is the whole model.

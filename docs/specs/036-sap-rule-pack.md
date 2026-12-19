# Spec 036 — SAP rule pack

Sprint 8, story S8-3. Depends on: 003 (checks), 007 (check lifecycle), 014 (benchmark),
ADR-0014 (SAP rule pack). Packages: `core/`, `docs/`.

## Goal

The `sap.*` rule pack of ADR-0014: on an extract whose columns look like SAP data, Sahifa adds
checks for SAP's own conventions — DATS dates, ALPHA keys, currency and unit references, client
consistency — and reports deletion flags as store health. Everything else in Sahifa stays the
generic catalogue. Done when the pack fires on an anonymised sample and is silent on clean
data (the sprint plan's criterion for S8-3).

## Interface

### Detection

- `sahifa_core.sap.looks_like_sap(asset)`: the asset has a `MANDT` column (capitals ignored) or
  at least three columns named like SAP fields (`MATNR`, `KUNNR`, `LIFNR`, `ERSDA`, `WAERS`,
  `DMBTR`, `BELNR`, `GJAHR`, ... — the list is `sap.SAP_FIELDS`).
- The pack's checks carry `Check.pack = "sap"` and `release = "R2"`; they are generated only on
  such assets. `accuracy.CHECKS` and the shop's fault tests (`test_checks.py`) measure the
  generic pack (`pack is None`); the pack's fault and clean tests are on the SAP sample.
- An SAP connector that "says so" (ADR-0014) is not needed: detection is by the profile; the
  HANA connector of S7-4 is blocked on the owner's instance.
- `sahifa_core.sap_sample.write_sap_sample(directory, rows=300, seed=7, clean=False,
  deletion_flags=False)` writes the anonymised sample as CSV files: `MARA`, `MARC`, `T001`,
  `T001W`, `KNA1`, `BSEG`, and the SAP tables the checks look up (`TCURC`, `T006`). Every name
  and value is synthetic. The sample needs at least 20 `BSEG` rows (`sap_sample.MIN_ROWS`,
  `UsageError` below): at 20 the two `KUNNR` misses are still a 90 % match and `BELNR` holds
  ten values, so every planted fault is found; a smaller sample would omit documented
  findings. The planted orphan's `KUNNR` is derived from the generated customer keys
  (`10 + len(customers)`), so it is never a generated customer at any row count.

### The checks

All are rule checks of severity high, key `sap.<name>:<asset label>:<column or columns>`.

- **`sap.dats_valid`** (validity, a column). Applies to a text or whole-number column whose
  values (the top values, by count) are at least 80 % `YYYYMMDD` dates or `00000000`, with a
  date-like name (`*dat`, `ersda`, `laeda`) or with every top value valid, and at least one
  top value a real `YYYYMMDD` date (a 0/1 flag column such as `updated` or an all-zero
  counter is no date field, however its name reads). A DATS field exported without quotes may
  have been read as `INTEGER`; a `00000000` in the column keeps it text because the zeros
  matter, and read as a number the same day arrives as `0` (both are SAP's "no date"; `0` is
  an empty date only in a whole-number column, in a text column it is a value). The check
  stores which column it was generated on as its parameter `numeric` (`true` for an
  `INTEGER` column, `false` for text; both shapes are contract forms), so in a text column
  `0` is evaluated and fails. Evaluated are
  the non-null values other than the zero date (counted as empty, not invalid, per ADR-0014);
  fails a value that is not a valid calendar date in `YYYYMMDD` (month 13, 30 February, a
  year 0000). Evaluated in Python over the grouped values, evaluated and failing counts
  exclude the zero-date rows; the zero date is the check's domain, not a value left unread:
  `truncated` is decided by the grouped read itself (at most `MAX_GROUPS` groups; cut off when
  their counts fall short of the column's non-null values), not by the evaluated count.
- **`sap.alpha_conversion`** (consistency, a column). Applies to a text column with at least 10
  values, all digits, at least one with a leading zero (ALPHA-converted content), that is not
  a DATS column (`sap.is_dats_column`: a date column holding `00000000` is no ALPHA key). Parameter
  `width`: the most frequent value length (by row count, the longer on a tie), counted over all
  rows in one `GROUP BY length(…)` query — not over the 20 shown top values, which with more
  than 20 distinct values are only the repeated ones. The length is measured on the trimmed
  value, as the domain and the failing test do: the SAP GUI pads ALPHA keys with spaces, and
  `" 0000000001"` is the 10-character key `0000000001`. "All digits" is tested on every row
  (`regex_full(trim(col), '[0-9]+')`, one count query), not by `numeric_like`, which also
  matches signs, decimal points, commas and exponents; the check's domain is the digit-only
  rows, so a saved check does not count `-3.25` either. Fails a value whose length is not
  `width` and that is not all zeros (the initial value is not a key). The scope is the values,
  not a list of key fields: a digit-only text column with leading zeros qualifies, so on
  master data a phone number or a postal-code field can be reported too.
- **`sap.currency_reference`** (consistency, an asset). Generated when the asset has a currency
  key column (`WAERS`, `HWAER`, `KWAER`, `RWAER`, or a name ending in `WAERS`) and numeric
  amount columns (names with `AMT`, `AMOUNT`, `BETRAG`, `BETR`, `BTR`, `WERT`, `NETWR`,
  `NETPR`). One check per amount column, `columns = [amount, currency]`, no parameters.
  One key column qualifies every amount of the asset: `WAERS` where the asset has one, else
  the first currency key column in column order. An asset with two currency keys (`WAERS` and
  `HWAER`) is not paired per amount — the second key is not looked at.
  Evaluated: rows with a non-null, non-zero amount. Fails: the currency key is null or blank,
  or (upper-cased, trimmed) is neither ISO 4217 nor one of the SAP legacy currencies
  (`sap.SAP_LEGACY_CURRENCIES`) and not in a `TCURC` asset of the scan (a table named `TCURC`
  with a `WAERS` column) when the source has one. Counted in its own query.
- **`sap.unit_reference`** (consistency, an asset). The same for quantities: quantity columns
  (names with `MENGE`, `QTY`, `QUANTITY`) and unit columns (`MEINS`, `MSEHI`, `GEWEI`,
  `VOLEH`; `MEINS` when the asset has it, else the first of these); known units are
  `sap.SAP_UNITS` plus the units of a `T006` asset of the scan (`MSEHI` or `MEINS` column)
  when there is one.
- **`sap.client_consistency`** (consistency), two forms in one check type:
  - *Rows*: on the `MANDT` column of an SAP asset with at least 10 values and an untruncated
    value list, the expected clients are the values holding at least a tenth of the rows
    (`params = {"clients": [...]}`); fails a row of another client.
  - *References*: for a column named like an SAP key (`MATNR`, `KUNNR`, `LIFNR`, `WERKS`,
    `BUKRS`, `EBELN`, `VBELN`, `SAKNR`, `KOSTL`, `AUFNR`, `VKORG`) of an SAP asset that has
    `MANDT`, when another asset of the scan has a column of that name with distinct values
    only and `MANDT` too (`params = {"parent", "parent_column"}`). The parent is the asset
    named in `sap.SAP_KEY_PARENT` (`MATNR` in `MARA`, `KUNNR` in `KNA1`, ...) or the only
    candidate; the named parent is taken even when its keys repeat across clients (a parent
    extract with more than one `MANDT`), the 90 % gate below decides whether the guess holds.
    A master table is nobody's child: the asset named as the parent of a key (`MARA` for
    `MATNR`) gets no reference check on that key, only its neighbours do.
    Evaluated: non-null, non-blank values that are not all zeros (SAP's initial
    value is no reference). Fails: no parent row with the same key in the same client. A
    candidate is kept only when at least 90 % of its references are found — name heuristics
    are mostly noise, a 90 % match is evidence (as for an inferred foreign key). Counted in
    its own query. A saved check whose parent asset or parent column is gone is listed as
    unevaluated (`parent_missing`, `column_missing`, spec 007) instead of failing the asset.
- **`sap.deletion_flag_share`** — store health, not a check: in `health_items`, an SAP asset
  with a `LOEKZ` (item), `LOEVM` (customer/vendor master) or `LVORM` (material master) column
  holding rows with any non-blank value (`X`, or `L` for deleted and `S` for blocked in
  `EKPO-LOEKZ`) reports a `HealthItem` of that type, the column, and how many rows of how
  many are flagged ("MARA.LVORM has 2 of 75 rows flagged for deletion (2.7 %)."). Nothing is
  reported when no row is flagged.

### Contracts

`sap.alpha_conversion` takes `{"width"}` and `sap.client_consistency` takes `{"clients"}` or
`{"parent", "parent_column"}`; `contract.PARAMS` holds both forms, the other pack checks take
no parameters.

## Behaviour

1. A scan of an asset that does not look like SAP generates no `sap.*` check; the scan of the
   generic shop is unchanged.
2. On the SAP sample with its faults the pack finds them all, with these exact counts: two
   invalid DATS dates in `MARA.ERSDA`, one unpadded key in `BSEG.BELNR`, two amounts without a
   valid currency key in `BSEG.DMBTR` / `WAERS`, two quantities without a unit in
   `BSEG.MENGE` / `MEINS`, one row in another client in `KNA1.MANDT`, and two references
   without a same-client parent in `BSEG.KUNNR` (one in another client, one orphan).
3. On the clean twin the pack is silent: no finding of the pack, every pack check evaluated
   with no failure, and no finding at all on the sample.
4. A finding carries its summary, the next step, and up to five examples (the failing dates,
   the unpadded key, the bad or empty currency/unit key, the foreign client). Only the pack's
   Python check (`sap.dats_valid`) names its failing values, so it can be explained by segment
   like `sah.semantic_format`.
5. `00000000` in a DATS column (or `0` when the field was read as a number) is neither a
   failure nor part of the evaluated count, and does not mark the result `truncated`; an
   all-zero ALPHA value is no key; the initial value of a reference column is no reference.
6. A weak reference guess (fewer than 90 % of the references found in the named parent) is
   dropped from the scan's checks; a locked one stays the owner's.
7. The generic checks are not changed. On real SAP data some of them may still report blank
   initial values or a non-ISO currency key (e.g. `sah.semantic_format` on `WAERS`): that is
   the generic catalogue's view, not this pack's.
8. No API, web or migration change: the pack's checks reach the API like every generated
   check (keys, lifecycle, history, findings, explanations, contracts).
9. The benchmark's clock: `run_benchmark` takes `now` (the clock when unset) and the
   `test_benchmark_small_run` test pins it to 2026-10-07 12:00 UTC. The shop's days and their
   weekdays move with the clock, and the short-day baseline of `sah.volume_trend` found its
   drift twin's fault on some calendars and missed it on others, so the test was red on `main`
   at some hours. No behaviour change to the command line.

## Acceptance criteria

- [x] Only an asset that looks like SAP (a `MANDT` column or three SAP field names) gets the
      pack's checks; the generic shop gets none (`test_detection_needs_mandt_or_three_sap_fields`,
      `test_the_generic_shop_gets_no_sap_check`).
- [x] The pack fires on the SAP sample with the counts of behaviour 2
      (`test_the_pack_fires_on_the_sap_sample`).
- [x] The clean twin has no finding and every pack check evaluated with no failure
      (`test_clean_sap_sample_is_silent`).
- [x] `00000000` counts as empty, not invalid (`test_zero_date_is_empty_not_invalid`).
- [x] `TCURC` and `T006` are read when the source has them, the built-in lists otherwise
      (`test_currency_keys_are_read_from_tcurc`, `test_unit_keys_are_read_from_t006`).
- [x] A reference guess without evidence is dropped (`test_a_reference_guess_without_evidence_is_dropped`);
      a missing parent is unevaluated (`test_a_missing_parent_is_unevaluated`).
- [x] Deletion flags are reported as store health (`test_deletion_flags_are_store_health`).
- [x] Every finding has summary, next step and examples (`test_sap_findings_explain_themselves`).
- [x] The same rows are found on Postgres as on DuckDB
      (`test_postgres.py::test_sap_pack_finds_the_same_on_postgres`).
- [x] Every pack parameter has a contract form (`test_pack_parameters_have_a_contract_form`).
- [x] The core suite is green on `main` at any hour (`test_benchmark_small_run` pins the clock).

## Test cases

Unit (`core/tests/test_sap_pack.py`): detection, the five types in the catalogue, the faulty
sample's exact counts, the clean twin's silence, `00000000` and its numeric form `0`
(`test_zero_date_is_empty_not_invalid`, `test_zero_date_read_as_a_number_is_empty_not_invalid`,
neither marked truncated), `TCURC`, `T006`, the preferred key columns
(`test_waers_is_the_key_when_two_currency_keys_exist`,
`test_meins_is_the_key_when_several_unit_keys_exist`), the ALPHA width over all rows
(`test_alpha_width_comes_from_all_rows_not_the_shown_top`) and of a space-padded key
(`test_space_padded_alpha_keys_are_measured_after_trim`), the sample's minimum size
(`test_the_minimum_sample_still_finds_every_planted_fault`), the orphan key
(`test_the_planted_orphan_is_no_generated_customer`) and a cut-off grouped read
(`test_a_cut_off_grouped_read_is_marked_truncated`), the client share
(`test_clients_are_a_tenth_of_all_rows`), a parent holding several clients
(`test_a_parent_holding_several_clients_is_still_a_candidate`), the dropped guess, deletion
flags, contract forms, the missing parent. `core/tests/test_postgres.py`:
`test_sap_pack_finds_the_same_on_postgres`. `core/tests/test_checks.py` and
`core/tests/test_accuracy.py` hold the pack type list and exclude it from the generic tests.

## Out of scope

- **Data-dictionary foreign keys** from `DD03L`/`DD08L` (ADR-0014, "when the login can read
  it"): references are inferred from SAP key names today. Reading the dictionary needs field
  names verified against a real SAP extract (or a HANA instance, S7-4) — a follow-up noted in
  `TASKS.md`.
- **Excluding rows flagged for deletion** from the completeness scoring of dependent checks
  "on request" (ADR-0014): the share is store health only.
- **`00000000` in the completeness scoring of ADR-0014**: the ADR says the zero date "counts
  as null for completeness, not as invalid", and the generic `sah.not_blank` still counts it
  as a present value (it is neither empty nor a placeholder token). Only the pack's own
  `sap.dats_valid` treats it as empty; the shared `is_blank` or the DATS completeness measure is
  a follow-up noted in `TASKS.md`.
- **A measure for the share of `00000000`** in a DATS column: the value is outside the check's
  domain; no separate measure or finding.
- **The HANA connector** that says a source is SAP (S7-4, blocked on the owner's instance).
- SAP currency codes and units outside the built-in lists when the source has no `TCURC` or
  `T006` table.
- The SAP sample in the accuracy benchmark: the pack has its own fault and clean tests.

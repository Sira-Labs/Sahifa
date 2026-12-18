# Spec 037 — European rule pack

Sprint 8, story S8-4. Depends on: 003 (checks), 007 (check lifecycle), 036 (the pack mechanism),
ADR-0019 (European rule pack). Packages: `core/`, `docs/`.

## Goal

The `eu.*` rule pack of ADR-0019: on columns that name a European postcode, a VAT
identification number or a national identification number, Sahifa checks each value by the
rules of its country — a postcode by its country's format and range, a VAT number by its
format and, where the country's number has one, its check digit, a national number by its
published check digit. Done when the pack fires on an anonymised European sample with the exact
counts below and is silent on the clean twin (the sprint plan's criterion for S8-4).

## Interface

### The checks

Three rule checks of R2, generated from the profile, evaluated in Python over the grouped
values, `Check.pack = "eu"`, key `eu.<name>:<asset label>:<column>`. Detection and value rules
live in `core/src/sahifa_core/europe.py`, the checks in `checks/eu_pack.py`.

- **`eu.postcode`** (validity, a column, severity medium, not personal). Applies to a text or
  whole-number column whose name names a postcode (`postcode`, `plz`, `postleitzahl`, `zip`,
  `postal`, `cp`, `cap`, `psc`, `code_postal`, `codigo_postal`, `postcode_<cc>`, ...) or whose
  inferred type is `postcode_de`, when the country is named — the strongest evidence first:
  a country code as the name's last word (`postcode_pl` → PL, `code_postal_be` → BE; a
  code inside the name is no country, so `zip_at_checkout` names none), else the asset's
  country column when its values name one country (alpha-2 or alpha-3; a country outside
  the pack's rules such as `US` means no check and no fallback), else the name's own word
  for the postcode (`code_postal` → FR, `plz` → DE, `codice_postale` → IT), else — only for a
  table with no country column — the inferred type (`postcode_de` → DE), else nothing. A
  postcode's digits alone do not say which country they belong to; without a country named
  no check is generated. Nor does a name alone make a column a list of postcodes: at least
  four in five of the seen values must look like a postcode of some known country
  (`europe.postcode_column_holds_postcodes`), so a `cap` column of words or a
  `postal_address` column of addresses gets no check, while a `plz` column of Dutch
  postcode is still checked against the German rule. A whole-number column needs a strong
  postcode name: `cap` and `cp` are also ordinary abbreviations (a cost cap, a cost price) and
  name a postcode on a text column only. A postcode read as a whole number is
  checked with the digits as stored, as the national-ID check does. Parameter
  `{"country": "<CC>"}` with CC in `europe.POSTCODES` (AT, BE, CH, CZ, DE, DK, ES, FI, FR, IT,
  LU, NL, NO, PL, PT, SE); spaces and dashes are ignored, the value is upper-cased. **Fails:**
  a non-blank value that is not a postcode of that country — the format and the range of the
  national operator (DE `01001`–`99998`, NL four digits and two letters, FR five digits
  `01000`–`99999` (overseas departments included; `2A`/`2B` are department codes, not
  postcodes), PL five digits with or without the dash, DK `0800`–`9999`, ...). **Explain:**
  "{k} of {n} values in {asset}.{column} are not a valid {label} ({share})."
- **`eu.vat_id`** (validity, a column, severity high, personal). Applies to a text column whose
  inferred type is `eu_vat` or whose name is a VAT identifier: a known one-word name, or
  every word a VAT word or an identifier word (`vat`, `vat_id`, `vat_number`, `ustidnr`,
  `ust_idnr`, `tva_intra`, `btw_nummer`, `partita_iva`, `codice_iva`, `nif`, `nip`, `num_tva`,
  ...); `codice` and `partita` are qualifiers that need `iva` — a plain `codice` ("code") or
  `partita` ("item") is no VAT column; `vat_status`, `vat_rate`, `tva_rate`, `iva_amount`,
  `vatican_city`, `ustensile` and `derivative` are ordinary columns. Each non-blank value is cleaned of spaces, dots,
  dashes and slashes, upper-cased, and judged by its two-letter prefix: the format from
  `semantics.EU_VAT` (28 prefixes, `EL` for Greece and `XI` included) and, where the country's
  number has a check digit, the check digit (`europe.VAT_CHECK`: AT, BE, DE, DK, ES, FI, FR,
  IT, LU, PL, PT, SE). The Netherlands is format only: since 2020 a one-person business may
  hold a number that fails the 11-test (ADR-0019). **Fails:** a non-blank value that is not a
  valid number of a known prefix. **Evidence rule (`accept`):** the check is kept only when at
  least four in five of its non-blank values pass; a column whose values mostly fail is not a
  list of VAT numbers and the check is dropped (the demo shop's `vat_id` is such a column).
  **Explain:** "{k} of {n} values in {asset}.{column} are not valid VAT identification numbers
  ({share})."
- **`eu.national_id`** (validity, a column, severity high, personal). Applies to a text or
  whole-number column whose name names one of three national identifiers — the hint as the
  whole flattened name (`steuer_id`, `steuerid`) or as a whole word (`steuer_idnr`, `bsn`),
  never a substring (`kunden_id_nr`, `obs_num`, `jobs_name`, `insza` are ordinary columns):
  `idnr` is a plain "ID number" and counts only as the whole name (`idnr`) or beside `steuer`
  (`steuer_idnr`), never on a name a VAT column claims (`ust_idnr`, `kunden_idnr`,
  `artikel_idnr` are no national-ID columns):
  `de_steuer_id` (German Steuer-ID: 11 digits, first digit not 0, among the first ten digits
  exactly one appears two or three times, ISO 7064 MOD 11,10 check digit), `nl_bsn` (Dutch
  BSN: 9 digits, 11-test), `be_national_number` (Belgian national number: 11 digits, month
  0–12, or 20–32 and 40–52 for BIS numbers (month + 20 or + 40, including 20/40 for an
  unknown month 00), `97 − first nine digits mod 97` as the last two, with a leading 2 for
  people born from 2000 on).
  Parameter `{"kind": "<kind>"}` with kind in `europe.NATIONAL_IDS`. **Fails:** a non-blank
  value that is not a valid number of that kind. **Evidence rule** as for `eu.vat_id`.
  **Explain:** "{k} of {n} values in {asset}.{column} are not a valid {label} ({share})."

### Contracts

`contract.PARAMS` holds `eu.postcode: {"country"}` (a key of `europe.POSTCODES`) and
`eu.national_id: {"kind"}` (a key of `europe.NATIONAL_IDS`); `eu.vat_id` takes none.

### Sample

`europe_sample.write_european_sample(directory, rows=300, seed=7, clean=False)` writes four
anonymised CSV tables: `customers_de` (id, name, city, country, postcode, vat_id, steuer_id),
`customers_nl` (id, name, city, country, postcode, vat_id, bsn), `clients_fr` (id, name, city,
pays, code_postal, tva_intra) and `companies` (id, name, country, vat_id — mixed AT, BE, IT,
ES, PL, PT, SE, DK, FI, LU). Every value is synthetic.

## Behaviour

1. The generic shop gets no `eu.*` check, and its clean scan still has no finding
   (`test_the_generic_shop_gets_no_eu_check`, `test_clean_shop_has_no_findings`).
2. On the sample with its faults the pack finds them all, with these exact counts: two
   postcodes in `customers_de.postcode` (`1234`, `00000`), one in `customers_nl.postcode`
   (`12345`), one in `clients_fr.code_postal` (`7500`); two VAT IDs in `customers_de.vat_id`
   (wrong check digit, `DE12345`), one in `customers_nl.vat_id` (`NL12345678B01`), one in
   `clients_fr.tva_intra`, one in `companies.vat_id`; one Steuer-ID in
   `customers_de.steuer_id` and one BSN in `customers_nl.bsn`.
3. On the clean twin the pack is silent: no finding at all, every pack check evaluated on 300
   values with no failure.
4. A finding carries its summary, next step and up to five examples. VAT IDs and national
   numbers are personal data whatever their inferred type says. A column is personal by its
   name, before any check is generated or dropped (`scan._personal_columns`: a personal
   check's `applies`); its profile is masked — top values masked, numeric min, max, mean and
   quantiles and a temporal column's `newest` date dropped (`profile.mask_personal`) — and
   every check on it masks its examples (`result_of`), not only the pack's own, including a
   column pair of `sah.column_order` that names a personal column. No generic candidate whose
   parameters carry the column's values (`sah.range`, `sah.outliers`,
   `sah.distribution_shift`, `sah.accepted_values`, the `mean` `sah.metric_anomaly`) is
   generated for it; a saved value-carrying check on such a column — a locked check kept from
   before the name was known to be personal — is not evaluated and is listed as unevaluated
   with reason `personal_column`, its value-bearing `params` withheld from the report
   whichever path created it. Because the set comes from the names, the evidence rule
   dropping a check or the owner retiring a saved one cannot un-mask the column, and such a
   column is never a segment column of an explanation. A postcode is shown. An asset whose
   checks could not run reports the error and no value-bearing part of its profile. The
   name-based set is the single answer to "is this column personal" (`europe.personal_column_names`),
   used by the scan (`missing_reason`), a custom rule (`custom_sql.Table.personal`) and a
   contract import: a hand-written value check (`sah.pattern`, `sah.accepted_values`,
   `sah.distribution_shift`) or a custom rule that compares such a column with a fixed value
   is listed as unevaluated with reason `personal_column`, not evaluated.
5. A VAT or national-ID candidate whose values pass fewer than four in five
   (`europe.KEEP_SHARE`) is dropped from the scan; a check the owner locked stays. The rule is
   decided afresh at each scan: a check that was kept in an earlier scan is dropped like any
   candidate when the share of passing values falls below it, and the generic format check 5
   still reports the column. A postcode
   candidate is gated before it is made: its seen values must look like postcodes of some
   known country (four in five), counted over all the column's grouped values, not only the
   twenty most frequent the profile shows (`Context.grouped`).
6. A national number or postcode read as a whole number (`INTEGER`) is checked with the
   digits as stored: an identifier whose leading zero was lost in the load fails, as it would
   in any join on the value.
7. The generic checks are not changed, except that a personal column gets no candidate that
   would repeat its values in its parameters (behaviour 4): `sah.semantic_format` still
   validates the format of an `eu_vat` column and may infer `postcode_de` for any five-digit
   postcode column (its name hints include `postal`); the pack's postcode check takes the
   name's last-word country code, else the table's country column, else the name's own word
   for the postcode, and only for a table without a country column falls back to the inferred
   type (a country column that names two countries gives no fallback — not to the name's own
   word either, so `plz` in a table of DE, AT and CH rows gets no check: an Italian 20100 is no
   German postcode). A country code as the last word outside the pack (`code_postal_us`) means
   no check, and `no` in a name is "number", not Norway (`postal_no`).
8. No API, web or migration change: the pack's checks reach the API like every generated check.
9. No lookup against VIES or any other register happens; a check digit finds a typo, it does
   not say whether a number is registered.
10. The check-digit algorithms were verified against python-stdnum (LGPL, not a dependency):
    for each of the twelve VAT countries and three national numbers, 20 000 random candidates
    gave the same verdict as that library (the Belgian number against `stdnum.be.nn` and,
    for the BIS months 20–32 and 40–52, `stdnum.be.bis`).

## Acceptance criteria

- [x] The pack is three rule checks of R2 and the generic shop gets none
      (`test_the_pack_is_three_rule_checks_of_r2`, `test_the_generic_shop_gets_no_eu_check`).
- [x] The pack fires on the sample with the counts of behaviour 2
      (`test_the_pack_fires_on_the_european_sample`).
- [x] The clean twin has no finding and every pack check evaluated with no failure
      (`test_clean_european_sample_is_silent`).
- [x] VAT and national-id examples are masked, postcodes are shown
      (`test_personal_pack_examples_are_masked`).
- [x] The postcode's country comes from the column name or the asset's country column, and no
      check is generated without a country (`test_the_country_of_a_postcode_comes_from_the_name`,
      `test_the_country_of_a_postcode_comes_from_the_country_column`,
      `test_a_postcode_column_with_a_country_in_the_name`,
      `test_no_postcode_check_when_the_country_is_not_named`). A postcode-named column whose
      values are not postcodes gets no check (`test_a_postcode_named_column_of_words_gets_no_check`,
      `test_a_postal_address_column_gets_no_postcode_check`); a postcode column of another
      country is still checked (`test_a_postcode_column_of_another_country_is_still_checked`).
- [x] A column of format-right random VAT numbers is dropped, a column with a few typos is
      kept (`test_a_column_of_random_vat_numbers_is_dropped`,
      `test_a_vat_column_with_some_typos_is_kept`).
- [x] A national number read as an integer is checked (`test_a_national_id_read_as_an_integer`);
      so is a postcode (`test_a_postcode_read_as_a_whole_number_is_checked`).
- [x] A personal column is masked also when its check is dropped by the evidence rule or
      retired by the owner and is never a segment column of an explanation
      (`test_a_dropped_pack_candidate_still_masks_its_column`,
      `test_a_personal_pack_column_is_never_a_segment_column`,
      `test_a_retired_pack_check_does_not_unmask_the_column`); every check on it masks its
      examples and no candidate repeating its values in its parameters is generated
      (`test_other_checks_on_a_personal_column_show_no_value`,
      `test_a_numeric_personal_column_gets_no_value_carrying_check`,
      `test_no_value_of_a_personal_pack_column_is_in_the_report`); a plain `vat_status`
      column is not masked (`test_a_plain_column_named_like_a_vat_word_is_not_masked`); a
      saved value-carrying check on it is not evaluated and its `params` are withheld
      (`test_a_saved_value_carrying_check_on_a_personal_column_is_not_evaluated`), a
      `sah.column_order` pair naming a personal column masks its example
      (`test_a_column_order_pair_of_national_ids_masks_its_examples`), and masking drops a
      temporal column's `newest` date (`test_mask_personal_drops_a_temporal_columns_newest_date`).
- [x] The postcode evidence gate counts every grouped value, not only the shown top twenty
      (`test_a_postcode_gate_counts_all_values_not_only_the_top_twenty`), and a country
      column that names two countries gives no `postcode_de` fallback
      (`test_a_country_column_with_two_countries_gives_no_inferred_postcode_fallback`).
- [x] Names match as whole identifiers or whole words: national-ID hints never as a
      substring and VAT names never by prefix (`test_national_id_names_match_as_words_or_the_whole_name`,
      `test_a_word_that_only_contains_a_national_id_hint_is_no_national_id_column`,
      `test_vat_column_names_are_whole_identifiers`, `test_a_plain_word_is_no_vat_column`).
- [x] The country of a postcode is the name's last-word country code, else the table's
      country column (alpha-2 or alpha-3; a country outside the pack means no check), else
      the name's own word, else the inferred `postcode_de` — not a two-letter word inside a
      name, not the inferred type over a country column
      (`test_a_country_word_in_the_middle_of_a_name_is_not_the_country`,
      `test_the_country_column_beats_the_inferred_postcode_type`,
      `test_the_country_column_of_a_table_beats_the_postcode_word_in_the_name`,
      `test_a_postcode_column_with_the_country_as_its_last_word`,
      `test_a_country_column_outside_the_pack_means_no_postcode_check`,
      `test_a_country_column_in_three_letters_is_read`).
- [x] French postcodes of the overseas departments and Monaco are valid
      (`test_french_overseas_postcodes_are_valid`).
- [x] A whole-number column needs a strong postcode name (`test_an_integer_column_named_cap_or_cp_is_no_postcode_column`),
      `no` in a postcode name is not Norway (`test_a_postcode_word_with_no_is_not_norway`), a
      table of several countries gets no postcode check (`test_a_postcode_word_in_a_table_of_several_countries_gets_no_check`),
      and a name whose country is outside the pack gets none either
      (`test_a_postcode_named_for_a_country_outside_the_pack_gets_no_check`).
- [x] The name-based personal set holds for hand-written checks, custom rules and contracts
      (`test_a_manual_value_check_on_a_national_id_column_is_not_evaluated`,
      `test_a_custom_rule_that_names_a_national_id_value_is_not_evaluated`,
      `test_a_contract_value_check_on_a_national_id_column_is_not_imported`); `idnr` alone or
      beside `steuer` is a Steuer-ID, `kunden_idnr` / `artikel_idnr` / `ust_idnr` are not
      (`test_a_word_that_only_contains_a_national_id_hint_is_no_national_id_column`), and a
      plain `codice` / `partita` is no VAT column (`test_a_plain_word_is_no_vat_column`).
- [x] VAT numbers are judged per country and national numbers by their check digit
      (`test_vat_numbers_are_checked_by_country`, `test_national_ids_are_checked_by_their_check_digit`).
- [x] Postcodes are judged per country (`test_postcodes_are_checked_by_country`).
- [x] A word that merely contains `vat` is no VAT column
      (`test_a_word_that_merely_contains_vat_is_no_vat_column`).
- [x] Every pack parameter has a contract form (`test_pack_parameters_have_a_contract_form`).
- [x] Every finding has summary, next step and examples (`test_eu_findings_explain_themselves`).

## Test cases

Unit (`core/tests/test_eu_pack.py`): the type list, detection, the faulty sample's exact
counts, the clean twin's silence, masking, the country of a postcode, the evidence rule, the
integer column, every check-digit vector, contract forms. `core/tests/test_checks.py` and
`core/tests/test_accuracy.py` exclude the pack checks from the generic tests and list them.

## Out of scope

- **Code lists (check 11 `sah.code_list`) and checks 21 (`sah.mixed_types`) and 23
  (`sah.aggregate_balance`)** of the story's line: they are not part of the pack. Built-in
  reference lists (ISO 3166-2 subdivisions, NUTS regions, ICD-10) are licensed data (ISO, EU,
  WHO) and cannot ship in an Apache-2.0 image without a licence decision; check 11 with an
  owner-uploaded list is a story of its own, 21 and 23 are separate checks. All three stay
  open in `TASKS.md`.
- **National identifiers beyond the three**: France's NIR, Austria's SVNr and others need the
  owner's decision on their lawful basis (ADR-0019).
- **The Dutch 11-test on VAT numbers**: a one-person business's number need not pass it
  (ADR-0019).
- **A wider set of `postcode_*` semantic types** in `semantics`: the generic check 5 may still
  infer `postcode_de` for a five-digit postcode column of another country; the pack's check
  takes the name's last-word country code, then the table's country column, then the name's
  own word, and falls back to the inferred type only for a table that names no country. A
  follow-up in `TASKS.md`.
- **VIES or any registry lookup**, and checking that a VAT ID and a country column agree.

# ADR-0019: European rule pack: postcodes, VAT numbers and national identification numbers

- **Status:** Accepted (implementation R2, sprint 8, spec 037)
- **Date:** 2026-12-18
- **Deciders:** owner

## Context

European data carries values whose shape is set by a national rule: postcodes per country,
VAT identification numbers per country, national identification numbers. The generic catalogue
sees them only as strings: check 5 (`sah.semantic_format`) knows one format per kind
(`eu_vat` without any check digit, `postcode_de` for Germany only), so a typo in a check digit
passes as valid, a French or Dutch postcode is read against German rules, and a national
number is not looked at at all.

Two constraints shape a pack for them:

- **The demo shop is generic data.** Its `invoices.vat_id` holds `DE` and nine random digits:
  the format is right, the check digits are wrong. A check that flags every value with a wrong
  check digit would give the clean shop findings it should not have, and on real data would do
  the same for any column that merely looks like a VAT column.
- **National identification numbers are personal data.** Some (France's NIR, for one) may only
  be processed with a legal basis the operator has, and an example value in a finding is the
  number itself.

## Decision

A rule pack `eu.` beside the SAP pack (ADR-0014): three rule checks, generated from the
profile, namespace `eu.`, `pack = "eu"`, evaluated in Python, with their own sample and tests
(`europe_sample.py`, `test_eu_pack.py`). The generic catalogue is not changed except that a
personal column gets no generic candidate whose parameters would repeat its values.

1. **`eu.postcode`** — the postcode of one named country. The country is the strongest
   evidence first: a country code as the name's last word (`postcode_pl`, `code_postal_be`),
   else the asset's country column when it holds one country (and no check at all when that
   country is outside the pack's rules: `US` does not fall back to Germany), else the name's
   own word for the postcode (`plz`, `code_postal`, `codice_postale`, ...), else — only for
   a text or whole-number column whose inferred type is `postcode_de` in a table without a
   country column — Germany; a postcode's digits alone do not say which country's format
   they follow, so without a country there is no check. A country column that names several
   countries gives no fallback (not to the name's word either); a country code as the name's
   last word outside the pack means no check; `no` in a name is "number", not Norway; and a
   whole-number column needs a strong postcode name (`cap`, `cp` are cost cap / cost price
   there, postcodes only as text). Nothing about the country is guessed
   from the values. Not personal: examples show the value.
2. **`eu.vat_id`** — format and, where the country's number has one, the check digit after the
   two-letter prefix. Applies to an `eu_vat` column or a name that is a known VAT identifier
   (`vat_id`, `ust_idnr`, `tva_intra`, `partita_iva`, ...) or whose words are all VAT words
   or identifier words (`vat_id_number`); `codice` and `partita` are qualifiers that need `iva`
   (a plain `codice` or `partita` is no VAT column); `vat_status`, `vat_rate`, `tva_rate`, `iva_amount`,
   `vatican_city` and `derivative` are ordinary columns. Check digits are verified for AT,
   BE, DE, DK, ES, FI, FR, IT, LU, PL, PT, SE; other prefixes of `semantics.EU_VAT`
   (including `EL` and `XI`) are held to their format only. **The Netherlands is format
   only**: since 1 January 2020 a one-person business may hold a number that fails the
   11-test, and flagging it would be wrong more often than right.
3. **`eu.national_id`** — the check digits of three numbers whose algorithm is published and
   stable: Germany's Steuer-ID (ISO 7064 MOD 11,10 with its repeat rule), the Netherlands' BSN
   (11-test) and Belgium's national number (mod 97, with the leading 2 of numbers from 2000
   on; the month digits are 0–12, or 20–32 and 40–52 for BIS numbers, where 20 or 40 is
   added). Others are left out until the owner decides on their lawful basis; the pack never
   requires such a column to exist, and no value is ever shown: a column is personal by its
   name — a hint as the whole flattened name (`steuer_id`, `steuerid`) or as a whole word
   (`steuer_idnr`, `bsn`), never a substring (`kunden_id_nr`, `obs_num`, `insza`); `idnr` alone
   is a plain "ID number" and only counts as the whole name or beside `steuer`, never on a
   VAT name (`ust_idnr`) — decided
   before checks are generated (`scan._personal_columns`, `europe.personal_column_names`).
   That one predicate is the answer for every path — the scan's `missing_reason`, a custom
   rule (`custom_sql.Table.personal`) and a contract import. Every check on such a column masks
   its examples, not only the pack's own — a `sah.column_order` pair that names one of them
   too — and a saved check whose parameters carry the column's values (a locked `sah.range`
   from before the name was known) is not evaluated: it is listed as unevaluated
   (`personal_column`) with those parameters withheld from the report. No generic candidate
   whose parameters carry the column's values (`sah.range`, `sah.outliers`,
   `sah.distribution_shift`, `sah.accepted_values`, the `mean` `sah.metric_anomaly`) is
   generated for it; and the column's profile is masked (top values masked, numeric min, max,
   mean and quantiles and a temporal column's `newest` date dropped) — a national number read
   as a whole number has no semantic type of its own, and the mean of a column that carries
   the same number in every row is that number. Because the set comes from the names, neither
   the evidence rule dropping a check nor the owner retiring it can un-mask the column, and
   it is never a segment column of an explanation. When an asset's checks cannot run, the
   asset carries the error and the value-bearing part of its whole profile is withheld.
4. **The evidence rule.** A check on VAT numbers or national numbers is kept only when at
   least four in five of the column's non-blank values pass (`europe.KEEP_SHARE`); below that
   the name is not evidence enough and the candidate is dropped like a weak inferred foreign
   key. A column of random digits with the right format is not a list of VAT numbers, and the
   demo shop keeps its clean report. The generic check 5 still reports a column whose format
   is wrong. The rule is decided afresh at each scan: a check kept in an earlier scan is
   dropped like any candidate when the share of passing values falls below the threshold (the
   generic format check still reports the column; only a locked check stays). A check the
   owner locked is never dropped.
5. **No register lookup.** No VIES or other registry call: a check digit finds a typo, it
   does not say whether a number is registered. No network access is added.
6. **The algorithms are the published ones.** Each check-digit algorithm was verified against
   python-stdnum (LGPL-2.1) on 20 000 random candidates per country (the Belgian number
   against `stdnum.be.nn` and, for the BIS months 20–32 and 40–52, `stdnum.be.bis`); the
   library is not a dependency (ADR-0008) and nothing of it is vendored.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Widen the semantic types (`postcode_nl`, `vat_id_de`, ...) | Reuses check 5 | Changes the generic catalogue for every scan; check 5 has one validator per type, not a checksum per country; a wrong semantic type hides the column's real type | Separate pack, as for SAP |
| Flagship check with a deny on every non-passing check digit | Finds a systematically broken column | The demo shop's clean report would gain findings, and a random column of digits would be reported as a list of VAT numbers | Evidence rule of point 4 |
| Flag NL VAT numbers that fail the 11-test | More coverage | Since 2020 wrong for every new one-person business | Format only |
| Recognise national IDs by their values | Works without a telling name | False positives on every nine-digit number; the name is what a person already knows | Name-based, with check digit |
| Ship built-in code lists (ISO 3166-2, NUTS, ICD-10) | Check 11 for free | Licensed data (ISO, EU, WHO) in an Apache-2.0 image | Not in this pack; owner decision |

## Consequences

- Check 11 (`sah.code_list`) with an owner-uploaded list, check 21 (`sah.mixed_types`) and
  check 23 (`sah.aggregate_balance`) remain open in `TASKS.md`; the built-in licensed code
  lists need a licence decision first.
- `Check.pack` and `Check.personal` exist for packs (the SAP pack uses `pack` too): a pack
  check marks its own values personal even without an inferred semantic type. A personal
  column is classified by its name before any check is generated; generic baseline
  candidates that would repeat a value of such a column in their parameters (`sah.range`,
  `sah.outliers`, `sah.distribution_shift`, `sah.accepted_values`, the `mean` anomaly) are
  not generated for it, so the mean measure and its anomaly are not available on such a
  column — the numbers are not to be shown at all.
- A wider set of per-country postcode semantic types in `semantics` is a follow-up; until
  then check 5 may still read a five-digit postcode column of another country as German.
- Adding a country is one table entry in `europe.py` (`POSTCODES`, `VAT_CHECK` or
  `NATIONAL_IDS`) and a test vector.

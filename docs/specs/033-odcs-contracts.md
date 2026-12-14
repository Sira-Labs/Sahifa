# Spec 033 — ODCS v3 contracts: export and import

Sprint 7, story S7-5. Depends on: spec 007 (assets and checks with their lifecycle), spec 016
(workspaces and roles), spec 003 (the command line), ADR-0013 (ODCS v3 as the contract
format), ADR-0005 (check lifecycle), ADR-0016. Packages: `core/`, `api/`, `web/`, `docs/`.

Status: written and implemented by the nightly run of 14 December 2026 (ADR-0016).

## Goal

Every asset has a data contract in the Open Data Contract Standard (ODCS) v3.1.0, inferred
from its columns and its active and locked checks: the schema, one quality rule per check,
and a latency agreement where a freshness check exists. The contract can be downloaded as
YAML. A contract can be imported: each rule Sahifa understands becomes a manual check, which
a scan keeps as it is. A contract Sahifa exported imports to the same checks.

## User story

As an analytics engineer, I download the contract of a table I am about to build on, keep
it in my repository, and import it into another Sahifa install (or after a reset) to get the
same checks back, without approving each baseline again.

## Interface

### The contract

ODCS `apiVersion: v3.1.0`, `kind: DataContract`, one schema object per contract.

| Sahifa | ODCS |
|---|---|
| asset name, kind | `schema[0].name`, `physicalName`, `physicalType` (`table`, `view`, `file`) |
| column name, physical type | property `name`, `physicalType` |
| logical type | `logicalType`: integer, decimal → `number`, boolean, text → `string`, date, timestamp, json → `object`; none for binary and other |
| semantic type | property `customProperties.sahifaSemanticType` |
| `sah.not_null` without tolerance | property `required: true`, and a `library` rule `nullValues`, `mustBe: 0` |
| `sah.not_null` with tolerance | `nullValues`, `mustBeLessOrEqualTo: <percent>`, `unit: percent` |
| `sah.unique` without tolerance | property `unique: true` (and `primaryKey: true` on a key column), rule `duplicateValues`, `mustBe: 0` |
| `sah.accepted_values` | rule `invalidValues` with `arguments.validValues` |
| `sah.row_count` without tolerance | schema rule `rowCount`, `mustBeGreaterThan: 0` |
| every other check, and a uniqueness or row-count check with a tolerance | rule `type: custom`, `engine: sahifa`, `implementation` holding the check |
| `sah.freshness` | also `slaProperties`: `latency`, value in hours, `unit: h`, `element: <asset>.<column>` |
| dimension | `dimension`: validity → `conformity`, currentness → `timeliness`, the others by name |
| severity | `severity` (critical, high, medium, low) |

Each rule carries the check it stands for, so that an import does not have to guess: type,
parameters, tolerance and, for checks on several columns, the columns. A `library` rule has
it in `customProperties.sahifaCheck`, a `custom` rule in `implementation`. What a scan
measured (`measured`, `age_hours`) is not part of a contract. Only active and locked checks
are exported. Volume has no ODCS agreement of its own; `sah.volume_trend` is a custom rule.

### Import

For a rule with Sahifa's check: that check. For other rules and properties:

| ODCS | Sahifa |
|---|---|
| property `required: true` | `sah.not_null` |
| property `unique: true` | `sah.unique` |
| `nullValues` with `mustBe: 0`, or `mustBeLessOrEqualTo` in percent | `sah.not_null`, with that tolerance |
| `duplicateValues` on a property, `mustBe: 0` | `sah.unique` |
| `invalidValues` with `arguments.validValues`, `mustBe: 0` | `sah.accepted_values` |
| `rowCount` with `mustBeGreaterThan: 0` or `mustBeGreaterOrEqualTo: 1` | `sah.row_count` |
| anything else (`sql`, `text`, another engine, other thresholds, a strict limit such as `mustBeLessThan`, two operators in one rule) | skipped, with the reason |

An imported check has origin `manual` and status `active`; its dimension and kind are those of
its check type.

### API

| Route | Role | Result |
|---|---|---|
| `GET /api/assets/{id}/contract` | viewer | the contract as `application/yaml`, `Content-Disposition: attachment; filename="<asset>.odcs.yaml"` |
| `POST /api/assets/{id}/contract` | editor | body: the contract (YAML or JSON, at most 1 MB). `200` with `{"created": n, "updated": n, "unchanged": n, "skipped": [{"where", "reason"}]}` |

Errors of the import: `413` over 1 MB; `422` when the body is not a contract (not YAML, not a
mapping, an alias in it, another `kind`, an `apiVersion` that is not v3, no schema object for
this asset). A rule that cannot become a check does not fail the import; it is listed under
`skipped`.

Database: migration 0015 allows the check event `imported`.

### Command line

- `sahifa contract SOURCE... --out DIR`: scans and writes `<asset>.odcs.yaml` per asset.
- `sahifa scan SOURCE... --contract FILE_OR_DIR` (repeatable): the checks of these contracts
  are used as saved manual checks of the scan. `sahifa contract` accepts it as well. Among
  several tables of one name in different schemas, a contract Sahifa wrote finds its own by
  the contract's `name`; a table that cannot be described is left out with a note on stderr.

### Web

The asset page has "Download contract" and "Import contract" (a file, editors only); after an
import it says how many checks were created, updated and unchanged, and lists what was skipped.

## Behaviour

1. Export takes the asset's columns in their order and its active and locked checks. A check
   of a column that is gone is left out. The contract's `id` is stable per asset
   (`sahifa-<asset id>` in the API, derived from the asset's label on the command line), its
   `version` is `1.0.0` and its `status` `active`.
2. The output validates against the ODCS v3.1.0 JSON schema (kept with the tests).
3. Import reads the body with a YAML loader that builds plain data only, refuses aliases and
   reads plain scalars as YAML 1.2 does (`010` is ten, `on` and `1:30` and a date are text);
   the API reads it off the event loop.
   It takes the schema object whose `name` or `physicalName` is the asset's name or label, or
   the only one there is.
4. Each rule is checked before it becomes a check: the type is in the catalogue; it sits
   where that type sits (one column, the table, or the table naming its columns, each once);
   every column is a column of the asset and of a type the check runs on (a range of numbers
   on a number column, of dates on a date column); the parameters have exactly the names and
   kinds that check type uses, within bounds (no empty lists, no control characters, finite
   numbers, a baseline with at least one row); a foreign key's parent is an asset of the
   connection and has the column; the tolerance is between 0 and 1. A check on the values of
   a personal column (`sah.accepted_values`, `sah.pattern`, `sah.distribution_shift`) is not
   imported: its counts would say whether a value is in the table. A rule that fails any of
   this is skipped with the reason, not imported in part.
4a. A standard rule Sahifa wrote whose standard fields were edited (another limit, other
   valid values) is read by those fields: they are what other tools read. Where they no
   longer say something Sahifa reads, the rule is skipped with the reason.
4b. Valid values of a rule Sahifa did not write must be texts: YAML has read an unquoted
   `007` as the number 7 before Sahifa sees it.
4c. Only a library rule (or a custom rule of engine `sahifa`) can carry a Sahifa check; a
   `text` or `sql` rule with that property is skipped like any other. A lower end above the
   upper end (`min: 5`, `max: 2`) is refused. Two rules that come to one key (column names
   are joined by commas) do not replace each other: the second is skipped.
5. A check's key is built from type, asset and column as the scanner builds it, never taken
   from the contract, so an imported check takes the place of the generated one.
6. In the API, a check that does not exist yet is created (`created`). An existing check
   with other parameters, severity or tolerance, or one that is not manual yet, or that is
   proposed or retired, is updated: the contract's values, origin `manual`, status `active`
   (a locked check stays locked), version plus one, an `imported` event and an audit entry.
   Where the contract states no severity, an existing check keeps the one it has.
   A check that already matches is `unchanged`. Checks the contract does not name are left
   alone.
7. A scan keeps a manual check's parameters (ADR-0005), so the imported contract holds until
   a person changes it.
7a. A manual check that cannot run on the table after all (its SQL does not bind, a value is
   no number, its evaluation raises) is listed as unevaluated with the reason `cannot_run`
   and costs nothing else: the table's other checks are counted without it and the scan
   ends as usual. A table whose checks could not run at all carries the error in its report.
7b. A manual check on the values of a column that a later scan recognises as personal is not
   run any more: it is listed as unevaluated with the reason `personal_column`.
8. No value from a contract is concatenated into SQL: parameters are rendered by `sql.py`
   when the check runs, as for generated checks.

## Acceptance criteria

- [x] The contract of each asset of the faulty shop validates against the ODCS v3.1.0 schema.
- [x] Export, import, export gives the same contract; the imported checks have the keys,
      types, columns, parameters, severities and tolerances of the exported ones.
- [x] A scan with the exported contracts as saved checks evaluates the same checks with the
      same results as the scan they came from.
- [x] `required`, `unique` and the four library metrics of a contract Sahifa did not write
      become checks; `sql`, `text` and foreign `custom` rules are skipped with a reason.
- [x] A rule with an unknown type, a column the asset does not have, wrong parameters or a
      tolerance outside 0 to 1 is skipped, never imported.
- [x] A body with an alias, over 1 MB, or that is not an ODCS v3 contract is refused.
- [x] API: a viewer downloads, an editor imports, a viewer cannot import; a second import of
      the same contract changes nothing; an import records events and an audit entry.
- [x] The web page downloads and imports, and shows what was skipped.
- [x] No new runtime dependency outside Apache/MIT/BSD (PyYAML is MIT).
- [x] Rules that pass as data but do not fit the table (a range on a text column, an empty
      pattern list, a baseline without rows, a parent column that is not there) are skipped
      at import; a manual check that still cannot run is `cannot_run` in the scan and the
      other results stand.
- [x] An edited standard rule imports as edited; a stated severity is applied, a missing one
      keeps the stored check's.
- [x] Text with line breaks of any kind survives the YAML round trip; the migration's
      downgrade removes the imported events under row-level security.

## Test cases

Unit (`core/tests/test_contract.py`): mapping of each rule form; schema validation of the
shop's contracts; round trip; parameter validation per check type (every check the shop
generates has a parameter form); foreign rules; refusals of the loader.

Integration (`core/tests/test_contract.py`): `test_a_scan_with_its_own_contracts_finds_the_same`;
the command line writes and reads contracts.

API (`api/tests/test_contracts.py`): download, import, idempotence, roles, skipped rules,
refusals, events and audit.

Web (`web/src/**/*.test.tsx`): the result of an import is shown.

## Out of scope

- One contract for several assets, contract versions and their history, and comparing a
  contract with the current checks: a later R2 story.
- `sql` rules as checks: with custom SQL checks (sprint 8).
- `missingValues` and `invalidValues` with a pattern: Sahifa's blank and pattern checks have
  no matching parameters yet.
- Running a contract with other tools (datacontract-cli): the `library` rules are standard;
  the `custom` rules need Sahifa.
- Servers, team, roles, pricing and support sections of ODCS.

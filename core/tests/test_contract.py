"""ODCS v3 contracts (spec 033): export, import, and the round trip."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import pytest
from jsonschema import Draft201909Validator

from sahifa_core import contract
from sahifa_core import scan as scan_module
from sahifa_core.cli import main
from sahifa_core.contract import (
    ContractColumn,
    contracts_of,
    dump_yaml,
    export_contract,
    file_name,
    import_contract,
    load_yaml,
    params_problem,
    saved_from_contracts,
)
from sahifa_core.errors import SourceError, UsageError
from sahifa_core.models import AssetRef, CheckSpec, CheckStatus, Dimension, Severity
from sahifa_core.scan import ScanOptions, run_scan

SCHEMA = json.loads((Path(__file__).parent / "fixtures" / "odcs-json-schema-v3.1.0.json").read_text())
ORDERS = AssetRef(name="orders", kind="table")
COLUMNS = [
    ContractColumn("id", "BIGINT", "integer", key=True),
    ContractColumn("email", "VARCHAR", "text", semantic_type="email"),
    ContractColumn("status", "VARCHAR", "text"),
    ContractColumn("ordered_at", "TIMESTAMP", "timestamp"),
    ContractColumn("shipped_at", "TIMESTAMP", "timestamp"),
    ContractColumn("payload", "BLOB", "binary"),
    ContractColumn("amount", "DOUBLE", "decimal"),
    ContractColumn("weight", "DOUBLE", "decimal"),
]
NAMES = [c.name for c in COLUMNS]


def spec(check_type: str, column: str | None = None, **more: Any) -> CheckSpec:
    columns = more.pop("columns", [])
    params = more.pop("params", {})
    values = {
        "id": contract.spec_id(check_type, ORDERS, column, columns, params),
        "type": check_type,
        "asset": ORDERS,
        "column": column,
        "columns": columns,
        "params": params,
        "dimension": Dimension.VALIDITY,
        "severity": Severity.HIGH,
        "kind": "rule",
        "status": CheckStatus.ACTIVE,
    }
    return CheckSpec(**(values | more))


def valid(doc: dict[str, Any]) -> None:
    errors = sorted(Draft201909Validator(SCHEMA).iter_errors(doc), key=str)
    assert not errors, errors[0].message


def columns_of(asset) -> list[ContractColumn]:  # type: ignore[no-untyped-def]
    return [
        ContractColumn(
            c.profile.name,
            c.profile.physical_type,
            c.profile.logical_type.value,
            c.profile.semantic_type,
            c.profile.role.value == "key",
        )
        for c in asset.columns
    ]


def essence(specs: list[CheckSpec]) -> list[tuple[Any, ...]]:
    return sorted(
        (
            s.id,
            s.type,
            s.column,
            tuple(s.columns),
            json.dumps(s.params, sort_keys=True),
            s.severity,
            s.max_fail_ratio,
        )
        for s in specs
    )


# -- export -----------------------------------------------------------------------------------


def test_the_contract_of_a_table() -> None:
    checks = [
        spec("sah.not_null", "id"),
        spec("sah.unique", "id", severity=Severity.CRITICAL),
        spec("sah.not_null", "email", max_fail_ratio=0.02),
        spec("sah.accepted_values", "status", params={"values": ["open", "paid"]}, status=CheckStatus.LOCKED),
        spec("sah.range", "id", params={"min": 1, "max": 900, "measured": {"x": 1}}),
        spec("sah.row_count"),
        spec("sah.column_order", columns=["ordered_at", "shipped_at"]),
        spec("sah.freshness", "ordered_at", params={"max_age_hours": 48, "age_hours": 3.5}),
        spec("sah.whitespace", "status", status=CheckStatus.PROPOSED),
        spec("sah.not_blank", "status", status=CheckStatus.RETIRED),
        spec("sah.not_null", "gone"),
    ]
    doc = export_contract(ORDERS, COLUMNS, checks, contract_id="sahifa-test")
    valid(doc)
    assert (doc["apiVersion"], doc["kind"], doc["id"], doc["status"]) == (
        "v3.1.0",
        "DataContract",
        "sahifa-test",
        "active",
    )
    (table,) = doc["schema"]
    assert (table["name"], table["physicalType"]) == ("orders", "table")
    by_name = {p["name"]: p for p in table["properties"]}
    assert list(by_name) == NAMES
    assert by_name["id"] | {"quality": None} == {
        "name": "id",
        "physicalType": "BIGINT",
        "logicalType": "integer",
        "required": True,
        "unique": True,
        "primaryKey": True,
        "quality": None,
    }
    assert "logicalType" not in by_name["payload"] and "quality" not in by_name["payload"]
    assert by_name["email"]["customProperties"] == [{"property": "sahifaSemanticType", "value": "email"}]
    assert "required" not in by_name["email"]  # two in a hundred may be missing
    (nulls,) = by_name["email"]["quality"]
    assert (nulls["metric"], nulls["mustBeLessOrEqualTo"], nulls["unit"]) == ("nullValues", 2.0, "percent")
    (accepted,) = by_name["status"]["quality"]  # the proposed and the retired check are not in it
    assert accepted["arguments"] == {"validValues": ["open", "paid"]}
    assert (accepted["type"], accepted["metric"], accepted["mustBe"]) == ("library", "invalidValues", 0)
    in_range = next(r for r in by_name["id"]["quality"] if r["type"] == "custom")
    assert in_range["engine"] == "sahifa"
    assert in_range["implementation"] == {
        "type": "sah.range",
        "params": {"min": 1, "max": 900},
        "maxFailRatio": 0.0,
    }
    assert in_range["dimension"] == "conformity" and in_range["severity"] == "high"
    assert [
        r.get("metric", r["implementation"]["type"] if "implementation" in r else None)
        for r in table["quality"]
    ] == [
        "sah.column_order",
        "rowCount",
    ]
    assert table["quality"][0]["implementation"]["columns"] == ["ordered_at", "shipped_at"]
    assert doc["slaProperties"] == [
        {"property": "latency", "value": 48, "unit": "h", "element": "orders.ordered_at"}
    ]
    assert '"age_hours"' not in json.dumps(doc) and "measured" not in json.dumps(doc)


def test_yaml_keeps_the_contract(shop_report) -> None:  # type: ignore[no-untyped-def]
    for doc in contracts_of(shop_report).values():
        assert load_yaml(dump_yaml(doc)) == doc


def test_every_contract_of_the_shop_is_valid_odcs(shop_report) -> None:  # type: ignore[no-untyped-def]
    docs = contracts_of(shop_report)
    assert sorted(docs) == sorted(a.ref.label for a in shop_report.assets)
    for doc in docs.values():
        valid(doc)
        assert doc["schema"][0]["properties"]


def test_every_generated_check_has_a_parameter_form(shop_report, clean_report) -> None:  # type: ignore[no-untyped-def]
    """A new check type, or a new parameter, must be added to `contract.PARAMS`."""
    for report in (shop_report, clean_report):
        for s in report.checks:
            assert params_problem(s.type, contract.clean_params(s.params)) is None, (s.type, sorted(s.params))


# -- round trip -------------------------------------------------------------------------------


def exported(report) -> list[CheckSpec]:  # type: ignore[no-untyped-def]
    return [s for s in report.checks if s.status.scores]


def test_an_exported_contract_imports_to_the_same_checks(shop_report) -> None:  # type: ignore[no-untyped-def]
    labels = {a.ref.label: [c.profile.name for c in a.columns] for a in shop_report.assets}
    back: list[CheckSpec] = []
    for asset in shop_report.assets:
        doc = load_yaml(dump_yaml(contracts_of(shop_report)[asset.ref.label]))
        read = import_contract(doc, asset.ref, columns=columns_of(asset), assets=labels)
        assert read.skipped == []
        assert {(s.origin, s.status) for s in read.specs} == {("manual", CheckStatus.ACTIVE)}
        back += read.specs
        again = export_contract(asset.ref, columns_of(asset), read.specs, contract_id=doc["id"])
        assert again == doc
    want = [s.model_copy(update={"params": contract.clean_params(s.params)}) for s in exported(shop_report)]
    assert essence(back) == essence(want)
    assert {s.type for s in back} >= {"sah.not_null", "sah.unique", "sah.foreign_key", "sah.row_count"}


def test_a_scan_with_its_own_contracts_finds_the_same(shop, shop_report, shop_now, tmp_path) -> None:  # type: ignore[no-untyped-def]
    docs = [load_yaml(dump_yaml(d)) for d in contracts_of(shop_report).values()]
    assets = {a.ref.label: (a.ref, columns_of(a)) for a in shop_report.assets}
    saved, skipped = saved_from_contracts(docs, assets)
    assert skipped == []
    again = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now), saved=saved)

    def results(report) -> list[tuple[str, int, int]]:  # type: ignore[no-untyped-def]
        keys = {s.id for s in exported(shop_report)}
        return sorted(
            (r.spec.id, r.evaluated, r.failed) for a in report.assets for r in a.checks if r.spec.id in keys
        )

    assert results(again) == results(shop_report)
    assert {s.origin for s in again.checks if s.id in {x.id for x in exported(shop_report)}} == {"manual"}
    assert sorted((f.check_id, f.failed) for f in again.findings) == sorted(
        (f.check_id, f.failed) for f in shop_report.findings
    )


def test_the_command_line_writes_and_reads_contracts(shop, tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    out = tmp_path / "contracts"
    assert main(["contract", str(shop), "--out", str(out), "--all-rows"]) == 0
    written = sorted(p.name for p in out.iterdir())
    assert "orders.odcs.yaml" in written and len(written) == len(capsys.readouterr().out.split())
    valid(load_yaml((out / "orders.odcs.yaml").read_text()))
    assert main(["scan", str(shop), "--all-rows", "--json", "--contract", str(out)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert {c["origin"] for c in report["checks"]} >= {"manual"}
    assert main(["scan", str(shop), "--contract", str(tmp_path / "none")]) == 2
    (tmp_path / "other.odcs.yaml").write_text(
        dump_yaml(export_contract(AssetRef(name="elsewhere"), [], [], contract_id="x"))
    )
    assert main(["scan", str(shop), "--contract", str(tmp_path / "other.odcs.yaml")]) == 2
    assert "does not describe exactly one table" in capsys.readouterr().err


def test_file_names_are_safe() -> None:
    assert file_name("sales.orders") == "sales.orders"
    assert file_name("../../etc/passwd") == "_.._etc_passwd"
    assert file_name("a b/c\\d") == "a_b_c_d"
    assert file_name("...") == "table"


# -- contracts Sahifa did not write -----------------------------------------------------------


def foreign(properties: list[dict[str, Any]], quality: list[Any] | None = None) -> dict[str, Any]:
    table: dict[str, Any] = {"name": "orders", "properties": properties}
    if quality is not None:
        table["quality"] = quality
    return {
        "apiVersion": "v3.0.2",
        "kind": "DataContract",
        "id": "x",
        "version": "1",
        "status": "active",
        "schema": [table],
    }


def test_standard_rules_become_checks() -> None:
    doc = foreign(
        [
            {"name": "id", "required": True, "unique": True},
            {
                "name": "email",
                "quality": [
                    {"metric": "nullValues", "mustBeLessOrEqualTo": 5, "unit": "percent", "severity": "low"}
                ],
            },
            {
                "name": "status",
                "required": True,
                "quality": [
                    {
                        "type": "library",
                        "rule": "invalidValues",
                        "arguments": {"validValues": ["paid", "open", "3"]},
                        "mustBe": 0,
                    },
                    {"type": "library", "metric": "nullValues", "mustBeLessOrEqualTo": 1, "unit": "percent"},
                    {"type": "library", "metric": "duplicateValues", "mustBe": 0},
                ],
            },
        ],
        [{"type": "library", "metric": "rowCount", "mustBeGreaterThan": 0}],
    )
    read = import_contract(doc, ORDERS, columns=COLUMNS)
    assert read.skipped == []
    got = {(s.type, s.column): s for s in read.specs}
    assert sorted(got) == [
        ("sah.accepted_values", "status"),
        ("sah.not_null", "email"),
        ("sah.not_null", "id"),
        ("sah.not_null", "status"),
        ("sah.row_count", None),
        ("sah.unique", "id"),
        ("sah.unique", "status"),
    ]
    assert got["sah.accepted_values", "status"].params == {"values": ["3", "open", "paid"]}
    assert got["sah.not_null", "email"].max_fail_ratio == 0.05
    assert got["sah.not_null", "email"].severity == Severity.LOW
    assert got["sah.not_null", "status"].max_fail_ratio == 0.01  # the rule, not the flag
    assert got["sah.unique", "id"].severity == Severity.CRITICAL  # the check's own
    assert got["sah.unique", "id"].id == "sah.unique:orders:id"
    assert {s.dimension for s in read.specs} == {
        Dimension.COMPLETENESS,
        Dimension.UNIQUENESS,
        Dimension.VALIDITY,
    }


@pytest.mark.parametrize(
    ("rule", "on", "reason"),
    [
        (
            {"type": "sql", "query": "SELECT count(*) FROM orders", "mustBe": 0},
            "id",
            "sql rules are not read yet",
        ),
        ({"type": "text", "description": "must be good"}, "id", "a text rule cannot be checked"),
        ({"type": "custom", "engine": "soda", "implementation": "x"}, "id", "another engine"),
        (
            {"metric": "nullValues", "mustBeLessThan": 10, "unit": "rows"},
            "id",
            "only mustBe 0 or mustBeLessOrEqualTo in percent",
        ),
        (
            {"metric": "nullValues", "mustBeLessThan": 150, "unit": "percent"},
            "id",
            "only mustBe 0 or mustBeLessOrEqualTo in percent",
        ),
        (
            {"metric": "duplicateValues", "mustBeLessThan": 5, "unit": "percent"},
            "id",
            "only mustBe 0 is read",
        ),
        ({"metric": "missingValues", "mustBe": 0}, "id", "the metric 'missingValues' is not read"),
        (
            {"metric": "invalidValues", "arguments": {"pattern": "^a"}, "mustBe": 0},
            "id",
            "only invalidValues with validValues",
        ),
        (
            {"metric": "invalidValues", "arguments": {"validValues": [{"a": 1}]}, "mustBe": 0},
            "id",
            "must be texts",
        ),
        (
            {"metric": "invalidValues", "arguments": {"validValues": ["01", 2]}, "mustBe": 0},
            "id",
            "must be texts",
        ),
        ({"metric": "rowCount", "mustBeGreaterThan": 100}, None, "only rowCount greater than 0"),
        (
            {"metric": "rowCount", "mustBeGreaterThan": 0, "mustBeLessThan": 100},
            None,
            "only rowCount greater than 0",
        ),
        (
            # Nor does a tolerance in the carried check.
            {
                "type": "library",
                "metric": "rowCount",
                "mustBeGreaterThan": 0,
                "mustBeLessThan": 100,
                "customProperties": [
                    {
                        "property": "sahifaCheck",
                        "value": {"type": "sah.row_count", "params": {}, "maxFailRatio": 0.02},
                    }
                ],
            },
            None,
            "only rowCount greater than 0",
        ),
        (
            # The check it carries does not let the second limit through.
            {
                "type": "library",
                "metric": "rowCount",
                "mustBeGreaterThan": 0,
                "mustBeLessThan": 100,
                "customProperties": [
                    {"property": "sahifaCheck", "value": {"type": "sah.row_count", "params": {}}}
                ],
            },
            None,
            "only rowCount greater than 0",
        ),
        (
            {"metric": "nullValues", "mustBeLessThan": 5, "unit": "percent"},
            "id",
            "only mustBe 0 or mustBeLessOrEqualTo",
        ),
        (
            {"metric": "nullValues", "mustBe": 0, "mustBeLessOrEqualTo": 5, "unit": "percent"},
            "id",
            "only mustBe 0 or",
        ),
        (
            {
                "type": "text",
                "customProperties": [{"property": "sahifaCheck", "value": {"type": "sah.not_null"}}],
            },
            "id",
            "a text rule cannot be checked",
        ),
        (
            {
                "type": "sql",
                "query": "SELECT 1",
                "mustBe": 1,
                "customProperties": [{"property": "sahifaCheck", "value": {"type": "sah.not_null"}}],
            },
            "id",
            "sql rules are not read yet",
        ),
        (
            {
                "metric": "nullValues",
                "mustBe": 0,
                "customProperties": [{"property": "sahifaCheck", "value": {"type": ["x"]}}],
            },
            "id",
            "carries a check its metric does not stand for",
        ),
        (
            {
                "metric": "nullValues",
                "mustBe": 0,
                "customProperties": [
                    {"property": "sahifaCheck", "value": {"type": "sah.not_null", "maxFailRatio": 16**400}}
                ],
            },
            "id",
            "tolerance is not between 0 and 1",
        ),
        ({"metric": "nullValues", "mustBe": 0}, None, "on the whole table is not read"),
        ({"metric": "nullValues", "mustBe": False}, "id", "only mustBe 0 or mustBeLessOrEqualTo in percent"),
        ("nonsense", "id", "not a rule"),
        ({}, "id", "a rule without a known type"),
    ],
)
def test_what_cannot_be_checked_is_skipped_with_the_reason(rule: Any, on: str | None, reason: str) -> None:
    doc = foreign([{"name": "id", "quality": [rule]}] if on else [{"name": "id"}], None if on else [rule])
    read = import_contract(doc, ORDERS, columns=COLUMNS)
    assert read.specs == []
    (skipped,) = read.skipped
    assert reason in skipped.reason
    assert skipped.where == ("column id, rule 1" if on else "table, rule 1")


def carried(check: dict[str, Any], *, library: bool = False) -> dict[str, Any]:
    if library:
        return {
            "metric": "nullValues",
            "mustBe": 0,
            "customProperties": [{"property": "sahifaCheck", "value": check}],
        }
    return {"type": "custom", "engine": "sahifa", "implementation": check}


@pytest.mark.parametrize(
    ("check", "on", "reason"),
    [
        ({"type": "sah.nope", "params": {}}, "id", "not a check of this Sahifa version"),
        ({"type": ["sah.range"]}, "id", "not a check of this Sahifa version"),
        ({"type": "sah.range", "params": {"min": 1}}, "id", "takes the parameters max, min"),
        ({"type": "sah.range", "params": {"min": 1, "max": 2, "more": 3}}, "id", "takes the parameters"),
        ({"type": "sah.range", "params": {"min": [1], "max": 2}}, "id", "takes the parameters"),
        ({"type": "sah.range", "params": "min"}, "id", "not a mapping"),
        ({"type": "sah.length", "params": {"min": "0 OR 1=1", "max": 5}}, "id", "takes the parameters"),
        ({"type": "sah.length", "params": {"min": True, "max": 5}}, "id", "takes the parameters"),
        (
            {"type": "sah.outliers", "params": {"median": 1, "mad": float("nan"), "z": 6}},
            "id",
            "takes the parameters",
        ),
        (
            {"type": "sah.semantic_format", "params": {"semantic_type": "no_such"}},
            "id",
            "takes the parameters",
        ),
        ({"type": "sah.not_null", "params": {"x": 1}}, "id", "takes the parameters none"),
        ({"type": "sah.not_null", "maxFailRatio": 1.5}, "id", "tolerance is not between 0 and 1"),
        ({"type": "sah.not_null", "maxFailRatio": "0"}, "id", "tolerance is not between 0 and 1"),
        ({"type": "sah.not_null"}, None, "is a check of one column"),
        ({"type": "sah.not_null", "columns": ["id", "email"]}, "id", "is a check of one column"),
        ({"type": "sah.row_count"}, "id", "is a check of the whole table"),
        ({"type": "sah.column_order", "columns": ["ordered_at"]}, None, "names its columns"),
        (
            {"type": "sah.column_order", "columns": ["ordered_at", "shipped_at", "ordered_at"]},
            None,
            "each once",
        ),
        ({"type": "sah.column_order", "columns": ["ordered_at", "amount"]}, None, "two columns of one type"),
        (
            {"type": "sah.column_order", "columns": ["status", "email"]},
            None,
            "does not run on a column of this type",
        ),
        ({"type": "sah.duplicate_rows", "columns": ["status", "id", "status"]}, None, "each once"),
        ({"type": "sah.range", "params": {"min": "abc", "max": "abd"}}, "id", "takes the parameters"),
        ({"type": "sah.range", "params": {"min": 9, "max": 3}}, "id", "min is above max"),
        (
            {"type": "sah.range", "params": {"min": "2026-02-01", "max": "2026-01-01"}},
            "ordered_at",
            "min is above max",
        ),
        (
            # Compared as the check does, by the wall clock: 03:00 is after 02:00.
            {
                "type": "sah.range",
                "params": {"min": "2026-01-01T03:00:00+03:00", "max": "2026-01-01T02:00:00+00:00"},
            },
            "ordered_at",
            "min is above max",
        ),
        ({"type": "sah.length", "params": {"min": 5, "max": 2}}, "status", "min is above max"),
        ({"type": "sah.range", "params": {"min": 1, "max": "2026-01-01"}}, "id", "takes the parameters"),
        ({"type": "sah.range", "params": {"min": "nan", "max": "inf"}}, "id", "takes the parameters"),
        ({"type": "sah.range", "params": {"min": 10**400, "max": 1}}, "id", "takes the parameters"),
        (
            {"type": "sah.range", "params": {"min": "2026-01-01", "max": "2026-02-01"}},
            "id",
            "not of the column's type",
        ),
        ({"type": "sah.range", "params": {"min": 1, "max": 2}}, "ordered_at", "not of the column's type"),
        (
            {"type": "sah.range", "params": {"min": 1, "max": 2}},
            "status",
            "does not run on a column of this type",
        ),
        ({"type": "sah.outliers", "params": {"median": 1, "mad": 0, "z": 6}}, "id", "takes the parameters"),
        (
            {"type": "sah.outliers", "params": {"median": 1, "mad": 1e308, "z": 1e308}},
            "id",
            "takes the parameters",
        ),
        (
            {"type": "sah.outliers", "params": {"median": 1, "mad": 1, "z": 6}},
            "status",
            "does not run on a column",
        ),
        ({"type": "sah.future_dates"}, "status", "does not run on a column of this type"),
        (
            {"type": "sah.freshness", "params": {"max_age_hours": 24}},
            "id",
            "does not run on a column of this type",
        ),
        ({"type": "sah.pattern", "params": {"patterns": []}}, "status", "takes the parameters"),
        ({"type": "sah.pattern", "params": {"patterns": ["A{5+}{5+}"]}}, "status", "takes the parameters"),
        ({"type": "sah.accepted_values", "params": {"values": []}}, "status", "takes the parameters"),
        ({"type": "sah.accepted_values", "params": {"values": ["a\x00b"]}}, "status", "takes the parameters"),
        (
            {"type": "sah.accepted_values", "params": {"values": ["a\ud800"]}},
            "status",
            "takes the parameters",
        ),
        (
            {"type": "sah.accepted_values", "params": {"values": ["a@example.org"]}},
            "email",
            "personal column",
        ),
        (
            {"type": "sap.client_consistency", "params": {"clients": ["a@example.org"]}},
            "email",
            "personal column",
        ),
        (
            {"type": "sah.metric_anomaly", "params": {"measure": "mean", "rate": 1e-320}},
            "id",
            "takes the parameters",
        ),
        (
            {"type": "sah.metric_anomaly", "params": {"measure": "mean", "rate": 0.01}},
            "status",
            "a mean needs a numeric",
        ),
        (
            {"type": "sah.distribution_shift", "params": {"form": "values", "rows": 0, "counts": {"a": 1}}},
            "status",
            "takes the",
        ),
        (
            {"type": "sah.distribution_shift", "params": {"form": "values", "rows": 5, "counts": {}}},
            "status",
            "takes the",
        ),
        (
            {
                "type": "sah.distribution_shift",
                "params": {"form": "values", "rows": 5, "counts": {"a": -1, "b": 2}},
            },
            "status",
            "takes the",
        ),
        (
            {"type": "sah.distribution_shift", "params": {"form": "values", "rows": 5, "counts": {"a": 0}}},
            "status",
            "takes the",
        ),
        (
            {
                "type": "sah.distribution_shift",
                "params": {"form": "numeric", "rows": 5, "quantiles": {"median": 1}},
            },
            "id",
            "takes the",
        ),
        (
            {
                "type": "sah.distribution_shift",
                "params": {
                    "form": "numeric",
                    "rows": 5,
                    "quantiles": dict.fromkeys(("min", "p01", "p25", "p50", "p75", "p99", "max"), 1),
                },
            },
            "status",
            "a numeric baseline needs a numeric column",
        ),
        ({"type": "sah.schema_drift", "params": {"columns": []}}, None, "takes the parameters"),
        (
            {
                "type": "sah.schema_drift",
                "params": {"columns": [{"name": "a", "type": "INT"}, {"name": "a", "type": "INT"}]},
            },
            None,
            "takes the parameters",
        ),
        (
            {
                "type": "sah.foreign_key",
                "params": {"parent": "customers", "parent_column": "nope", "inferred": False},
            },
            "id",
            "parent table does not have that column",
        ),
        ({"type": "sah.not_null", "maxFailRatio": 16**400}, "id", "tolerance is not between 0 and 1"),
        (
            {"type": "sah.column_order", "columns": ["ordered_at", "nope"]},
            None,
            "a column the table does not have",
        ),
        ({"type": "sah.column_order", "columns": "ordered_at,shipped_at"}, None, "not a list of names"),
        (
            {
                "type": "sah.foreign_key",
                "params": {"parent": "ghosts", "parent_column": "id", "inferred": False},
            },
            "id",
            "parent table is not in this source",
        ),
        ("sah.not_null", "id", "is not a mapping"),
        (
            {
                "type": "sah.functional_dependency",
                "columns": ["status", "amount"],
                "params": {"determinant": ["status"], "dependent": "email", "confidence": 0.99},
            },
            None,
            "not the determinant columns followed by the dependent",
        ),
        (
            {
                "type": "sah.functional_dependency",
                "columns": ["status", "email"],
                "params": {"determinant": ["status"], "dependent": "email", "confidence": 0.99},
            },
            None,
            "personal column",
        ),
        (
            {
                "type": "sah.functional_dependency",
                "columns": ["status", "amount"],
                "params": {"determinant": ["status", "amount"], "dependent": "amount", "confidence": 0.99},
            },
            None,
            "determinant columns followed by the dependent",
        ),
    ],
)
def test_a_wrong_sahifa_rule_is_never_imported(check: Any, on: str | None, reason: str) -> None:
    doc = foreign(
        [{"name": on, "quality": [carried(check)]}] if on else [{"name": "id"}],
        None if on else [carried(check)],
    )
    read = import_contract(doc, ORDERS, columns=COLUMNS, assets={"orders": NAMES, "customers": ["id"]})
    assert read.specs == []
    assert reason in read.skipped[0].reason


def test_a_functional_dependency_whose_columns_match_its_parameters_imports() -> None:
    check = {
        "type": "sah.functional_dependency",
        "columns": ["status", "amount"],
        "params": {"determinant": ["status"], "dependent": "amount", "confidence": 0.99},
    }
    doc = foreign([{"name": "id"}], [carried(check)])
    read = import_contract(doc, ORDERS, columns=COLUMNS)
    assert [s.type for s in read.specs] == ["sah.functional_dependency"]
    assert read.specs[0].columns == ["status", "amount"]


def test_a_two_column_functional_dependency_imports_and_round_trips() -> None:
    check = {
        "type": "sah.functional_dependency",
        "columns": ["status", "weight", "amount"],
        "params": {"determinant": ["status", "weight"], "dependent": "amount", "confidence": 0.99},
    }
    doc = foreign([{"name": "id"}], [carried(check)])
    read = import_contract(doc, ORDERS, columns=COLUMNS)
    assert [s.type for s in read.specs] == ["sah.functional_dependency"]
    assert read.specs[0].columns == ["status", "weight", "amount"]
    assert read.specs[0].params == check["params"]
    again = import_contract(
        export_contract(ORDERS, COLUMNS, read.specs, contract_id="sahifa-test"),
        ORDERS,
        columns=COLUMNS,
    )
    assert [s.columns for s in again.specs] == [["status", "weight", "amount"]]
    assert [s.params for s in again.specs] == [check["params"]]


def test_a_rule_on_a_column_the_table_lacks_is_skipped() -> None:
    doc = foreign([{"name": "nope", "required": True}, {"quality": []}, "x", {"name": "", "required": True}])
    read = import_contract(doc, ORDERS, columns=COLUMNS)
    assert read.specs == []
    assert [s.reason for s in read.skipped] == [
        "a column the table does not have",
        "a property without a usable name",
        "a property without a usable name",
        "a property without a usable name",
    ]


def test_the_key_is_built_here_not_taken_from_the_contract() -> None:
    check = {
        "type": "sah.metric_anomaly",
        "params": {"measure": "mean", "rate": 0.01},
        "id": "evil",
        "key": "evil",
    }
    read = import_contract(foreign([{"name": "id", "quality": [carried(check)]}]), ORDERS, columns=COLUMNS)
    assert [s.id for s in read.specs] == ["sah.metric_anomaly:orders:id:mean"]
    library = carried({"type": "sah.not_blank", "params": {}}, library=True)
    read = import_contract(foreign([{"name": "status", "quality": [library]}]), ORDERS, columns=COLUMNS)
    assert read.specs == []  # a standard rule carries the check its metric stands for, no other
    assert [s.reason for s in read.skipped] == [
        "it carries a check its metric does not stand for"
    ]  # the check it names, not the metric


# -- what is not a contract -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"kind": "Other"}, "kind is not DataContract"),
        ({"apiVersion": "v2.2.2"}, "only ODCS v3"),
        ({"apiVersion": 3}, "only ODCS v3"),
        ({"schema": []}, "has no schema"),
        ({"schema": "orders"}, "has no schema"),
        ({"schema": [{"name": "a"}, {"name": "b"}]}, "does not describe orders"),
        ({"schema": [{"name": "orders", "properties": {}}]}, "properties are not a list"),
    ],
)
def test_what_is_not_a_contract_for_this_table_is_refused(change: dict[str, Any], said: str) -> None:
    with pytest.raises(UsageError, match=said):
        import_contract(foreign([]) | change, ORDERS, columns=COLUMNS)


def test_the_schema_object_is_found_by_name() -> None:
    doc = foreign([]) | {
        "schema": [
            {"name": "customers"},
            {"name": "x", "physicalName": "orders", "properties": [{"name": "id", "unique": True}]},
        ]
    }
    assert [s.id for s in import_contract(doc, ORDERS, columns=COLUMNS).specs] == ["sah.unique:orders:id"]


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("a: &x [1, 2]\nb: *x\n", "must not use YAML aliases"),
        ("- 1\n- 2\n", "is a YAML mapping"),
        ("a: [1, 2\n", "not valid YAML"),
        ("a: !!python/object/apply:os.system ['true']\n", "not valid YAML"),
        ("x" * 1_000_001, "at most 1 MB"),
        ("", "is a YAML mapping"),
    ],
)
def test_the_loader_refuses(text: str, said: str) -> None:
    with pytest.raises(UsageError, match=said):
        load_yaml(text)


def test_json_is_read_too() -> None:
    doc = foreign([{"name": "id", "required": True}])
    assert load_yaml(json.dumps(doc)) == doc


def test_text_with_line_breaks_of_any_kind_survives_yaml() -> None:
    doc = {"a": ["x\x85y", "x y", "x\ny", " lead", "007", "yes", "1:30", "2026-01-01", "ü"]}
    assert load_yaml(dump_yaml(doc)) == doc


def test_plain_scalars_are_read_as_yaml_1_2_reads_them() -> None:
    read = load_yaml(
        "a: 1:30\nb: 12\nc: 1.5\nd: 010\ne: on\nf: 2026-01-01\ng: 0x10\nh: true\ni: ~\nj: 1e3\nk: yes\n"
    )
    assert read == {
        "a": "1:30",
        "b": 12,
        "c": 1.5,
        "d": 10,
        "e": "on",
        "f": "2026-01-01",
        "g": 16,
        "h": True,
        "i": None,
        "j": 1000.0,
        "k": "yes",
    }
    assert load_yaml("a: " + "1:" * 200_000 + "1\n")["a"].startswith("1:1:")  # at once, not in minutes
    with pytest.raises(UsageError, match="not valid YAML"):
        load_yaml("a: " + "9" * 5000 + "\n")


def test_a_range_of_large_numbers_and_one_value_comes_back() -> None:
    checks = [
        spec("sah.range", "id", params={"min": 5, "max": 10_000_000_000_000_000}),
        spec("sah.range", "amount", params={"min": 2.5, "max": 2.5}),
        spec("sah.range", "weight", params={"min": -1e301, "max": 1.5e308}),
        spec("sah.range", "ordered_at", params={"min": "2026-01-01T00:00:00", "max": "2026-12-31T23:59:59"}),
    ]
    doc = load_yaml(dump_yaml(export_contract(ORDERS, COLUMNS, checks, contract_id="x")))
    read = import_contract(doc, ORDERS, columns=COLUMNS)
    assert read.skipped == []
    assert sorted((s.column, s.params["min"], s.params["max"]) for s in read.specs) == sorted(
        (s.column, s.params["min"], s.params["max"]) for s in checks
    )


def test_a_tolerance_the_standard_cannot_say_is_kept_in_a_custom_rule() -> None:
    checks = [spec("sah.unique", "id", max_fail_ratio=0.02), spec("sah.row_count", max_fail_ratio=1.0)]
    doc = export_contract(ORDERS, COLUMNS, checks, contract_id="x")
    valid(doc)
    (table,) = doc["schema"]
    key = next(p for p in table["properties"] if p["name"] == "id")
    assert "unique" not in key and "primaryKey" not in key
    assert [r["type"] for r in key["quality"]] == ["custom"] and [r["type"] for r in table["quality"]] == [
        "custom"
    ]
    read = import_contract(load_yaml(dump_yaml(doc)), ORDERS, columns=COLUMNS)
    assert read.skipped == []
    assert {s.type: s.max_fail_ratio for s in read.specs} == {"sah.unique": 0.02, "sah.row_count": 1.0}


def test_two_rules_that_come_to_one_key_do_not_replace_each_other() -> None:
    columns = [
        ContractColumn("a,b", "DATE", "date"),
        ContractColumn("c", "DATE", "date"),
        ContractColumn("a", "DATE", "date"),
        ContractColumn("b,c", "DATE", "date"),
    ]
    rules = [carried({"type": "sah.column_order", "columns": pair}) for pair in (["a,b", "c"], ["a", "b,c"])]
    read = import_contract(foreign([{"name": c.name} for c in columns], rules), ORDERS, columns=columns)
    assert [s.columns for s in read.specs] == [["a,b", "c"]]
    assert [(s.where, s.reason) for s in read.skipped] == [
        ("table, rule 2", "another rule of this contract has the same key")
    ]


def test_a_contract_sahifa_wrote_finds_its_table_among_two_of_one_name(shop_report) -> None:  # type: ignore[no-untyped-def]
    sales, archive = AssetRef(namespace="sales", name="orders"), AssetRef(namespace="archive", name="orders")
    tables = {ref.label: (ref, COLUMNS) for ref in (sales, archive)}
    doc = export_contract(
        sales, COLUMNS, [spec("sah.not_null", "id").model_copy(update={"asset": sales})], contract_id="x"
    )
    saved, skipped = saved_from_contracts([doc], tables)
    assert skipped == [] and list(saved) == ["sales.orders"]
    assert [s.id for s in saved["sales.orders"]] == ["sah.not_null:sales.orders:id"]
    with pytest.raises(UsageError, match="does not describe exactly one table"):
        saved_from_contracts([foreign([{"name": "id", "required": True}])], tables)


def test_a_value_check_on_a_column_that_became_personal_is_not_run(shop, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    customers = next(a for a in shop_report.assets if a.ref.name == "customers")
    personal = next(c.profile.name for c in customers.columns if c.profile.semantic_type == "email")
    plain = next(
        c.profile.name
        for c in customers.columns
        if c.profile.semantic_type is None and c.profile.logical_type == "text"
    )
    saved = [
        manual("sah.accepted_values", customers.ref, personal, params={"values": ["a@example.org"]}),
        manual("sah.accepted_values", customers.ref, plain, params={"values": ["x"]}),
        manual("sah.not_null", customers.ref, personal),
    ]
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now), saved={customers.ref.label: saved})
    asset = next(a for a in report.assets if a.ref.name == "customers")
    assert {u.spec.id: u.reason for u in asset.unevaluated} == {saved[0].id: "personal_column"}
    assert {saved[1].id, saved[2].id} <= {r.spec.id for r in asset.checks}


def test_an_edited_standard_rule_wins_over_the_check_it_carried() -> None:
    checks = [
        spec("sah.not_null", "email", max_fail_ratio=0.02),
        spec("sah.accepted_values", "status", params={"values": ["open", "paid"]}),
        spec("sah.unique", "id"),
    ]
    doc = export_contract(ORDERS, COLUMNS, checks, contract_id="x")
    by_name = {p["name"]: p for p in doc["schema"][0]["properties"]}
    same = import_contract(doc, ORDERS, columns=COLUMNS)
    assert [(s.id, s.params, s.max_fail_ratio) for s in same.specs] == sorted(
        (s.id, s.params, s.max_fail_ratio) for s in checks
    )
    by_name["email"]["quality"][0]["mustBeLessOrEqualTo"] = 50
    by_name["status"]["quality"][0]["arguments"]["validValues"] = ["zzz"]
    by_name["id"]["quality"][0]["mustBe"] = 7
    read = import_contract(doc, ORDERS, columns=COLUMNS)
    got = {s.type: s for s in read.specs}
    assert got["sah.not_null"].max_fail_ratio == 0.5
    assert got["sah.accepted_values"].params == {"values": ["zzz"]}
    assert [(s.where, s.reason) for s in read.skipped] == [
        (
            "column id, rule 1",
            "its standard fields were changed to something Sahifa does not read (only mustBe 0 is read)",
        )
    ]
    assert got["sah.unique"].id == "sah.unique:orders:id"  # the flag `unique: true` still stands


def test_a_stated_severity_is_told_apart_from_the_check_types_own() -> None:
    doc = foreign(
        [
            {"name": "id", "required": True},
            {"name": "status", "quality": [{"metric": "nullValues", "mustBe": 0, "severity": "low"}]},
            {"name": "email", "quality": [{"metric": "nullValues", "mustBe": 0, "severity": "urgent"}]},
        ]
    )
    read = import_contract(doc, ORDERS, columns=COLUMNS)
    assert read.severity_given == {"sah.not_null:orders:status"}
    own = contract.BY_TYPE["sah.not_null"].severity
    assert {s.column: s.severity for s in read.specs} == {"id": own, "status": Severity.LOW, "email": own}


def manual(
    check_type: str,
    asset: AssetRef,
    column: str | None = None,
    *,
    origin: Literal["generated", "manual", "suggested", "declared"] = "manual",
    status: CheckStatus = CheckStatus.ACTIVE,
    **more: Any,
) -> CheckSpec:
    columns = more.pop("columns", [])
    params = more.pop("params", {})
    check = contract.BY_TYPE[check_type]
    key = f"{check_type}:{asset.label}:{column or ','.join(columns)}:{len(more)}{sorted(params)}"
    return CheckSpec(
        id=key,
        type=check_type,
        asset=asset,
        column=column,
        columns=columns,
        params=params,
        dimension=check.dimension,
        severity=check.severity,
        kind=check.kind,
        status=status,
        origin=origin,
    )


def test_a_manual_check_that_cannot_run_costs_only_itself(shop, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    """Whatever does not fit the table (here: put past the import by hand) is listed as
    unevaluated; the table keeps its other results and the scan its end."""
    orders = next(a.ref for a in shop_report.assets if a.ref.name == "orders")
    quantiles = {"form": "numeric", "rows": 5, "quantiles": {"p50": 1}}
    broken = [
        manual("sah.range", orders, "status", params={"min": 1, "max": 2}),  # numbers on a text column
        manual("sah.range", orders, "id", params={"min": "abc", "max": "abd"}),  # not numbers at all
        manual("sah.outliers", orders, "status", params={"median": 1, "mad": 1, "z": 6}),
        manual("sah.column_order", orders, columns=["id", "status", "id"]),
        manual("sah.pattern", orders, "status", params={"patterns": []}),
        manual("sah.freshness", orders, "status", params={"max_age_hours": 24}),
        manual(
            "sah.distribution_shift", orders, "status", params={"form": "values", "rows": 0, "counts": {}}
        ),
        manual("sah.distribution_shift", orders, "id", params=quantiles),
        manual("sah.metric_anomaly", orders, "id", params={"measure": "mean", "rate": 1e-320}),
        manual("sah.semantic_format", orders, "status", params={"semantic_type": "no_such"}),
        manual("sah.length", orders, "status", params={}),
    ]
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now), saved={orders.label: broken})
    asset = next(a for a in report.assets if a.ref.name == "orders")
    before = next(a for a in shop_report.assets if a.ref.name == "orders")
    assert asset.error is None
    stopped = {u.spec.id: u.reason for u in asset.unevaluated}
    ran = {r.spec.id for r in asset.checks}
    assert all(stopped.get(s.id) == "cannot_run" or s.id in ran for s in broken)
    assert len(stopped) >= 8
    mine = {s.id for s in broken}
    untouched = {r.spec.id: (r.evaluated, r.failed) for r in before.checks if r.spec.id not in mine}
    assert {r.spec.id: (r.evaluated, r.failed) for r in asset.checks if r.spec.id in untouched} == untouched


def test_a_suggested_check_that_cannot_run_costs_only_itself(shop, shop_report, shop_now) -> None:  # type: ignore[no-untyped-def]
    """A proposal is isolated like a manual check (spec 040): a numeric range on a text
    column is listed as unevaluated, not left to discard the table's other results."""
    orders = next(a.ref for a in shop_report.assets if a.ref.name == "orders")
    broken = [
        manual(
            "sah.range",
            orders,
            "status",
            params={"min": 1, "max": 2},
            origin="suggested",
            status=CheckStatus.PROPOSED,
        ),
    ]
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now), saved={orders.label: broken})
    asset = next(a for a in report.assets if a.ref.name == "orders")
    before = next(a for a in shop_report.assets if a.ref.name == "orders")
    assert asset.error is None
    assert {u.spec.id: u.reason for u in asset.unevaluated}.get(broken[0].id) == "cannot_run"
    mine = {s.id for s in broken}
    untouched = {r.spec.id: (r.evaluated, r.failed) for r in before.checks if r.spec.id not in mine}
    assert untouched
    assert {r.spec.id: (r.evaluated, r.failed) for r in asset.checks if r.spec.id in untouched} == untouched


def test_a_manual_check_whose_values_cannot_be_grouped_costs_only_itself(  # type: ignore[no-untyped-def]
    shop, shop_report, shop_now, monkeypatch
) -> None:
    """Reading a column's values for a check evaluated in Python is inside the boundary too."""
    orders = next(a.ref for a in shop_report.assets if a.ref.name == "orders")
    grouped = scan_module.grouped_values

    def failing(ctx, column):  # type: ignore[no-untyped-def]
        if ctx.asset.ref.label == orders.label and column == "id":
            raise SourceError("the query took too long")
        return grouped(ctx, column)

    monkeypatch.setattr(scan_module, "grouped_values", failing)
    check = manual("sah.semantic_format", orders, "id", params={"semantic_type": "email"})
    report = run_scan(str(shop), ScanOptions(sample_rows=0, now=shop_now), saved={orders.label: [check]})
    asset = next(a for a in report.assets if a.ref.name == "orders")
    before = next(a for a in shop_report.assets if a.ref.name == "orders")
    assert asset.error is None
    assert {u.spec.id: u.reason for u in asset.unevaluated}.get(check.id) == "cannot_run"
    untouched = {r.spec.id: (r.evaluated, r.failed) for r in before.checks if r.spec.id != check.id}
    assert untouched
    assert {r.spec.id: (r.evaluated, r.failed) for r in asset.checks if r.spec.id in untouched} == untouched


def test_date_ends_are_compared_to_the_second_as_the_check_renders_them() -> None:
    same_second = {"min": "2026-01-01T00:00:00.900", "max": "2026-01-01T00:00:00.100"}
    assert params_problem("sah.range", same_second) is None
    later = {"min": "2026-01-01T00:00:01.100", "max": "2026-01-01T00:00:00.900"}
    assert "min is above max" in (params_problem("sah.range", later) or "")


def test_a_custom_rule_is_shown_in_a_contract_and_not_imported_from_one() -> None:
    rule = spec("sah.custom_sql", None, params={"name": "No negative amounts", "sql": "amount < 0"})
    doc = export_contract(ORDERS, COLUMNS, [rule], contract_id="x")
    valid(doc)
    (written,) = doc["schema"][0]["quality"]
    assert written["name"] == "No negative amounts" and written["type"] == "custom"
    assert written["implementation"]["params"]["sql"] == "amount < 0"
    read = import_contract(load_yaml(dump_yaml(doc)), ORDERS, columns=COLUMNS)
    assert read.specs == []
    assert [s.reason for s in read.skipped] == [
        "a custom rule is not imported from a contract; write it in Sahifa"
    ]


def test_text_that_looks_like_a_number_in_either_yaml_stays_text() -> None:
    texts = [
        "0o10",
        "1e3",
        "1E3",
        "0x1F",
        "010",
        "~",
        ".5",
        "+1",
        "-0",
        "1_000",
        "on",
        "null",
        "true",
        ".inf",
        "1.",
        "0o8",
    ]
    doc = {"a": [*texts, ""], "counts": dict.fromkeys(texts, 1)}
    assert load_yaml(dump_yaml(doc)) == doc
    numbers = {"n": [8, 1000.0, 0.5, True, None, -1]}
    assert load_yaml(dump_yaml(numbers)) == numbers


def test_range_ends_with_offsets_in_order_by_the_wall_clock_are_read() -> None:
    check = {"type": "sah.range", "params": {"min": "2026-01-01T00:00:00+00:00", "max": "2026-02-01"}}
    read = import_contract(
        foreign([{"name": "ordered_at", "quality": [carried(check)]}]), ORDERS, columns=COLUMNS
    )
    assert read.skipped == [] and len(read.specs) == 1


def test_a_second_contract_does_not_replace_a_check_under_the_same_key() -> None:
    columns = [ContractColumn(n, "DATE", "date") for n in ("a,b", "c", "a", "b,c")]
    table = {"orders": (ORDERS, columns)}

    def doc(pair: list[str]) -> dict[str, Any]:
        return foreign(
            [{"name": c.name} for c in columns], [carried({"type": "sah.column_order", "columns": pair})]
        )

    saved, skipped = saved_from_contracts([doc(["a,b", "c"]), doc(["a", "b,c"]), doc(["a,b", "c"])], table)
    assert [s.columns for s in saved["orders"]] == [["a,b", "c"]]
    assert [s.reason for s in skipped] == ["another contract's rule has the same key"]


def test_a_table_that_cannot_be_described_keeps_the_other_contracts(
    shop, tmp_path, capsys, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from sahifa_core.connectors.duckdb import DuckDBConnector
    from sahifa_core.errors import SourceError

    out = tmp_path / "contracts"
    assert main(["contract", str(shop), "--out", str(out), "--all-rows"]) == 0
    capsys.readouterr()
    describe = DuckDBConnector.describe

    def failing(self, ref):  # type: ignore[no-untyped-def]
        if ref.name == "returns":
            raise SourceError("no columns listed")
        return describe(self, ref)

    monkeypatch.setattr(DuckDBConnector, "describe", failing)
    from sahifa_core import cli

    saved = cli.saved_checks(str(shop), [out])
    err = capsys.readouterr().err
    assert "the columns of returns cannot be read: no columns listed" in err
    assert "returns, column" in err and "a column the table does not have" in err
    assert {"orders", "customers"} <= set(saved) and saved["orders"]
    assert all(s.column is None for s in saved.get("returns", []))

"""Data contracts in the Open Data Contract Standard v3 (spec 033, ADR-0013).

A contract is a view of an asset's columns and its active and locked checks. `export_contract`
writes it, `import_contract` reads one back into manual checks. Sahifa's checks stay the
source of truth: every rule carries the check it stands for, and a rule Sahifa did not write
becomes a check only where the mapping is exact.

Nothing here touches a source. What an import accepts is checked field by field, because the
parameters of a check end up in the SQL a scan runs (rendered by `sql.py`, never pasted).
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import yaml

from . import semantics
from .checks import BY_TYPE
from .errors import UsageError
from .models import AssetRef, CheckSpec, CheckStatus, Dimension, LogicalType, ScanReport, Severity

ODCS_VERSION = "v3.1.0"
ENGINE = "sahifa"
CHECK_PROPERTY = "sahifaCheck"
SEMANTIC_PROPERTY = "sahifaSemanticType"
MAX_BYTES = 1_000_000
# What a scan writes into a check's parameters about its last run; not part of a contract.
TRANSIENT = frozenset({"measured", "age_hours"})

ODCS_DIMENSION = {
    Dimension.COMPLETENESS: "completeness",
    Dimension.VALIDITY: "conformity",
    Dimension.ACCURACY: "accuracy",
    Dimension.CONSISTENCY: "consistency",
    Dimension.UNIQUENESS: "uniqueness",
    Dimension.CURRENTNESS: "timeliness",
}
ODCS_LOGICAL = {
    LogicalType.INTEGER: "integer",
    LogicalType.DECIMAL: "number",
    LogicalType.BOOLEAN: "boolean",
    LogicalType.TEXT: "string",
    LogicalType.DATE: "date",
    LogicalType.TIMESTAMP: "timestamp",
    LogicalType.JSON: "object",
}
# Check types with a standard ODCS metric; every other check is a `custom` rule.
LIBRARY_METRIC = {
    "sah.not_null": "nullValues",
    "sah.unique": "duplicateValues",
    "sah.accepted_values": "invalidValues",
    "sah.row_count": "rowCount",
}


# Where a check type sits: on one column (the default), on the whole table, or on the table
# while naming the columns it compares.
SHAPE = {
    "sah.row_count": "table",
    "sah.schema_drift": "table",
    "sah.column_order": "columns",
    "sah.duplicate_rows": "columns",
}
COLUMNS_NEEDED: dict[str, Callable[[int], bool]] = {
    "sah.column_order": lambda n: n == 2,
    "sah.duplicate_rows": lambda n: n >= 2,
}


@dataclass(frozen=True)
class ContractColumn:
    """A column as a contract describes it."""

    name: str
    physical_type: str
    logical_type: str
    semantic_type: str | None = None
    key: bool = False


@dataclass(frozen=True)
class Skipped:
    """A rule or property of a contract that did not become a check, and why."""

    where: str
    reason: str


@dataclass
class Imported:
    specs: list[CheckSpec] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)


# -- parameters ---------------------------------------------------------------------------------


def _number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


def _whole(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _text(v: Any) -> bool:
    return isinstance(v, str) and len(v) <= 2000


def _texts(v: Any) -> bool:
    return isinstance(v, list) and len(v) <= 5000 and all(_text(x) for x in v)


def _bound(v: Any) -> bool:
    """A range's end: a number, or a date or time as text."""
    return _number(v) or (_text(v) and bool(v))


def _share(v: Any) -> bool:
    return _number(v) and 0 <= v <= 1


def _rate(v: Any) -> bool:
    return _number(v) and 0 < v < 1


def _numbers_by_name(v: Any) -> bool:
    return isinstance(v, dict) and len(v) <= 5000 and all(_text(k) and _number(x) for k, x in v.items())


def _schema_columns(v: Any) -> bool:
    return (
        isinstance(v, list)
        and len(v) <= 5000
        and all(
            isinstance(c, dict) and set(c) == {"name", "type"} and _text(c["name"]) and _text(c["type"])
            for c in v
        )
    )


Form = dict[str, Callable[[Any], bool]]
# The parameters of each check type: exactly these names, each of this kind. A type that is
# not listed takes none. `test_contract.py` holds every generated check against this table.
PARAMS: dict[str, tuple[Form, ...]] = {
    "sah.type_conformance": ({"expected": lambda v: v in ("number", "date"), "majority": _share},),
    "sah.semantic_format": ({"semantic_type": lambda v: _text(v) and v in semantics.BY_NAME},),
    "sah.pattern": ({"patterns": _texts},),
    "sah.accepted_values": ({"values": _texts},),
    "sah.length": ({"min": _whole, "max": _whole},),
    "sah.range": ({"min": _bound, "max": _bound},),
    "sah.outliers": ({"median": _number, "mad": _number, "z": lambda v: _number(v) and v > 0},),
    "sah.foreign_key": (
        {"parent": _text, "parent_column": _text, "inferred": lambda v: isinstance(v, bool)},
    ),
    "sah.distribution_shift": (
        {"form": lambda v: v == "values", "rows": _whole, "counts": _numbers_by_name},
        {"form": lambda v: v == "numeric", "rows": _whole, "quantiles": _numbers_by_name},
    ),
    "sah.metric_anomaly": ({"measure": lambda v: v in ("null_share", "mean"), "rate": _rate},),
    "sah.schema_drift": ({"columns": _schema_columns},),
    "sah.freshness": ({"max_age_hours": lambda v: _number(v) and v > 0},),
    "sah.volume_trend": ({"rate": _rate, "days": lambda v: _whole(v) and 7 <= v <= 366},),
}


def params_problem(check_type: str, params: Any) -> str | None:
    """Why these parameters do not fit the check type, or None when they do."""
    if not isinstance(params, dict):
        return "its parameters are not a mapping"
    forms = PARAMS.get(check_type, ({},))
    for form in forms:
        if set(params) == set(form) and all(test(params[name]) for name, test in form.items()):
            return None
    names = " or ".join(", ".join(sorted(form)) or "none" for form in forms)
    return f"{check_type} takes the parameters {names}, each of the kind the check uses"


def clean_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """A check's parameters without what its last run measured."""
    return {k: v for k, v in params.items() if k not in TRANSIENT}


def spec_id(
    check_type: str, asset: AssetRef, column: str | None, columns: list[str], params: Mapping[str, Any]
) -> str:
    """A check's key as the scanner builds it (`Check.spec`; one per measure for anomalies)."""
    key = f"{check_type}:{asset.label}:{column or ','.join(columns)}"
    return f"{key}:{params['measure']}" if check_type == "sah.metric_anomaly" else key


# -- export -------------------------------------------------------------------------------------


def file_name(label: str) -> str:
    """An asset label as a file name: what is not a letter, digit, dot, dash or underscore
    becomes an underscore."""
    safe = "".join(ch if ch.isascii() and (ch.isalnum() or ch in "._-") else "_" for ch in label).strip(".")
    return safe[:120] or "table"


def contract_id(label: str) -> str:
    """A stable id for the contract of an asset known only by its label (the command line)."""
    return f"sahifa-{uuid.uuid5(uuid.NAMESPACE_URL, 'sahifa:asset:' + label)}"


def _threshold(spec: CheckSpec) -> dict[str, Any]:
    if spec.max_fail_ratio > 0:
        return {"mustBeLessOrEqualTo": round(spec.max_fail_ratio * 100, 6), "unit": "percent"}
    return {"mustBe": 0, "unit": "rows"}


def _rule(spec: CheckSpec) -> dict[str, Any]:
    """One check as an ODCS quality rule that also says which check it is."""
    check = BY_TYPE[spec.type]
    carried: dict[str, Any] = {
        "type": spec.type,
        "params": clean_params(spec.params),
        "maxFailRatio": spec.max_fail_ratio,
    }
    if spec.columns:
        carried["columns"] = list(spec.columns)
    rule: dict[str, Any] = {"name": check.title}
    metric = LIBRARY_METRIC.get(spec.type)
    if metric is None:
        rule |= {"type": "custom", "engine": ENGINE, "implementation": carried}
    else:
        rule |= {"type": "library", "metric": metric}
        if spec.type == "sah.row_count":
            rule |= {"mustBeGreaterThan": 0, "unit": "rows"}
        else:
            rule |= _threshold(spec)
        if spec.type == "sah.accepted_values":
            rule["arguments"] = {"validValues": list(spec.params.get("values", []))}
        rule["customProperties"] = [{"property": CHECK_PROPERTY, "value": carried}]
    rule |= {
        "dimension": ODCS_DIMENSION[Dimension(spec.dimension)],
        "severity": Severity(spec.severity).value,
    }
    return rule


def export_contract(
    asset: AssetRef,
    columns: Iterable[ContractColumn],
    checks: Iterable[CheckSpec],
    *,
    contract_id: str,
) -> dict[str, Any]:
    """The asset's contract as ODCS v3 data: its columns, and its active and locked checks."""
    columns = list(columns)
    known = {c.name for c in columns}
    kept = [
        s
        for s in checks
        if CheckStatus(s.status).scores
        and s.type in BY_TYPE
        and (s.column is None or s.column in known)
        and all(c in known for c in s.columns)
    ]
    kept.sort(key=lambda s: s.id)
    by_column: dict[str, list[CheckSpec]] = {}
    for s in kept:
        if s.column is not None:
            by_column.setdefault(s.column, []).append(s)
    properties = []
    for c in columns:
        prop: dict[str, Any] = {"name": c.name, "physicalType": c.physical_type}
        try:
            logical = ODCS_LOGICAL.get(LogicalType(c.logical_type))
        except ValueError:
            logical = None
        if logical:
            prop["logicalType"] = logical
        mine = by_column.get(c.name, [])
        if any(s.type == "sah.not_null" and s.max_fail_ratio == 0 for s in mine):
            prop["required"] = True
        if any(s.type == "sah.unique" for s in mine):
            prop["unique"] = True
            if c.key:
                prop["primaryKey"] = True
        if c.semantic_type:
            prop["customProperties"] = [{"property": SEMANTIC_PROPERTY, "value": c.semantic_type}]
        if mine:
            prop["quality"] = [_rule(s) for s in mine]
        properties.append(prop)
    schema: dict[str, Any] = {
        "name": asset.name,
        "physicalName": asset.name,
        "physicalType": asset.kind,
        "logicalType": "object",
        "properties": properties,
    }
    whole = [s for s in kept if s.column is None]
    if whole:
        schema["quality"] = [_rule(s) for s in whole]
    purpose = f"Inferred by Sahifa from the columns and the active and locked checks of {asset.label}."
    doc: dict[str, Any] = {
        "apiVersion": ODCS_VERSION,
        "kind": "DataContract",
        "id": contract_id,
        "name": asset.label,
        "version": "1.0.0",
        "status": "active",
        "description": {"purpose": purpose},
        "schema": [schema],
    }
    latency = [
        {
            "property": "latency",
            "value": s.params["max_age_hours"],
            "unit": "h",
            "element": f"{asset.name}.{s.column}",
        }
        for s in kept
        if s.type == "sah.freshness" and s.column and _number(s.params.get("max_age_hours"))
    ]
    if latency:
        doc["slaProperties"] = latency
    return doc


# -- YAML ---------------------------------------------------------------------------------------


class _Loader(yaml.SafeLoader):
    """Plain data only, and no aliases: a few nested anchors can stand for gigabytes."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise UsageError("a contract must not use YAML aliases")
        return super().compose_node(parent, index)


def dump_yaml(doc: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(doc), sort_keys=False, allow_unicode=True, width=100)


def load_yaml(text: str | bytes) -> dict[str, Any]:
    """A contract's text as data; raises `UsageError` for what cannot be one."""
    size = len(text if isinstance(text, bytes) else text.encode("utf-8", "replace"))
    if size > MAX_BYTES:
        raise UsageError("a contract is at most 1 MB")
    try:
        doc = yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise UsageError(f"the contract is not valid YAML{where}") from e
    except (RecursionError, ValueError) as e:
        raise UsageError("the contract is not valid YAML") from e
    if not isinstance(doc, dict):
        raise UsageError("a contract is a YAML mapping")
    return doc


# -- import -------------------------------------------------------------------------------------


def _schema_object(doc: Mapping[str, Any], asset: AssetRef) -> Mapping[str, Any]:
    if doc.get("kind") != "DataContract":
        raise UsageError("not a data contract: kind is not DataContract")
    version = doc.get("apiVersion")
    if not isinstance(version, str) or not version.startswith("v3."):
        raise UsageError("only ODCS v3 contracts are read (apiVersion v3.x)")
    objects = doc.get("schema")
    if not isinstance(objects, list) or not all(isinstance(o, dict) for o in objects) or not objects:
        raise UsageError("the contract has no schema")
    names = (asset.name, asset.label)
    found: list[dict[str, Any]] = [
        o for o in objects if o.get("name") in names or o.get("physicalName") in names
    ]
    if not found and len(objects) == 1:
        found = [objects[0]]
    if len(found) == 1:
        return found[0]
    raise UsageError(f"the contract's schema does not describe {asset.label}")


def _carried(rule: Mapping[str, Any]) -> Any:
    """The Sahifa check a rule says it stands for, or None."""
    if rule.get("type") == "custom" and rule.get("engine") == ENGINE:
        return rule.get("implementation")
    custom = rule.get("customProperties")
    if isinstance(custom, list):
        for item in custom:
            if isinstance(item, dict) and item.get("property") == CHECK_PROPERTY:
                return item.get("value")
    return None


def _tolerance(rule: Mapping[str, Any]) -> float | None:
    """The share of failing rows a library rule allows, or None when Sahifa cannot say it."""
    if rule.get("mustBe") == 0 and not isinstance(rule.get("mustBe"), bool):
        return 0.0
    if rule.get("unit") == "percent":
        for name in ("mustBeLessOrEqualTo", "mustBeLessThan"):
            limit = rule.get(name)
            if isinstance(limit, int | float) and _number(limit) and 0 <= limit <= 100:
                return float(limit) / 100
    return None


def _foreign(rule: Mapping[str, Any], column: str | None) -> tuple[str, dict[str, Any], float] | str:
    """A rule Sahifa did not write as (check type, parameters, tolerance), or why not."""
    kind = rule.get("type", "library" if "metric" in rule or "rule" in rule else None)
    if kind != "library":
        return {
            "sql": "sql rules are not read yet (custom SQL checks)",
            "text": "a text rule cannot be checked",
            "custom": "a rule of another engine",
        }.get(str(kind), "a rule without a known type")
    metric = rule.get("metric", rule.get("rule"))
    tolerance = _tolerance(rule)
    if metric == "rowCount" and column is None:
        if rule.get("mustBeGreaterThan") == 0 or rule.get("mustBeGreaterOrEqualTo") == 1:
            return "sah.row_count", {}, 0.0
        return "only rowCount greater than 0 is read"
    if column is None:
        return f"{metric} on the whole table is not read"
    if metric == "nullValues":
        return (
            ("sah.not_null", {}, tolerance)
            if tolerance is not None
            else "only mustBe 0 or a limit in percent is read"
        )
    if metric == "duplicateValues":
        return ("sah.unique", {}, 0.0) if tolerance == 0 else "only mustBe 0 is read"
    if metric == "invalidValues":
        arguments = rule.get("arguments")
        values = arguments.get("validValues") if isinstance(arguments, dict) else None
        if not isinstance(values, list) or not values or tolerance is None:
            return "only invalidValues with validValues and mustBe 0 or a limit in percent is read"
        if not all(isinstance(v, str | int | float) and not isinstance(v, bool) for v in values):
            return "validValues must be texts or numbers"
        return "sah.accepted_values", {"values": sorted({str(v) for v in values})}, tolerance
    return (
        f"the metric {metric!r} is not read"
        if isinstance(metric, str) and len(metric) <= 40
        else "an unknown metric"
    )


def import_contract(
    doc: Mapping[str, Any],
    asset: AssetRef,
    *,
    columns: Iterable[str],
    assets: Iterable[str] | None = None,
) -> Imported:
    """The checks a contract asks for on `asset`, as manual checks, and what was skipped.

    `columns` are the asset's columns; `assets` the labels a foreign key may point at (None:
    not checked). Raises `UsageError` when `doc` is not an ODCS v3 contract for this asset."""
    known = set(columns)
    labels = None if assets is None else set(assets)
    out = Imported()
    found: dict[str, CheckSpec] = {}

    def add(
        where: str,
        check_type: Any,
        column: str | None,
        several: Any,
        params: Any,
        tolerance: Any,
        severity: Any,
    ) -> None:
        if not isinstance(check_type, str) or check_type not in BY_TYPE:
            return out.skipped.append(Skipped(where, "not a check of this Sahifa version"))
        check = BY_TYPE[check_type]
        several = [] if several is None else several
        if not isinstance(several, list) or not all(isinstance(c, str) for c in several):
            return out.skipped.append(Skipped(where, "its columns are not a list of names"))
        shape = SHAPE.get(check_type, "column")
        if shape == "column" and (column is None or several):
            return out.skipped.append(Skipped(where, f"{check_type} is a check of one column"))
        if shape == "table" and (column is not None or several):
            return out.skipped.append(Skipped(where, f"{check_type} is a check of the whole table"))
        if shape == "columns" and (column is not None or not COLUMNS_NEEDED[check_type](len(set(several)))):
            return out.skipped.append(Skipped(where, f"{check_type} is a table rule that names its columns"))
        missing = [c for c in ([column] if column else several) if c not in known]
        if missing:
            return out.skipped.append(Skipped(where, "a column the table does not have"))
        problem = params_problem(check_type, params)
        if problem:
            return out.skipped.append(Skipped(where, problem))
        if not _number(tolerance) or not 0 <= tolerance <= 1:
            return out.skipped.append(Skipped(where, "its tolerance is not between 0 and 1"))
        if check_type == "sah.foreign_key" and labels is not None and params["parent"] not in labels:
            return out.skipped.append(Skipped(where, "its parent table is not in this source"))
        try:
            level = Severity(severity) if isinstance(severity, str) else check.severity
        except ValueError:
            level = check.severity
        spec = CheckSpec(
            id=spec_id(check_type, asset, column, several, params),
            type=check_type,
            asset=asset,
            column=column,
            columns=several,
            params=params,
            dimension=check.dimension,
            severity=level,
            kind=check.kind,
            status=CheckStatus.ACTIVE,
            max_fail_ratio=float(tolerance),
            origin="manual",
        )
        found[spec.id] = spec
        return None

    def rules(owner: Mapping[str, Any], column: str | None, where: str) -> None:
        listed = owner.get("quality")
        if listed is None:
            return
        if not isinstance(listed, list):
            out.skipped.append(Skipped(where, "its quality is not a list"))
            return
        for number, rule in enumerate(listed, start=1):
            at = f"{where}, rule {number}"
            if not isinstance(rule, dict):
                out.skipped.append(Skipped(at, "not a rule"))
                continue
            carried = _carried(rule)
            if carried is not None:
                if not isinstance(carried, dict):
                    out.skipped.append(Skipped(at, "its Sahifa check is not a mapping"))
                    continue
                add(
                    at,
                    carried.get("type"),
                    column,
                    carried.get("columns"),
                    carried.get("params", {}),
                    carried.get("maxFailRatio", 0.0),
                    rule.get("severity"),
                )
                continue
            read = _foreign(rule, column)
            if isinstance(read, str):
                out.skipped.append(Skipped(at, read))
            else:
                add(at, read[0], column, None, read[1], read[2], rule.get("severity"))

    schema = _schema_object(doc, asset)
    properties = schema.get("properties", [])
    if not isinstance(properties, list):
        raise UsageError("the schema's properties are not a list")
    for position, prop in enumerate(properties, start=1):
        name = prop.get("name") if isinstance(prop, dict) else None
        if not isinstance(name, str):
            out.skipped.append(Skipped(f"property {position}", "a property without a name"))
            continue
        where = f"column {name[:80]}"
        # The flags first: a rule for the same check, with its tolerance, then takes their place.
        if prop.get("required") is True:
            add(where, "sah.not_null", name, None, {}, 0.0, None)
        if prop.get("unique") is True:
            add(where, "sah.unique", name, None, {}, 0.0, None)
        rules(prop, name, where)
    rules(schema, None, "table")
    out.specs = sorted(found.values(), key=lambda s: s.id)
    return out


# -- a whole scan -------------------------------------------------------------------------------


def contracts_of(report: ScanReport) -> dict[str, dict[str, Any]]:
    """The contract of every asset of a scan report (`ScanReport`), by asset label."""
    by_label: dict[str, list[CheckSpec]] = {}
    for spec in report.checks:
        by_label.setdefault(spec.asset.label, []).append(spec)
    out = {}
    for asset in report.assets:
        if asset.error:
            continue
        columns = [
            ContractColumn(
                name=c.profile.name,
                physical_type=c.profile.physical_type,
                logical_type=c.profile.logical_type.value,
                semantic_type=c.profile.semantic_type,
                key=c.profile.role.value == "key",
            )
            for c in asset.columns
        ]
        label = asset.ref.label
        out[label] = export_contract(
            asset.ref, columns, by_label.get(label, []), contract_id=contract_id(label)
        )
    return out


def saved_from_contracts(
    docs: Iterable[Mapping[str, Any]], columns_of: Mapping[str, tuple[AssetRef, list[str]]]
) -> tuple[dict[str, list[CheckSpec]], list[Skipped]]:
    """Contracts as the saved checks of a scan. `columns_of` holds each asset of the source by
    label with its columns. A contract that describes none of the assets is a `UsageError`."""
    saved: dict[str, list[CheckSpec]] = {}
    skipped: list[Skipped] = []
    labels = set(columns_of)
    for doc in docs:
        objects = doc.get("schema")
        names = {
            str(o.get(k))
            for o in (objects if isinstance(objects, list) else [])
            if isinstance(o, dict)
            for k in ("name", "physicalName")
        }
        matching = [label for label, (ref, _) in columns_of.items() if label in names or ref.name in names]
        if len(matching) != 1:
            shown = str(doc.get("name", "a contract"))[:80]
            raise UsageError(f"{shown} does not describe exactly one table of this source")
        ref, columns = columns_of[matching[0]]
        read = import_contract(doc, ref, columns=columns, assets=labels)
        kept = {s.id: s for s in saved.get(ref.label, [])} | {s.id: s for s in read.specs}
        saved[ref.label] = list(kept.values())
        skipped += [Skipped(f"{ref.label}, {s.where}", s.reason) for s in read.skipped]
    return saved, skipped

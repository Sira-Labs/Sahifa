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
import re
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import yaml

from . import europe, semantics
from .checks import BY_TYPE, VALUE_CHECKS
from .errors import UsageError
from .models import AssetRef, CheckSpec, CheckStatus, Dimension, LogicalType, ScanReport, Severity
from .profile import pattern_regex

CUSTOM_SQL = "sah.custom_sql"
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
    # The linkage compares the records on the columns it names (spec 042).
    "sah.near_duplicates": "columns",
    "sah.functional_dependency": "columns",
    # The SAP pack's reference checks read a measure column and its key column (spec 036).
    "sap.currency_reference": "columns",
    "sap.unit_reference": "columns",
}
COLUMNS_NEEDED: dict[str, Callable[[int], bool]] = {
    "sah.column_order": lambda n: n == 2,
    "sah.duplicate_rows": lambda n: n >= 2,
    "sah.near_duplicates": lambda n: n >= 2,
    "sah.functional_dependency": lambda n: n in (2, 3),
    "sap.currency_reference": lambda n: n == 2,
    "sap.unit_reference": lambda n: n == 2,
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
    # The keys of the checks whose severity the contract states; the others carry their
    # check type's own, and a stored check keeps the one it has.
    severity_given: set[str] = field(default_factory=set)


# -- parameters ---------------------------------------------------------------------------------

QUANTILES = frozenset({"min", "p01", "p25", "p50", "p75", "p99", "max"})
# Numbers a contract may carry: finite, and far from where arithmetic on them overflows.
LARGEST = 1e300


def _number(v: Any) -> bool:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return False
    if isinstance(v, int):
        return abs(v) <= LARGEST
    return math.isfinite(v) and abs(v) <= LARGEST


def _finite(v: Any) -> bool:
    """Any number a database can hold as a double: an end of a range is only compared with."""
    if isinstance(v, bool) or not isinstance(v, int | float):
        return False
    try:
        return math.isfinite(float(v))
    except OverflowError:
        return False


def _whole(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and abs(v) <= LARGEST


def _text(v: Any) -> bool:
    """Text a check can compare with: no control characters (a database refuses some, YAML
    rewrites others) and no half characters."""
    return (
        isinstance(v, str)
        and len(v) <= 2000
        and not any(ch < " " or "\x7f" <= ch <= "\x9f" or "\ud800" <= ch <= "\udfff" for ch in v)
        and "\u2028" not in v
        and "\u2029" not in v
    )


def _name(v: Any) -> bool:
    return _text(v) and bool(v)


def _texts(v: Any) -> bool:
    return isinstance(v, list) and 1 <= len(v) <= 5000 and all(_text(x) for x in v)


def _moment(v: Any) -> bool:
    if not _name(v):
        return False
    try:
        datetime.fromisoformat(v)
    except ValueError:
        return False
    return True


def _share(v: Any) -> bool:
    return _number(v) and 0 <= v <= 1


def _rate(v: Any) -> bool:
    return _number(v) and 1e-6 <= v < 1


def _rows(v: Any) -> bool:
    return _whole(v) and v >= 1


def _counts(v: Any) -> bool:
    return (
        isinstance(v, dict)
        and 1 <= len(v) <= 5000
        and all(_text(k) and _whole(x) and x >= 0 for k, x in v.items())
        and sum(v.values()) > 0
    )


def _quantiles(v: Any) -> bool:
    return isinstance(v, dict) and set(v) == QUANTILES and all(_number(x) for x in v.values())


def _patterns(v: Any) -> bool:
    """Value shapes as the profile writes them (`A`, `9`, `{5+}`, other characters as they are)."""
    if not (isinstance(v, list) and 1 <= len(v) <= 20 and all(_name(p) and len(p) <= 200 for p in v)):
        return False
    try:
        for shape in v:
            re.compile(pattern_regex(shape, "[A-Za-z]"))
    except re.error:
        return False
    return True


def _schema_columns(v: Any) -> bool:
    return (
        isinstance(v, list)
        and 1 <= len(v) <= 5000
        and all(
            isinstance(c, dict) and set(c) == {"name", "type"} and _name(c["name"]) and _text(c["type"])
            for c in v
        )
        and len({c["name"] for c in v}) == len(v)
    )


Form = dict[str, Callable[[Any], bool]]
# The parameters of each check type: exactly these names, each of this kind. A type that is
# not listed takes none. `test_contract.py` holds every generated check against this table.
PARAMS: dict[str, tuple[Form, ...]] = {
    "sah.type_conformance": ({"expected": lambda v: v in ("number", "date"), "majority": _share},),
    "sah.semantic_format": ({"semantic_type": lambda v: _text(v) and v in semantics.BY_NAME},),
    "sah.pattern": ({"patterns": _patterns},),
    "sah.accepted_values": ({"values": _texts},),
    "sah.length": ({"min": lambda v: _whole(v) and v >= 0, "max": lambda v: _whole(v) and v >= 0},),
    # A range of numbers, or of dates and times: both ends of one kind.
    "sah.range": ({"min": _finite, "max": _finite}, {"min": _moment, "max": _moment}),
    "sah.outliers": (
        {
            "median": _number,
            "mad": lambda v: _number(v) and v > 0,
            "z": lambda v: _number(v) and 0 < v <= 1000,
        },
    ),
    "sah.foreign_key": (
        {"parent": _name, "parent_column": _name, "inferred": lambda v: isinstance(v, bool)},
    ),
    "sah.distribution_shift": (
        {"form": lambda v: v == "values", "rows": _rows, "counts": _counts},
        {"form": lambda v: v == "numeric", "rows": _rows, "quantiles": _quantiles},
    ),
    "sah.metric_anomaly": ({"measure": lambda v: v in ("null_share", "mean"), "rate": _rate},),
    "sah.schema_drift": ({"columns": _schema_columns},),
    "sah.freshness": ({"max_age_hours": lambda v: _number(v) and v > 0},),
    "sah.volume_trend": ({"rate": _rate, "days": lambda v: _whole(v) and 7 <= v <= 366},),
    # Check 22 (spec 041): the dependent is a column, not in the determinant, and the
    # confidence is the share of its rows that follow it.
    "sah.functional_dependency": (
        {
            "determinant": lambda v: _texts(v) and 1 <= len(v) <= 2,
            "dependent": _name,
            "confidence": _share,
        },
    ),
    "eu.postcode": ({"country": lambda v: _text(v) and v in europe.POSTCODES},),
    "eu.national_id": ({"kind": lambda v: _text(v) and v in europe.NATIONAL_IDS},),
    "sap.dats_valid": ({"numeric": lambda v: isinstance(v, bool)}, {}),
    "sap.alpha_conversion": ({"width": lambda v: _whole(v) and v >= 2},),
    "sap.client_consistency": (
        {"clients": _texts},
        {"parent": _name, "parent_column": _name},
    ),
}

NUMERIC = frozenset({"integer", "decimal"})
TEMPORAL = frozenset({"date", "timestamp"})
TEXTUAL = frozenset({"text"})
# The kinds of column a check type can run on; a type that is not listed runs on any.
COLUMN_KINDS: dict[str, frozenset[str]] = {
    "sah.not_blank": TEXTUAL,
    "sah.type_conformance": TEXTUAL,
    "sah.semantic_format": TEXTUAL,
    "sah.pattern": TEXTUAL,
    "sah.length": TEXTUAL,
    "sah.whitespace": TEXTUAL,
    "sah.non_printing": TEXTUAL,
    "sah.casing_variants": TEXTUAL,
    "sah.outliers": NUMERIC,
    "sah.future_dates": TEMPORAL,
    "sah.implausible_dates": TEMPORAL,
    "sah.freshness": TEMPORAL,
    "sah.volume_trend": TEMPORAL,
    "sah.column_order": NUMERIC | TEMPORAL,
    "sah.range": NUMERIC | TEMPORAL,
    "sah.near_duplicates": TEXTUAL,
}


def kind_problem(check_type: str, params: Mapping[str, Any], kinds: list[str]) -> str | None:
    """Why a check type does not fit columns of these logical types, or None when it does."""
    allowed = COLUMN_KINDS.get(check_type)
    if allowed is not None and not all(k in allowed for k in kinds):
        return f"{check_type} does not run on a column of this type"
    if check_type == "sah.range":
        numbers = _finite(params["min"])
        if any((k in NUMERIC) != numbers for k in kinds):
            return "the range's ends are not of the column's type"
    if check_type == "sah.column_order" and len({k in NUMERIC for k in kinds}) > 1:
        return "sah.column_order compares two columns of one type"
    if check_type == "sah.distribution_shift" and params["form"] == "numeric" and kinds[0] not in NUMERIC:
        return "a numeric baseline needs a numeric column"
    if check_type == "sah.metric_anomaly" and params["measure"] == "mean" and kinds[0] not in NUMERIC:
        return "a mean needs a numeric column"
    return None


def params_problem(check_type: str, params: Any) -> str | None:
    """Why these parameters do not fit the check type, or None when they do."""
    if not isinstance(params, dict):
        return "its parameters are not a mapping"
    forms = PARAMS.get(check_type, ({},))
    for form in forms:
        if set(params) == set(form) and all(test(params[name]) for name, test in form.items()):
            return None if _in_order(check_type, params) else f"{check_type}: min is above max"
    names = " or ".join(", ".join(sorted(form)) or "none" for form in forms)
    return f"{check_type} takes the parameters {names}, each of the kind the check uses"


def _in_order(check_type: str, params: Mapping[str, Any]) -> bool:
    """Whether a check's lower end is not above its upper end; `min: 5, max: 2` fails every row."""
    if check_type not in ("sah.length", "sah.range"):
        return True
    low, high = params["min"], params["max"]
    if isinstance(low, str):
        # As the check compares them (`Dialect.timestamp`): the wall-clock time to the second,
        # offsets dropped.
        first, last = (datetime.fromisoformat(v).replace(tzinfo=None, microsecond=0) for v in (low, high))
        return first <= last
    return bool(low <= high)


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
    if spec.type == CUSTOM_SQL and isinstance(spec.params.get("name"), str):
        rule["name"] = spec.params["name"]  # the name its author gave it
    metric = LIBRARY_METRIC.get(spec.type)
    # A uniqueness or row-count check with a tolerance has no standard form: the flag and
    # the metric would promise more than the check holds.
    if spec.type in ("sah.unique", "sah.row_count") and spec.max_fail_ratio > 0:
        metric = None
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
        if any(s.type == "sah.unique" and s.max_fail_ratio == 0 for s in mine):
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
    """Plain data only, and no aliases: a few nested anchors can stand for gigabytes. Plain
    scalars are read as YAML 1.2 does (`_core_schema`)."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise UsageError("a contract must not use YAML aliases")
        return super().compose_node(parent, index)


class _Dumper(yaml.SafeDumper):
    """Text is written so that it reads back as the same text."""


def _represent_text(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    # A line break of any kind inside a plain or folded scalar comes back as a space.
    odd = any(ch in value for ch in "\n\r\x85\u2028\u2029")
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style='"' if odd else None)


_Dumper.add_representer(str, _represent_text)


def dump_yaml(doc: Mapping[str, Any]) -> str:
    return yaml.dump(dict(doc), Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)


def _whole_number(loader: yaml.Loader, node: yaml.ScalarNode) -> int:
    text = str(loader.construct_scalar(node))
    if text.startswith("0o"):
        return int(text[2:], 8)
    if text.startswith("0x"):
        return int(text[2:], 16)
    return int(text, 10)


def _real_number(loader: yaml.Loader, node: yaml.ScalarNode) -> float:
    text = str(loader.construct_scalar(node)).lower()
    if text.endswith(".nan"):
        return math.nan
    if text.endswith(".inf"):
        return -math.inf if text.startswith("-") else math.inf
    return float(text)


def _truth(loader: yaml.Loader, node: yaml.ScalarNode) -> bool:
    return str(loader.construct_scalar(node)).lower() == "true"


def _core_schema() -> None:
    """Give the loader YAML 1.2's reading of plain scalars instead of PyYAML's YAML 1.1:
    `010` is ten (not octal eight), `on`, `off`, `yes` and `no` are text, `1:30` is text (not
    base sixty), a date is text. That is what the standard's other tools read, and none of
    the forms takes more than a glance to parse."""
    _Loader.yaml_implicit_resolvers = {}
    forms = (
        ("null", r"^(?:~|null|Null|NULL|)$", ["~", "n", "N", ""]),
        ("bool", r"^(?:true|True|TRUE|false|False|FALSE)$", list("tTfF")),
        ("int", r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$", list("-+0123456789")),
        (
            "float",
            r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$",
            list("-+0123456789."),
        ),
    )
    for name, pattern, first in forms:
        _Loader.add_implicit_resolver(f"tag:yaml.org,2002:{name}", re.compile(pattern), first)
        # The dumper keeps PyYAML's YAML 1.1 forms and gets these on top: it quotes every
        # text that either reading would take for something else (`0o10`, `1e3`, `yes`).
        _Dumper.add_implicit_resolver(f"tag:yaml.org,2002:{name}", re.compile(pattern), first)
    _Loader.add_constructor("tag:yaml.org,2002:int", _whole_number)
    _Loader.add_constructor("tag:yaml.org,2002:float", _real_number)
    _Loader.add_constructor("tag:yaml.org,2002:bool", _truth)


_core_schema()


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
    except (RecursionError, ValueError, OverflowError) as e:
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


OPERATORS = (
    "mustBe",
    "mustNotBe",
    "mustBeGreaterThan",
    "mustBeGreaterOrEqualTo",
    "mustBeLessThan",
    "mustBeLessOrEqualTo",
    "mustBeBetween",
    "mustNotBeBetween",
)


def _kind(rule: Mapping[str, Any]) -> Any:
    """A rule's type; a rule that names a metric and no type is a library rule."""
    return rule.get("type", "library" if "metric" in rule or "rule" in rule else None)


def _carried(rule: Mapping[str, Any]) -> Any:
    """The Sahifa check a rule says it stands for, or None. Only a library rule and a custom
    rule of Sahifa's engine can carry one: a text or sql rule stays what it says it is."""
    if rule.get("type") == "custom":
        return rule.get("implementation") if rule.get("engine") == ENGINE else None
    custom = rule.get("customProperties")
    if _kind(rule) == "library" and isinstance(custom, list):
        for item in custom:
            if isinstance(item, dict) and item.get("property") == CHECK_PROPERTY:
                return item.get("value")
    return None


def _tolerance(rule: Mapping[str, Any]) -> float | None:
    """The share of failing rows a library rule allows, or None when Sahifa cannot say it."""
    given = [name for name in OPERATORS if name in rule]
    if len(given) != 1:  # two conditions cannot be one tolerance
        return None
    if rule.get("mustBe") == 0 and not isinstance(rule.get("mustBe"), bool):
        return 0.0
    # "At most": a strict limit (`mustBeLessThan`) is another rule, which a tolerance cannot say.
    limit = rule.get("mustBeLessOrEqualTo")
    if (
        rule.get("unit") == "percent"
        and isinstance(limit, int | float)
        and _number(limit)
        and 0 <= limit <= 100
    ):
        return float(limit) / 100
    return None


def _foreign(rule: Mapping[str, Any], column: str | None) -> tuple[str, dict[str, Any], float] | str:
    """A rule Sahifa did not write as (check type, parameters, tolerance), or why not."""
    kind = _kind(rule)
    if kind != "library":
        return {
            "sql": "sql rules are not read yet (custom SQL checks)",
            "text": "a text rule cannot be checked",
            "custom": "a rule of another engine",
        }.get(str(kind), "a rule without a known type")
    metric = rule.get("metric", rule.get("rule"))
    tolerance = _tolerance(rule)
    if metric == "rowCount" and column is None:
        given = {name: rule[name] for name in OPERATORS if name in rule}
        if given in ({"mustBeGreaterThan": 0}, {"mustBeGreaterOrEqualTo": 1}) and not isinstance(
            next(iter(given.values())), bool
        ):
            return "sah.row_count", {}, 0.0
        return "only rowCount greater than 0 is read"
    if column is None:
        return f"{metric} on the whole table is not read"
    if metric == "nullValues":
        return (
            ("sah.not_null", {}, tolerance)
            if tolerance is not None
            else "only mustBe 0 or mustBeLessOrEqualTo in percent is read"
        )
    if metric == "duplicateValues":
        return ("sah.unique", {}, 0.0) if tolerance == 0 else "only mustBe 0 is read"
    if metric == "invalidValues":
        arguments = rule.get("arguments")
        values = arguments.get("validValues") if isinstance(arguments, dict) else None
        if not isinstance(values, list) or not values or tolerance is None:
            return (
                "only invalidValues with validValues and mustBe 0 or mustBeLessOrEqualTo in percent is read"
            )
        # YAML has already read an unquoted 007 as 7 and 1.0 as a number: only text is sure.
        if not all(isinstance(v, str) for v in values):
            return "validValues must be texts; put numbers in quotes"
        return "sah.accepted_values", {"values": sorted(set(values))}, tolerance
    return (
        f"the metric {metric!r} is not read"
        if isinstance(metric, str) and len(metric) <= 40
        else "an unknown metric"
    )


def _edited(rule: Mapping[str, Any], column: str | None, carried: Mapping[str, Any]) -> Any:
    """For a standard rule Sahifa wrote: what its standard fields say when they no longer
    say what the carried check does (a person edited the file), else None. The standard
    fields are what other tools read, so they win."""
    check_type = carried.get("type")
    if _kind(rule) != "library":
        return None  # a custom rule of Sahifa's engine: the check it holds is all there is
    # A standard rule carries the check its metric stands for, or it is not one Sahifa wrote.
    if not isinstance(check_type, str) or LIBRARY_METRIC.get(check_type) != rule.get(
        "metric", rule.get("rule")
    ):
        return "it carries a check its metric does not stand for"
    was = carried.get("maxFailRatio", 0.0)
    if not _share(was):
        return "its tolerance is not between 0 and 1"
    read = _foreign(rule, column)
    if isinstance(read, str):
        return f"its standard fields were changed to something Sahifa does not read ({read})"
    read_type, params, tolerance = read
    same = (
        read_type == check_type
        and (check_type != "sah.accepted_values" or params == carried.get("params"))
        and abs(tolerance - was) < 1e-8
    )
    return None if same else read


def import_contract(
    doc: Mapping[str, Any],
    asset: AssetRef,
    *,
    columns: Iterable[ContractColumn],
    assets: Mapping[str, Iterable[str]] | None = None,
) -> Imported:
    """The checks a contract asks for on `asset`, as manual checks, and what was skipped.

    `columns` are the asset's columns; `assets` the tables a foreign key may point at, by
    label with their column names (None: not checked). Raises `UsageError` when `doc` is not
    an ODCS v3 contract for this asset."""
    known = {c.name: c for c in columns}
    parents = None if assets is None else {label: set(names) for label, names in assets.items()}
    out = Imported()
    found: dict[str, CheckSpec] = {}

    def problem(check_type: Any, column: str | None, several: Any, params: Any, tolerance: Any) -> str | None:
        """Why this is not a check Sahifa can run on the asset, or None when it is."""
        if not isinstance(check_type, str) or check_type not in BY_TYPE:
            return "not a check of this Sahifa version"
        if check_type == CUSTOM_SQL:
            # A condition is checked against the source it runs on, which a contract does not
            # name (spec 034): it is shown in the contract and written in Sahifa.
            return "a custom rule is not imported from a contract; write it in Sahifa"
        if not isinstance(several, list) or not all(isinstance(c, str) for c in several):
            return "its columns are not a list of names"
        shape = SHAPE.get(check_type, "column")
        if shape == "column" and (column is None or several):
            return f"{check_type} is a check of one column"
        if shape == "table" and (column is not None or several):
            return f"{check_type} is a check of the whole table"
        if shape == "columns" and (
            column is not None
            or len(set(several)) != len(several)
            or not COLUMNS_NEEDED[check_type](len(several))
        ):
            return f"{check_type} is a table rule that names its columns, each once"
        if check_type == "sah.functional_dependency" and isinstance(params, dict):
            # The names a dependency reads are its determinant and its dependent: the personal
            # column check below must see those, not whatever `columns` happens to list.
            det, dep = params.get("determinant"), params.get("dependent")
            if (
                not isinstance(det, list)
                or not all(isinstance(c, str) for c in det)
                or not isinstance(dep, str)
                or several != [*det, dep]
            ):
                return "its columns are not the determinant columns followed by the dependent"
        named = [column] if column is not None else several
        if any(c not in known for c in named):
            return "a column the table does not have"
        said = params_problem(check_type, params)
        if said:
            return said
        if isinstance(tolerance, bool) or not isinstance(tolerance, int | float) or not 0 <= tolerance <= 1:
            return "its tolerance is not between 0 and 1"
        said = kind_problem(check_type, params, [known[c].logical_type for c in named])
        if said:
            return said
        if (check_type in VALUE_CHECKS or check_type == "sah.functional_dependency") and any(
            known[c].semantic_type in semantics.PERSONAL
            or europe.personal_column_names(known[c].name, known[c].logical_type, known[c].semantic_type)
            for c in named
        ):
            return "a check on the values of a personal column is not imported"
        if check_type == "sah.foreign_key" and parents is not None:
            if params["parent"] not in parents:
                return "its parent table is not in this source"
            if params["parent_column"] not in parents[params["parent"]]:
                return "its parent table does not have that column"
        return None

    def add(
        where: str,
        check_type: Any,
        column: str | None,
        several: Any,
        params: Any,
        tolerance: Any,
        severity: Any,
    ) -> None:
        several = [] if several is None else several
        said = problem(check_type, column, several, params, tolerance)
        if said:
            out.skipped.append(Skipped(where, said))
            return
        check = BY_TYPE[check_type]
        level = check.severity
        key = spec_id(check_type, asset, column, several, params)
        # Column names are joined by commas in a key, so `a,b` + `c` and `a` + `b,c` meet.
        if key in found and (found[key].column, found[key].columns) != (column, several):
            out.skipped.append(Skipped(where, "another rule of this contract has the same key"))
            return
        out.severity_given.discard(key)
        if isinstance(severity, str) and severity in {x.value for x in Severity}:
            level = Severity(severity)
            out.severity_given.add(key)
        found[key] = CheckSpec(
            id=key,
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
            if carried is not None and not isinstance(carried, dict):
                out.skipped.append(Skipped(at, "its Sahifa check is not a mapping"))
                continue
            read = _foreign(rule, column) if carried is None else _edited(rule, column, carried)
            if isinstance(read, str):
                out.skipped.append(Skipped(at, read))
            elif read is not None:
                add(at, read[0], column, None, read[1], read[2], rule.get("severity"))
            elif carried is not None:
                add(
                    at,
                    carried.get("type"),
                    column,
                    carried.get("columns"),
                    carried.get("params", {}),
                    carried.get("maxFailRatio", 0.0),
                    rule.get("severity"),
                )

    schema = _schema_object(doc, asset)
    properties = schema.get("properties", [])
    if not isinstance(properties, list):
        raise UsageError("the schema's properties are not a list")
    for position, prop in enumerate(properties, start=1):
        name = prop.get("name") if isinstance(prop, dict) else None
        if not isinstance(name, str) or not _name(name):
            out.skipped.append(Skipped(f"property {position}", "a property without a usable name"))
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
    docs: Iterable[Mapping[str, Any]], tables: Mapping[str, tuple[AssetRef, list[ContractColumn]]]
) -> tuple[dict[str, list[CheckSpec]], list[Skipped]]:
    """Contracts as the saved checks of a scan. `tables` holds each asset of the source by
    label with its columns. A contract that describes none of the assets is a `UsageError`."""
    saved: dict[str, list[CheckSpec]] = {}
    skipped: list[Skipped] = []
    parents = {label: [c.name for c in columns] for label, (_, columns) in tables.items()}
    for doc in docs:
        objects = doc.get("schema")
        names = {
            o[k]
            for o in (objects if isinstance(objects, list) else [])
            if isinstance(o, dict)
            for k in ("name", "physicalName")
            if isinstance(o.get(k), str)
        }
        matching = [label for label, (ref, _) in tables.items() if label in names or ref.name in names]
        # Two schemas can each have an `orders`; a contract Sahifa wrote names its table in full.
        if len(matching) > 1 and doc.get("name") in matching:
            matching = [doc["name"]]
        if len(matching) != 1:
            shown = str(doc.get("name", "a contract"))[:80]
            raise UsageError(f"{shown} does not describe exactly one table of this source")
        ref, columns = tables[matching[0]]
        read = import_contract(doc, ref, columns=columns, assets=parents)
        kept = {s.id: s for s in saved.get(ref.label, [])}
        for spec in read.specs:
            other = kept.get(spec.id)
            # A later contract may state the same check again, not another one under its key.
            if other is not None and (other.column, other.columns) != (spec.column, spec.columns):
                skipped.append(Skipped(f"{ref.label}, {spec.id}", "another contract's rule has the same key"))
                continue
            kept[spec.id] = spec
        saved[ref.label] = list(kept.values())
        skipped += [Skipped(f"{ref.label}, {s.where}", s.reason) for s in read.skipped]
    return saved, skipped

"""The checks of docs/checks/catalogue.md that exist: the 20 of R1, checks 16, 17, 24, 29 and
30 of R2, and checks 22 and 27 of R3 (specs 041 and 042)."""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any, ClassVar

from .. import anomaly, custom_sql, drift, entity, europe, functional, semantics
from ..models import CheckSpec, ColumnProfile, Dimension, LogicalType, Role, Severity
from ..profile import pattern_regex
from ..sql import (
    DATE_LIKE,
    LEADING_ZERO_NUMBER,
    NON_PRINTING_CLASS,
    NUMERIC_LIKE,
    WHITESPACE_CLASS,
)
from .base import Check, Context, pct, where
from .eu_pack import EU_CHECKS
from .sap_pack import SAP_CHECKS

log = logging.getLogger(__name__)
KEYISH = (Role.KEY, Role.FOREIGN_KEY)
FUTURE_OK = (
    "due",
    "expir",
    "valid_to",
    "valid_until",
    "end",
    "until",
    "planned",
    "scheduled",
    "deadline",
    "forecast",
)
MAX_GROUPS = 50_000


def _is_text(c: ColumnProfile) -> bool:
    return c.logical_type == LogicalType.TEXT


def _iso_dt(v: float | str | None) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


# --- completeness ---------------------------------------------------------------------------


class NotNull(Check):
    type = "sah.not_null"
    title = "Missing values"
    dimension = Dimension.COMPLETENESS
    next_step = "Find the load that leaves the column empty, or retire the check if the column is optional."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return True

    def severity_for(self, col: ColumnProfile | None) -> Severity:
        if col and col.role in KEYISH:
            return Severity.CRITICAL
        if col and col.role == Role.TIMESTAMP:
            return Severity.HIGH
        return Severity.LOW

    def tolerance_for(self, col: ColumnProfile | None) -> float:
        if col and (col.role in (*KEYISH, Role.TIMESTAMP) or col.declared_not_null):
            return 0.0
        return 1.0

    def domain(self, spec: CheckSpec, ctx: Context) -> str:
        return "TRUE"

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        # The count below does not need it; splitting the failing rows by segment does (spec 030).
        return f"{ctx.q(spec.column or '')} IS NULL"

    def n_expr(self, spec: CheckSpec, ctx: Context) -> str:
        return "count(*)"

    def k_expr(self, spec: CheckSpec, ctx: Context) -> str:
        return f"count(*) - count({ctx.q(spec.column or '')})"

    def examples_sql(self, spec: CheckSpec, ctx: Context) -> str | None:
        return None

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} of {n:,} rows have no value in {where(spec)} ({pct(k, n)})."


class NotBlank(Check):
    type = "sah.not_blank"
    title = "Blank and placeholder values"
    dimension = Dimension.COMPLETENESS
    next_step = "Convert placeholders to NULL in the pipeline; decide whether the column is optional."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return _is_text(col) and col.non_null > 0

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        return ctx.d.is_blank(ctx.d.as_text(ctx.q(spec.column or "")))

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} values in {where(spec)} are blank or a placeholder such as 'N/A' ({pct(k, n)})."


class RowCount(Check):
    type = "sah.row_count"
    title = "Empty table"
    dimension = Dimension.COMPLETENESS
    level = "asset"
    severity = Severity.CRITICAL
    evaluation = "profile"
    next_step = "Check the last load of the table."

    def generate(self, ctx: Context) -> list[CheckSpec]:
        return [self.spec(ctx)]

    def evaluate_profile(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        return 1, int(ctx.asset.population == 0), []

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{spec.asset.label} has no rows." if k else f"{spec.asset.label} has rows."


# --- validity -------------------------------------------------------------------------------


class TypeConformance(Check):
    type = "sah.type_conformance"
    title = "Values of the wrong type"
    dimension = Dimension.VALIDITY
    next_step = "Cast the column in the pipeline and route rows that fail the cast to a reject table."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        if not _is_text(col) or col.non_null < 10 or col.semantic_type:
            return False
        numeric = (col.numeric_like or 0) / col.non_null
        dates = (col.date_like or 0) / col.non_null
        return (numeric >= 0.9 and not col.leading_zero_numbers) or dates >= 0.9

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        numeric = (col.numeric_like or 0) >= (col.date_like or 0)
        majority = (col.numeric_like if numeric else col.date_like) or 0
        return {"expected": "number" if numeric else "date", "majority": round(majority / col.non_null, 4)}

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        pattern = NUMERIC_LIKE if spec.params["expected"] == "number" else DATE_LIKE
        return f"NOT {ctx.d.regex_full(ctx.d.as_text(ctx.q(spec.column or '')), pattern)}"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        share = f"{spec.params['majority'] * 100:.1f} %"
        return (
            f"{k:,} values in {where(spec)} are not {spec.params['expected']}s, "
            f"although {share} of the column is."
        )


class SemanticFormat(Check):
    type = "sah.semantic_format"
    title = "Invalid format"
    dimension = Dimension.VALIDITY
    severity = Severity.HIGH
    evaluation = "python"
    next_step = "Validate at entry; for IBAN and VAT IDs, check the source system's input mask."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return _is_text(col) and col.semantic_type is not None

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        return {"semantic_type": col.semantic_type}

    def evaluate_values(
        self, spec: CheckSpec, values: list[tuple[str, int]]
    ) -> tuple[int, int, list[tuple[str, int]]]:
        validate = semantics.BY_NAME[spec.params["semantic_type"]].validate
        bad = [(v, c) for v, c in values if not validate(v.strip())]
        return sum(c for _, c in values), sum(c for _, c in bad), sorted(bad, key=lambda x: -x[1])[:5]

    def failing_values(self, spec: CheckSpec, values: list[tuple[str, int]]) -> list[str] | None:
        validate = semantics.BY_NAME[spec.params["semantic_type"]].validate
        return [v for v, _c in values if not validate(v.strip())]

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        label = semantics.BY_NAME[spec.params["semantic_type"]].label
        plural = label + ("es" if label.endswith("s") else "s")
        return f"{k:,} of {n:,} values in {where(spec)} are not valid {plural} ({pct(k, n)})."


class Pattern(Check):
    type = "sah.pattern"
    title = "Unusual value shape"
    dimension = Dimension.VALIDITY
    kind = "baseline"
    next_step = "If the new values are legitimate, approve the new baseline; otherwise trace the source."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        if not _is_text(col) or col.non_null < 50 or not col.patterns or col.semantic_type:
            return False
        covered = sum(p.count for p in col.patterns[:3])
        return covered >= 0.99 * col.non_null and len(col.patterns) > 0

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        return {"patterns": [p.value for p in col.patterns[:3] if p.value]}

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        t = ctx.d.as_text(ctx.q(spec.column or ""))
        ors = " OR ".join(
            ctx.d.regex_full(t, pattern_regex(p, ctx.d.letter_class)) for p in spec.params["patterns"]
        )
        return f"NOT ({ors})"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        shapes = ", ".join(spec.params["patterns"])
        return f"{k:,} values in {where(spec)} do not have the usual shape ({shapes})."


class AcceptedValues(Check):
    type = "sah.accepted_values"
    title = "Unexpected category"
    dimension = Dimension.VALIDITY
    kind = "baseline"
    severity = Severity.HIGH
    next_step = "If the new values are legitimate, approve the new baseline; otherwise trace the source."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return (
            col.logical_type in (LogicalType.TEXT, LogicalType.INTEGER)
            and col.role not in KEYISH
            and 2 <= (col.distinct or 0) <= 20
            and col.non_null >= 50
            and col.distinct_ratio <= 0.2
            and col.semantic_type not in semantics.PERSONAL
            and not col.top_truncated
        )

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        return {"values": sorted(v.value for v in col.top if v.value is not None)}

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        return f"{ctx.d.as_text(ctx.q(spec.column or ''))} NOT IN {ctx.d.literal_list(spec.params['values'])}"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        vals = ", ".join(spec.params["values"][:8]) + ("…" if len(spec.params["values"]) > 8 else "")
        return f"{k:,} rows in {where(spec)} have a value outside {{{vals}}}."


class Length(Check):
    type = "sah.length"
    title = "Text too short or too long"
    dimension = Dimension.VALIDITY
    kind = "baseline"
    severity = Severity.LOW
    next_step = "If the new values are legitimate, approve the new baseline; otherwise trace the source."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return _is_text(col) and col.non_null >= 50 and col.min_length is not None

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        return {"min": col.min_length, "max": col.max_length}

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        n = f"length({ctx.d.as_text(ctx.q(spec.column or ''))})"
        return f"({n} < {int(spec.params['min'])} OR {n} > {int(spec.params['max'])})"


class Whitespace(Check):
    type = "sah.whitespace"
    title = "Leading or trailing spaces"
    dimension = Dimension.VALIDITY
    severity = Severity.LOW
    next_step = "Trim in the pipeline; check the export's settings."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return _is_text(col) and col.non_null > 0

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        t = ctx.d.as_text(ctx.q(spec.column or ""))
        return f"{t} <> trim({t})"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} values in {where(spec)} have leading or trailing spaces ({pct(k, n)})."


class NonPrinting(Check):
    type = "sah.non_printing"
    title = "Control and invisible characters"
    dimension = Dimension.VALIDITY
    next_step = "Clean in the pipeline; check the export's encoding."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return _is_text(col) and col.non_null > 0

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        return ctx.d.regex_search(ctx.d.as_text(ctx.q(spec.column or "")), NON_PRINTING_CLASS)

    def example_value(self, spec: CheckSpec, ctx: Context) -> str | None:
        return ctx.d.as_text(ctx.q(spec.column or ""))

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} values in {where(spec)} contain control or invisible characters ({pct(k, n)})."


# --- accuracy -------------------------------------------------------------------------------


class Range(Check):
    type = "sah.range"
    title = "Outside the observed range"
    dimension = Dimension.ACCURACY
    kind = "baseline"
    severity = Severity.HIGH
    next_step = "If the new values are legitimate, approve the new baseline; otherwise trace the source."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return (
            (col.logical_type.is_numeric or col.logical_type.is_temporal)
            and col.non_null >= 50
            and col.min is not None
            and col.role not in KEYISH
        )

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        return {"min": col.min, "max": col.max}

    def _lit(self, v: Any, ctx: Context) -> str:
        dt = _iso_dt(v)
        return ctx.d.timestamp(dt) if dt else ctx.d.literal(float(v))

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        q = ctx.q(spec.column or "")
        return f"({q} < {self._lit(spec.params['min'], ctx)} OR {q} > {self._lit(spec.params['max'], ctx)})"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} values in {where(spec)} are outside {spec.params['min']} – {spec.params['max']}."


class Outliers(Check):
    type = "sah.outliers"
    title = "Extreme values"
    dimension = Dimension.ACCURACY
    severity = Severity.LOW
    next_step = (
        "Look at the example values; a unit or decimal-separator error often shows as a factor of "
        "100 or 1,000."
    )

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return (
            col.logical_type.is_numeric
            and col.role == Role.MEASURE
            and col.non_null >= 30
            and bool(col.mad)
            and col.quantiles is not None
            and "p50" in col.quantiles
        )

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        assert col.quantiles is not None and col.mad
        return {"median": col.quantiles["p50"], "mad": col.mad, "z": 6.0}

    def tolerance_for(self, col: ColumnProfile | None) -> float:
        return 0.01

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        x = ctx.d.as_double(ctx.q(spec.column or ""))
        scale = 1.4826 * float(spec.params["mad"])
        median = ctx.d.literal(float(spec.params["median"]))
        return f"abs({x} - {median}) > {ctx.d.literal(spec.params['z'] * scale)}"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return (
            f"{k:,} values in {where(spec)} are more than 6 robust deviations from the median "
            f"{spec.params['median']:g} ({pct(k, n)})."
        )


class FutureDates(Check):
    type = "sah.future_dates"
    title = "Dates in the future"
    dimension = Dimension.ACCURACY
    severity = Severity.HIGH
    next_step = "Check time zones and default dates in the source application."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return col.logical_type.is_temporal and not any(h in col.name.lower() for h in FUTURE_OK)

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        from datetime import timedelta

        return f"{ctx.q(spec.column or '')} > {ctx.d.timestamp(ctx.scan_time + timedelta(days=1))}"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} values in {where(spec)} lie more than a day in the future ({pct(k, n)})."


class ImplausibleDates(Check):
    type = "sah.implausible_dates"
    title = "Dates before 1900 or after 2200"
    dimension = Dimension.ACCURACY
    next_step = "Check time zones and default dates in the source application."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return col.logical_type.is_temporal

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        q = ctx.q(spec.column or "")
        return (
            f"({q} < {ctx.d.timestamp(datetime(1900, 1, 1))} OR "
            f"{q} > {ctx.d.timestamp(datetime(2200, 1, 1))})"
        )

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return (
            f"{k:,} values in {where(spec)} are before 1900 or after 2200, often default dates ({pct(k, n)})."
        )


# --- consistency ----------------------------------------------------------------------------


class ForeignKey(Check):
    type = "sah.foreign_key"
    title = "Orphan references"
    dimension = Dimension.CONSISTENCY
    severity = Severity.CRITICAL
    next_step = "Load parents before children, or find where the parent rows were deleted."

    def generate(self, ctx: Context) -> list[CheckSpec]:
        out = []
        declared = {fk.column: fk for fk in ctx.asset.foreign_keys}
        for col in ctx.asset.columns:
            if col.non_null == 0:
                continue
            fk = declared.get(col.name)
            if fk is not None and fk.parent.label in ctx.assets:
                out.append(
                    self.spec(
                        ctx,
                        column=col.name,
                        origin="declared",
                        params={
                            "parent": fk.parent.label,
                            "parent_column": fk.parent_column,
                            "inferred": False,
                        },
                    )
                )
                continue
            if col.role != Role.FOREIGN_KEY or not col.name.lower().endswith("_id"):
                continue
            stem = col.name.lower()[:-3]
            for label, parent in ctx.assets.items():
                if parent is ctx.asset or parent.error:
                    continue
                if parent.ref.name.lower() not in {stem, stem + "s", stem + "es", stem[:-1] + "ies"}:
                    continue
                key = next(
                    (
                        c
                        for c in parent.columns
                        if c.role == Role.KEY and c.name.lower() in {"id", f"{stem}_id"}
                    ),
                    None,
                )
                if key is not None:
                    out.append(
                        self.spec(
                            ctx,
                            column=col.name,
                            params={"parent": label, "parent_column": key.name, "inferred": True},
                        )
                    )
                    break
        return out

    own_query = True

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        """No parent row with this key. Compared natively when both columns have the same
        logical type, so the parent's index (or a hash join) applies; as text otherwise."""
        parent = ctx.assets[spec.params["parent"]]
        pk = f"p.{ctx.d.ident(spec.params['parent_column'])}"
        fk = ctx.q(spec.column or "")
        child_col = ctx.asset.column(spec.column or "")
        parent_col = parent.column(spec.params["parent_column"])
        if not (child_col and parent_col and child_col.logical_type == parent_col.logical_type):
            pk, fk = ctx.d.as_text(pk), ctx.d.as_text(fk)
        return f"NOT EXISTS (SELECT 1 FROM {ctx.src.full_ref(parent.ref)} AS p WHERE {pk} = {fk})"

    def accept(self, spec: CheckSpec, n: int, k: int) -> bool:
        # An inferred reference is kept only when most values are found: mined constraints are
        # mostly noise (research 03), a 90 % match is evidence the guess is right.
        return not spec.params.get("inferred") or (n > 0 and (n - k) / n >= 0.9)

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return (
            f"{k:,} rows in {where(spec)} refer to {spec.params['parent']} rows that do not exist "
            f"({pct(k, n)})."
        )


PAIRS = (("_start", "_end"), ("start_", "end_"), ("_from", "_to"), ("min_", "max_"))
NAMED_PAIRS = (
    ("valid_from", "valid_to"),
    ("created_at", "updated_at"),
    ("start_date", "end_date"),
    ("ordered_at", "shipped_at"),
    ("order_date", "ship_date"),
)


class ColumnOrder(Check):
    type = "sah.column_order"
    title = "Start after end"
    dimension = Dimension.CONSISTENCY
    level = "asset"
    severity = Severity.HIGH
    next_step = "Check whether the two columns are swapped in the load."

    def generate(self, ctx: Context) -> list[CheckSpec]:
        cols = {
            c.name.lower(): c
            for c in ctx.asset.columns
            if c.logical_type.is_temporal or c.logical_type.is_numeric
        }
        out, seen = [], set()
        candidates = list(NAMED_PAIRS)
        for name in cols:
            for a, b in PAIRS:
                if a.startswith("_") and name.endswith(a):
                    candidates.append((name, name[: -len(a)] + b))
                elif not a.startswith("_") and name.startswith(a):
                    candidates.append((name, b + name[len(a) :]))
        for a, b in candidates:
            if (
                a in cols
                and b in cols
                and (a, b) not in seen
                and cols[a].logical_type == cols[b].logical_type
            ):
                seen.add((a, b))
                out.append(self.spec(ctx, columns=[cols[a].name, cols[b].name]))
        return out

    def domain(self, spec: CheckSpec, ctx: Context) -> str:
        a, b = (ctx.q(c) for c in spec.columns)
        return f"{a} IS NOT NULL AND {b} IS NOT NULL"

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        a, b = (ctx.q(c) for c in spec.columns)
        return f"{a} > {b}"

    def example_value(self, spec: CheckSpec, ctx: Context) -> str | None:
        a, b = (ctx.d.as_text(ctx.q(c)) for c in spec.columns)
        return f"{a} || ' > ' || {b}"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        a, b = spec.columns
        return f"{k:,} rows in {spec.asset.label} have {a} after {b} ({pct(k, n)})."


class CasingVariants(Check):
    type = "sah.casing_variants"
    title = "Same value, different spelling"
    dimension = Dimension.CONSISTENCY
    severity = Severity.LOW
    evaluation = "python"
    next_step = "Normalise case in the pipeline or map variants to one code."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return (
            _is_text(col)
            and 2 <= (col.distinct or 0) <= 10_000
            and col.role not in KEYISH
            and col.semantic_type not in semantics.PERSONAL
        )

    def evaluate_values(
        self, spec: CheckSpec, values: list[tuple[str, int]]
    ) -> tuple[int, int, list[tuple[str, int]]]:
        groups: dict[str, list[tuple[str, int]]] = {}
        for v, c in values:
            groups.setdefault(v.strip().lower(), []).append((v, c))
        bad: list[tuple[str, int]] = []
        for variants in groups.values():
            if len(variants) > 1:
                variants.sort(key=lambda x: -x[1])
                bad += variants[1:]
        return sum(c for _, c in values), sum(c for _, c in bad), sorted(bad, key=lambda x: -x[1])[:5]

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} values in {where(spec)} are spelling variants of a more frequent value ({pct(k, n)})."


# --- uniqueness -----------------------------------------------------------------------------


class Unique(Check):
    type = "sah.unique"
    title = "Duplicate keys"
    dimension = Dimension.UNIQUENESS
    severity = Severity.CRITICAL
    next_step = "Find the double load; add a unique constraint where the store allows it."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return col.role == Role.KEY and col.logical_type.is_scalar

    def n_expr(self, spec: CheckSpec, ctx: Context) -> str:
        return f"count({ctx.q(spec.column or '')})"

    def k_expr(self, spec: CheckSpec, ctx: Context) -> str:
        q = ctx.q(spec.column or "")
        return f"count({q}) - count(DISTINCT {q})"

    def examples_sql(self, spec: CheckSpec, ctx: Context) -> str | None:
        q = ctx.q(spec.column or "")
        t = ctx.d.as_text(q)
        return ctx.rel.query(
            f"SELECT {t} AS v, count(*) AS n FROM {ctx.rel.ref} AS s WHERE {q} IS NOT NULL "
            f"GROUP BY {t} HAVING count(*) > 1 ORDER BY n DESC, v LIMIT 5"
        )

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} rows in {where(spec)} repeat a key that appears earlier ({pct(k, n)})."


class DuplicateRows(Check):
    type = "sah.duplicate_rows"
    title = "Identical rows"
    dimension = Dimension.UNIQUENESS
    level = "asset"
    severity = Severity.HIGH
    next_step = "Find the double load; add a unique constraint where the store allows it."

    def generate(self, ctx: Context) -> list[CheckSpec]:
        cols = [c.name for c in ctx.asset.columns if c.logical_type.is_scalar]
        return [self.spec(ctx, columns=cols)] if len(cols) >= 2 else []

    def n_expr(self, spec: CheckSpec, ctx: Context) -> str:
        return "count(*)"

    def k_expr(self, spec: CheckSpec, ctx: Context) -> str:
        cols = ", ".join(ctx.d.ident(c) for c in spec.columns)
        return f"count(*) - (SELECT count(*) FROM (SELECT DISTINCT {cols} FROM {ctx.rel.ref}) AS dd)"

    def examples_sql(self, spec: CheckSpec, ctx: Context) -> str | None:
        return None

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} rows in {spec.asset.label} are exact copies of another row ({pct(k, n)})."


def _record_key(row: Sequence[Any], columns: int) -> tuple[str | None, ...]:
    """A row's normalised record as `entity.normalise` has it: the compared values, the
    uid the read numbered the row with left out."""
    return tuple(entity.normalise(row[i + 1]) for i in range(columns))


class NearDuplicates(Check):
    """Check 27 (spec 042): probable duplicate records, linked by Splink on the table's own
    rows.

    Not proposed column by column and left out of the accuracy benchmark (`generated=False`,
    like `sah.custom_sql`): the link is mined from the rows as records, not judged on one
    column, and the benchmark's shop has no single fault of this type to plant —
    `test_entity_resolution.py` holds the planted-duplicates tests."""

    type = "sah.near_duplicates"
    title = "Probable duplicate records"
    dimension = Dimension.UNIQUENESS
    level = "asset"
    kind = "rule"
    severity = Severity.MEDIUM
    evaluation = "records"
    release = "R3"
    row_level = True
    generated = False
    next_step = "Open the linked records: merge them, or find the import that wrote a record twice."

    #: Rows a content sample aims at, as a share of `MATCH_ROWS`: the last tenth is left to
    #: the sampling noise of the hash buckets, so the `LIMIT` does not cut clusters.
    SAMPLE_SHARE = 0.9

    def generate(self, ctx: Context) -> list[CheckSpec]:
        columns = entity.matching_columns(ctx.asset.columns)
        if len(columns) < 2:
            return []
        names = tuple(c.name for c in columns)
        try:
            found = self._resolution(names, ctx)
        except Exception:  # the model has no answer for this sample: no check this scan
            log.warning("near_duplicates.failed %s", ctx.asset.ref.label, exc_info=True)
            return []
        if not found.links:
            return []
        return [self.spec(ctx, columns=list(names))]

    def evaluate_records(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        found = self._resolution(tuple(spec.columns), ctx)
        return found.rows, self._scaled(found.duplicates, found.rows, ctx), found.examples()

    def records_sql(self, spec: CheckSpec, ctx: Context) -> str | None:
        # Through the relation's prefix: on Postgres the read is wrapped in the sample CTE the
        # finding's `sql` must carry to run as shown (DeepSeek review of #103). The query is
        # `_rows`' own read (`MATCH_ROWS + 1` rows, the extra one shows a cut group), not the
        # shorter `LIMIT` the finding would otherwise carry (CodeRabbit review of #103).
        limit = entity.MATCH_ROWS + 1
        return ctx.rel.query(self._read_sql(ctx, tuple(sorted(spec.columns)), limit=limit))

    @staticmethod
    def _exact(ctx: Context) -> bool:
        """Above `MATCH_ROWS` the read is a sample by record content and the model is not fitted:
        the check compares the records identical after normalisation (spec 042)."""
        return max(ctx.asset.sample_rows, 1) > entity.MATCH_ROWS

    @staticmethod
    def _scaled(k: int, n: int, ctx: Context) -> int:
        """Duplicate rows among the rows read, scaled to the table the scan sampled: both rows
        of a pair must survive the connector's own sample, probability
        (sample_rows/population)², so the read shows a share smaller by sample_rows/population;
        scaling `k` by population/sample_rows restores the estimate and the interval. The
        content sample of the read keeps both rows of a record together and adds no bias."""
        if not ctx.asset.sampled or ctx.asset.sample_rows <= 0:
            return k
        if ctx.asset.population <= ctx.asset.sample_rows:
            return k
        return min(n, round(k * ctx.asset.population / ctx.asset.sample_rows))

    @staticmethod
    def _resolution(columns: tuple[str, ...], ctx: Context) -> entity.Resolution:
        """The comparison of the rows read for these columns, once per scan and asset: what the
        generation found is what the evaluation counts (the same sample, the same comparison).
        The columns are taken in name order, so a contract that lists the same columns in
        another order shares the read and the comparison (spec 042)."""
        key = tuple(sorted(columns))
        cache: dict[tuple[str, ...], entity.Resolution] = ctx.extra.setdefault("near_duplicates", {})
        if key not in cache:
            rows = NearDuplicates._rows(ctx, key)
            cache[key] = (
                entity.exact_duplicates(key, rows)
                if NearDuplicates._exact(ctx)
                else entity.resolve(key, rows)
            )
        return cache[key]

    @staticmethod
    def _read_sql(ctx: Context, columns: Sequence[str], limit: int = entity.MATCH_ROWS) -> str:
        """The one query that reads the rows the check compares (spec 042). Up to `limit`
        rows: all of them when the sample is that small, else a consistent sample by the
        content of the compared columns — every row whose normalised record (lower case, runs
        of whitespace as one space, as `entity.normalise` has it) falls into one hash bucket
        of `step`, `step` = ceil(sample rows / `SAMPLE_SHARE` × `MATCH_ROWS`).
        The hash is the md5 of the record's values, so identical records land in the same
        bucket and are read together: adjacent duplicates are not skipped (a stride over row
        numbers missed every one of them), and both rows of a pair identical after
        normalisation are in the sample or neither. The whitespace class is
        `sql.WHITESPACE_CLASS` — Python's `str.split` whitespace, not RE2's ASCII `\\s`: a
        no-break space collapses as `entity.normalise` collapses it, so the two spellings of
        a record share their bucket. The row-number alias is named so that no source column
        can be called the same, and the numbering is ordered by the hash and the columns, so
        the ids follow the records' values rather than the engine's scan order (rows
        identical in the compared columns tie and may swap ids)."""
        uid = entity.header_names(columns)[0]
        quoted_uid = ctx.d.ident(uid)
        cols = ", ".join(ctx.d.ident(c) for c in columns)
        whitespace = ctx.d.literal(WHITESPACE_CLASS + "+")
        record = " || chr(31) || ".join(
            f"CASE WHEN {ctx.d.ident(c)} IS NULL THEN '' ELSE "
            f"lower(trim(regexp_replace(CAST({ctx.d.ident(c)} AS VARCHAR), {whitespace}, ' ', 'g'))) END"
            for c in columns
        )
        bucket = f"CAST(('x' || substr(md5({record}), 1, 15)) AS BIT(60))::BIGINT"
        rows = max(ctx.asset.sample_rows, 1)
        where = ""
        if rows > entity.MATCH_ROWS:
            target = max(1, int(entity.MATCH_ROWS * NearDuplicates.SAMPLE_SHARE))
            where = f" WHERE {bucket} % {math.ceil(rows / target)} = 0"
        return (
            f"SELECT row_number() OVER (ORDER BY {bucket}, {cols}) AS {quoted_uid}, {cols} "
            f"FROM {ctx.rel.ref} AS s{where} LIMIT {limit}"
        )

    @staticmethod
    def _rows(ctx: Context, columns: Sequence[str]) -> list[tuple[Any, ...]]:
        """The rows the check reads (`_read_sql`), never a record group cut by the `LIMIT`.

        The rows of one normalised record share their hash bucket and are ordered together,
        so one extra row tells whether the `LIMIT` falls inside a group: when it does, the
        rows of that record before the limit are dropped. Every group in the read is then
        whole and the duplicate count is the count of whole groups, not a prefix of one
        (CodeRabbit review of #103). A record whose group alone exceeds `MATCH_ROWS` is left
        out of the read, and the read never holds more than `MATCH_ROWS` rows."""
        sql = NearDuplicates._read_sql(ctx, columns, limit=entity.MATCH_ROWS + 1)
        rows = [tuple(row) for row in ctx.src.query(ctx.rel.query(sql))]
        if len(rows) <= entity.MATCH_ROWS:
            return rows
        cut = _record_key(rows[entity.MATCH_ROWS], len(columns))
        return [row for row in rows[: entity.MATCH_ROWS] if _record_key(row, len(columns)) != cut]

    def summary_for(self, spec: CheckSpec, n: int, k: int, ctx: Context) -> str:
        if not self._exact(ctx):
            return self.summary(spec, n, k)
        label = spec.asset.label
        tail = (
            f"above {entity.MATCH_ROWS:,} rows the check compares records identical after "
            f"normalisation, not probable duplicates"
        )
        if not k:
            return f"No row of {label} is an identical duplicate of another ({n:,} rows compared); {tail}."
        return (
            f"{k:,} of the {n:,} rows compared in {label} are identical duplicates of another row "
            f"after normalisation ({pct(k, n)}); {tail}."
        )

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        if not k:
            return f"No row of {spec.asset.label} is a probable duplicate of another ({n:,} rows compared)."
        return (
            f"{k:,} of the {n:,} rows compared in {spec.asset.label} are probable duplicates of "
            f"another row ({pct(k, n)})."
        )


# --- currentness ----------------------------------------------------------------------------


class DistributionShift(Check):
    """Check 16 (spec 026): the column's distribution against the one its baseline recorded.

    The baseline is the profile of the scan that proposed the check: the distribution function
    at seven points for numbers, the count per value for a column with few values. A proposed
    check follows each scan; once locked, later scans are measured against it (ADR-0005)."""

    type = "sah.distribution_shift"
    title = "Distribution changed"
    dimension = Dimension.ACCURACY
    kind = "baseline"
    severity = Severity.MEDIUM
    evaluation = "profile"
    release = "R2"
    next_step = (
        "If the change is legitimate (a new mix, a season, a migration), approve the new baseline; "
        "otherwise find the load or the source that changed."
    )
    MIN_ROWS = 100

    def _few_values(self, col: ColumnProfile) -> bool:
        return (
            col.logical_type in (LogicalType.TEXT, LogicalType.INTEGER)
            and 2 <= (col.distinct or 0) <= 20
            and col.distinct_ratio <= 0.2
            and not col.top_truncated
        )

    def _points(self, col: ColumnProfile) -> list[tuple[float, float]] | None:
        """The numeric column's distribution function, or None when its profile lacks a part."""
        quantiles = col.quantiles or {}
        if not col.logical_type.is_numeric or len(quantiles) < len(drift.LEVELS):
            return None
        if not isinstance(col.min, int | float) or not isinstance(col.max, int | float):
            return None
        points = drift.points_of(col.min, quantiles, col.max)
        return points if all(math.isfinite(v) for v, _u in points) else None

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        if col.role in KEYISH or col.non_null < self.MIN_ROWS or col.semantic_type in semantics.PERSONAL:
            return False
        return self._few_values(col) or (self._points(col) is not None and col.min != col.max)

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        if self._few_values(col):
            counts = {v.value: v.count for v in col.top if v.value is not None}
            return {"form": "values", "rows": sum(counts.values()), "counts": counts}
        return {
            "form": "numeric",
            "rows": col.non_null,
            "quantiles": {"min": col.min, **dict(sorted((col.quantiles or {}).items())), "max": col.max},
        }

    def evaluate_profile(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        col = ctx.asset.column(spec.column or "")
        spec.params.pop("measured", None)
        # A column since recognised as personal data shows masked values: nothing to compare.
        if col is None or col.non_null < 1 or col.semantic_type in semantics.PERSONAL:
            return 0, 0, []
        if spec.params["form"] == "values":
            return self._evaluate_values(spec, col)
        return self._evaluate_numeric(spec, col)

    def _evaluate_numeric(
        self, spec: CheckSpec, col: ColumnProfile
    ) -> tuple[int, int, list[tuple[str, int]]]:
        current = self._points(col)
        if current is None:
            return 0, 0, []  # no number column any more, or one with infinite values
        saved = dict(spec.params["quantiles"])
        reference = drift.points_of(saved.pop("min"), saved, saved.pop("max"))
        n = col.non_null
        distance = drift.ks_distance(reference, current)
        critical = drift.ks_critical(n, int(spec.params["rows"]))
        moved = drift.wasserstein_in_iqr(reference, current)
        spec.params["measured"] = {
            "distance": round(distance, 4),
            "threshold": round(max(drift.MIN_EFFECT, critical), 4),
            "moved_iqr": None if moved is None else round(moved, 3),
            "median": [drift.cdf_inverse(reference, 0.5), drift.cdf_inverse(current, 0.5)],
        }
        shifted = distance >= max(drift.MIN_EFFECT, critical)
        return n, min(n, math.ceil(distance * n)) if shifted else 0, []

    def _evaluate_values(self, spec: CheckSpec, col: ColumnProfile) -> tuple[int, int, list[tuple[str, int]]]:
        n, m = col.non_null, int(spec.params["rows"])
        now = {v.value: v.count for v in col.top if v.value is not None}
        bins = drift.bins_of(spec.params["counts"], now, n)
        distance, index = drift.js_distance(bins), drift.psi(bins)
        critical = drift.psi_critical(len(bins), n, m)
        changed = drift.total_variation(bins)
        spec.params["measured"] = {
            "distance": round(distance, 4),
            "threshold": drift.MIN_EFFECT,
            "psi": round(index, 4),
            "psi_critical": round(critical, 4),
            "changed": round(changed, 4),
        }
        if distance < drift.MIN_EFFECT or index < critical:
            return n, 0, []
        ranked = sorted(bins, key=lambda b: -abs(b[1] / m - b[2] / n))
        examples = [(f"{value}: {pct(ref, m)} → {pct(cur, n)}", cur) for value, ref, cur in ranked[:5]]
        return n, min(n, max(1, round(changed * n))), examples

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        measured = spec.params.get("measured")
        if not measured:
            return (
                f"{where(spec)} could not be compared with its baseline: it holds no finite numbers "
                f"or no plain values to compare now."
            )
        distance, threshold = measured["distance"], measured["threshold"]
        if spec.params["form"] == "values":
            if not k:
                return (
                    f"The mix of values in {where(spec)} matches its baseline: Jensen–Shannon "
                    f"distance {distance:.2f} (reported from {threshold:.2f}), PSI {measured['psi']:.3f} "
                    f"(critical value {measured['psi_critical']:.3f})."
                )
            return (
                f"The mix of values in {where(spec)} changed against its baseline: Jensen–Shannon "
                f"distance {distance:.2f} (reported from {threshold:.2f}), PSI {measured['psi']:.3f} "
                f"(critical value {measured['psi_critical']:.3f}); at least {pct(k, n)} of the rows "
                f"have another value than before."
            )
        if not k:
            return (
                f"The values in {where(spec)} match their baseline: Kolmogorov–Smirnov distance "
                f"{distance:.2f} (reported from {threshold:.2f})."
            )
        before, after = measured["median"]
        moved = measured["moved_iqr"]
        size = "" if moved is None else f", on average by {moved:.2f} interquartile ranges (Wasserstein)"
        return (
            f"The values in {where(spec)} moved against their baseline: Kolmogorov–Smirnov distance "
            f"{distance:.2f} (reported from {threshold:.2f}){size}; the median went from {before:,.6g} "
            f"to {after:,.6g}."
        )


class MetricAnomaly(Check):
    """Check 17 (spec 027): one measure of a column in this scan against what the scans before
    it measured. The baseline is that history, handed to the scan (`run_scan(history=...)`),
    not a parameter: the check has nothing to lock, and without history it judges nothing.

    One check per column and measure, so that each is approved, and reported, on its own, at a
    false-alarm rate that is its own."""

    type = "sah.metric_anomaly"
    title = "Unusual measure"
    dimension = Dimension.ACCURACY
    kind = "baseline"
    severity = Severity.MEDIUM
    evaluation = "profile"
    release = "R2"
    needs_history = True
    next_step = (
        "Open the measure's chart: if the value belongs to a change you know (a new load, a "
        "migration), it becomes history with the next scans; otherwise look at the load before it."
    )
    MIN_ROWS = 100
    # Measure → how the sentence names it. The names are those of the stored measures (spec 024).
    MEASURES: ClassVar[dict[str, str]] = {"null_share": "share of empty values", "mean": "mean"}

    def _measures(self, col: ColumnProfile) -> list[str]:
        if col.rows < self.MIN_ROWS:
            return []
        measures = ["null_share"]
        if col.logical_type.is_numeric and col.role not in KEYISH and col.mean is not None:
            measures.append("mean")
        return measures

    def generate(self, ctx: Context) -> list[CheckSpec]:
        out = []
        for col in ctx.asset.columns:
            for measure in self._measures(col):
                spec = self.spec(
                    ctx, column=col.name, params={"measure": measure, "rate": anomaly.DEFAULT_RATE}
                )
                out.append(spec.model_copy(update={"id": f"{spec.id}:{measure}"}))
        return out

    @staticmethod
    def value_of(col: ColumnProfile, measure: str) -> float | None:
        """The measure as spec 024 stores it, or None when the profile does not have it."""
        if measure == "null_share":
            return col.null_ratio if col.rows else None
        value = col.mean if measure == "mean" else None
        return float(value) if value is not None and math.isfinite(value) else None

    def evaluate_profile(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        spec.params.pop("measured", None)
        measure, rate = str(spec.params["measure"]), float(spec.params["rate"])
        col = ctx.asset.column(spec.column or "")
        value = self.value_of(col, measure) if col else None
        history = ctx.extra.get("history", {}).get(spec.column or "", {}).get(measure)
        period = (history or {}).get("period")
        readings = [float(v) for v in (history or {}).get("values", [])]
        needed = anomaly.readings_needed(rate, period)
        measured: dict[str, Any] = {"value": value, "readings": len(readings), "readings_needed": needed}
        spec.params["measured"] = measured
        if value is None:
            measured["unjudged"] = "no_value"
        elif history is None or not spec.status.scores:
            measured["unjudged"] = "no_history"  # a proposal, or a scan outside the API
        elif len(readings) < needed:
            measured["unjudged"] = "too_few"
        found = anomaly.threshold(readings, rate, period) if "unjudged" not in measured else None
        if found is None or value is None:
            measured.setdefault("unjudged", "no_interval")
            return 0, 0, []
        if measure.endswith("_share"):
            found = anomaly.within_share(found)
        measured.update(expected=found.expected, low=found.low, high=found.high)
        unusual = found.outside(value)
        shown = f"{self._shown(measure, value)} (expected {self._shown(measure, found.low)} to "
        return 1, int(unusual), [(f"{shown}{self._shown(measure, found.high)})", 1)] if unusual else []

    @staticmethod
    def _shown(measure: str, value: float) -> str:
        return f"{100 * value:.2f} %" if measure.endswith("_share") else f"{value:,.6g}"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        measure = str(spec.params["measure"])
        name = self.MEASURES.get(measure, measure)
        measured = spec.params.get("measured") or {}
        readings, needed = measured.get("readings", 0), measured.get("readings_needed", 0)
        unjudged = measured.get("unjudged")
        if unjudged == "no_value":
            return f"The {name} of {where(spec)} could not be measured in this scan."
        if unjudged == "too_few":
            return (
                f"The {name} of {where(spec)} is not judged yet: that takes {needed} earlier scans, "
                f"and there are {readings}."
            )
        if unjudged == "no_interval":
            return (
                f"The {name} of {where(spec)} could not be judged: the {readings} scans before it "
                f"hold values too large to compute with."
            )
        if unjudged or "low" not in measured:
            return (
                f"The {name} of {where(spec)} is not judged: a verdict takes an approved check and "
                f"{needed} earlier scans."
            )
        value = self._shown(measure, measured["value"])
        low, high = self._shown(measure, measured["low"]), self._shown(measure, measured["high"])
        rate = float(spec.params["rate"])
        verdict = "outside" if k else "within"
        return (
            f"The {name} of {where(spec)} was {value} in this scan, {verdict} the {low} to {high} that "
            f"the {readings} scans before it make ordinary (about one ordinary scan in "
            f"{round(1 / rate)} falls outside)."
        )


class SchemaDrift(Check):
    """Check 24 (spec 028): the table's columns and their types against the ones its baseline
    recorded. A proposed check follows each scan; locked, a later scan reports every column
    that is gone, new or of another type. The order of the columns is not part of it."""

    type = "sah.schema_drift"
    title = "Schema changed"
    max_examples = 50  # every difference is something to act on; a table rarely has more
    dimension = Dimension.CONSISTENCY
    level = "asset"
    kind = "baseline"
    severity = Severity.HIGH
    evaluation = "profile"
    release = "R2"
    next_step = (
        "If the change is intended, approve the new baseline and review the checks of the columns "
        "it touches; otherwise ask the owner of the source what was deployed."
    )

    def generate(self, ctx: Context) -> list[CheckSpec]:
        if not ctx.asset.columns:
            return []
        columns = [{"name": c.name, "type": c.physical_type} for c in ctx.asset.columns]
        return [self.spec(ctx, params={"columns": columns})]

    @staticmethod
    def changes(before: dict[str, str], now: dict[str, str]) -> list[tuple[str, str]]:
        """(kind, description) per column that differs: removed, then retyped, then added, each
        in the order of its table."""
        removed = [
            ("removed", f"removed: {name} ({kind})") for name, kind in before.items() if name not in now
        ]
        retyped = [
            ("retyped", f"type: {name} {kind} → {now[name]}")
            for name, kind in before.items()
            if name in now and now[name] != kind
        ]
        added = [("added", f"added: {name} ({kind})") for name, kind in now.items() if name not in before]
        return [*removed, *retyped, *added]

    def evaluate_profile(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        spec.params.pop("measured", None)
        before = {str(c["name"]): str(c["type"]) for c in spec.params["columns"]}
        now = {c.name: c.physical_type for c in ctx.asset.columns}
        found = self.changes(before, now)
        spec.params["measured"] = {
            kind: sum(1 for k, _d in found if k == kind) for kind in ("removed", "retyped", "added")
        }
        return len(before.keys() | now.keys()), len(found), [(text, 1) for _kind, text in found]

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        if not k:
            return f"The columns of {spec.asset.label} and their types match the baseline ({n:,} columns)."
        measured = spec.params.get("measured") or {}
        words = (("removed", "removed"), ("retyped", "of another type"), ("added", "new"))
        parts = [f"{measured[kind]} {word}" for kind, word in words if measured.get(kind)]
        return (
            f"The schema of {spec.asset.label} changed against its baseline: {', '.join(parts)} "
            f"({k:,} of {n:,} columns)."
        )


FRESH_NAMES = ("_at", "_time", "_date", "_ts", "timestamp", "loaded", "updated", "created")


def feed_column(ctx: Context) -> ColumnProfile | None:
    """The timestamp column that says when rows arrived: named like one, with the newest value
    of the table's candidates. None for a table without such a column."""
    cands = [
        c
        for c in ctx.asset.columns
        if c.role == Role.TIMESTAMP
        and c.max is not None
        and (c.name.lower().endswith(FRESH_NAMES) or c.name.lower() in ("ts", "time", "date"))
    ]
    return max(cands, key=lambda c: str(c.max), default=None)


class Freshness(Check):
    type = "sah.freshness"
    title = "Data not updated"
    dimension = Dimension.CURRENTNESS
    level = "asset"
    kind = "baseline"
    severity = Severity.HIGH
    evaluation = "profile"
    next_step = "Check the scheduler of the load that writes this table."

    def generate(self, ctx: Context) -> list[CheckSpec]:
        newest = feed_column(ctx)
        if newest is None:
            return []
        dt = _iso_dt(newest.max)
        if dt is None:
            return []
        age_h = max(
            0.0, (ctx.scan_time.replace(tzinfo=None) - dt.replace(tzinfo=None)).total_seconds() / 3600
        )
        if age_h > 24 * 365:
            return []  # a historical table, not a feed
        return [self.spec(ctx, column=newest.name, params={"max_age_hours": max(24, math.ceil(2 * age_h))})]

    def evaluate_profile(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        q = ctx.d.ident(spec.column or "")
        newest = ctx.src.query(f"SELECT max({q}) FROM {ctx.rel.full}")[0][0]
        if newest is None:
            return 1, 1, []
        nd = newest if isinstance(newest, datetime) else datetime.fromisoformat(str(newest))
        age_h = (ctx.scan_time.replace(tzinfo=None) - nd.replace(tzinfo=None)).total_seconds() / 3600
        spec.params["age_hours"] = round(age_h, 1)
        return 1, int(age_h > spec.params["max_age_hours"]), [(str(newest), 1)]

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        age = spec.params.get("age_hours")
        state = "older than" if k else "within"
        return (
            f"The newest {spec.column} in {spec.asset.label} is {age} h old, {state} the "
            f"{spec.params['max_age_hours']} h allowed."
        )


class VolumeTrend(Check):
    """Check 29 (spec 029): the rows of the last complete day against the days before it.

    The history is in the table: rows per day of its feed timestamp, read with one query. The
    newest day with rows may still be filling, so the day before it is the one judged, by the
    baseline with a weekly cycle and the conformal interval of spec 025. Reported is a drop: a
    day below the interval and below half of what was expected. A feed that stopped altogether
    is freshness' finding."""

    type = "sah.volume_trend"
    title = "Rows missing for a day"
    dimension = Dimension.CURRENTNESS
    level = "asset"
    kind = "baseline"
    severity = Severity.HIGH
    evaluation = "profile"
    release = "R2"
    next_step = "Check the load of that day: whether it ran, ran in part, or its rows arrive late."
    # Days of history read, at most; a verdict needs `anomaly.readings_needed(rate, WEEK)`.
    DAYS = 56
    WEEK = 7
    # Fewer rows a day than this are too few to tell a short day from chance.
    MIN_DAILY_ROWS = 20
    # Reported from a drop to this share of the expected rows.
    DROP = 0.5

    def generate(self, ctx: Context) -> list[CheckSpec]:
        column = feed_column(ctx)
        first, newest = (_iso_dt(column.min), _iso_dt(column.max)) if column else (None, None)
        if column is None or first is None or newest is None:
            return []
        needed = anomaly.readings_needed(anomaly.DEFAULT_RATE, self.WEEK) + 2
        # Rows of the table, not of the sample: a small sample must not make the check go away.
        # Its oldest and newest value are the sample's too, so a sampled table is not turned
        # away for its span: the query counts the days, and too few of them give no verdict.
        rows = max(ctx.asset.population, column.non_null)
        too_short = not ctx.asset.sampled and (newest - first).days < needed
        if too_short or rows < needed * self.MIN_DAILY_ROWS:
            return []  # not enough days, or rows, for a verdict
        return [self.spec(ctx, column=column.name, params={"rate": anomaly.DEFAULT_RATE, "days": self.DAYS})]

    def daily_sql(self, spec: CheckSpec, ctx: Context, since: datetime, until: datetime) -> str:
        column = ctx.d.ident(spec.column or "")
        day = f"CAST({column} AS DATE)"
        return (
            f"SELECT {day} AS d, count(*) AS n FROM {ctx.rel.full} "
            f"WHERE {column} >= {ctx.d.timestamp(since)} AND {column} < {ctx.d.timestamp(until)} "
            f"GROUP BY {day} ORDER BY d"
        )

    def _settings(self, spec: CheckSpec) -> tuple[int, float]:
        """Days of history and rate of a spec; the defaults where a saved spec lacks them."""
        days, rate = spec.params.get("days"), spec.params.get("rate")
        return (
            int(days) if isinstance(days, int | float) and days >= 1 else self.DAYS,
            float(rate) if isinstance(rate, int | float) and 0 < rate < 1 else anomaly.DEFAULT_RATE,
        )

    def evaluate_profile(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        spec.params.pop("measured", None)
        col = ctx.asset.column(spec.column or "")
        newest = _iso_dt(col.max) if col else None
        if newest is None:
            return 0, 0, []
        days, rate = self._settings(spec)
        # Days after the scan's own day are not a feed's (a date typed wrongly, a delivery date
        # ahead): they are left out, and the window ends at the scan, wherever the profile's
        # newest value lies. The profile's newest value comes from the sample; the query finds
        # the true newest day.
        today = ctx.scan_time.replace(tzinfo=None).date()
        end = min(newest.replace(tzinfo=None).date(), today)
        since = datetime.combine(end - timedelta(days=days + 2), datetime.min.time())
        until = datetime.combine(today + timedelta(days=1), datetime.min.time())
        counts: dict[date, int] = {}
        for d, n in ctx.src.query(self.daily_sql(spec, ctx, since, until)):
            day = (
                d.date()
                if isinstance(d, datetime)
                else d
                if isinstance(d, date)
                else date.fromisoformat(str(d)[:10])
            )
            counts[day] = int(n)
        if len(counts) < 2:
            return 0, 0, []
        judged = max(counts) - timedelta(days=1)
        first = max(min(counts), judged - timedelta(days=days))
        history = [counts.get(first + timedelta(days=i), 0) for i in range((judged - first).days)]
        value = counts.get(judged, 0)
        measured: dict[str, Any] = {"day": judged.isoformat(), "rows": value, "days": len(history)}
        spec.params["measured"] = measured
        found = anomaly.threshold([float(v) for v in history], rate, self.WEEK)
        if found is None or found.expected < self.MIN_DAILY_ROWS:
            return 0, 0, []
        low = max(0.0, found.low)
        measured.update(expected=found.expected, low=low, high=found.high)
        # A day without any row is short whatever the interval: on an uneven feed the interval
        # reaches down to zero, and no count could fall below it.
        short = value <= self.DROP * found.expected and (value < low or value == 0)
        shown = f"{judged.isoformat()}: {value:,} rows (expected {low:,.0f} to {found.high:,.0f})"
        return 1, int(short), [(shown, value)] if short else []

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        measured = spec.params.get("measured") or {}
        label, column = spec.asset.label, spec.column
        if "low" not in measured:
            needed = anomaly.readings_needed(self._settings(spec)[1], self.WEEK)
            return (
                f"The rows per day of {label} (by {column}) are not judged: that takes {needed} days of "
                f"history with about {self.MIN_DAILY_ROWS} rows a day or more."
            )
        rows, low, high = measured["rows"], measured["low"], measured["high"]
        if k:
            return (
                f"{label} has {rows:,} rows for {measured['day']} (by {column}); the {measured['days']} days "
                f"before it make {low:,.0f} to {high:,.0f} ordinary, and about "
                f"{measured['expected']:,.0f} were expected."
            )
        return (
            f"{label} has {rows:,} rows for {measured['day']} (by {column}), no drop against the "
            f"{low:,.0f} to {high:,.0f} that the {measured['days']} days before it make ordinary."
        )


class FunctionalDependency(Check):
    """Check 22 (spec 041): approximate functional dependencies mined from a sample of the
    table and proposed, strongest first; a locked dependency reports the rows that break it.

    Not proposed column by column and left out of the accuracy benchmark (`generated=False`,
    like `sah.custom_sql`): mined proposals are ranked against each other, and the benchmark's
    shop has no single fault of this type to plant — `test_functional_dependency.py` holds the
    planted-dependency tests."""

    type = "sah.functional_dependency"
    title = "Functional dependency broken"
    dimension = Dimension.CONSISTENCY
    level = "asset"
    kind = "baseline"
    severity = Severity.MEDIUM
    evaluation = "sql"
    release = "R3"
    own_query = True
    generated = False
    next_step = (
        "Read the rows of one determinant value that disagree; if the dependency is a rule of "
        "the data, find what writes the other value, otherwise retire the proposal."
    )

    @staticmethod
    def parts(spec: CheckSpec) -> tuple[list[str], str]:
        det = [str(c) for c in spec.params.get("determinant", [])]
        return det, str(spec.params.get("dependent", ""))

    @staticmethod
    def arrow(spec: CheckSpec) -> str:
        det, dep = FunctionalDependency.parts(spec)
        return f"{', '.join(det)} → {dep}"

    def generate(self, ctx: Context) -> list[CheckSpec]:
        columns = functional.dependency_columns(ctx.asset.columns)
        if len(columns) < 2:
            return []
        names = [c.name for c in columns]
        cols = ", ".join(ctx.d.ident(n) for n in names)
        rows = ctx.src.query(
            ctx.rel.query(f"SELECT {cols} FROM {ctx.rel.ref} AS s LIMIT {functional.SAMPLE_ROWS}")
        )
        out: list[CheckSpec] = []
        for cand in functional.discover(names, rows)[: functional.MAX_PROPOSALS]:
            det = list(cand.determinant)
            out.append(
                self.spec(
                    ctx,
                    columns=[*det, cand.dependent],
                    params={
                        "determinant": det,
                        "dependent": cand.dependent,
                        "confidence": round(cand.confidence, 4),
                    },
                )
            )
        return out

    def domain(self, spec: CheckSpec, ctx: Context) -> str:
        det, dep = self.parts(spec)
        cols = [*det, dep]
        return " AND ".join(f"{ctx.q(c)} IS NOT NULL" for c in cols if c) or "TRUE"

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        raise NotImplementedError("counted in a query of its own (own_query)")

    def k_query(self, spec: CheckSpec, ctx: Context) -> str:
        det, dep = self.parts(spec)
        # Every column is projected under an internal alias: a dependent called `total` or `cnt`
        # must not meet the computed columns.
        det_as = self._aliases(det, ctx)
        det_keys = ", ".join(ctx.d.ident(c) for c in det)
        dep_key = ctx.d.ident(dep)
        grouped = (
            f"SELECT {det_as}, {dep_key} AS fd_v, count(*) AS fd_cnt, "
            f"sum(count(*)) OVER (PARTITION BY {det_keys}) AS fd_total "
            f"FROM {ctx.rel.ref} AS s WHERE ({self.domain(spec, ctx)}) "
            f"GROUP BY {det_keys}, {dep_key}"
        )
        ranked = (
            f"SELECT fd_total, fd_cnt, row_number() OVER "
            f"(PARTITION BY {self._det_aliases(len(det))} ORDER BY fd_cnt DESC, "
            f"{ctx.d.as_text('fd_v')} ASC) AS rn "
            f"FROM ({grouped}) AS a"
        )
        return ctx.rel.query(f"SELECT coalesce(sum(fd_total - fd_cnt), 0) FROM ({ranked}) AS b WHERE rn = 1")

    def examples_sql(self, spec: CheckSpec, ctx: Context) -> str | None:
        det, dep = self.parts(spec)
        if not det or not dep:
            return None
        det_as = self._aliases(det, ctx)
        det_keys = ", ".join(ctx.d.ident(c) for c in det)
        dep_key = ctx.d.ident(dep)
        det_text = " || ', ' || ".join(ctx.d.as_text(ctx.q(c)) for c in det)
        value = f"{det_text} || ' → ' || {ctx.d.as_text(ctx.q(dep))}"
        grouped = (
            f"SELECT {det_as}, {dep_key} AS fd_v, {value} AS fd_label, "
            f"{ctx.d.as_text(ctx.q(dep))} AS fd_vt, count(*) AS fd_cnt "
            f"FROM {ctx.rel.ref} AS s WHERE ({self.domain(spec, ctx)}) "
            f"GROUP BY {det_keys}, {dep_key}"
        )
        ranked = (
            f"SELECT fd_label, fd_cnt, row_number() OVER "
            f"(PARTITION BY {self._det_aliases(len(det))} ORDER BY fd_cnt DESC, fd_vt ASC) AS rn "
            f"FROM ({grouped}) AS a"
        )
        return ctx.rel.query(
            f"SELECT fd_label AS v, fd_cnt AS cnt FROM ({ranked}) AS b WHERE rn > 1 "
            f"ORDER BY fd_cnt DESC, fd_label LIMIT 5"
        )

    @staticmethod
    def _aliases(det: list[str], ctx: Context) -> str:
        """The determinant columns projected under `fd_d0`, `fd_d1`, ... (comma-separated)."""
        return ", ".join(f"{ctx.d.ident(c)} AS fd_d{i}" for i, c in enumerate(det))

    @staticmethod
    def _det_aliases(n: int) -> str:
        return ", ".join(f"fd_d{i}" for i in range(n))

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        arrow = self.arrow(spec)
        if not k:
            return f"Every row of {spec.asset.label} carrying {arrow} follows it ({n:,} rows)."
        return f"{k:,} of {n:,} rows of {spec.asset.label} break {arrow} ({pct(k, n)})."


class CustomSql(Check):
    """A rule a person wrote: a condition that is true for a failing row (spec 034, ADR-0018).
    Never generated. The stored text is checked and rendered again at every scan
    (`custom_sql.compile_condition`); the text itself never reaches the source."""

    type = custom_sql.TYPE
    title = "Custom rule"
    dimension = Dimension.VALIDITY
    level = "asset"
    release = "R2"
    row_level = True
    generated = False
    next_step = "Read the failing rows with the query below; whoever wrote the rule knows what it protects."

    def generate(self, ctx: Context) -> list[CheckSpec]:
        return []

    def domain(self, spec: CheckSpec, ctx: Context) -> str:
        return "TRUE"

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        def table(p: Any) -> custom_sql.Table:
            return custom_sql.Table(
                ref=p.ref,
                columns={c.name: c.semantic_type for c in p.columns},
                personal=frozenset(c.name for c in p.columns if europe.is_personal_column(c)),
            )

        tables = {label: table(p) for label, p in ctx.assets.items()}
        mine = table(ctx.asset)
        return custom_sql.compile_condition(str(spec.params.get("sql", "")), ctx.d, mine, tables).sql

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        name = str(spec.params.get("name", ""))[:80]
        return f"{k:,} of {n:,} rows of {spec.asset.label} fail the custom rule “{name}” ({pct(k, n)})."


CATALOGUE: tuple[Check, ...] = (
    NotNull(),
    NotBlank(),
    RowCount(),
    TypeConformance(),
    SemanticFormat(),
    Pattern(),
    AcceptedValues(),
    Length(),
    Whitespace(),
    NonPrinting(),
    Range(),
    Outliers(),
    FutureDates(),
    ImplausibleDates(),
    ForeignKey(),
    ColumnOrder(),
    CasingVariants(),
    Unique(),
    DuplicateRows(),
    NearDuplicates(),
    Freshness(),
    DistributionShift(),
    MetricAnomaly(),
    SchemaDrift(),
    VolumeTrend(),
    FunctionalDependency(),
    CustomSql(),
    *SAP_CHECKS,
    *EU_CHECKS,
)
BY_TYPE: dict[str, Check] = {c.type: c for c in CATALOGUE}
# Checks that count values. On a column of personal data a hand-written one would answer "is
# this value in the table?" through its count, which the masked examples are there to prevent:
# such a check is not imported (spec 033) and not run. `sap.client_consistency`'s `clients`
# form compares a column against a list, the same question as `sah.accepted_values`.
VALUE_CHECKS = frozenset(
    {"sah.accepted_values", "sah.pattern", "sah.distribution_shift", "sap.client_consistency"}
)
LEADING_ZERO = LEADING_ZERO_NUMBER

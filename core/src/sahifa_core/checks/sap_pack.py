"""The SAP rule pack (spec 036, ADR-0014): `sap.*` checks generated only on an asset whose
profile looks like SAP data (`sap.looks_like_sap`). Their tests and sample are separate from
the generic shop (`sap_sample.py`, `test_sap_pack.py`), so the accuracy benchmark of the
generic catalogue does not measure them.
"""

from __future__ import annotations

from typing import Any

from .. import sap
from ..models import AssetProfile, CheckSpec, ColumnProfile, Dimension, LogicalType, Severity
from .base import Check, Context, pct, where


class DatsValid(Check):
    """`CHAR(8)` dates in SAP's `YYYYMMDD` form; `00000000` is "no date", not an invalid one."""

    type = "sap.dats_valid"
    title = "Invalid SAP date (DATS)"
    dimension = Dimension.VALIDITY
    severity = Severity.HIGH
    evaluation = "python"
    release = "R2"
    pack = "sap"
    next_step = "Correct the date at its source; export DATS fields as CHAR(8) YYYYMMDD."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return sap.looks_like_sap(ctx.asset) and sap.is_dats_column(col)

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        # `0` is SAP's "no date" only in a column read as a whole number (`is_dats_column`
        # decides by the same fact); a text column holds `0` as a value of its own.
        return {"numeric": col.logical_type == LogicalType.INTEGER}

    def evaluate_values(
        self, spec: CheckSpec, values: list[tuple[str, int]]
    ) -> tuple[int, int, list[tuple[str, int]]]:
        numeric = bool(spec.params.get("numeric", False))
        dates = [(v, c) for v, c in values if not sap.is_empty_dats(v, numeric=numeric)]
        bad = [(v, c) for v, c in dates if not sap.is_dats_value(v)]
        return sum(c for _, c in dates), sum(c for _, c in bad), sorted(bad, key=lambda x: -x[1])[:5]

    def failing_values(self, spec: CheckSpec, values: list[tuple[str, int]]) -> list[str] | None:
        numeric = bool(spec.params.get("numeric", False))
        return [
            v for v, _c in values if not sap.is_empty_dats(v, numeric=numeric) and not sap.is_dats_value(v)
        ]

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return (
            f"{k:,} of {n:,} date values in {where(spec)} are not valid YYYYMMDD dates "
            f"({pct(k, n)}); 00000000 (no date) counts as empty."
        )


class AlphaConversion(Check):
    """Keys SAP pads with leading zeros to a fixed length (ALPHA conversion) in some rows only."""

    type = "sap.alpha_conversion"
    title = "SAP key not zero-padded (ALPHA)"
    dimension = Dimension.CONSISTENCY
    severity = Severity.HIGH
    release = "R2"
    pack = "sap"
    next_step = (
        "Find the export or load that dropped leading zeros; SAP keys join only when padded "
        "to their full length."
    )

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return (
            sap.looks_like_sap(ctx.asset)
            and col.logical_type == LogicalType.TEXT
            and col.non_null >= 10
            and (col.numeric_like or 0) == col.non_null
            and (col.leading_zero_numbers or 0) > 0
            and (col.max_length or 0) >= 2
            and not sap.is_dats_column(col)
            and self._digits_only(col, ctx)
        )

    def _digits_only(self, col: ColumnProfile, ctx: Context) -> bool:
        """Digits only, as the spec says: `numeric_like` also matches signs, decimal points,
        commas and exponents, and `-3.25` is no ALPHA key."""
        t = ctx.d.as_text(ctx.q(col.name))
        rows = ctx.src.query(
            ctx.rel.query(
                f"SELECT {ctx.d.sum_case(ctx.d.regex_full(f'trim({t})', '[0-9]+'))} "
                f"FROM {ctx.rel.ref} AS s WHERE {t} IS NOT NULL"
            )
        )
        return bool(rows) and int(rows[0][0] or 0) == col.non_null

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        # The width is the most frequent length over ALL rows, not over the 20 shown top values:
        # with >20 distinct values the shown top is exactly the repeated (here unpadded) ones.
        # Measured after trim, as the domain and fail() do: the SAP GUI pads ALPHA keys with spaces.
        t = ctx.d.as_text(ctx.q(col.name))
        trimmed = f"trim({t})"
        rows = ctx.src.query(
            ctx.rel.query(
                f"SELECT length({trimmed}) AS l, count(*) AS n FROM {ctx.rel.ref} AS s "
                f"WHERE {t} IS NOT NULL GROUP BY length({trimmed}) ORDER BY n DESC, l DESC LIMIT 1"
            )
        )
        width = int(rows[0][0]) if rows and rows[0][0] is not None else int(col.max_length or 0)
        # The check applies from 2 characters; a contract refuses a width below that.
        return {"width": max(2, width)}

    def domain(self, spec: CheckSpec, ctx: Context) -> str:
        # The values, not the column type, decide: a saved check also skips `-3.25` or `1e5`.
        t = ctx.d.as_text(ctx.q(spec.column or ""))
        return f"{t} IS NOT NULL AND {ctx.d.regex_full(f'trim({t})', '[0-9]+')}"

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        t = ctx.d.as_text(ctx.q(spec.column or ""))
        trimmed = f"trim({t})"
        return f"length({trimmed}) <> {int(spec.params['width'])} AND ltrim({trimmed}, '0') <> ''"

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        width = int(spec.params["width"])
        return (
            f"{k:,} of {n:,} rows in {where(spec)} are not zero-padded to {width} characters ({pct(k, n)})."
        )


def _code_fail(
    spec: CheckSpec, ctx: Context, codes: frozenset[str], table: str, table_columns: tuple[str, ...]
) -> str:
    """The SQL for a key column that must hold one of `codes`, or a code of `table` when the
    source has that table (`TCURC`, `T006`)."""
    column = spec.columns[1]
    text = ctx.d.as_text(ctx.q(column))
    shown = f"upper(trim({text}))"
    missing = f"{shown} NOT IN {ctx.d.literal_list(sorted(codes))}"
    found = sap.reference_table(ctx.assets, table, table_columns)
    if found is not None:
        asset, col = found
        other = f"upper(trim({ctx.d.as_text(f't.{ctx.d.ident(col.name)}')}))"
        missing = (
            f"({missing} AND NOT EXISTS (SELECT 1 FROM {ctx.src.full_ref(asset.ref)} AS t "
            f"WHERE {other} = {shown}))"
        )
    return f"({text} IS NULL OR trim({text}) = '' OR {missing})"


class _ReferenceCheck(Check):
    """A non-zero measure and the key column that qualifies it (currency, unit)."""

    release = "R2"
    pack = "sap"
    own_query = True
    codes: frozenset[str]
    table: str
    table_columns: tuple[str, ...]
    #: The key column taken when the asset has several (`WAERS` for currencies, `MEINS` for units).
    preferred_key: str

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return False

    def _measure(self, col: ColumnProfile) -> bool:
        raise NotImplementedError

    def _key(self, name: str) -> bool:
        raise NotImplementedError

    def generate(self, ctx: Context) -> list[CheckSpec]:
        if not sap.looks_like_sap(ctx.asset):
            return []
        keys = [c for c in ctx.asset.columns if self._key(c.name)]
        # One key column qualifies every measure of the asset: the preferred key where the
        # asset has it, else the first key column in column order (spec 036).
        key = next((c for c in keys if c.name.upper() == self.preferred_key), keys[0] if keys else None)
        if key is None:
            return []
        return [self.spec(ctx, columns=[c.name, key.name]) for c in ctx.asset.columns if self._measure(c)]

    def domain(self, spec: CheckSpec, ctx: Context) -> str:
        measure = ctx.q(spec.columns[0])
        return f"{measure} IS NOT NULL AND {measure} <> 0"

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        return _code_fail(spec, ctx, self.codes, self.table, self.table_columns)

    def example_value(self, spec: CheckSpec, ctx: Context) -> str | None:
        return f"coalesce({ctx.d.as_text(ctx.q(spec.columns[1]))}, '')"


class CurrencyReference(_ReferenceCheck):
    type = "sap.currency_reference"
    title = "Amount without a currency key"
    dimension = Dimension.CONSISTENCY
    severity = Severity.HIGH
    codes = sap.CURRENCIES
    table = "TCURC"
    table_columns = ("WAERS",)
    preferred_key = "WAERS"
    next_step = (
        "Fill the currency key for every amount (keys from TCURC); an amount without one cannot be compared."
    )

    def _measure(self, col: ColumnProfile) -> bool:
        return sap.is_amount_column(col)

    def _key(self, name: str) -> bool:
        return sap.is_currency_key(name)

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        amount, currency = spec.columns
        return (
            f"{k:,} of {n:,} non-zero values of {spec.asset.label}.{amount} have no valid "
            f"currency key in {currency} ({pct(k, n)})."
        )


class UnitReference(_ReferenceCheck):
    type = "sap.unit_reference"
    title = "Quantity without a unit of measure"
    dimension = Dimension.CONSISTENCY
    severity = Severity.HIGH
    codes = sap.SAP_UNITS
    table = "T006"
    table_columns = ("MSEHI", "MEINS")
    preferred_key = "MEINS"
    next_step = (
        "Fill the unit of measure for every quantity (units from T006); a quantity without "
        "one cannot be compared."
    )

    def _measure(self, col: ColumnProfile) -> bool:
        return sap.is_quantity_column(col)

    def _key(self, name: str) -> bool:
        return sap.is_unit_key(name)

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        quantity, unit = spec.columns
        return (
            f"{k:,} of {n:,} non-zero values of {spec.asset.label}.{quantity} have no valid "
            f"unit of measure in {unit} ({pct(k, n)})."
        )


class ClientConsistency(Check):
    """Rows belong to the expected client(s), and SAP key references match within the same
    client (`MANDT`). Two forms of spec: `{"clients": [...]}` on the client column, and
    `{"parent", "parent_column"}` on a key column whose parent asset holds `MANDT` too.
    The parent is a name-based SAP guess and is kept only when 90 % of the references match
    (dictionary-driven inference from `DD03L`/`DD08L` is a later story)."""

    type = "sap.client_consistency"
    title = "Cross-client data (MANDT)"
    dimension = Dimension.CONSISTENCY
    severity = Severity.HIGH
    release = "R2"
    pack = "sap"
    own_query = True
    next_step = "Load and join within one client; a key of another client does not belong in this extract."

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return False

    def generate(self, ctx: Context) -> list[CheckSpec]:
        if not sap.looks_like_sap(ctx.asset):
            return []
        out: list[CheckSpec] = []
        mandt = sap.mandt_column(ctx.asset)
        if mandt is not None and mandt.non_null >= 10 and mandt.top and not mandt.top_truncated:
            total = mandt.non_null  # a tenth of the rows, not of the 20 shown top values
            clients = sorted(
                v.value for v in mandt.top if v.value is not None and not v.masked and v.count >= 0.1 * total
            )
            if clients:
                out.append(self.spec(ctx, column=mandt.name, params={"clients": clients}))
        if mandt is None:
            return out
        for col in ctx.asset.columns:
            if col.non_null == 0:
                continue
            found = sap.key_parent(ctx.asset, col.name, ctx.assets)
            if found is None:
                continue
            parent, parent_col = found
            out.append(
                self.spec(
                    ctx,
                    column=col.name,
                    params={"parent": parent.ref.label, "parent_column": parent_col.name},
                )
            )
        return out

    def domain(self, spec: CheckSpec, ctx: Context) -> str:
        if "clients" in spec.params:
            return f"{ctx.q(spec.column or '')} IS NOT NULL"
        t = ctx.d.as_text(ctx.q(spec.column or ""))
        return f"{t} IS NOT NULL AND trim({t}) <> '' AND ltrim(trim({t}), '0') <> ''"

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        if "clients" in spec.params:
            t = ctx.d.as_text(ctx.q(spec.column or ""))
            return f"{t} NOT IN {ctx.d.literal_list(spec.params['clients'])}"
        parent: AssetProfile = ctx.assets[spec.params["parent"]]
        mine, theirs = sap.mandt_column(ctx.asset), sap.mandt_column(parent)
        assert mine is not None and theirs is not None
        pk = ctx.d.as_text(f"p.{ctx.d.ident(spec.params['parent_column'])}")
        fk = ctx.d.as_text(ctx.q(spec.column or ""))
        pm = ctx.d.as_text(f"p.{ctx.d.ident(theirs.name)}")
        cm = ctx.d.as_text(ctx.q(mine.name))
        return (
            f"NOT EXISTS (SELECT 1 FROM {ctx.src.full_ref(parent.ref)} AS p "
            f"WHERE trim({pk}) = trim({fk}) AND {pm} = {cm})"
        )

    def accept(self, spec: CheckSpec, n: int, k: int) -> bool:
        if "clients" in spec.params:
            return True
        # A name-based reference is kept only when most values are found: heuristics are mostly
        # noise, a 90 % match is evidence the guess is right (as for an inferred foreign key).
        return n > 0 and (n - k) / n >= 0.9

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        if "clients" in spec.params:
            clients = ", ".join(str(c) for c in spec.params["clients"])
            return (
                f"{k:,} of {n:,} rows of {spec.asset.label} belong to a client outside "
                f"{{{clients}}} ({pct(k, n)})."
            )
        return (
            f"{k:,} of {n:,} references in {where(spec)} are not found in "
            f"{spec.params['parent']}.{spec.params['parent_column']} within the same client "
            f"(MANDT) ({pct(k, n)})."
        )


SAP_CHECKS: tuple[Check, ...] = (
    DatsValid(),
    AlphaConversion(),
    CurrencyReference(),
    UnitReference(),
    ClientConsistency(),
)

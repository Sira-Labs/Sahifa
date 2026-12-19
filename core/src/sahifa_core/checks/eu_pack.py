"""The European rule pack (spec 037, ADR-0019): `eu.*` checks.

Three rule checks on columns that name a European postcode, a VAT identification number or a
national identification number. A value is judged by the rules of its country: a postcode by
its country's format and range, a VAT number by its format and — where the country's number
has one — its check digit. The evidence rule for the two check-digit checks: a column is
treated as numbers of that kind only when at least four in five of its values pass (`accept`);
the generic `sah.semantic_format` still reports a column whose format is wrong.

The checks run on their own sample (`europe_sample.py`, `test_eu_pack.py`); the accuracy
benchmark and the shop's tests cover the generic catalogue (`pack is None`).
"""

from __future__ import annotations

from typing import Any

from .. import europe
from ..models import CheckSpec, ColumnProfile, Dimension, Severity
from .base import Check, Context, pct, where


class _ValueCheck(Check):
    """A check that judges each of a column's values in Python."""

    release = "R2"
    pack = "eu"
    evaluation = "python"

    def valid(self, spec: CheckSpec, value: str) -> bool:
        raise NotImplementedError

    def evaluate_values(
        self, spec: CheckSpec, values: list[tuple[str, int]]
    ) -> tuple[int, int, list[tuple[str, int]]]:
        evaluated = [(v, c) for v, c in values if v.strip()]
        bad = [(v, c) for v, c in evaluated if not self.valid(spec, v)]
        return sum(c for _, c in evaluated), sum(c for _, c in bad), sorted(bad, key=lambda x: -x[1])[:5]

    def failing_values(self, spec: CheckSpec, values: list[tuple[str, int]]) -> list[str] | None:
        return [v for v, _c in values if v.strip() and not self.valid(spec, v)]


class VatId(_ValueCheck):
    """VAT identification numbers per country: format and, where it has one, the check digit."""

    type = "eu.vat_id"
    title = "Invalid VAT identification number"
    dimension = Dimension.VALIDITY
    severity = Severity.HIGH
    personal = True
    next_step = (
        "Correct the number at its source: a VAT ID with a wrong check digit does not match "
        "the country's register and blocks an invoice."
    )

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return europe.is_vat_column(col)

    def valid(self, spec: CheckSpec, value: str) -> bool:
        return europe.vat_ok(value)

    def accept(self, spec: CheckSpec, n: int, k: int) -> bool:
        # A name says "vat", the values say otherwise when most of them do not pass: a column of
        # digits that only has the format is not a list of VAT numbers (ADR-0019).
        return n > 0 and (n - k) / n >= europe.KEEP_SHARE

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return (
            f"{k:,} of {n:,} values in {where(spec)} are not valid VAT identification numbers ({pct(k, n)})."
        )


class Postcode(_ValueCheck):
    """Postcodes of one country: format and range, from the country named by the column name,
    the inferred type (`postcode_de`) or the asset's country column."""

    type = "eu.postcode"
    title = "Invalid postcode"
    dimension = Dimension.VALIDITY
    severity = Severity.MEDIUM
    next_step = (
        "Correct the postcode at its source; a postcode of another country or shape breaks "
        "address matching and delivery."
    )

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return (
            europe.is_postcode_column(col)
            and europe.postcode_country(col, ctx.asset) is not None
            and europe.postcode_column_holds_postcodes(col, ctx.grouped(col.name))
        )

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        return {"country": europe.postcode_country(col, ctx.asset)}

    def valid(self, spec: CheckSpec, value: str) -> bool:
        return europe.postcode_ok(str(spec.params.get("country", "")), value)

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        fmt = europe.POSTCODES.get(str(spec.params.get("country", "")))
        label = fmt.label if fmt is not None else "postcode"
        return f"{k:,} of {n:,} values in {where(spec)} are not a valid {label} ({pct(k, n)})."


class NationalId(_ValueCheck):
    """National identification numbers whose check digit is published (ADR-0019). The values
    are personal data: examples are masked like those of a personal semantic type."""

    type = "eu.national_id"
    title = "Invalid national identification number"
    dimension = Dimension.VALIDITY
    severity = Severity.HIGH
    personal = True
    next_step = (
        "Correct the number at its source; a typo in its check digit makes it unusable to match a person."
    )

    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return europe.national_id_kind(col) is not None

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        return {"kind": europe.national_id_kind(col)}

    def valid(self, spec: CheckSpec, value: str) -> bool:
        return europe.national_id_ok(str(spec.params.get("kind", "")), value)

    def accept(self, spec: CheckSpec, n: int, k: int) -> bool:
        return n > 0 and (n - k) / n >= europe.KEEP_SHARE

    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        entry = europe.NATIONAL_IDS.get(str(spec.params.get("kind", "")))
        label = entry.label if entry is not None else "national identification number"
        return f"{k:,} of {n:,} values in {where(spec)} are not a valid {label} ({pct(k, n)})."


EU_CHECKS: tuple[Check, ...] = (Postcode(), VatId(), NationalId())

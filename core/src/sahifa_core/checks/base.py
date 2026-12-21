"""The check contract (docs/checks/00-check-specification.md)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Literal

from ..connectors.base import Connector, Relation
from ..models import AssetProfile, CheckSpec, CheckStatus, ColumnProfile, Dimension, Severity
from ..sql import Dialect

#: At most this many distinct values a grouped query returns (a check's evaluation and the
#: pack's evidence gate read the same observations).
MAX_GROUPS = 50_000

Evaluation = Literal["sql", "python", "profile", "records"]


@dataclass
class Context:
    """What a check may look at while generating and evaluating; no I/O beyond `src` queries."""

    asset: AssetProfile
    assets: dict[str, AssetProfile]
    src: Connector
    rel: Relation
    scan_time: datetime
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def d(self) -> Dialect:
        return self.src.dialect

    def q(self, column: str) -> str:
        return f"s.{self.d.ident(column)}"

    def grouped(self, column: str) -> list[tuple[str, int]]:
        """The column's non-null values with their counts, most frequent first, at most
        `MAX_GROUPS` distinct values; memoised in `extra` so a gate and the check's own
        evaluation share one query."""
        cache: dict[str, list[tuple[str, int]]] = self.extra.setdefault("grouped", {})
        if column not in cache:
            q = self.q(column)
            t = self.d.as_text(q)
            rows = self.src.query(
                self.rel.query(
                    f"SELECT {t} AS v, count(*) AS n FROM {self.rel.ref} AS s WHERE {q} IS NOT NULL "
                    f"GROUP BY {t} ORDER BY n DESC, v LIMIT {MAX_GROUPS}"
                )
            )
            cache[column] = [(str(v), int(n)) for v, n in rows]
        return cache[column]


class Check:
    """Base class: one check type of the catalogue."""

    type: ClassVar[str]
    title: ClassVar[str]
    dimension: ClassVar[Dimension]
    level: ClassVar[Literal["column", "asset"]] = "column"
    kind: ClassVar[Literal["rule", "baseline"]] = "rule"
    severity: ClassVar[Severity] = Severity.MEDIUM
    evaluation: ClassVar[Evaluation] = "sql"
    next_step: ClassVar[str] = ""
    release: ClassVar[str] = "R1"
    # Which rule pack generates it: None for the generic catalogue, "sap" for the SAP pack
    # (spec 036), "eu" for the European pack (spec 037). The accuracy benchmark and the shop's
    # fault tests cover the generic pack.
    pack: ClassVar[str | None] = None
    # The check's own values are personal data, whatever the column's inferred type says (a
    # national identification number has no semantic type): its examples are masked.
    personal: ClassVar[bool] = False
    # Examples kept per result. More where an example is a difference to act on, not a sample.
    max_examples: ClassVar[int] = 5
    # Judges by what earlier scans measured; a scan without that history has nothing to find.
    needs_history: ClassVar[bool] = False
    # False for a check only a person writes (`sah.custom_sql`): no scan proposes one, so the
    # benchmark of generated checks has no fault to plant for it.
    generated: ClassVar[bool] = True
    # Tests each row although it belongs to no column: a sample's count is scaled to the table.
    row_level: ClassVar[bool] = False

    # -- generation -------------------------------------------------------------------------
    def applies(self, col: ColumnProfile, ctx: Context) -> bool:
        return False

    def params(self, col: ColumnProfile, ctx: Context) -> dict[str, Any]:
        return {}

    def generate(self, ctx: Context) -> list[CheckSpec]:
        out = []
        if self.level == "column":
            for col in ctx.asset.columns:
                if self.applies(col, ctx):
                    out.append(
                        self.spec(
                            ctx,
                            column=col.name,
                            params=self.params(col, ctx),
                            severity=self.severity_for(col),
                            tolerance=self.tolerance_for(col),
                        )
                    )
        return out

    def severity_for(self, col: ColumnProfile | None) -> Severity:
        return self.severity

    def tolerance_for(self, col: ColumnProfile | None) -> float:
        return 0.0

    def spec(
        self,
        ctx: Context,
        *,
        column: str | None = None,
        columns: list[str] | None = None,
        params: dict[str, Any] | None = None,
        severity: Severity | None = None,
        tolerance: float = 0.0,
        origin: str = "generated",
    ) -> CheckSpec:
        target = column or ",".join(columns or [])
        return CheckSpec(
            id=f"{self.type}:{ctx.asset.ref.label}:{target}",
            type=self.type,
            asset=ctx.asset.ref,
            column=column,
            columns=columns or [],
            params=params or {},
            dimension=self.dimension,
            severity=severity or self.severity,
            kind=self.kind,
            status=CheckStatus.ACTIVE if self.kind == "rule" else CheckStatus.PROPOSED,
            max_fail_ratio=tolerance,
            origin=origin,  # type: ignore[arg-type]
        )

    # -- SQL evaluation ---------------------------------------------------------------------
    def domain(self, spec: CheckSpec, ctx: Context) -> str:
        """Rows the check applies to (n); default: the column is not null."""
        return f"{ctx.q(spec.column)} IS NOT NULL" if spec.column else "TRUE"

    def fail(self, spec: CheckSpec, ctx: Context) -> str:
        raise NotImplementedError

    def n_expr(self, spec: CheckSpec, ctx: Context) -> str:
        return ctx.d.sum_case(self.domain(spec, ctx))

    def k_expr(self, spec: CheckSpec, ctx: Context) -> str:
        return ctx.d.sum_case(f"({self.domain(spec, ctx)}) AND ({self.fail(spec, ctx)})")

    # A check whose failure test is a subquery counts its failures in a query of its own, where
    # the subquery sits in WHERE and the database can turn it into a join; in the batched
    # aggregate it would run once per row.
    own_query = False

    def k_query(self, spec: CheckSpec, ctx: Context) -> str:
        where = f"({self.domain(spec, ctx)}) AND ({self.fail(spec, ctx)})"
        return ctx.rel.query(f"SELECT count(*) FROM {ctx.rel.ref} AS s WHERE {where}")

    def example_value(self, spec: CheckSpec, ctx: Context) -> str | None:
        return ctx.d.as_text(ctx.q(spec.column)) if spec.column else None

    def examples_sql(self, spec: CheckSpec, ctx: Context) -> str | None:
        value = self.example_value(spec, ctx)
        if value is None:
            return None
        return ctx.rel.query(
            f"SELECT {value} AS v, count(*) AS n FROM {ctx.rel.ref} AS s "
            f"WHERE ({self.domain(spec, ctx)}) AND ({self.fail(spec, ctx)}) GROUP BY {value} "
            f"ORDER BY n DESC, v LIMIT 5"
        )

    # -- Python and profile evaluation -------------------------------------------------------
    def evaluate_values(
        self, spec: CheckSpec, values: list[tuple[str, int]]
    ) -> tuple[int, int, list[tuple[str, int]]]:
        raise NotImplementedError

    def failing_values(self, spec: CheckSpec, values: list[tuple[str, int]]) -> list[str] | None:
        """For a check evaluated on grouped values: the values that fail, most frequent first,
        so that their rows can be found again (spec 030). None when the check cannot say."""
        return None

    def evaluate_profile(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        raise NotImplementedError

    def evaluate_records(self, spec: CheckSpec, ctx: Context) -> tuple[int, int, list[tuple[str, int]]]:
        """For a check evaluated on the sample's rows as records (spec 042): the rows it read,
        the rows that fail and the examples it found itself. Only such a check overrides it."""
        raise NotImplementedError

    def records_sql(self, spec: CheckSpec, ctx: Context) -> str | None:
        """For a record check: the query that read the rows it compared, kept in the finding's
        `sql` (spec 042). None when the check has no read query of its own."""
        return None

    def accept(self, spec: CheckSpec, n: int, k: int) -> bool:
        """Keep the result? Candidates (inferred foreign keys) are dropped when the evidence is weak."""
        return True

    # -- explanation ------------------------------------------------------------------------
    def summary(self, spec: CheckSpec, n: int, k: int) -> str:
        return f"{k:,} of {n:,} rows fail {self.title.lower()} in {where(spec)} ({pct(k, n)})."

    def summary_for(self, spec: CheckSpec, n: int, k: int, ctx: Context) -> str:
        """The summary a result carries: `summary`, unless the check's wording depends on what
        the scan measured of the asset (spec 042: exact or modelled linkage)."""
        return self.summary(spec, n, k)


def where(spec: CheckSpec) -> str:
    target = spec.column or ", ".join(spec.columns)
    return f"{spec.asset.label}.{target}" if target else spec.asset.label


def pct(k: int, n: int) -> str:
    if n == 0:
        return "0 %"
    v = 100 * k / n
    return f"{v:.2f} %" if v < 1 else f"{v:.1f} %"

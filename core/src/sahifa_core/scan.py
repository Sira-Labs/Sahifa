"""One scan of a source (spec 003): discover → sample → profile → check → score → report."""

from __future__ import annotations

import contextlib
import logging
import queue
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeVar

from . import sap, semantics
from .checks import BY_TYPE, CATALOGUE, VALUE_CHECKS, Check, Context
from .checks.base import MAX_GROUPS, pct
from .checks.lifecycle import KEPT_ORIGINS, keeps_saved, reconcile
from .connectors import Connector, Relation, open_source
from .custom_sql import TYPE as CUSTOM_SQL
from .custom_sql import PersonalColumnError
from .errors import SahifaError, UnsafeValueError, UsageError
from .explain import Cluster, Segment, clearest, cluster
from .lineage import LineageError, parse_view
from .models import (
    AssetLineage,
    AssetProfile,
    AssetRef,
    AssetReport,
    CheckResult,
    CheckSpec,
    ColumnReport,
    Dimension,
    Explanation,
    Finding,
    HealthItem,
    LogicalType,
    Role,
    ScanOptionsModel,
    ScanReport,
    ScanStats,
    SourceInfo,
    UnevaluatedCheck,
    ValueCount,
)
from .profile import mask_personal, profile_asset
from .score import (
    ROLE_WEIGHT,
    Estimate,
    asset_weight,
    check_interval,
    product,
    to_score,
    variance_of,
    weighted_mean,
)

log = logging.getLogger("sahifa_core.scan")
T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True)
class ScanOptions:
    sample_rows: int = 100_000
    seed: int = 42
    assets: tuple[str, ...] | None = None
    memory_limit: str = "1GB"
    statement_timeout_s: int = 60
    # Assets scanned at once, each on its own read-only session (spec 013). Postgres only: a
    # DuckDB source keeps its samples as temporary tables of one connection and parallelises
    # each query itself.
    workers: int = 2
    # Record what the source's login may do (spec 021); off for uploads, Sahifa's own copies.
    access: bool = True
    # The time the scan measures against (dates in the future, freshness) and reports as its
    # start; the clock when unset. Tests pin it, so data written for a fixed day never expires.
    now: datetime | None = None


@dataclass
class _Scanned:
    """What phase one keeps of an asset: its profile and, unless it failed, its sample."""

    profile: AssetProfile
    relation: Relation | None = None


@dataclass
class _Evaluated:
    report: AssetReport
    dims: dict[Dimension, Estimate] | None
    results: list[CheckResult]
    specs: list[CheckSpec]


class _Pool:
    """The scan's source sessions: the first one opened by the caller, `workers - 1` more for a
    Postgres source. Each task borrows one, so no session is used by two threads at once."""

    def __init__(self, first: Connector, extra: list[Connector]) -> None:
        self.all = [first, *extra]
        self.free: queue.Queue[Connector] = queue.Queue()
        for c in self.all:
            self.free.put(c)

    def map(self, fn: Callable[[Connector, T], R], items: list[T]) -> list[R]:
        """`fn(session, item)` for every item, on as many sessions as there are, in order."""

        def run(item: T) -> R:
            con = self.free.get()
            try:
                return fn(con, item)
            finally:
                self.free.put(con)

        if len(self.all) == 1:
            return [run(i) for i in items]
        with ThreadPoolExecutor(max_workers=len(self.all), thread_name_prefix="sahifa-scan") as ex:
            return list(ex.map(run, items))

    @property
    def queries(self) -> int:
        return sum(c.queries for c in self.all)


def run_scan(
    source: str | list[str],
    options: ScanOptions | None = None,
    *,
    scan_id: str | None = None,
    names: dict[str, str] | None = None,
    saved: Mapping[str, list[CheckSpec]] | None = None,
    history: Mapping[str, Mapping[str, Any]] | None = None,
) -> ScanReport:
    """Assess every asset of `source` and return the report. Raises `SahifaError` when the
    source cannot be opened; a failing asset is recorded in the report and the scan goes on.

    `saved` holds the stored checks per asset label (spec 007); they are reconciled with the
    generated ones. Without it every check is generated afresh.

    `history` holds, per asset label, column and measure, what earlier scans measured (spec
    027): `{"period": int | None, "values": [readings, oldest first]}`. The anomaly check
    judges this scan's measures by it; without it that check judges nothing.

    Phase one profiles every asset; phase two evaluates the checks, which may look at other
    assets' profiles (foreign keys). Each phase runs on `options.workers` sessions (spec 013);
    the report is the same whatever their number."""
    options = options or ScanOptions()
    scan_id = scan_id or str(uuid.uuid4())
    started = (options.now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    t0 = time.monotonic()

    def connect(worker: int) -> Connector:
        return open_source(
            source,
            names=names,
            memory_limit=options.memory_limit,
            statement_timeout_s=options.statement_timeout_s,
            application_name=f"sahifa/{scan_id}" + (f"/{worker}" if worker else ""),
        )

    with connect(0) as src:
        extra: list[Connector] = []
        try:
            # One at a time inside the guard, so a failing connect closes the ones already open.
            if src.kind == "postgres":
                for i in range(1, max(1, options.workers)):
                    extra.append(connect(i))
            pool = _Pool(src, extra)
            access = src.access_report() if options.access else None
            refs = src.list_assets()
            if options.assets:
                wanted = set(options.assets)
                refs = [r for r in refs if r.label in wanted or r.name in wanted]

            def scan_one(con: Connector, ref: AssetRef) -> _Scanned:
                t = time.monotonic()
                before = con.queries
                try:
                    info = con.describe(ref)
                    population, exact = con.count_rows(ref, info)
                    rel = con.sample(ref, options.sample_rows, options.seed, population)
                    out = _Scanned(profile_asset(con, info, rel, population, exact, started), rel)
                except SahifaError as e:
                    log.warning("asset.failed %s: %s", ref.label, e)
                    out = _Scanned(AssetProfile(ref=ref, error=str(e)))
                _timing[ref.label] = [time.monotonic() - t, con.queries - before]
                return out

            _timing: dict[str, list[float]] = {}
            scanned = dict(zip((r.label for r in refs), pool.map(scan_one, refs), strict=True))
            profiles = {label: s.profile for label, s in scanned.items()}

            def evaluate_one(con: Connector, label: str) -> _Evaluated:
                t = time.monotonic()
                before = con.queries
                prof, rel = profiles[label], scanned[label].relation
                if prof.error or rel is None:
                    report = AssetReport(
                        ref=prof.ref,
                        population=0,
                        population_exact=False,
                        sample_rows=0,
                        sampled=False,
                        score=to_score({}),
                        error=prof.error,
                    )
                    return _Evaluated(report, None, [], [])
                ctx = Context(
                    asset=prof,
                    assets=profiles,
                    src=con,
                    rel=rel,
                    scan_time=started,
                    extra={"history": (history or {}).get(label, {})},
                )
                try:
                    evaluation = evaluate_asset(ctx, (saved or {}).get(label))
                except SahifaError as e:
                    log.warning("asset.checks_failed %s: %s", label, e)
                    prof.error = str(e)
                    evaluation = AssetEvaluation()
                    # Which of the columns are personal is a result of the checks, so a failed
                    # evaluation cannot say: withhold the value-bearing part of the whole profile.
                    mask_personal(prof, {p.name for p in prof.columns})
                finally:
                    con.release(rel)
                if evaluation.personal_columns:
                    # After every check of the asset (the pack reads `top` to classify the
                    # column); before the report is built from the profile.
                    mask_personal(prof, evaluation.personal_columns)
                report, dims = asset_report(prof, evaluation.results)
                report.unevaluated = evaluation.unevaluated
                # A table whose checks could not run says so; it is not a table without faults.
                report.error = prof.error
                seconds, queries = _timing[label]
                seconds += time.monotonic() - t
                queries += con.queries - before
                _timing[label] = [seconds, queries]
                report.duration_s, report.queries = round(seconds, 3), int(queries)
                log.info("asset.scanned %s: %.2f s, %d queries", label, seconds, queries)
                return _Evaluated(report, dims, evaluation.results, evaluation.specs)

            evaluated = pool.map(evaluate_one, list(profiles))
            # Spec 044: the SQL of every view, read on the first connection before it closes.
            lineage = view_lineage(src, [p.ref for p in profiles.values()], profiles)
        finally:
            for con in extra:
                con.close()
        assets = [e.report for e in evaluated]
        asset_dims = [(e.report, e.dims) for e in evaluated if e.dims is not None]
        results_all = [r for e in evaluated for r in e.results]
        specs_all = [s for e in evaluated for s in e.specs]
        per_asset = [int(q) for _s, q in _timing.values()]
        stats = ScanStats(
            assets=len(profiles),
            assets_failed=sum(1 for p in profiles.values() if p.error),
            columns=sum(len(p.columns) for p in profiles.values()),
            checks_active=sum(1 for r in results_all if r.spec.status.scores),
            checks_proposed=sum(1 for r in results_all if not r.spec.status.scores),
            queries=pool.queries,
            queries_per_asset_max=max(per_asset, default=0),
            queries_per_asset_mean=round(sum(per_asset) / len(per_asset), 1) if per_asset else 0.0,
            workers=len(pool.all),
        )
        kind, label = src.kind, src.label

    store_dims = store_dimensions(asset_dims)
    findings = sorted(
        (finding_of(r) for r in results_all if is_finding(r)),
        key=lambda f: (list(SEVERITY_ORDER).index(f.severity), f.ratio),
    )
    stats.duration_s = round(time.monotonic() - t0, 2)
    log.info("scan.stats %s", stats.model_dump_json())
    return ScanReport(
        scan_id=scan_id,
        started_at=started,
        finished_at=datetime.now(UTC).replace(microsecond=0),
        source=SourceInfo(kind=kind, label=label),
        options=ScanOptionsModel(sample_rows=options.sample_rows, seed=options.seed),
        score=to_score(store_dims),
        assets=assets,
        findings=findings,
        health=health_items(list(profiles.values()), kind),
        proposed=[r for r in results_all if not r.spec.status.scores],
        checks=specs_all,
        stats=stats,
        source_access=access,
        lineage=lineage,
    )


def view_lineage(
    src: Connector, refs: list[AssetRef], profiles: Mapping[str, AssetProfile]
) -> list[AssetLineage]:
    """Column lineage of every view of the scan (spec 044).

    A view whose definition cannot be read or parsed is recorded with `error` and no edges;
    nothing here fails the scan. Tables the scan profiled are `known`, so `*` expands to
    their columns."""
    known = {
        label: [c.name for c in profile.columns] for label, profile in profiles.items() if not profile.error
    }
    out: list[AssetLineage] = []
    for ref in refs:
        if ref.kind != "view":
            continue
        try:
            sql = src.view_definition(ref)
        except SahifaError as e:
            out.append(AssetLineage(asset=ref, source="view", error=str(e)[:300]))
            continue
        if not sql:
            out.append(AssetLineage(asset=ref, source="view", error="the source gave no view definition"))
            continue
        profile = profiles.get(ref.label)
        columns = [c.name for c in profile.columns] if profile is not None and not profile.error else None
        try:
            out.append(parse_view(ref, sql, dialect=src.dialect.sqlglot_name, columns=columns, known=known))
        except LineageError as e:
            out.append(AssetLineage(asset=ref, source="view", error=str(e)[:300]))
    return out


SEVERITY_ORDER = ("critical", "high", "medium", "low")
# Spec 013: example queries per asset; failing checks past this many get none.
EXAMPLES_PER_ASSET = 10


@dataclass
class AssetEvaluation:
    """What `evaluate_asset` found for one asset."""

    # The reconciled specs as they were before evaluation (the API persists these).
    specs: list[CheckSpec] = field(default_factory=list)
    results: list[CheckResult] = field(default_factory=list)
    unevaluated: list[UnevaluatedCheck] = field(default_factory=list)
    # Names of columns that are personal data; their profile is masked.
    personal_columns: set[str] = field(default_factory=set)


def missing_reason(
    s: CheckSpec, ctx: Context, personal_columns: set[str] | frozenset[str] = frozenset()
) -> str | None:
    """Why a (saved) check cannot run against this asset now, or None when it can."""
    if s.type not in BY_TYPE:
        return "unknown_type"
    present = {c.name for c in ctx.asset.columns}
    if any(c not in present for c in [s.column or "", *s.columns] if c):
        return "column_missing"
    parent = (
        s.params.get("parent")
        if s.type == "sah.foreign_key" or (s.type == "sap.client_consistency" and "parent" in s.params)
        else None
    )
    if parent is not None and parent not in ctx.assets:
        return "parent_missing"
    if s.type == "sap.client_consistency" and "parent" in s.params and parent is not None:
        other = ctx.assets[parent]
        if (
            other.column(str(s.params.get("parent_column", ""))) is None
            or sap.mandt_column(other) is None
            or sap.mandt_column(ctx.asset) is None
        ):
            return "column_missing"
    if s.type == CUSTOM_SQL:
        try:
            BY_TYPE[s.type].fail(s, ctx)
        except PersonalColumnError:
            return "personal_column"
        except SahifaError:
            return None  # listed as `cannot_run` with its reason when the scan tries it
    if s.origin in KEPT_ORIGINS and s.type in VALUE_CHECKS:
        column = ctx.asset.column(s.column or "")
        if column is not None and (
            column.semantic_type in semantics.PERSONAL or column.name in personal_columns
        ):
            return "personal_column"
    return None


def _trial(c: Check, s: CheckSpec, ctx: Context) -> None:
    """Build a manual check's SQL and let the database bind it against no rows. Raises when
    the check cannot run on this table."""
    if c.evaluation != "sql":
        return
    counted = f"{c.n_expr(s, ctx)}, {'0' if c.own_query else c.k_expr(s, ctx)}"
    ctx.src.query(ctx.rel.query(f"SELECT {counted} FROM {ctx.rel.ref} AS s WHERE 1 = 0"))
    if c.own_query:
        c.k_query(s, ctx)
    c.examples_sql(s, ctx)


def _limit(s: CheckSpec, ctx: Context) -> contextlib.AbstractContextManager[None]:
    """The statement timeout for what a person wrote (spec 034); nothing for other checks."""
    return ctx.src.time_limit() if s.type == CUSTOM_SQL else contextlib.nullcontext()


def _manual(s: CheckSpec) -> bool:
    """A check a person or the model wrote (`manual`, `suggested`), not one the catalogue
    generated: whatever is wrong with its parameters must cost that check only (spec 040)."""
    return s.origin in KEPT_ORIGINS


def _personal_columns(ctx: Context) -> set[str]:
    """The columns whose values are personal data, before any check is generated or dropped.

    A column is personal when a check with `Check.personal` applies to it — for the European
    pack that is a pure function of the column's name (a national identification number or a
    VAT ID whatever its values do). The name is what makes the column personal, so neither
    the evidence rule dropping the check nor the owner retiring it can un-mask the column.
    """
    return {col.name for col in ctx.asset.columns for c in CATALOGUE if c.personal and c.applies(col, ctx)}


#: Candidates of the generic catalogue whose parameters carry values read from the column's
#: profile (min and max, quantiles, the accepted values). On a personal column those values
#: are the data itself: they are not generated for it, so `checks[].params` and the summary
#: print none of them. `sah.metric_anomaly` carries the mean in the same way.
_VALUE_PARAM_CHECKS = frozenset(
    {"sah.range", "sah.outliers", "sah.distribution_shift", "sah.accepted_values"}
)


def _states_column_values(s: CheckSpec) -> bool:
    if s.type in _VALUE_PARAM_CHECKS:
        return True
    return s.type == "sah.metric_anomaly" and s.params.get("measure") == "mean"


def _names_personal_column(s: CheckSpec, personal_columns: set[str] | frozenset[str]) -> bool:
    """Whether the spec is about a personal column — `column` or any of a pair's `columns`."""
    return any(n in personal_columns for n in (s.column, *s.columns) if n)


def evaluate_asset(ctx: Context, saved: list[CheckSpec] | None = None) -> AssetEvaluation:
    """Generate the asset's checks, reconcile them with the saved ones and evaluate the result.

    Retired checks are not evaluated. A saved check whose column (or parent table) is gone is
    listed as unevaluated instead of failing the asset. So is a manual check that cannot run:
    its parameters come from a file a person wrote (spec 033), and whatever is wrong with
    them must cost that check only, never the table's other results or the scan."""
    out = AssetEvaluation()
    # Which columns are personal is decided from their names before anything is generated:
    # a candidate dropped by the evidence rule or a saved check retired by the owner leaves
    # the masking in place, and no candidate of the generic catalogue may repeat a personal
    # value in its parameters.
    out.personal_columns = _personal_columns(ctx)
    generated = [
        s
        for c in CATALOGUE
        for s in c.generate(ctx)
        if not (s.column in out.personal_columns and _states_column_values(s))
    ]
    specs: list[tuple[Check, CheckSpec]] = []
    originals: dict[str, CheckSpec] = {}

    def cannot_run(s: CheckSpec, e: Exception) -> None:
        # A source's own words can hold values from the data; Sahifa's refusals do not.
        said = str(e)[:200] if isinstance(e, UsageError) else "the source could not run it"
        log.warning("check.cannot_run %s: %s: %s", s.id, type(e).__name__, said)
        out.unevaluated.append(UnevaluatedCheck(spec=originals.get(s.id, s), reason="cannot_run"))

    for s in reconcile(generated, saved or []):
        originals[s.id] = s
        # A saved value-carrying check on a personal column (a locked `sah.range` kept from before
        # the name was known to be personal) repeats the column's values in its `params`, and
        # counting rows against them tells whether a value is present. It is not evaluated, and
        # its parameters are withheld from the report (spec 037, behaviour 4).
        if _states_column_values(s) and _names_personal_column(s, out.personal_columns):
            held = s.model_copy(update={"params": {}})
            out.specs.append(held)
            out.unevaluated.append(UnevaluatedCheck(spec=held, reason="personal_column"))
            continue
        reason = missing_reason(s, ctx, out.personal_columns)
        if reason is not None:
            out.specs.append(s)
            out.unevaluated.append(UnevaluatedCheck(spec=s, reason=reason))  # type: ignore[arg-type]
            continue
        # Evaluate a copy: profile checks note what they measured in their params.
        copy = s.model_copy(deep=True)
        out.specs.append(s)
        if _manual(s) and s.status.scores:
            try:
                with _limit(s, ctx):
                    _trial(BY_TYPE[s.type], copy, ctx)
            except Exception as e:
                cannot_run(s, e)
                continue
        specs.append((BY_TYPE[s.type], copy))
    # A column whose check names it as personal data stays personal whatever happens to the
    # check: the set was taken from the names before `reconcile` and `accept` (`out.personal_columns`).
    counts: dict[str, tuple[int, int, list[tuple[str, int]]]] = {}
    # A condition a person wrote is counted in a statement of its own, within the statement
    # timeout on every engine: it must not cost the table's other checks their one query.
    written = [(c, s) for c, s in specs if s.type == CUSTOM_SQL]
    sql_specs = [(c, s) for c, s in specs if c.evaluation == "sql" and s.type != CUSTOM_SQL]

    def counted(some: list[tuple[Check, CheckSpec]]) -> tuple[Any, ...]:
        exprs = [f"{c.n_expr(s, ctx)}, {'0' if c.own_query else c.k_expr(s, ctx)}" for c, s in some]
        return ctx.src.query(ctx.rel.query(f"SELECT {', '.join(exprs)} FROM {ctx.rel.ref} AS s"))[0]

    def own_count(c: Check, s: CheckSpec) -> int:
        return int(ctx.src.query(c.k_query(s, ctx))[0][0] or 0)

    if sql_specs:
        try:
            row = counted(sql_specs)
        except SahifaError:
            # One query counts every check of the table. When it fails and manual checks are in
            # it, each of those is run alone: the ones that fail on the rows (a text that is
            # no number) are set aside, and the others are counted again without them.
            stopped: set[str] = set()
            for c, s in sql_specs:
                if _manual(s):
                    try:
                        counted([(c, s)])
                    except SahifaError as e:
                        cannot_run(s, e)
                        stopped.add(s.id)
            if not stopped:
                raise
            specs = [(c, s) for c, s in specs if s.id not in stopped]
            sql_specs = [(c, s) for c, s in sql_specs if s.id not in stopped]
            row = counted(sql_specs) if sql_specs else ()
        for i, (c, s) in enumerate(sql_specs):
            if c.own_query:
                try:
                    k = own_count(c, s)
                except SahifaError as e:
                    if not _manual(s):
                        raise
                    cannot_run(s, e)
                    continue
            else:
                k = int(row[2 * i + 1] or 0)
            counts[s.id] = (int(row[2 * i] or 0), k, [])
    for c, s in written:
        try:
            with _limit(s, ctx):
                n, k = counted([(c, s)])
            counts[s.id] = (int(n or 0), int(k or 0), [])
        except SahifaError as e:
            cannot_run(s, e)
    specs = [(c, s) for c, s in specs if c.evaluation != "sql" or s.id in counts]
    py_specs = [(c, s) for c, s in specs if c.evaluation == "python"]
    values_cache: dict[str, list[tuple[str, int]]] = {}
    failed: set[str] = set()
    for c, s in py_specs:
        col = s.column or ""
        if col not in values_cache:
            try:
                values_cache[col] = grouped_values(ctx, col)
            except SahifaError as e:
                if not _manual(s):
                    raise
                cannot_run(s, e)
                failed.add(s.id)
                continue
        try:
            counts[s.id] = c.evaluate_values(s, values_cache[col])
        except Exception as e:
            if not _manual(s):
                raise
            cannot_run(s, e)
            failed.add(s.id)
    for c, s in specs:
        if c.evaluation == "profile":
            try:
                counts[s.id] = c.evaluate_profile(s, ctx)
            except Exception as e:
                if not _manual(s):
                    raise
                cannot_run(s, e)
                failed.add(s.id)
    specs = [(c, s) for c, s in specs if s.id not in failed]

    dropped: set[str] = set()
    kept = []
    for c, s in specs:
        n, k, _examples = counts[s.id]
        # Weak evidence drops a generated candidate; a locked or manual one is the owner's call.
        if not keeps_saved(s) and not c.accept(s, n, k):
            dropped.add(s.id)
            continue
        kept.append((c, s))
    # Examples for at most EXAMPLES_PER_ASSET failing SQL checks: those that score (findings)
    # before proposals, the most severe first.
    wants = [(c, s) for c, s in kept if counts[s.id][1] > 0 and c.evaluation == "sql" and not counts[s.id][2]]
    wants.sort(key=lambda cs: (not cs[1].status.scores, list(SEVERITY_ORDER).index(cs[1].severity)))
    fetch = {s.id for _c, s in wants[:EXAMPLES_PER_ASSET]}
    for c, s in kept:
        n, k, examples = counts[s.id]
        skipped = False
        if k > 0 and c.evaluation == "sql" and not examples:
            try:
                sql = c.examples_sql(s, ctx) if s.id in fetch else None
                if sql:
                    with _limit(s, ctx):
                        examples = [(str(v), int(m)) for v, m in ctx.src.query(sql)]
            except SahifaError as e:
                if not _manual(s):
                    raise
                cannot_run(s, e)
                continue
            skipped = s.id not in fetch
        try:
            result = result_of(
                c,
                s,
                n,
                k,
                examples,
                ctx,
                values_cache.get(s.column or "") if c.evaluation == "python" else None,
                personal_columns=out.personal_columns,
            )
        except Exception as e:
            if not _manual(s):
                raise
            cannot_run(s, e)
            continue
        result.examples_skipped = skipped
        out.results.append(result)
    explain_findings(ctx, kept, out.results, values_cache, out.personal_columns)
    out.specs = [s for s in out.specs if s.id not in dropped]
    return out


# Findings per asset whose failing rows are looked for in segments, and the columns they are
# split by: one query per column, for all those findings together (spec 030).
EXPLAINED_PER_ASSET = 10
SEGMENT_COLUMNS = 8
SEGMENT_VALUES = 20
# Characters of a segment's value that are kept in the report.
SEGMENT_VALUE_SHOWN = 200
# A check on grouped values is explained when it has at most this many distinct failing values.
FAILING_VALUES = 500


def segment_columns(ctx: Context, personal: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """The columns whose values split a table into a few segments: few distinct values, known
    in full, not personal data — including the columns a pack check declared personal, whose
    values a segment would otherwise print. Fewest values first."""
    found = [
        c
        for c in ctx.asset.columns
        if c.logical_type in (LogicalType.TEXT, LogicalType.INTEGER, LogicalType.BOOLEAN)
        and 2 <= (c.distinct or 0) <= SEGMENT_VALUES
        and not c.top_truncated
        and c.semantic_type not in semantics.PERSONAL
        and c.name not in personal
    ]
    return [c.name for c in sorted(found, key=lambda c: (c.distinct or 0, c.position))[:SEGMENT_COLUMNS]]


def _predicates(
    c: Check, s: CheckSpec, ctx: Context, values_cache: dict[str, list[tuple[str, int]]]
) -> tuple[str, str] | None:
    """(the rows the check evaluated, the rows that failed) as SQL, or None for a check whose
    failing rows cannot be found again in one pass over the sample."""
    if c.evaluation == "sql" and not c.own_query:
        try:
            domain, fail = c.domain(s, ctx), c.fail(s, ctx)
        except NotImplementedError:
            return None  # counted another way than row by row (duplicates)
        return domain, f"({domain}) AND ({fail})"
    if c.evaluation == "python" and s.column:
        values = values_cache.get(s.column, [])
        failing = c.failing_values(s, values)
        # All failing values or none: the first few hundred of more are those that sort first,
        # and a segment that goes with the spelling would be taken for the cause.
        if not failing or len(failing) > FAILING_VALUES or len(values) >= MAX_GROUPS:
            return None
        q = ctx.q(s.column)
        try:
            listed = ctx.d.literal_list(failing)
        except UnsafeValueError:
            return None
        return f"{q} IS NOT NULL", f"{q} IS NOT NULL AND {ctx.d.as_text(q)} IN {listed}"
    return None


def explain_findings(
    ctx: Context,
    evaluated: list[tuple[Check, CheckSpec]],
    results: list[CheckResult],
    values_cache: dict[str, list[tuple[str, int]]],
    personal: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Attach to each finding of the asset the segment its failing rows cluster in, if there is
    one. Reads the sample once per segment column; an asset without findings costs nothing."""
    by_id = {r.spec.id: r for r in results}
    wanted: list[tuple[CheckSpec, str, str]] = []
    for c, s in evaluated:
        r = by_id.get(s.id)
        if r is None or not is_finding(r):
            continue
        predicates = _predicates(c, s, ctx, values_cache)
        if predicates is not None:
            wanted.append((s, *predicates))
    wanted.sort(key=lambda w: list(SEVERITY_ORDER).index(w[0].severity))
    wanted = wanted[:EXPLAINED_PER_ASSET]
    columns = segment_columns(ctx, personal) if wanted else []
    found: dict[str, list[Cluster]] = {}
    for column in columns:
        about = [w for w in wanted if column != w[0].column and column not in w[0].columns]
        if not about:
            continue
        value = ctx.d.as_text(ctx.q(column))
        counts = ", ".join(
            f"{ctx.d.sum_case(failed)}, {ctx.d.sum_case(domain)}" for _s, domain, failed in about
        )
        limited = any(w[0].type == CUSTOM_SQL for w in about)
        try:
            with ctx.src.time_limit() if limited else contextlib.nullcontext():
                rows = ctx.src.query(
                    ctx.rel.query(f"SELECT {value} AS v, {counts} FROM {ctx.rel.ref} AS s GROUP BY {value}")
                )
        except SahifaError as e:
            # An explanation is an addition: a query that fails or times out costs that column's
            # explanations, never the asset's results.
            log.warning("scan.explanation_skipped %s.%s: %s", ctx.asset.ref.label, column, str(e)[:200])
            continue
        for i, (s, _domain, _failed) in enumerate(about):
            segments = [
                Segment(
                    column,
                    None if row[0] is None else str(row[0]),
                    int(row[1 + 2 * i] or 0),
                    int(row[2 + 2 * i] or 0),
                )
                for row in rows
            ]
            # The segments must add up to the failing rows the check itself counted. They do not
            # when the source changed between the two statements (they share no snapshot): an
            # explanation of other rows than the finding's is worse than none.
            if sum(segment.failed for segment in segments) != by_id[s.id].failed:
                continue
            best = cluster(segments)
            if best is not None:
                found.setdefault(s.id, []).append(best)
    for check_id, clusters in found.items():
        best = clearest(clusters)
        if best is not None:
            by_id[check_id].explanation = explanation_of(best)


def explanation_of(found: Cluster) -> Explanation:
    segment = found.segment
    # The value is kept and shown up to a length, and in the sentence without characters that
    # would break a line or reach a terminal as control codes.
    value = None if segment.value is None else segment.value[:SEGMENT_VALUE_SHOWN]
    printable = "".join(ch if ch.isprintable() else " " for ch in value or "")
    shown = "no value" if value is None else printable if printable.strip() else "empty text"
    truncated = segment.value is not None and len(segment.value) > SEGMENT_VALUE_SHOWN
    if truncated:
        shown += "…"  # neither sentence nor page may pass a part off as the whole value
    return Explanation(
        column=segment.column,
        value=value,
        value_truncated=truncated,
        failed_in_segment=segment.failed,
        failed=found.failed,
        rows_in_segment=segment.rows,
        rows=found.rows,
        support=found.support,
        lift=found.lift,
        text=(
            f"{pct(segment.failed, found.failed)} of the failing rows ({segment.failed:,} of "
            f"{found.failed:,}) have {segment.column} = {shown}; rows with it fail {found.lift:.1f} "
            f"times as often as the table as a whole ({pct(segment.failed, segment.rows)} against "
            f"{pct(found.failed, found.rows)})."
        ),
    )


def grouped_values(ctx: Context, column: str) -> list[tuple[str, int]]:
    return ctx.grouped(column)


def result_of(
    c: Check,
    s: CheckSpec,
    n: int,
    k: int,
    examples: list[tuple[str, int]],
    ctx: Context,
    values: list[tuple[str, int]] | None = None,
    personal_columns: set[str] | frozenset[str] = frozenset(),
) -> CheckResult:
    population = n
    if c.level == "column" or s.columns or c.row_level:
        # Row-level checks: scale the evaluated count to the asset's population.
        rows = max(ctx.asset.sample_rows, 1)
        population = max(n, round(n * ctx.asset.population / rows)) if ctx.asset.sampled else n
    ratio, low, high = check_interval(n, k, population)
    col = ctx.asset.column(s.column) if s.column else None
    # A row-level check names its columns in `columns` and leaves `column` unset
    # (`sah.column_order`'s start_bsn/end_bsn pair): its example joins both raw values, so one
    # personal column of the pair makes the example personal.
    named = [n for n in (s.column, *s.columns) if n]
    personal = bool(
        c.personal
        or any(n in personal_columns for n in named)
        or any(
            p is not None and p.semantic_type in semantics.PERSONAL
            for p in (ctx.asset.column(n) for n in named)
        )
    )
    shown = [
        ValueCount(value=semantics.mask(v) if personal else v[:200], count=m, masked=personal)
        for v, m in examples[: c.max_examples]
    ]
    passed = ratio >= 1 - s.max_fail_ratio - 1e-12 if k else True
    sql = None
    if c.evaluation == "sql" and k:
        sql = c.examples_sql(s, ctx) or ctx.rel.query(
            f"SELECT {c.n_expr(s, ctx)} AS evaluated, {c.k_expr(s, ctx)} AS failed FROM {ctx.rel.ref} AS s"
        )
    # A Python check reads the column's grouped values, at most MAX_GROUPS groups; the read
    # was cut off when their counts fall short of the column's non-null values. The evaluated
    # count itself can be smaller by definition (SAP's zero date is the check's domain), so
    # the grouped read, not `n`, says whether a value was left unread.
    cut_off = (
        c.evaluation == "python"
        and col is not None
        and values is not None
        and sum(count for _v, count in values) < col.non_null
    )
    return CheckResult(
        spec=s,
        evaluated=n,
        failed=k,
        population=population,
        ratio=ratio,
        low=low,
        high=high,
        passed=passed,
        summary=c.summary(s, n, k),
        next_step=c.next_step,
        examples=shown,
        sql=sql,
        truncated=cut_off,
    )


def is_finding(r: CheckResult) -> bool:
    return r.spec.status.scores and r.failed > 0 and not r.passed


def finding_of(r: CheckResult) -> Finding:
    from .checks import BY_TYPE

    return Finding(
        check_id=r.spec.id,
        check_type=r.spec.type,
        title=BY_TYPE[r.spec.type].title,
        asset=r.spec.asset.label,
        column=r.spec.column or (", ".join(r.spec.columns) or None),
        dimension=r.spec.dimension,
        severity=r.spec.severity,
        evaluated=r.evaluated,
        failed=r.failed,
        ratio=r.ratio,
        low=r.low,
        high=r.high,
        summary=r.summary,
        next_step=r.next_step,
        examples=r.examples,
        sql=r.sql,
        examples_skipped=r.examples_skipped,
        explanation=r.explanation,
    )


def _estimate(r: CheckResult) -> tuple[float, float, float]:
    return r.ratio, variance_of(r.low, r.high), r.spec.severity.weight


def asset_report(
    prof: AssetProfile, results: list[CheckResult]
) -> tuple[AssetReport, dict[Dimension, Estimate]]:
    # A check that evaluated nothing (an anomaly check without a verdict, a column without
    # values) measured nothing: it is listed, and adds no dimension, score or check count.
    scored = [r for r in results if r.spec.status.scores and r.evaluated > 0]
    columns: list[ColumnReport] = []
    col_dims: dict[str, dict[Dimension, Estimate]] = {}
    for col in prof.columns:
        dims: dict[Dimension, Estimate] = {}
        for d in Dimension:
            est = product(_estimate(r) for r in scored if r.spec.column == col.name and r.spec.dimension == d)
            if est:
                dims[d] = est
        col_dims[col.name] = dims
        columns.append(ColumnReport(profile=col, score=to_score(dims)))
    asset_dims: dict[Dimension, Estimate] = {}
    for d in Dimension:
        mean = weighted_mean(
            (col_dims[c.name][d], ROLE_WEIGHT[c.role]) for c in prof.columns if d in col_dims[c.name]
        )
        table = product(_estimate(r) for r in scored if not r.spec.column and r.spec.dimension == d)
        if mean and table:
            v = mean.value * table.value
            var = (table.value**2) * mean.var + (mean.value**2) * table.var
            asset_dims[d] = Estimate(v, var, mean.checks + table.checks)
        elif mean or table:
            asset_dims[d] = mean or table  # type: ignore[assignment]
    report = AssetReport(
        ref=prof.ref,
        population=prof.population,
        population_exact=prof.population_exact,
        sample_rows=prof.sample_rows,
        sampled=prof.sampled,
        score=to_score(asset_dims),
        columns=columns,
        checks=results,
        time_series_candidate=prof.time_series_candidate,
    )
    return report, asset_dims


def store_dimensions(
    assets: list[tuple[AssetReport, dict[Dimension, Estimate]]],
) -> dict[Dimension, Estimate]:
    out: dict[Dimension, Estimate] = {}
    for d in Dimension:
        est = weighted_mean((dims[d], asset_weight(a.population)) for a, dims in assets if d in dims)
        if est:
            out[d] = est
    return out


def health_items(profiles: list[AssetProfile], kind: str) -> list[Any]:
    items: list[HealthItem] = []
    for p in profiles:
        if p.error:
            continue
        if p.population == 0:
            items.append(
                HealthItem(type="store.empty_table", asset=p.ref.label, summary=f"{p.ref.label} has no rows.")
            )
        if kind == "postgres" and p.ref.kind == "table" and not p.primary_key:
            items.append(
                HealthItem(
                    type="store.no_primary_key",
                    asset=p.ref.label,
                    summary=f"{p.ref.label} has no declared primary key.",
                )
            )
        for c in p.columns:
            if (
                c.logical_type == LogicalType.TEXT
                and c.non_null > 0
                and c.numeric_like == c.non_null
                and not c.leading_zero_numbers
                and c.role not in (Role.KEY, Role.FOREIGN_KEY)
            ):
                items.append(
                    HealthItem(
                        type="store.numbers_as_text",
                        asset=p.ref.label,
                        column=c.name,
                        summary=f"{p.ref.label}.{c.name} stores numbers as text "
                        f"({pct(c.non_null, c.non_null)} of values are numeric).",
                    )
                )
        if sap.looks_like_sap(p):
            for c in p.columns:
                if c.name.upper() not in sap.SAP_DELETION_FLAGS or p.sample_rows == 0:
                    continue
                flagged = sum(v.count for v in c.top if v.value is not None and v.value.strip() != "")
                if c.top_truncated:
                    # any non-blank value is a flag: what is not blank counts (profile counts blanks).
                    flagged = max(flagged, c.non_null - (c.blanks or 0))
                if flagged:
                    if p.sampled:
                        text = (
                            f"{p.ref.label}.{c.name} has {flagged:,} of {c.rows:,} sampled rows "
                            f"flagged for deletion ({pct(flagged, c.rows)} of the sample)."
                        )
                    else:
                        text = (
                            f"{p.ref.label}.{c.name} has {flagged:,} of {c.rows:,} rows flagged "
                            f"for deletion ({pct(flagged, c.rows)})."
                        )
                    items.append(
                        HealthItem(
                            type="sap.deletion_flag_share",
                            asset=p.ref.label,
                            column=c.name,
                            summary=text,
                        )
                    )
    return items

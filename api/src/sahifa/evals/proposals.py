"""How precise are rule proposals? The evaluation set and its judge (spec 043, S9-3).

A proposal is judged by the data, not by a label someone wrote: the evaluation set is the
synthetic shop in two twins, one clean and one with planted faults. The model is shown the
profile of the faulty twin, as it is in real use. Its answer goes through the validation of
spec 040 exactly as the route applies it, and every proposal that would be stored is run
against the clean twin:

- **correct**: it runs and no clean row fails it (a true rule of the data);
- **wrong**: a clean row fails it, or it cannot run on its column.

Precision is correct / stored. A correct proposal that fails on the faulty twin also *caught*
a planted fault (reported, not part of the target).

`python -m sahifa.evals.proposals` judges the recorded answers (CI does the same in
`tests/test_proposal_eval.py`); `--live` asks the configured gateway instead and `--record`
keeps what it answered. Nothing here touches the metadata database.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pydantic import ValidationError

from ..services import llm, proposals
from ..services.measures import measures_of
from ..settings import Settings

# Four of five stored proposals are rules a steward can approve as they are.
TARGET = 0.8
# The twins are written for this moment, with this size and seed: the set is the same on
# every machine and every day.
NOW = datetime(2026, 10, 2, 6, tzinfo=UTC)
ROWS = 600
SEED = 11
RECORDED = "proposal_answers.json"


@dataclass(frozen=True)
class Judged:
    """One entry of a model's answer and what became of it."""

    table: str
    index: int
    column: str | None
    type: str | None
    # `correct`, `wrong`, or the reason the entry was not stored (spec 040, behaviour 1).
    verdict: str
    # For a stored proposal: clean rows that fail it (None when it could not run).
    clean_failed: int | None = None
    caught: bool = False


@dataclass
class Result:
    """The judged answers of one model over the whole set."""

    model: str
    entries: list[Judged] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    # Tables of the set the answers say nothing about: a part of the set is not the set.
    unanswered: list[str] = field(default_factory=list)

    @property
    def stored(self) -> list[Judged]:
        return [e for e in self.entries if e.verdict in ("correct", "wrong")]

    @property
    def correct(self) -> int:
        return sum(1 for e in self.entries if e.verdict == "correct")

    @property
    def precision(self) -> float | None:
        """Correct / stored; None when nothing was stored (no proposal, no precision)."""
        return self.correct / len(self.stored) if self.stored else None

    @property
    def caught(self) -> int:
        return sum(1 for e in self.entries if e.caught)

    @property
    def passed(self) -> bool:
        complete = not self.unreadable and not self.unanswered
        return self.precision is not None and self.precision >= TARGET and complete

    def as_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "target": TARGET,
            "precision": self.precision,
            "stored": len(self.stored),
            "correct": self.correct,
            "caught": self.caught,
            "entries": len(self.entries),
            "unreadable": self.unreadable,
            "unanswered": self.unanswered,
            "passed": self.passed,
            "judged": [asdict(e) for e in self.entries],
        }


@dataclass(frozen=True)
class Twins:
    """The evaluation set on disk: the clean shop, the faulty shop and the faulty one's scan."""

    clean: Path
    faulty: Path
    report: Any  # sahifa_core.models.ScanReport of the faulty twin


def write_twins(directory: Path) -> Twins:
    from sahifa_core.scan import ScanOptions, run_scan
    from sahifa_core.synth import write_shop

    clean, faulty = directory / "clean", directory / "faulty"
    write_shop(clean, rows=ROWS, seed=SEED, clean=True, now=NOW)
    write_shop(faulty, rows=ROWS, seed=SEED, now=NOW)
    return Twins(clean, faulty, run_scan(str(faulty), ScanOptions(sample_rows=0, now=NOW)))


def tables(twins: Twins) -> list[str]:
    """The tables of the set: those both twins have (a model is asked once per table)."""
    in_clean = {p.stem for p in twins.clean.glob("*.csv")}
    return sorted(a.ref.name for a in twins.report.assets if a.ref.name in in_clean and not a.error)


def _asset(twins: Twins, table: str) -> Any:
    return next(a for a in twins.report.assets if a.ref.name == table)


def context_of(twins: Twins, table: str) -> dict[str, Any]:
    """The profile a model is shown for `table`: what `services.llm` sends for a stored table
    (spec 039), built from the faulty twin's scan with the same function."""
    asset = _asset(twins, table)
    columns = [
        SimpleNamespace(
            name=c.profile.name,
            position=c.profile.position,
            physical_type=c.profile.physical_type,
            logical_type=c.profile.logical_type.value,
            semantic_type=c.profile.semantic_type,
            role=c.profile.role.value,
        )
        for c in sorted(asset.columns, key=lambda c: (c.profile.position, c.profile.name))
    ]
    measures = {c.profile.name: measures_of(c.profile.model_dump(mode="json")) for c in asset.columns}
    occurrences = [
        SimpleNamespace(
            column_name=f.column,
            evidence={"examples": [e.model_dump(mode="json") for e in f.examples]},
        )
        # In the order the route reads a table's occurrences: by column, table-level last.
        for f in sorted(
            (f for f in twins.report.findings if f.asset == asset.ref.label),
            key=lambda f: (f.column is None, f.column or "", f.check_type),
        )
    ]
    return llm.asset_context(
        connection=SimpleNamespace(name="evaluation", kind="duckdb"),  # type: ignore[arg-type]
        asset=SimpleNamespace(  # type: ignore[arg-type]
            namespace=asset.ref.namespace,
            name=asset.ref.name,
            kind=asset.ref.kind,
            row_count=asset.population,
        ),
        columns=columns,  # type: ignore[arg-type]
        measures=measures,
        occurrences=occurrences,  # type: ignore[arg-type]
    )


def messages_of(twins: Twins, table: str) -> list[dict[str, str]]:
    """The prompt of `POST /api/assets/{id}/proposals` for one table of the set."""
    return llm.profile_messages(context_of(twins, table), task=proposals.PROPOSE_TASK)


def _drafts(twins: Twins, table: str, entries: Sequence[Any]) -> list[tuple[int, proposals.Draft | str, Any]]:
    """Each entry as the route would treat it: a draft to store, or the reason it is skipped."""
    asset = _asset(twins, table)
    names = {c.profile.name for c in asset.columns}
    personal = proposals.personal_columns(
        (c.profile.name, c.profile.logical_type.value, c.profile.semantic_type) for c in asset.columns
    )
    # What the table already has after its scan: a proposal of the same type and column is
    # not stored again.
    label = asset.ref.label
    seen = {(r.spec.type, r.spec.column) for r in asset.checks}
    seen |= {(r.spec.type, r.spec.column) for r in twins.report.proposed if r.spec.asset.label == label}
    seen |= {(u.spec.type, u.spec.column) for u in asset.unevaluated}
    out: list[tuple[int, proposals.Draft | str, Any]] = []
    for index, entry in enumerate(entries):
        if index >= proposals.MAX_PROPOSALS:
            out.append((index, "too_many", entry))
            continue
        draft = proposals.validate(entry, columns=names, personal=personal)
        if not isinstance(draft, str):
            if (draft.type, draft.column) in seen:
                draft = "already_exists"
            else:
                seen.add((draft.type, draft.column))
        out.append((index, draft, entry))
    return out


def _spec(asset_ref: Any, draft: proposals.Draft) -> Any:
    from sahifa_core.checks import BY_TYPE
    from sahifa_core.models import CheckSpec, CheckStatus

    klass = BY_TYPE[draft.type]
    return CheckSpec(
        id=f"{draft.type}:{asset_ref.label}:{draft.column}",
        type=draft.type,
        asset=asset_ref,
        column=draft.column,
        params=dict(draft.params),
        dimension=klass.dimension,
        severity=draft.severity,  # type: ignore[arg-type]
        kind=klass.kind,
        status=CheckStatus.PROPOSED,
        origin="suggested",
    )


def _failed_by_id(source: Path, saved: Mapping[str, list[Any]]) -> dict[str, int]:
    """Run the suggested checks on one twin: failing rows by check id, for those that ran."""
    from sahifa_core.scan import ScanOptions, run_scan

    report = run_scan(str(source), ScanOptions(sample_rows=0, now=NOW), saved=dict(saved))
    wanted = {s.id for specs in saved.values() for s in specs}
    results = [r for a in report.assets for r in a.checks] + list(report.proposed)
    return {r.spec.id: r.failed for r in results if r.spec.id in wanted}


def judge(twins: Twins, answers: Mapping[str, str], *, model: str = "recorded") -> Result:
    """Judge one model's answers, by table name. A table without an answer is listed as
    unanswered; an answer that is not JSON of proposals as unreadable (the route's 422).
    `ValueError` for an answer to a table the set does not have (a misspelt name would
    otherwise be judged as no answer at all)."""
    known = tables(twins)
    unknown = sorted(set(answers) - set(known))
    if unknown:
        raise ValueError(
            f"the set has no table {', '.join(unknown)[:200]}; its tables are {', '.join(known)}"
        )
    result = Result(model=model, unanswered=[t for t in known if t not in answers])
    pending: list[tuple[str, int, proposals.Draft, Any]] = []
    saved: dict[str, list[Any]] = {}
    clean_refs = {p.stem for p in twins.clean.glob("*.csv")}
    for table in tables(twins):
        text = answers.get(table)
        if text is None:
            continue
        try:
            entries = proposals.parse_answer(text)
        except proposals.ProposalAnswerError:
            result.unreadable.append(table)
            continue
        ref = _asset(twins, table).ref
        for index, draft, entry in _drafts(twins, table, entries):
            if isinstance(draft, str):
                column = entry.get("column") if isinstance(entry, Mapping) else None
                kind = entry.get("type") if isinstance(entry, Mapping) else None
                result.entries.append(
                    Judged(
                        table,
                        index,
                        column if isinstance(column, str) else None,
                        kind if isinstance(kind, str) else None,
                        draft,
                    )
                )
                continue
            spec = _spec(ref, draft)
            if table in clean_refs:
                saved.setdefault(ref.label, []).append(spec)
            pending.append((table, index, draft, spec))
    on_clean = _failed_by_id(twins.clean, saved) if saved else {}
    on_faulty = _failed_by_id(twins.faulty, saved) if saved else {}
    for table, index, draft, spec in pending:
        failed = on_clean.get(spec.id)
        correct = failed == 0
        result.entries.append(
            Judged(
                table,
                index,
                draft.column,
                draft.type,
                "correct" if correct else "wrong",
                clean_failed=failed,
                caught=correct and on_faulty.get(spec.id, 0) > 0,
            )
        )
    result.entries.sort(key=lambda e: (e.table, e.index))
    return result


def recorded_answers() -> tuple[str, dict[str, str]]:
    """The recorded answers shipped with Sahifa: who answered, and the answer per table."""
    text = resources.files("sahifa.evals").joinpath("recorded", RECORDED).read_text(encoding="utf-8")
    return _answers(json.loads(text))


def _answers(payload: Any) -> tuple[str, dict[str, str]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
        raise ValueError('an answers file is {"model": "...", "answers": {"<table>": <answer>}}')
    answers = {
        str(table): answer if isinstance(answer, str) else json.dumps(answer)
        for table, answer in payload["answers"].items()
    }
    return str(payload.get("model") or "recorded"), answers


async def ask(twins: Twins, settings: Settings, answers: dict[str, str]) -> None:
    """Ask the configured gateway for proposals, one request per table of the set, into
    `answers` (so that what was answered before a failure is not lost). The calls are the
    operator's own: they are in no workspace's ledger and count against no budget."""
    for table in tables(twins):
        done = await llm.post_completion(settings, messages_of(twins, table))
        answers[table] = done.text


def render(result: Result) -> str:
    precision = "none (nothing stored)" if result.precision is None else f"{result.precision:.2f}"
    lines = [
        f"Rule proposals of {result.model}: precision {precision} (target {TARGET:.2f}), "
        f"{result.correct} of {len(result.stored)} stored proposals correct, "
        f"{result.caught} caught a planted fault, {len(result.entries)} entries answered.",
        "",
        "| Table | Column | Type | Verdict | Clean rows failing |",
        "|---|---|---|---|---|",
    ]
    for e in result.entries:
        failing = "" if e.clean_failed is None else str(e.clean_failed)
        verdict = e.verdict + (" (caught a fault)" if e.caught else "")
        lines.append(f"| {e.table} | {e.column or ''} | {e.type or ''} | {verdict} | {failing} |")
    lines += [f"Unreadable answer for {table}." for table in result.unreadable]
    lines += [f"No answer for {table}." for table in result.unanswered]
    return "\n".join(lines)


def _say(text: str, *, error: bool = False) -> None:
    """The command's output: the result on stdout, what stopped it on stderr."""
    (sys.stderr if error else sys.stdout).write(text + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sahifa.evals.proposals",
        description="Measure the precision of rule proposals on Sahifa's evaluation set.",
    )
    parser.add_argument("--answers", type=Path, help="a file of answers to judge (default: the recorded set)")
    parser.add_argument("--live", action="store_true", help="ask the gateway of SAHIFA_LLM_* instead")
    parser.add_argument("--record", type=Path, help="with --live: write the answers to this file")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    if args.record and not args.live:
        parser.error("--record needs --live")
    if args.live and args.answers:
        parser.error("--live and --answers are two sources of answers; give one")
    settings: Settings | None = None
    if args.live:
        try:
            settings = Settings()
        except ValidationError as e:
            # Field names only: a rejected value can be a URL with a password in it.
            fields = sorted({".".join(str(part) for part in error["loc"]) for error in e.errors()})
            _say(f"the settings are not valid: {', '.join(fields)}", error=True)
            return 2
        if not settings.llm_configured:
            _say(llm.NOT_CONFIGURED, error=True)
            return 2
        if args.record:
            try:
                args.record.touch()
            except OSError as e:
                _say(f"cannot write {args.record}: {e.strerror or e}", error=True)
                return 2
    with tempfile.TemporaryDirectory(prefix="sahifa-eval-") as directory:
        twins = write_twins(Path(directory))
        answers: dict[str, str] = {}
        if settings is not None:
            model = str(settings.llm_model)
            failure: llm.LlmError | None = None
            try:
                asyncio.run(ask(twins, settings, answers))
            except llm.LlmError as e:
                failure = e
            if args.record:
                # Also after a failure: the answers so far were paid for.
                args.record.write_text(
                    json.dumps({"model": model, "answers": answers}, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            if failure is not None:
                _say(f"the gateway could not be asked: {failure}", error=True)
                return 2
        elif args.answers:
            try:
                model, answers = _answers(json.loads(args.answers.read_text(encoding="utf-8")))
            except (OSError, ValueError, RecursionError) as e:
                _say(f"cannot read {args.answers}: {type(e).__name__}: {str(e)[:200]}", error=True)
                return 2
        else:
            model, answers = recorded_answers()
        try:
            result = judge(twins, answers, model=model)
        except ValueError as e:
            _say(str(e), error=True)
            return 2
    _say(json.dumps(result.as_dict(), indent=2) if args.json else render(result))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())

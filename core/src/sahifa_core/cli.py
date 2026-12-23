"""`sahifa` command line: scan a source, write the demo shop, list the catalogue (spec 003), the
performance and accuracy benchmarks (specs 013, 014), and what a source's login may do (spec 021)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .errors import SahifaError, SourceError, UsageError

SEV_MARK = {"critical": "●", "high": "●", "medium": "●", "low": "●"}


def _fmt_interval(value: float | None, low: float | None, high: float | None) -> str:
    if value is None:
        return "—  no active checks"
    if low == high:
        return f"{value:5.1f}  full read"
    return f"{value:5.1f}  {low:.1f}–{high:.1f}"


def pretty(report: dict) -> str:  # type: ignore[type-arg]
    s = report["score"]
    st = report["stats"]
    lines = [
        f"Sahifa scan of {report['source']['label']} ({report['source']['kind']})",
        f"{st['assets']} assets · {st['columns']} columns · {st['checks_active']} checks active · "
        f"{st['checks_proposed']} proposed · {st['duration_s']} s",
        "",
        f"  Store score   {_fmt_interval(s['overall'], s['low'], s['high'])}",
    ]
    for name, d in s["dimensions"].items():
        lines.append(f"  {name:<13} {_fmt_interval(d['value'], d['low'], d['high'])}")
    lines.append("")
    for f in report["findings"]:
        lines.append(f"{SEV_MARK[f['severity']]} {f['severity']:<8} {f['summary']}  ({f['check_type']})")
        if f.get("explanation"):
            lines.append(f"{'':<11}{f['explanation']['text']}")
    if not report["findings"]:
        lines.append("No findings from active checks.")
    for h in report["health"]:
        lines.append(f"  health   {h['summary']}  ({h['type']})")
        if h.get("evidence"):
            lines.append(f"{'':<11}{h['evidence']}")
        if h.get("next_step"):
            lines.append(f"{'':<11}Next: {h['next_step']}")
    return "\n".join(lines)


# Exit codes of `sahifa access`: a setup script stops on a login that could write (spec 021).
ACCESS_EXIT = {"read_only": 0, "can_write": 3, "unknown": 1}


def access_command(source: list[str], *, as_json: bool) -> int:
    from .connectors import open_source

    try:
        with open_source(source if len(source) > 1 else source[0], application_name="sahifa/access") as src:
            report = src.access_report()
    except UsageError as e:
        print(f"sahifa: {e}", file=sys.stderr)
        return 2
    except SahifaError as e:
        print(f"sahifa: {e}", file=sys.stderr)
        return 1
    if as_json:
        print(report.model_dump_json())
    else:
        verdict = {
            "read_only": "Read-only: this login can read but not change the source.",
            "can_write": "This login could write to the source.",
            "unknown": f"Could not tell what this login may do: {report.reason}",
        }[report.verdict]
        print(verdict)
        print(f"  readable: {report.readable}, not readable: {report.unreadable}")
        if report.writable_count:
            shown = ", ".join(report.writable)
            more = report.writable_count - len(report.writable)
            print(f"  writable: {report.writable_count} ({shown}{f' and {more} more' if more else ''})")
        for line in (
            *(f"  may create in {c}" for c in report.can_create_in),
            *(f"  role: {f}" for f in report.role_flags),
        ):
            print(line)
        if report.advice:
            print(f"  {report.advice}")
    return ACCESS_EXIT[report.verdict]


def saved_checks(source: str | list[str], paths: list[Path]) -> dict[str, list[Any]]:
    """The checks of the given contracts (files, or folders of `*.odcs.yaml`) as the saved
    manual checks of a scan of `source`. What a contract asks for and Sahifa cannot check is
    said on stderr."""
    from .connectors import open_source
    from .contract import ContractColumn, load_yaml, saved_from_contracts

    files: list[Path] = []
    for path in paths:
        found = sorted(path.glob("*.odcs.yaml")) if path.is_dir() else [path]
        if not found or not all(f.is_file() for f in found):
            raise UsageError(f"no contract at {path}")
        files += found
    docs = [load_yaml(f.read_bytes()) for f in files]
    with open_source(source, application_name="sahifa/contract") as src:
        assets: dict[str, tuple[Any, list[ContractColumn]]] = {}
        for ref in src.list_assets():
            try:
                described = src.describe(ref).columns
            except SourceError as e:
                # One table that cannot be described does not stop the others' contracts. It
                # stays known, without columns: a contract for it is matched and its column
                # rules are skipped with their reason, instead of the contract fitting no table.
                print(f"sahifa: the columns of {ref.label} cannot be read: {e}", file=sys.stderr)
                assets[ref.label] = (ref, [])
                continue
            assets[ref.label] = (
                ref,
                [ContractColumn(c.name, c.physical_type, c.logical_type.value) for c in described],
            )
    saved, skipped = saved_from_contracts(docs, assets)
    for item in skipped:
        print(f"sahifa: skipped {item.where}: {item.reason}", file=sys.stderr)
    return dict(saved)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sahifa", description="Assess the quality of a data store.")
    parser.add_argument("--version", action="version", version=f"sahifa {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="profile, check and score a source")
    scan.add_argument(
        "source",
        nargs="+",
        help="files, folders, globs, duckdb:///file, postgresql:// URL, s3://bucket/path, "
        "iceberg:<table>, delta:<table>",
    )
    scan.add_argument("--sample-rows", type=int, default=100_000)
    scan.add_argument("--all-rows", action="store_true", help="read every row (no sampling)")
    scan.add_argument("--seed", type=int, default=42)
    scan.add_argument(
        "--workers", type=int, default=2, help="Postgres sessions scanning assets at once (default 2)"
    )
    out = scan.add_mutually_exclusive_group()
    out.add_argument("--json", action="store_true", help="print the report as JSON")
    out.add_argument("--pretty", action="store_true", help="print a summary (default)")
    scan.add_argument("--out", type=Path, help="also write the JSON report to this file")
    scan.add_argument(
        "--contract",
        type=Path,
        action="append",
        default=[],
        help="an ODCS contract, or a folder of *.odcs.yaml: its checks are scanned as manual checks",
    )

    contract = sub.add_parser("contract", help="scan a source and write each table's ODCS contract")
    contract.add_argument("source", nargs="+", help="as for scan")
    contract.add_argument("--out", type=Path, required=True, help="folder for <table>.odcs.yaml")
    contract.add_argument("--sample-rows", type=int, default=100_000)
    contract.add_argument("--all-rows", action="store_true", help="read every row (no sampling)")
    contract.add_argument("--seed", type=int, default=42)
    contract.add_argument("--workers", type=int, default=2)
    contract.add_argument("--contract", type=Path, action="append", default=[], help="as for scan")

    synth = sub.add_parser("synth", help="write the demo shop dataset")
    synth.add_argument("directory", type=Path)
    form = synth.add_mutually_exclusive_group()
    form.add_argument("--clean", action="store_true", help="write the twin without faults")
    form.add_argument(
        "--drift", action="store_true", help="write the clean twin with one fault per baseline check"
    )
    synth.add_argument("--rows", type=int, default=10_000)
    synth.add_argument("--seed", type=int, default=7)

    sub.add_parser("checks", help="list the check catalogue")

    access = sub.add_parser(
        "access",
        help="what the login or process may do on a source; exit 0 read-only, 3 could write, 1 unknown",
    )
    access.add_argument("source", nargs="+", help="as for scan")
    access.add_argument("--json", action="store_true", help="print the report as JSON")

    bench = sub.add_parser(
        "bench-schema", help="create the wide Postgres schema of the performance run (spec 013)"
    )
    bench.add_argument("url", help="postgresql:// URL of a benchmark database, never a source")
    bench.add_argument("--schema", default="bench")
    bench.add_argument(
        "--mix", default=None, help="tiers as TABLESxROWS,...; default 700x10000,270x100000,30x1000000"
    )

    accuracy = sub.add_parser(
        "bench-accuracy", help="measure each check against the synthetic shop's known faults (spec 014)"
    )
    accuracy.add_argument("--seeds", type=int, default=20)
    accuracy.add_argument("--rows", type=int, default=5000)
    accuracy.add_argument("--sample-rows", type=int, default=500)
    accuracy.add_argument("--json", action="store_true", help="print the measures as JSON")

    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0

    if args.command == "synth":
        from .synth import write_shop

        for p in write_shop(
            args.directory, clean=args.clean, drift=args.drift, rows=args.rows, seed=args.seed
        ):
            print(p)
        return 0
    if args.command == "bench-schema":
        from .bench import DEFAULT_MIX, create_schema

        try:
            n = create_schema(args.url, schema=args.schema, mix=args.mix or DEFAULT_MIX, progress=print)
        except UsageError as e:
            print(f"sahifa: {e}", file=sys.stderr)
            return 2
        print(f"{n} tables in schema {args.schema}")
        return 0
    if args.command == "bench-accuracy":
        from .accuracy import render_markdown, run_benchmark

        try:
            result = run_benchmark(
                seeds=args.seeds,
                rows=args.rows,
                sample_rows=args.sample_rows,
                progress=lambda m: print(m, file=sys.stderr),
            )
        except UsageError as e:
            print(f"sahifa: {e}", file=sys.stderr)
            return 2
        print(json.dumps(result.as_dict(), indent=2) if args.json else render_markdown(result))
        return 0
    if args.command == "access":
        return access_command(args.source, as_json=args.json)
    if args.command == "checks":
        from .checks import CATALOGUE

        for c in CATALOGUE:
            print(f"{c.type:<24} {c.dimension.value:<13} {c.kind:<9} {c.severity.value:<9} {c.release}")
        return 0

    from .scan import ScanOptions, run_scan

    source = args.source if len(args.source) > 1 else args.source[0]
    try:
        saved = saved_checks(source, args.contract) if args.contract else None
        report = run_scan(
            source,
            ScanOptions(
                sample_rows=0 if args.all_rows else args.sample_rows,
                seed=args.seed,
                workers=max(1, args.workers),
            ),
            saved=saved,
        )
    except UsageError as e:
        print(f"sahifa: {e}", file=sys.stderr)
        return 2
    except SahifaError as e:
        print(f"sahifa: {e}", file=sys.stderr)
        return 3
    if args.command == "contract":
        from .contract import contracts_of, dump_yaml, file_name

        args.out.mkdir(parents=True, exist_ok=True)
        written: set[str] = set()
        for label, doc in contracts_of(report).items():
            name = file_name(label)
            while name in written:  # two labels can come to one file name
                name += "_"
            written.add(name)
            path = args.out / f"{name}.odcs.yaml"
            path.write_text(dump_yaml(doc), encoding="utf-8")
            print(path)
        return 0
    data = report.model_dump(mode="json")
    if args.out:
        args.out.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    print(json.dumps(data, ensure_ascii=False) if args.json else pretty(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())

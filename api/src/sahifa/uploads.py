"""`python -m sahifa.uploads`: move existing local upload batches into the upload bucket (spec 056).

    python -m sahifa.uploads move [--dry-run]

An install that turns on `SAHIFA_UPLOADS_S3` after it already took uploads has batches in
`SAHIFA_DATA_DIR/uploads/<batch>/` that a worker on another node cannot read. `move` PUTs each
batch's files to the bucket (the key `<batch>/<file name>`, spec 049), rewrites the connection's
`paths` and `names` to the bucket's locations, commits, and only then deletes the local folder.
A batch with a queued or running scan waits; a batch whose local file lies outside
`uploads/<batch>/`, is a symlink or is missing is refused, and a failed PUT leaves the
connection, its folder and the bucket as they were. The command is safe to run again: a moved
connection is only `s3://` paths and is skipped. `--dry-run` counts without a PUT, a change or
a deletion.

Exit codes: 0 done (also with nothing to move or a batch waiting for its scan), 2 usage or
settings, 3 a batch was refused or the bucket failed for one. No key is printed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from pydantic import ValidationError
from sahifa_core.errors import UsageError

from .db import Database
from .services.s3 import StorageError
from .services.uploads import Moved, move_local_uploads, s3_store
from .settings import get_settings

EXIT_USAGE = 2
EXIT_FAILED = 3


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _print_moved(report: Moved, *, dry_run: bool, target: str) -> None:
    lead = "would move" if dry_run else "moved"
    for batch in report.moved:
        print(  # noqa: T201
            f"{lead} {batch.connection}: {_count(batch.files, 'file', 'files')}, {batch.size} bytes"
        )
    print(  # noqa: T201
        f"{lead} {_count(report.batches, 'batch', 'batches')}, "
        f"{_count(report.files, 'file', 'files')}, {report.size} bytes to {target}"
    )
    if report.skipped:
        print(f"skipped {_count(report.skipped, 'batch', 'batches')} already in the bucket")  # noqa: T201
    if report.waiting:
        print(  # noqa: T201
            f"waiting {_count(report.waiting, 'batch', 'batches')} with an active scan"
        )
    if report.problems:
        print(f"refused {_count(len(report.problems), 'batch', 'batches')}:")  # noqa: T201
        for problem in report.problems:
            print(f"  {problem}")  # noqa: T201


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sahifa.uploads",
        description="Move existing local upload batches into the SAHIFA_UPLOADS_S3 bucket (spec 056).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    move = sub.add_parser("move", help="PUT each local batch to the bucket and rewrite its connection")
    move.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and count without a PUT, a change or a deletion",
    )
    args = parser.parse_args(argv)
    try:
        settings = get_settings()
        store = s3_store(settings)
        target = store.base if store is not None else ""

        async def run() -> Moved:
            database = Database(settings.database_url)
            try:
                return await move_local_uploads(database.system, settings, dry_run=args.dry_run)
            finally:
                await database.dispose()

        report = asyncio.run(run())
        _print_moved(report, dry_run=args.dry_run, target=target)
    except UsageError as e:
        print(f"sahifa uploads: {e}", file=sys.stderr)  # noqa: T201
        return EXIT_USAGE
    except (StorageError, OSError) as e:
        print(f"sahifa uploads: {e}", file=sys.stderr)  # noqa: T201
        return EXIT_FAILED
    except ValidationError as e:
        first = e.errors()[0] if e.errors() else {"loc": (), "msg": "invalid settings"}
        where = ".".join(str(part) for part in first.get("loc", ())) or "settings"
        print(f"sahifa uploads: invalid settings ({where}): {first.get('msg', '')}", file=sys.stderr)  # noqa: T201
        return EXIT_USAGE
    return EXIT_FAILED if report.problems else 0


if __name__ == "__main__":
    sys.exit(main())

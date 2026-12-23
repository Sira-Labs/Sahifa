"""DuckDB connector: uploaded and local files, `.duckdb` databases (ADR-0002), and objects
on S3 and Iceberg tables (spec 032), Delta tables (spec 057)."""

from __future__ import annotations

import contextlib
import glob
import os
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import duckdb

from ..access import files_access
from ..errors import SourceError, UsageError
from ..models import AssetInfo, AssetRef, ColumnInfo, ForeignKey, LogicalType, SourceAccess
from ..sql import DuckDBDialect
from .base import Connector, Relation
from .remote import (
    GLOB_CHARS,
    RemoteSource,
    S3Access,
    delta_name,
    newest_metadata,
    shown,
    table_folder,
    table_name,
)

FILE_READERS: dict[str, str] = {
    ".csv": "read_csv",
    ".tsv": "read_csv",
    ".txt": "read_csv",
    ".parquet": "read_parquet",
    ".json": "read_json_auto",
    ".jsonl": "read_json_auto",
    ".ndjson": "read_json_auto",
}
SUPPORTED_EXTENSIONS = frozenset(FILE_READERS)
# Characters DuckDB does not take literally in the name of an object it is asked to read.
UNREADABLE_BY_NAME = "?*["
# Objects one S3 location may name: each becomes a table of the scan.
REMOTE_OBJECTS_MAX = 200


def logical_type(physical: str) -> LogicalType:
    """Map a DuckDB type name to the logical type the checks reason about."""
    t = physical.upper()
    if t.endswith("[]") or t.startswith(("STRUCT", "MAP", "UNION")) or "[" in t:
        return LogicalType.OTHER
    if t in {
        "TINYINT",
        "SMALLINT",
        "INTEGER",
        "BIGINT",
        "HUGEINT",
        "UTINYINT",
        "USMALLINT",
        "UINTEGER",
        "UBIGINT",
        "UHUGEINT",
        "INT",
        "INT8",
        "INT4",
        "INT2",
    }:
        return LogicalType.INTEGER
    if t in {"FLOAT", "DOUBLE", "REAL"} or t.startswith(("DECIMAL", "NUMERIC")):
        return LogicalType.DECIMAL
    if t == "BOOLEAN":
        return LogicalType.BOOLEAN
    if t in {"VARCHAR", "UUID", "TEXT", "STRING"} or t.startswith(("VARCHAR", "ENUM")):
        return LogicalType.TEXT
    if t == "DATE":
        return LogicalType.DATE
    if t.startswith("TIMESTAMP") or t == "DATETIME":
        return LogicalType.TIMESTAMP
    if t == "JSON":
        return LogicalType.JSON
    if t in {"BLOB", "BYTEA", "BIT"}:
        return LogicalType.BINARY
    return LogicalType.OTHER


def expand_paths(paths: list[str]) -> list[Path]:
    """Files named directly, every supported file in a named directory, or a glob's matches."""
    files: list[Path] = []
    for raw in paths:
        if raw.startswith(("gs://", "http://", "https://")):
            raise UsageError(f"of remote stores only S3 is read (s3://bucket/path): {shown(raw)}")
        p = Path(raw).expanduser()
        if any(ch in raw for ch in "*?["):
            files.extend(
                sorted(
                    Path(m)
                    for m in glob.glob(str(p))
                    if Path(m).is_file() and Path(m).suffix.lower() in SUPPORTED_EXTENSIONS
                )
            )
        elif p.is_dir():
            files.extend(
                sorted(x for x in p.iterdir() if x.is_file() and x.suffix.lower() in SUPPORTED_EXTENSIONS)
            )
        elif p.is_file():
            if p.suffix.lower() not in SUPPORTED_EXTENSIONS:
                raise UsageError(f"unsupported file type {p.suffix!r}: {p.name}")
            files.append(p)
        else:
            raise UsageError(f"no such file or directory: {raw}")
    if not files:
        raise UsageError("no CSV, Parquet or JSON files found")
    return files


class DuckDBConnector(Connector):
    """One in-memory DuckDB per scan, with a view per file, or a read-only `.duckdb` file."""

    kind: Literal["duckdb", "postgres"] = "duckdb"

    def __init__(
        self,
        files: list[Path] | None = None,
        database: Path | None = None,
        *,
        names: dict[str, str] | None = None,
        memory_limit: str = "1GB",
        threads: int = 2,
        remote: list[RemoteSource] | None = None,
        statement_timeout_s: int = 60,
    ) -> None:
        super().__init__()
        self._timeout_s = statement_timeout_s
        self._limited = False
        self.dialect = DuckDBDialect()
        self._views: dict[str, AssetRef] = {}
        self._counter = 0
        try:
            if database is not None:
                self.con = duckdb.connect(str(database), read_only=True)
                self.label = database.name
            else:
                self.con = duckdb.connect(":memory:")
                shown = [f.name for f in files or []] + [r.location for r in remote or []]
                self.label = ", ".join(shown[:3]) + (f" and {len(shown) - 3} more" if len(shown) > 3 else "")
            self.con.execute(f"SET memory_limit = {self.dialect.literal(memory_limit)}")
            self.con.execute(f"SET threads = {int(threads)}")
            # Without ICU, timestamps with time zone stay in local time.
            with contextlib.suppress(duckdb.Error):
                self.con.execute("SET TimeZone = 'UTC'")
        except duckdb.Error as e:
            raise SourceError(f"cannot open DuckDB: {e}") from e
        self._database = database
        self._files = list(files or [])
        self._remote = list(remote or [])
        self._used: set[str] = set()  # folded as DuckDB compares names, see `_fold`
        self._scopes: list[tuple[str, S3Access]] = []
        # The metadata file each Iceberg view is read at (spec 045, `store.small_files`).
        self._iceberg: dict[str, str] = {}
        # Where each Delta view's table lies (spec 057, `store.small_files`).
        self._delta: dict[str, str] = {}
        if files:
            self._register_files(files, names or {})
        for number, source in enumerate(self._remote):
            self._register_remote(source, number, names or {})

    def _register_files(self, files: list[Path], names: dict[str, str]) -> None:
        for f in files:
            self._view_of_file(names.get(str(f), f.stem), f.suffix.lower(), str(f.resolve()), f.name)

    def _view_of_file(self, stem: str, suffix: str, location: str, shown: str) -> None:
        """A view over one file, local or on S3, named after it (with its type when taken)."""
        name = stem if _fold(stem) not in self._used else f"{stem}_{suffix.lstrip('.')}"
        reader = FILE_READERS[suffix]
        path = self.dialect.literal(location)
        if reader == "read_csv":
            # sample_size=-1: detect types on every row, so a late "N/A" makes the column
            # text instead of failing the scan halfway through.
            delim = ", delim = '\t'" if suffix == ".tsv" else ""
            source = f"read_csv({path}, auto_detect = true, sample_size = -1{delim})"
        else:
            source = f"{reader}({path})"
        self._view(name, source, "file", shown)

    def _view(self, name: str, source: str, kind: Literal["file", "table"], shown: str) -> None:
        if _fold(name) in self._used:
            raise UsageError(f"two sources would both be called {name!r}; scan them separately")
        self._used.add(_fold(name))
        try:
            self.con.execute(f"CREATE VIEW {self.dialect.ident(name)} AS SELECT * FROM {source}")
        except duckdb.Error as e:
            raise SourceError(f"cannot read {shown}: {_clean(str(e))}") from e
        self._views[name] = AssetRef(name=name, kind=kind)

    # -- S3 and Iceberg (spec 032), Delta (spec 057) ------------------------------------------

    def _extension(self, name: str) -> None:
        """Load a DuckDB extension, fetching it once where it is not installed yet."""
        try:
            self.con.execute(f"LOAD {name}")
            return
        except duckdb.Error:
            pass
        try:
            self.con.execute(f"INSTALL {name}")
            self.con.execute(f"LOAD {name}")
        except duckdb.Error as e:
            raise SourceError(
                f"DuckDB's {name} extension is not installed and could not be fetched. Sahifa's API image "
                f"carries it; elsewhere run `INSTALL {name}` in DuckDB once with network access. "
                f"({_clean(str(e))[:200]})"
            ) from e

    def _secret(self, access: S3Access, scopes: list[str], number: int) -> None:
        """Tell DuckDB how to reach one source's bucket. The statement holds the keys, so it is
        run directly and never logged, and an error names the place, not the statement."""
        lit = self.dialect.literal
        scope = ", ".join(lit(x) for x in scopes)
        settings = [f"TYPE s3, SCOPE ({scope}), REGION {lit(access.region)}"]
        if access.key_id and access.secret:
            settings.append(f"KEY_ID {lit(access.key_id)}, SECRET {lit(access.secret)}")
            if access.session_token:
                settings.append(f"SESSION_TOKEN {lit(access.session_token)}")
        else:
            settings.append("PROVIDER config")  # a public bucket: no keys, no signing
        if access.endpoint:
            settings.append(f"ENDPOINT {lit(access.endpoint)}")
        if access.url_style:
            settings.append(f"URL_STYLE {lit(access.url_style)}")
        settings.append(f"USE_SSL {'true' if access.use_ssl else 'false'}")
        try:
            self.con.execute(
                f"CREATE OR REPLACE TEMPORARY SECRET sahifa_s3_{int(number)} ({', '.join(settings)})"
            )
        except duckdb.Error as e:
            raise SourceError(f"cannot set up S3 access for {scopes[0]} ({type(e).__name__})") from e

    def _reach(self, source: RemoteSource, access: S3Access, number: int) -> None:
        """Set up one source's access, once per place. DuckDB picks keys by the place an object
        lies in, so two sources whose places overlap cannot have different access: one would
        be read with the other's keys."""
        for scope, other in self._scopes:
            if scope.startswith(source.scope) or source.scope.startswith(scope):
                if other != access:
                    raise UsageError(
                        f"two sources at {source.scope} name different credentials or settings; "
                        f"scan them separately"
                    )
                if scope == source.scope and not source.iceberg:
                    return
        self._scopes.append((source.scope, access))
        self._secret(access, source.scopes, number)

    def _register_remote(self, source: RemoteSource, number: int, names: dict[str, str]) -> None:
        if source.access is not None:
            self._extension("httpfs")
            self._reach(source, source.access, number)
        if source.iceberg:
            self._extension("iceberg")
            name = table_name(source.location)
            metadata = self._metadata_file(source.location)
            self._view(name, f"iceberg_scan({self.dialect.literal(metadata)})", "table", source.location)
            self._iceberg[name] = metadata
            return
        if source.delta:
            self._extension("delta")
            name = delta_name(source.location)
            location = self._delta_table(source.location)
            self._view(name, f"delta_scan({self.dialect.literal(location)})", "table", source.location)
            self._delta[name] = location
            return
        for location in self._objects(source.location):
            leaf = location.rsplit("/", 1)[-1]
            suffix = _suffix(location)
            # `names` maps a stored object's location to the name to show (spec 049: an upload
            # on S3 keeps its original file name although the object is stored under a token).
            self._view_of_file(names.get(location, leaf[: -len(suffix)]), suffix, location, location)

    def _metadata_file(self, location: str) -> str:
        """The metadata file an Iceberg source is read at: the one it names, else the newest
        in the table's folder. DuckDB's own guess orders the files by spelling, which reads
        version 9 where version 10 exists; so the version is told here, by number."""
        if location.endswith(".metadata.json"):
            return location
        pattern = f"{location.rstrip('/')}/metadata/*.metadata.json"
        try:
            rows = self.con.execute(f"SELECT file FROM glob({self.dialect.literal(pattern)})").fetchall()
        except duckdb.Error as e:
            raise SourceError(f"cannot list {location}: {_clean(str(e))}") from e
        if not rows:
            raise SourceError(f"no Iceberg table at {location}: no metadata/*.metadata.json there")
        newest = newest_metadata([str(r[0]) for r in rows])
        if newest is None or any(ch in newest for ch in UNREADABLE_BY_NAME):
            raise UsageError(
                f"cannot tell the newest version of the Iceberg table at {location}; name its "
                f"metadata file: iceberg:<table>/metadata/<file>.metadata.json"
            )
        return newest

    def iceberg_metadata_file(self, ref: AssetRef) -> str | None:
        return self._iceberg.get(ref.name)

    def _delta_table(self, location: str) -> str:
        """The folder a Delta source is read at, once its transaction log is seen to be there:
        without the check the reader's own error would be the only word on a wrong folder."""
        folder = location.rstrip("/")
        pattern = f"{folder}/_delta_log/*"
        try:
            rows = self.con.execute(f"SELECT 1 FROM glob({self.dialect.literal(pattern)}) LIMIT 1").fetchall()
        except duckdb.Error as e:
            raise SourceError(f"cannot list {location}: {_clean(str(e))}") from e
        if not rows:
            raise SourceError(f"no Delta table at {location}: no _delta_log there")
        return folder

    def delta_table_location(self, ref: AssetRef) -> str | None:
        return self._delta.get(ref.name)

    def _objects(self, location: str) -> list[str]:
        """The objects a location names: itself, a glob's matches, or what lies directly under
        a prefix that ends in `/`; only file types Sahifa reads."""
        if not location.endswith("/") and not any(ch in location for ch in GLOB_CHARS):
            leaf = location.rsplit("/", 1)[-1]
            if _suffix(location) not in SUPPORTED_EXTENSIONS:
                raise UsageError(
                    f"unsupported file type: {leaf}. For a folder end the location with /, "
                    f"for an Iceberg table start it with iceberg:, for a Delta table with delta:"
                )
            return [location]
        pattern = f"{location}*" if location.endswith("/") else location
        try:
            rows = self.con.execute(
                f"SELECT file FROM glob({self.dialect.literal(pattern)}) ORDER BY 1"
            ).fetchall()
        except duckdb.Error as e:
            raise SourceError(f"cannot list {location}: {_clean(str(e))}") from e
        found = [str(r[0]) for r in rows if _suffix(str(r[0])) in SUPPORTED_EXTENSIONS]
        # A listed name is data, but DuckDB reads `*` and `[` in it as a pattern again and what
        # follows `?` as settings of the request (an endpoint, for one): such an object would
        # be read as another, or the signed request sent where its name says. They are refused
        # rather than left out, so that no table goes missing without a word.
        odd = [f for f in found if any(ch in f for ch in UNREADABLE_BY_NAME)]
        if odd:
            raise UsageError(
                f"{len(odd)} object(s) at {location} have ?, * or [ in their names and cannot be read "
                f"by name; rename them or narrow the pattern to leave them out"
            )
        if not found:
            raise UsageError(f"no CSV, Parquet or JSON objects found at {location}")
        if len(found) > REMOTE_OBJECTS_MAX:
            raise UsageError(
                f"{location} names {len(found):,} objects; a scan reads at most {REMOTE_OBJECTS_MAX}. "
                f"Narrow the pattern, or scan a table format such as Iceberg"
            )
        return found

    def list_assets(self) -> list[AssetRef]:
        if self._database is None:
            return list(self._views.values())
        rows = self.query(
            "SELECT table_schema, table_name, table_type FROM information_schema.tables "
            "WHERE table_schema NOT IN ('information_schema', 'pg_catalog') ORDER BY 1, 2"
        )
        return [
            AssetRef(namespace="" if s == "main" else s, name=n, kind="view" if t == "VIEW" else "table")
            for s, n, t in rows
        ]

    def full_ref(self, ref: AssetRef) -> str:
        return self._from(ref)

    def view_definition(self, ref: AssetRef) -> str | None:
        """The view's SQL from `duckdb_views()`; a file's generated view is not a view of the source."""
        if self._database is None or ref.kind != "view":
            return None
        schema = ref.namespace or "main"
        try:
            rows = self.query(
                "SELECT sql FROM duckdb_views() WHERE NOT internal AND NOT temporary "
                f"AND schema_name = {self.dialect.literal(schema)} "
                f"AND view_name = {self.dialect.literal(ref.name)}"
            )
        except duckdb.Error as e:
            raise SourceError(f"cannot read the definition of {ref.label}: {_clean(str(e))}") from e
        return str(rows[0][0]) if rows and rows[0][0] else None

    def _from(self, ref: AssetRef) -> str:
        if ref.namespace:
            return self.dialect.table(ref)
        return self.dialect.ident(ref.name)

    def describe(self, ref: AssetRef) -> AssetInfo:
        try:
            rows = self.query(f"DESCRIBE SELECT * FROM {self._from(ref)}")
        except duckdb.Error as e:
            raise SourceError(f"cannot describe {ref.label}: {e}") from e
        columns = [
            ColumnInfo(
                name=r[0], position=i + 1, physical_type=str(r[1]), logical_type=logical_type(str(r[1]))
            )
            for i, r in enumerate(rows)
        ]
        info = AssetInfo(ref=ref, columns=columns)
        if self._database is not None and ref.kind == "table":
            self._declared_constraints(info)
        return info

    def _declared_constraints(self, info: AssetInfo) -> None:
        schema = info.ref.namespace or "main"
        rows = self.query(
            "SELECT constraint_type, constraint_column_names, referenced_table, referenced_column_names "
            "FROM duckdb_constraints() WHERE schema_name = "
            f"{self.dialect.literal(schema)} AND table_name = {self.dialect.literal(info.ref.name)}"
        )
        not_null: set[str] = set()
        for ctype, cols, ref_table, ref_cols in rows:
            cols = list(cols or [])
            if ctype == "PRIMARY KEY":
                info.primary_key = cols
                not_null.update(cols)
            elif ctype == "UNIQUE":
                info.unique.append(cols)
            elif ctype == "NOT NULL":
                not_null.update(cols)
            elif ctype == "FOREIGN KEY" and len(cols) == 1 and ref_table and ref_cols:
                info.foreign_keys.append(
                    ForeignKey(
                        column=cols[0],
                        parent=AssetRef(namespace=info.ref.namespace, name=ref_table),
                        parent_column=next(iter(ref_cols)),
                    )
                )
        for c in info.columns:
            c.declared_not_null = c.name in not_null

    def count_rows(self, ref: AssetRef, info: AssetInfo) -> tuple[int, bool]:
        rows = self.query(f"SELECT count(*) FROM {self._from(ref)}")
        return int(rows[0][0]), True

    def sample(self, ref: AssetRef, rows: int, seed: int, population: int) -> Relation:
        self._counter += 1
        name = self.dialect.ident(f"_sahifa_sample_{self._counter}")
        full = self._from(ref)
        if rows <= 0 or population <= rows:
            body, method = f"SELECT * FROM {full}", "full"
        else:
            body = f"SELECT * FROM {full} USING SAMPLE reservoir({int(rows)} ROWS) REPEATABLE ({int(seed)})"
            method = f"reservoir sample of {rows:,} rows (seed {seed})"
        try:
            self.query(f"CREATE TEMP TABLE {name} AS {body}")
        except duckdb.Error as e:
            raise SourceError(f"cannot read {ref.label}: {e}") from e
        return Relation(asset=ref, ref=name, full=full, method=method)

    def release(self, relation: Relation) -> None:
        self.con.execute(f"DROP TABLE IF EXISTS {relation.ref}")

    def _execute(self, sql: str) -> list[tuple[Any, ...]]:
        # DuckDB has no statement timeout: inside `time_limit` a timer interrupts the statement.
        timer = threading.Timer(self._timeout_s, self.con.interrupt) if self._limited else None
        if timer is not None:
            timer.daemon = True
            timer.start()
        try:
            return self.con.execute(sql).fetchall()
        except duckdb.InterruptException as e:
            raise SourceError(f"the statement took longer than {self._timeout_s} s and was stopped") from e
        except duckdb.Error as e:
            raise SourceError(_clean(str(e))) from e
        finally:
            if timer is not None:
                # Wait for the timer's thread: an interrupt that fires as the statement ends
                # must not land on the next one.
                timer.cancel()
                timer.join()

    @contextlib.contextmanager
    def time_limit(self) -> Iterator[None]:
        before, self._limited = self._limited, True
        try:
            yield
        finally:
            self._limited = before

    def access_report(self) -> SourceAccess:
        """Whether this process could change the files or the `.duckdb` file it reads (spec 021):
        the file itself, or its folder, where a file could be replaced or deleted."""
        paths = [self._database] if self._database is not None else list(self._files)
        # An Iceberg or Delta table in a local folder is files like any other: its folder is
        # checked.
        paths += [
            Path(r.location if r.delta else table_folder(r.location))
            for r in self._remote
            if r.access is None
        ]
        folders = sorted({p.parent for p in paths})
        writable = [p.name for p in paths if _writable(p)]
        writable += [f"{f}/" for f in folders if _writable(f)]
        local = files_access(
            readable=sum(1 for p in paths if os.access(p, os.R_OK)),
            unreadable=sum(1 for p in paths if not os.access(p, os.R_OK)),
            writable=writable,
        )
        if not any(r.access is not None for r in self._remote) or local.verdict == "can_write":
            return local
        # What a key may do is the bucket's policy, which reading objects does not show.
        return SourceAccess(
            verdict="unknown",
            readable=len(self._views),
            reason="Sahifa cannot see what its S3 key may do beyond reading these objects.",
            advice="Give Sahifa a key whose policy allows s3:GetObject and s3:ListBucket where "
            "this data lies (for an Iceberg table: its metadata and data files; for a Delta "
            "table: its folder) and nothing else.",
        )

    def close(self) -> None:
        self.con.close()


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fold(name: str) -> str:
    """A name as DuckDB compares it: without regard to the case of A to Z only, so `A` and
    `a` are one name, `Ä` and `ä` two."""
    return name.translate(_ASCII_LOWER)


def _suffix(location: str) -> str:
    """The file type of an object, in lower case with its dot; empty when the name has none
    (an object called `csv` is not a CSV file)."""
    leaf = location.rsplit("/", 1)[-1]
    stem, dot, suffix = leaf.rpartition(".")
    return f".{suffix.lower()}" if dot and stem else ""


def _clean(message: str) -> str:
    return re.sub(r"\s+", " ", message).strip()[:500]


def _writable(path: Path) -> bool:
    """Whether this process may change `path` (a read-only mount answers no, even for root)."""
    return os.access(path, os.W_OK)

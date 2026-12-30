"""Store health items of a scan (spec 003, 036, 045): what they rest on and the step to take.

The profile-based items of spec 003/036 come first, then the R3 items of spec 045: unused
tables and missing indexes on Postgres, tables that hold the same rows on any source, and
small files of an Iceberg or Delta partition. No item changes a score.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import query_stats, sap
from .checks.base import pct
from .connectors import Connector
from .errors import SourceError
from .models import AssetProfile, AssetRef, HealthItem, LogicalType, Role, label_of

log = logging.getLogger("sahifa_core.health")

#: A Postgres table's statistics must cover at least this many days before it can be called
#: unused (spec 045; `ScanOptions.unused_days`).
UNUSED_DAYS = 90
#: Rows read from each table for the MinHash estimate of shared rows.
DUPLICATE_ROWS = 200
#: A table up to this many rows is ordered by its row hash to pick the duplicate sample (spec
#: 047; that reads the table once). Above it the plain `LIMIT` stands, so a very large table is
#: never read in full: 5 million wide rows took about 2 s on Postgres 16, and the session's
#: `statement_timeout` is 60 s (ADR-0006, ADR-0020).
DUPLICATE_ORDERED_ROWS = 2_000_000
#: MinHash permutations; the estimate is the matching positions out of these.
DUPLICATE_HASHES = 64
#: Estimated share of shared rows from which two tables are reported.
DUPLICATE_SHARE = 0.5
#: A partition may hold this many data files before `store.small_files` reports it.
SMALL_FILES_LIMIT = 4
#: The partition label of an Iceberg table without a partition spec.
WHOLE_TABLE = "(whole table)"

_PRIME = (1 << 61) - 1


def _permutations() -> list[tuple[int, int]]:
    """Fixed (a, b) pairs for MinHash, derived from the hash function rather than a PRNG."""
    out: list[tuple[int, int]] = []
    for i in range(DUPLICATE_HASHES):
        digest = hashlib.blake2b(f"sahifa.minhash.{i}".encode(), digest_size=16).digest()
        a = int.from_bytes(digest[:8], "big") % (_PRIME - 1) + 1
        b = int.from_bytes(digest[8:], "big") % _PRIME
        out.append((a, b))
    return out


_PERMS = _permutations()


@dataclass
class StoreFacts:
    """What a Postgres source's statistics said when the scan started (spec 045)."""

    #: The time the statistics window starts: `pg_stat_database.stats_reset`, else the server's start.
    window_start: datetime
    #: True when the statistics were reset then; False when the window is the server's uptime.
    reset: bool
    #: Reads per (schema, table) when the scan started: `seq_scan + idx_scan`.
    reads: dict[tuple[str, str], int] = field(default_factory=dict)
    #: Spec 058. Index scans per (schema, index) when the scan started; None when the
    #: snapshot could not be read or the server does not count (`track_counts = off`).
    index_scans: dict[tuple[str, str], int] | None = None


def collect_facts(src: Connector) -> StoreFacts | None:
    """Snapshot what the source's statistics say now, before the scan reads any table
    (spec 045). None for a source without such statistics."""
    if src.kind != "postgres":
        return None
    rows = src.query(
        "SELECT (SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()), "
        "pg_postmaster_start_time()"
    )
    reset_at, started_at = rows[0] if rows else (None, None)
    window_start = reset_at or started_at
    if window_start is None:
        return None
    reads: dict[tuple[str, str], int] = {}
    # Postgres counts the reads of a partitioned table on its partitions, not on the parent
    # (pg_stat_user_tables has a row for each, and the parent's stay at 0): sum a table and its
    # partitions under the root the catalog lists (spec 045).
    for schema, table, n in src.query(
        "SELECT rn.nspname, rc.relname, "
        "coalesce(sum(coalesce(s.seq_scan, 0) + coalesce(s.idx_scan, 0)), 0) "
        "FROM pg_stat_user_tables s "
        "JOIN pg_class c ON c.oid = s.relid "
        "JOIN pg_class rc ON rc.oid = coalesce(pg_partition_root(c.oid), c.oid) "
        "JOIN pg_namespace rn ON rn.oid = rc.relnamespace "
        "GROUP BY rn.nspname, rc.relname"
    ):
        reads[(str(schema), str(table))] = int(n or 0)
    facts = StoreFacts(window_start=window_start, reset=reset_at is not None, reads=reads)
    try:
        _index_facts(src, facts)
    except SourceError as e:  # the index advice is lost, the facts above stand (spec 058)
        log.warning("health.index_facts_failed: %s", e)
        facts.index_scans = None
    return facts


def _index_facts(src: Connector, facts: StoreFacts) -> None:
    """Snapshot how often each index was used, before the scan reads (spec 058). A server
    that does not count (`track_counts = off`) has zeros for every index: no snapshot then."""
    rows = src.query(
        "SELECT schemaname, indexrelname, coalesce(idx_scan, 0), current_setting('track_counts') "
        "FROM pg_stat_user_indexes"
    )
    if any(str(row[3]) != "on" for row in rows):
        log.warning("health.index_facts_skipped: track_counts is off")
        return
    facts.index_scans = {(str(schema), str(index)): int(n or 0) for schema, index, n, _ in rows}


def health_items(
    profiles: list[AssetProfile],
    src: Connector,
    facts: StoreFacts | None = None,
    now: datetime | None = None,
    *,
    unused_days: int = UNUSED_DAYS,
) -> list[HealthItem]:
    """Every store health item of one scan: the profile-based ones first, then the R3 items."""
    items = _profile_items(profiles, src.kind)
    if src.kind == "postgres":
        items += _safe(_unused_tables, profiles, src, facts, now, unused_days)
        items += _safe(_missing_indexes, profiles, src)
        items += _safe(_index_advice, profiles, src, facts, now, unused_days)
        items += _safe(_unindexed_filters, profiles, src)
    items += _safe(_duplicate_tables, profiles, src)
    items += _safe(_small_files, profiles, src)
    return items


def _safe(fn: Callable[..., list[HealthItem]], *args: Any) -> list[HealthItem]:
    """Run one detector; a source that refuses the query leaves that group out (spec 045)."""
    try:
        return fn(*args)
    except SourceError as e:
        log.warning("health.failed %s: %s", getattr(fn, "__name__", fn), e)
        return []


# -- the profile-based items (spec 003, 036) ----------------------------------------------------


def _profile_items(profiles: list[AssetProfile], kind: str) -> list[HealthItem]:
    items: list[HealthItem] = []
    for p in profiles:
        if p.error:
            continue
        if p.population == 0:
            items.append(
                HealthItem(
                    type="store.empty_table",
                    asset=p.ref.label,
                    summary=f"{p.ref.label} has no rows.",
                    evidence=f"A full count of {p.ref.label} returned 0 rows.",
                    next_step="Drop the table, or find the load that stopped filling it.",
                )
            )
        if kind == "postgres" and p.ref.kind == "table" and not p.primary_key:
            items.append(
                HealthItem(
                    type="store.no_primary_key",
                    asset=p.ref.label,
                    summary=f"{p.ref.label} has no declared primary key.",
                    evidence=f"The catalog declares no primary key on {p.ref.label}.",
                    next_step=(
                        "Declare a primary key on the columns that identify a row, "
                        "or keep the table as staging."
                    ),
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
                        evidence=f"{c.non_null:,} of {c.non_null:,} non-null values are numbers "
                        f"without a leading zero.",
                        next_step="Store the column as a number (ALTER TABLE … ALTER COLUMN … "
                        "TYPE numeric), and keep text only where leading zeros matter.",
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
                            evidence=text,
                            next_step="Archive or delete the flagged rows, and stop the load "
                            "marking rows for deletion.",
                        )
                    )
    return items


# -- store.unused_table (Postgres, spec 045) ---------------------------------------------------


def _unused_tables(
    profiles: list[AssetProfile],
    src: Connector,
    facts: StoreFacts | None,
    now: datetime | None,
    unused_days: int,
) -> list[HealthItem]:
    if facts is None or now is None:
        return []
    days = (now - facts.window_start).days
    if days < max(unused_days, 0):
        return []
    since = f"the statistics were reset on {facts.window_start.date().isoformat()}"
    if not facts.reset:
        since = f"the server started on {facts.window_start.date().isoformat()}"
    out: list[HealthItem] = []
    for p in profiles:
        if p.error or p.ref.kind != "table":
            continue
        reads = facts.reads.get((p.ref.namespace, p.ref.name))
        if reads is None or reads > 0:
            continue
        out.append(
            HealthItem(
                type="store.unused_table",
                asset=p.ref.label,
                summary=f"{p.ref.label} had no reads in the {days:,} days of the server's statistics.",
                evidence=f"No reads (seq_scan 0, idx_scan 0) in the {days:,} days of statistics "
                f"since {since}.",
                next_step="Confirm no scheduled query reads it, then drop the table or move it to "
                "an archive.",
            )
        )
    return _sorted(out)


# -- store.missing_index (Postgres, spec 045) --------------------------------------------------

FOREIGN_KEYS_SQL = """
SELECT n.nspname, c.relname, con.conname,
       (SELECT array_agg(a.attname ORDER BY k.ord)
          FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
          JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum),
       fn.nspname, fc.relname
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_class fc ON fc.oid = con.confrelid
JOIN pg_namespace fn ON fn.oid = fc.relnamespace
WHERE con.contype = 'f'
  AND left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
ORDER BY 1, 2, 3
"""

INDEXES_SQL = """
SELECT n.nspname, c.relname,
       (SELECT array_agg(a.attname ORDER BY k.ord)
          FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
          LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum AND k.attnum > 0
         WHERE k.ord <= i.indnkeyatts)
FROM pg_index i
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE i.indisvalid AND i.indpred IS NULL
  AND left(n.nspname, 3) <> 'pg_' AND n.nspname <> 'information_schema'
ORDER BY 1, 2
"""


def _missing_indexes(profiles: list[AssetProfile], src: Connector) -> list[HealthItem]:
    known = {p.ref.label for p in profiles if not p.error and p.ref.kind == "table"}
    if not known:
        return []
    indexes: dict[tuple[str, str], list[list[str | None]]] = {}
    for schema, table, cols in src.query(INDEXES_SQL):
        if cols is not None:
            indexes.setdefault((str(schema), str(table)), []).append(list(cols))
    out: list[HealthItem] = []
    for schema, table, conname, cols, ref_schema, ref_table in src.query(FOREIGN_KEYS_SQL):
        schema, table, conname = str(schema), str(table), str(conname)
        ref = AssetRef(namespace=schema, name=table, kind="table")
        if ref.label not in known:
            continue
        fk_cols = [str(c) for c in (cols or [])]
        if not fk_cols or _covered(indexes.get((schema, table), []), fk_cols):
            continue
        columns = ", ".join(fk_cols)
        target = src.dialect.table(ref)
        out.append(
            HealthItem(
                type="store.missing_index",
                asset=ref.label,
                summary=f"{ref.label} has a foreign key without an index: {conname} ({columns}).",
                evidence=f"Foreign key {conname} on ({columns}) references "
                f"{label_of(str(ref_schema or ''), str(ref_table or ''))}: no index on {ref.label} "
                f"starts with these columns.",
                next_step=f"CREATE INDEX ON {target} ({', '.join(src.dialect.ident(c) for c in fk_cols)});",
            )
        )
    return _sorted(out)


def _covered(indexes: list[list[str | None]], fk_cols: list[str]) -> bool:
    """Whether one index's leading columns are the foreign key's columns (in any order).

    An expression position is None in the index's list and covers no column name, not even a
    column that happens to be called `(expression)`."""
    wanted = sorted(fk_cols)
    for cols in indexes:
        prefix = cols[: len(wanted)]
        if len(prefix) < len(wanted) or any(c is None for c in prefix):
            continue
        if sorted(str(c) for c in prefix) == wanted:
            return True
    return False


# -- store.unused_index, store.duplicate_index (Postgres, spec 058) -----------------------------

#: The indexes of the tables in the scan's schemas, with what tells two indexes apart. The
#: schemas are named in the statement, so no other part of the database is read; nothing here
#: takes a lock on an index (sizes are asked for separately, see `_sizes`). A constraint an
#: index backs is a primary key, a unique or an exclusion constraint; a foreign key names the
#: referenced table's index in `conindid` too and is left out. `{schemas}` is a list of
#: literals rendered by `sql.py`.
INDEX_CATALOG_SQL = """
SELECT n.nspname, c.relname, ic.relname, am.amname, i.indisunique, i.indisclustered,
       ARRAY(SELECT con.conname FROM pg_constraint con
              WHERE con.conindid = i.indexrelid AND con.contype IN ('p', 'u', 'x') ORDER BY 1),
       (SELECT array_agg(a.attname ORDER BY k.ord)
          FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
          LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum AND k.attnum > 0),
       i.indnkeyatts,
       concat_ws('|', i.indkey::text, i.indclass::text, i.indcollation::text, i.indoption::text,
                 pg_get_expr(i.indexprs, i.indrelid), ic.reloptions::text, ic.reltablespace::text,
                 -- NULLS NOT DISTINCT exists from Postgres 15 on; through the row as JSON an
                 -- older server gives NULL instead of an error.
                 to_jsonb(i) ->> 'indnullsnotdistinct',
                 -- Operator-class parameters, such as the signature length of a GiST index.
                 (SELECT string_agg(a.attnum::text || ':' || a.attoptions::text, ',' ORDER BY a.attnum)
                    FROM pg_attribute a WHERE a.attrelid = i.indexrelid AND a.attoptions IS NOT NULL),
                 -- What a constraint can add to its index beyond uniqueness: being checked
                 -- at the end of the transaction, and the operators of an exclusion.
                 (SELECT string_agg(con.contype::text || con.condeferred::text
                                    || coalesce(con.conexclop::text, ''), ',' ORDER BY con.conname)
                    FROM pg_constraint con
                   WHERE con.conindid = i.indexrelid
                     AND (con.contype = 'x' OR (con.contype IN ('p', 'u') AND con.condeferrable)))),
       pg_get_expr(i.indpred, i.indrelid)
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_am am ON am.oid = ic.relam
WHERE i.indisvalid AND ic.relkind = 'i' AND c.relkind IN ('r', 'm')
  AND n.nspname IN ({schemas})
ORDER BY 1, 2, 3
"""

#: The size of the indexes an item names. `pg_relation_size` waits for a lock on each index
#: it measures, so only these are asked for, and a failure costs the size and not the item.
INDEX_SIZES_SQL = """
SELECT n.nspname, ic.relname, pg_relation_size(ic.oid)
FROM pg_class ic JOIN pg_namespace n ON n.oid = ic.relnamespace
WHERE ic.relkind = 'i' AND (n.nspname, ic.relname) IN ({indexes})
"""


@dataclass(frozen=True)
class _Index:
    schema: str
    table: str
    name: str
    method: str
    unique: bool
    clustered: bool
    constraints: tuple[str, ...]
    columns: tuple[str | None, ...]  # None at an expression position; included columns last
    key_columns: int
    definition: tuple[str, ...]  # what two indexes must share to be the same index
    partial: bool

    @property
    def shown(self) -> str:
        """`(a, b) INCLUDE (c)`, an expression position as `<expression>`."""
        names = [_plain(c) if c is not None else "<expression>" for c in self.columns]
        key, included = names[: self.key_columns], names[self.key_columns :]
        return f"({', '.join(key)})" + (f" INCLUDE ({', '.join(included)})" if included else "")

    @property
    def protected(self) -> bool:
        """Whether something beyond its reads needs this index: a constraint, uniqueness, or
        a `CLUSTER` that sorts the table by it."""
        return bool(self.constraints) or self.unique or self.clustered


def _plain(name: str) -> str:
    """An index or column name as a summary shows it: as it is when it is a plain word, else
    quoted and on one line, so that `a, b` reads as one name and not as two."""
    if name.replace("_", "a").isalnum():
        return name
    text = "".join(ch if ch.isprintable() else " " for ch in name)
    return '"' + text.replace('"', '""') + '"'


def _indexes(src: Connector, profiles: list[AssetProfile]) -> list[_Index]:
    tables = {(p.ref.namespace, p.ref.name) for p in profiles if not p.error and p.ref.kind == "table"}
    schemas = sorted({schema for schema, _ in tables})
    if not schemas:
        return []
    sql = INDEX_CATALOG_SQL.format(schemas=", ".join(src.dialect.literal(x) for x in schemas))
    out: list[_Index] = []
    for row in src.query(sql):
        schema, table, name, method, unique, clustered, constraints, columns, key_columns = row[:9]
        rest, pred = row[9:]
        if (str(schema), str(table)) not in tables:
            continue
        out.append(
            _Index(
                schema=str(schema),
                table=str(table),
                name=str(name),
                method=str(method),
                unique=bool(unique),
                clustered=bool(clustered),
                constraints=tuple(str(c) for c in constraints or []),
                columns=tuple(None if c is None else str(c) for c in columns or []),
                key_columns=int(key_columns or 0),
                definition=(str(method), str(key_columns), str(rest or ""), str(pred or "")),
                partial=pred is not None,
            )
        )
    return out


def _sizes(src: Connector, indexes: list[_Index]) -> dict[tuple[str, str], int]:
    """The bytes each of these indexes takes; empty when the server would not say (an index
    locked by a rebuild, for one): the items then leave the size out."""
    if not indexes:
        return {}
    lit = src.dialect.literal
    pairs = ", ".join(f"({lit(i.schema)}, {lit(i.name)})" for i in indexes)
    try:
        rows = src.query(INDEX_SIZES_SQL.format(indexes=pairs))
    except SourceError as e:
        log.warning("health.index_sizes_failed: %s", e)
        return {}
    return {(str(schema), str(name)): int(size or 0) for schema, name, size in rows}


def _index_advice(
    profiles: list[AssetProfile],
    src: Connector,
    facts: StoreFacts | None,
    now: datetime | None,
    unused_days: int,
) -> list[HealthItem]:
    if facts is None or facts.index_scans is None:
        return []
    indexes = _indexes(src, profiles)
    if not indexes:
        return []
    scans = facts.index_scans
    groups: dict[tuple[str, str, tuple[str, ...]], list[_Index]] = {}
    for index in indexes:
        groups.setdefault((index.schema, index.table, index.definition), []).append(index)
    duplicates = [sorted(g, key=lambda i: i.name) for g in groups.values() if len(g) > 1]
    # An index of a duplicate group is that group's business: which of them is used says
    # which to keep, and the one that is kept is not called unused in the same breath.
    grouped = {(i.schema, i.name) for g in duplicates for i in g}
    unused: list[_Index] = []
    if now is not None and (now - facts.window_start).days >= max(unused_days, 0):
        foreign_keys: dict[tuple[str, str], list[list[str]]] = {}
        for schema, table, _name, cols, _rs, _rt in src.query(FOREIGN_KEYS_SQL):
            foreign_keys.setdefault((str(schema), str(table)), []).append([str(c) for c in cols or []])
        for index in indexes:
            if index.protected or (index.schema, index.name) in grouped:
                continue
            if scans.get((index.schema, index.name)) != 0:
                continue
            # A partial index covers no foreign key (spec 045), so it is not kept for one.
            keys = foreign_keys.get((index.schema, index.table), [])
            key_columns = [list(index.columns[: index.key_columns])]
            if not index.partial and any(fk and _covered(key_columns, fk) for fk in keys):
                continue
            unused.append(index)
    sizes = _sizes(src, unused + [i for g in duplicates for i in g])
    out = [_duplicate_item(g, src, scans, sizes) for g in duplicates]
    if now is not None:
        out += [_unused_item(i, src, facts, now, sizes) for i in unused]
    return _sorted(out)


def _window(facts: StoreFacts, now: datetime) -> tuple[int, str]:
    """The days the statistics cover and the words for where they start."""
    since = "the statistics were reset on" if facts.reset else "the server started on"
    return (now - facts.window_start).days, f"{since} {facts.window_start.date().isoformat()}"


def _drop(src: Connector, index: _Index) -> str:
    ident = src.dialect.ident
    return f"DROP INDEX {ident(index.schema)}.{ident(index.name)};"


def _unused_item(
    index: _Index, src: Connector, facts: StoreFacts, now: datetime, sizes: dict[tuple[str, str], int]
) -> HealthItem:
    days, since = _window(facts, now)
    table = label_of(index.schema, index.table)
    size = sizes.get((index.schema, index.name))
    takes = "" if size is None else f"; the index takes {_size(size)}"
    return HealthItem(
        type="store.unused_index",
        asset=table,
        summary=f"Index {_plain(index.name)} on {table} was not used in the {days:,} days of the "
        f"server's statistics.",
        evidence=f"No index scans (idx_scan 0) in the {days:,} days of statistics since {since}{takes}.",
        next_step="Confirm that it is not new (Postgres does not record when an index was made), "
        "that no rare job needs it (a month-end report) and that no replica uses it "
        f"(statistics are kept per server), then: {_drop(src, index)}",
    )


def _duplicate_item(
    group: list[_Index],
    src: Connector,
    scans: dict[tuple[str, str], int],
    sizes: dict[tuple[str, str], int],
) -> HealthItem:
    first = group[0]
    table = label_of(first.schema, first.table)

    def used(index: _Index) -> int:
        return scans.get((index.schema, index.name), 0)

    # Kept: what a constraint needs, else a unique one, else the one a CLUSTER sorts by, else
    # the one the planner uses most; by name when nothing tells them apart.
    kept = min(group, key=lambda i: (not i.constraints, not i.unique, not i.clustered, -used(i), i.name))
    drops = [i for i in group if i is not kept and not i.protected]
    names = ", ".join(_plain(i.name) for i in group)
    if drops:
        # Only what the statements drop is named: a protected index of the group stays.
        stay = [_plain(i.name) for i in group if i is not kept and i not in drops]
        also = f" ({', '.join(stay)} stays too: unique, clustered or under a constraint)" if stay else ""
        next_step = (
            f"Keep {_plain(kept.name)}{also} and drop {', '.join(_plain(i.name) for i in drops)}: "
            + " ".join(_drop(src, i) for i in drops)
        )
    elif all(i.constraints for i in group):
        constraints = ", ".join(_plain(c) for i in group for c in i.constraints)
        next_step = (
            f"These constraints enforce the same thing ({constraints}); drop all but one, "
            f"keeping one a foreign key references."
        )
    else:
        next_step = (
            "Each is unique, clustered or under a constraint; drop the one no constraint, no "
            "ON CONFLICT clause and no CLUSTER names."
        )
    known = [sizes[(i.schema, i.name)] for i in group if (i.schema, i.name) in sizes]
    take = f"; together they take {_size(sum(known))}" if len(known) == len(group) else ""
    counts = ", ".join(f"{_plain(i.name)} {used(i):,}" for i in group)
    return HealthItem(
        type="store.duplicate_index",
        asset=table,
        summary=f"{table} has {len(group)} indexes with the same definition: {names}.",
        evidence=f"Each is a {first.method} index on {first.shown}"
        f"{', partial' if first.partial else ''}{take}. Index scans so far: {counts}.",
        next_step=next_step,
    )


def _size(size: int) -> str:
    """A size in bytes as a person reads it: powers of 1024, one decimal from MB up."""
    if size < 1024:
        return f"{size} bytes"
    if size < 1024**2:
        return f"{round(size / 1024):,} kB"
    if size < 1024**3:
        return f"{size / 1024**2:.1f} MB"
    return f"{size / 1024**3:.1f} GB"


# -- store.unindexed_filter (Postgres with pg_stat_statements, spec 059) ------------------------

#: The statements of other logins that filter on a column ran at least this often together,
FILTER_CALLS = 100
#: on a table of at least this many rows,
FILTER_ROWS = 10_000
#: and the column holds at least this many different values (an index on a flag helps nobody).
FILTER_DISTINCT = 100
#: The most often called statements that are read.
FILTER_STATEMENTS = 1000

#: The schema the extension's views live in; no row when the source does not have it.
STATEMENTS_SCHEMA_SQL = (
    "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
    "WHERE e.extname = 'pg_stat_statements'"
)
#: What other logins ran in this database, most called first. The statements of Sahifa's own
#: login are left out here, by user: that is what makes the item free of Sahifa's own reads
#: (ADR-0022). So are statements run inside a function (`toplevel`, Postgres 14 and later, which
#: `pg_stat_statements.track = all` records): a function with SECURITY DEFINER behind a view
#: Sahifa reads runs them as its owner, not as Sahifa. One row per text, with the calls of every
#: login that ran it, so that the limit counts statements and not logins. `{view}` is an
#: identifier pair and `{limit}` a number, both rendered here.
STATEMENTS_SQL = """
SELECT s.query, sum(s.calls), sum(s.total_exec_time)
FROM {view} s
WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND s.userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user)
  AND s.calls > 0 AND s.query IS NOT NULL
  AND coalesce((to_jsonb(s) ->> 'toplevel')::boolean, true)
GROUP BY s.query
ORDER BY sum(s.calls) DESC, s.query
LIMIT {limit}
"""
#: What the view shows in place of a text the login may not read.
HIDDEN_TEXT = "<insufficient privilege>"
#: The names among `{names}` (literals) that more than one table, view or foreign table of the
#: database has, temporary ones of other sessions included. A statement that says such a name
#: without a schema may have meant any of them.
SHARED_NAMES_SQL = """
SELECT c.relname FROM pg_class c
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND c.relname IN ({names})
GROUP BY c.relname HAVING count(*) > 1
"""
#: The first key column of every valid index that is not partial, in the scan's schemas. A
#: partitioned table's index counts (`relkind = 'I'`), which the catalog of spec 058 leaves
#: out; an expression in first place is no column. `{schemas}` is a list of literals.
LEADING_COLUMNS_SQL = """
SELECT n.nspname, c.relname, a.attname
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
WHERE i.indisvalid AND i.indpred IS NULL AND i.indkey[0] > 0
  AND ic.relkind IN ('i', 'I') AND n.nspname IN ({schemas})
"""


def _unindexed_filters(profiles: list[AssetProfile], src: Connector) -> list[HealthItem]:
    scanned = {(p.ref.namespace, p.ref.name): p for p in profiles if not p.error and p.ref.kind == "table"}
    large = {key: p for key, p in scanned.items() if p.population >= FILTER_ROWS}
    if not large:
        return []
    rows = src.query(STATEMENTS_SCHEMA_SQL)
    if not rows:
        return []  # the source does not have the extension: nothing to say
    ident = src.dialect.ident
    schema = str(rows[0][0])
    view = f"{ident(schema)}.{ident('pg_stat_statements')}"
    statements = [
        query_stats.Statement(str(text), int(calls or 0), float(total or 0.0))
        for text, calls, total in src.query(STATEMENTS_SQL.format(view=view, limit=FILTER_STATEMENTS))
    ]
    if len(statements) == FILTER_STATEMENTS:
        log.info("health.statements_limit: only the %d most called statements were read", FILTER_STATEMENTS)
    readable = [s for s in statements if s.text != HIDDEN_TEXT]
    if statements and not readable:
        log.warning(
            "health.statements_hidden: this login may not read other logins' statements "
            "(the role pg_read_all_stats allows it)"
        )
    # Every table of the scan is known to the parser, so that a column is not taken for a
    # large table's when a small one in the same statement has it too.
    tables = {key: frozenset(c.name for c in p.columns) for key, p in scanned.items()}
    names = ", ".join(src.dialect.literal(x) for x in sorted({key[1] for key in tables}))
    shared = frozenset(str(r[0]) for r in src.query(SHARED_NAMES_SQL.format(names=names)))
    use, unread = query_stats.filter_use(readable, tables, shared)
    if unread:
        log.info("health.statements_unread: %d of %d statements were not parsed", unread, len(readable))
    candidates = {
        target: u
        for target, u in use.items()
        if u.calls >= FILTER_CALLS and target[:2] in large and _varied(scanned[target[:2]], target[2])
    }
    if not candidates:
        return []
    schemas = ", ".join(src.dialect.literal(x) for x in sorted({key[0] for key in large}))
    leading = {(str(s), str(t), str(c)) for s, t, c in src.query(LEADING_COLUMNS_SQL.format(schemas=schemas))}
    since = _statements_since(src, f"{ident(schema)}.{ident('pg_stat_statements_info')}")
    out: list[HealthItem] = []
    for (schema_name, table_name, column), u in candidates.items():
        if (schema_name, table_name, column) in leading:
            continue
        profile = large[(schema_name, table_name)]
        table = profile.ref.label
        statements_word = "statement of other logins filters"
        if u.statements != 1:
            statements_word = "statements of other logins filter"
        out.append(
            HealthItem(
                type="store.unindexed_filter",
                asset=table,
                column=column,
                summary=f"{table} is filtered on {_plain(column)} by frequent statements, and no "
                f"index starts with that column.",
                evidence=f"{u.statements:,} {statements_word} {table} on "
                f"{_plain(column)}: {u.calls:,} calls taking {_duration(u.total_ms)} in all{since}. "
                f"The table has {'' if profile.population_exact else 'about '}"
                f"{profile.population:,} rows.{_BARE_NAME if u.bare else ''}",
                next_step="Look at one of the statements with EXPLAIN (pg_stat_statements lists "
                "them); if it reads the whole table: CREATE INDEX ON "
                f"{src.dialect.table(profile.ref)} ({ident(column)});",
            )
        )
    return _sorted(out)


#: Said when a statement named the table without its schema: its search path chose the table.
_BARE_NAME = (
    " The statements name the table without its schema; no other table or view in this "
    "database has that name today."
)


def _varied(profile: AssetProfile, column: str) -> bool:
    """Whether a column holds enough different values for an index to narrow a search; a
    column the profile did not count is given the benefit of the doubt. A sample smaller than
    twice the threshold cannot show that many values: there, half its rows being different
    is enough."""
    needed = FILTER_DISTINCT
    if profile.sampled:
        needed = min(FILTER_DISTINCT, max(2, profile.sample_rows // 2))
    for c in profile.columns:
        if c.name == column:
            return c.distinct is None or c.distinct >= needed
    return False


def _statements_since(src: Connector, info: str) -> str:
    """` since <date>`, the day the statement statistics were last reset; empty where the
    server does not say (before Postgres 14) or will not."""
    try:
        rows = src.query(f"SELECT stats_reset FROM {info}")
    except SourceError:
        return ""
    reset = rows[0][0] if rows else None
    return f" since {reset.date().isoformat()}" if isinstance(reset, datetime) else ""


def _duration(ms: float) -> str:
    """Milliseconds as a person reads them."""
    if ms < 1000:
        return f"{ms:.0f} ms"
    seconds = ms / 1000
    if seconds < 120:
        return f"{seconds:.1f} s"
    if seconds < 7200:
        return f"{seconds / 60:.1f} min"
    return f"{seconds / 3600:.1f} h"


# -- store.duplicate_tables (any source, spec 045) ----------------------------------------------


def _signature(p: AssetProfile) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((c.name, str(c.logical_type)) for c in p.columns))


def _duplicate_tables(profiles: list[AssetProfile], src: Connector) -> list[HealthItem]:
    tables = sorted(
        (p for p in profiles if not p.error and p.ref.kind == "table" and p.population > 0 and p.columns),
        key=lambda p: p.ref.label,
    )
    sigs: dict[str, tuple[list[int], int]] = {}

    def signature_of(p: AssetProfile) -> tuple[list[int], int]:
        if p.ref.label not in sigs:
            try:
                sigs[p.ref.label] = _minhash(src, p)
            except SourceError as e:
                # One table that times out or is refused loses its pairs, not the whole group.
                log.warning("health.duplicate_tables.failed %s: %s", p.ref.label, e)
                sigs[p.ref.label] = ([], 0)
        return sigs[p.ref.label]

    out: list[HealthItem] = []
    for i, a in enumerate(tables):
        for b in tables[i + 1 :]:
            if _signature(a) != _signature(b):
                continue
            sig_a, rows_a = signature_of(a)
            sig_b, rows_b = signature_of(b)
            if not sig_a or not sig_b:
                continue
            matches = sum(1 for x, y in zip(sig_a, sig_b, strict=True) if x == y)
            share = matches / DUPLICATE_HASHES
            if share < DUPLICATE_SHARE:
                continue
            a_label, b_label = a.ref.label, b.ref.label
            out.append(
                HealthItem(
                    type="store.duplicate_tables",
                    asset=a_label,
                    summary=f"{a_label} and {b_label} overlap: an estimated "
                    f"{pct(matches, DUPLICATE_HASHES)} of their rows are shared.",
                    evidence=f"MinHash over {rows_a:,} rows read from {a_label} and {rows_b:,} "
                    f"from {b_label}: {matches} of {DUPLICATE_HASHES} signature positions agree.",
                    next_step=f"Keep one of {a_label} and {b_label} — drop the other, or tell them "
                    f"apart by what loads them.",
                )
            )
    return _sorted(out)


def _minhash(src: Connector, p: AssetProfile) -> tuple[list[int], int]:
    """The MinHash signature of a content-ordered sample of at most `DUPLICATE_ROWS` rows of one
    table, and how many it read (spec 045; the sample by content, spec 047)."""
    cols = [src.dialect.ident(c.name) for c in sorted(p.columns, key=lambda c: c.name)]
    table = src.full_ref(p.ref)
    if p.population <= DUPLICATE_ORDERED_ROWS:
        # The rows with the lowest row hash: the same rows whatever the order or row count.
        rows = src.query(
            f"SELECT {', '.join(cols)} FROM {table} ORDER BY {src.dialect.row_hash(cols)} "
            f"LIMIT {DUPLICATE_ROWS}"
        )
    else:
        rows = src.query(f"SELECT {', '.join(cols)} FROM {table} LIMIT {DUPLICATE_ROWS}")
    sig: list[int] | None = None
    for row in rows:
        digest = hashlib.blake2b(repr(tuple(row)).encode("utf-8", "surrogatepass"), digest_size=8).digest()
        h = int.from_bytes(digest, "big")
        values = [(a * h + b) % _PRIME for a, b in _PERMS]
        sig = values if sig is None else [min(x, y) for x, y in zip(sig, values, strict=True)]
    return sig or [], len(rows)


# -- store.small_files (Iceberg: spec 045, Delta: spec 057) --------------------------------------


def _small_files(profiles: list[AssetProfile], src: Connector) -> list[HealthItem]:
    # A source that is not a `Connector` subclass (a stand-in) has neither kind of table.
    iceberg_file = getattr(src, "iceberg_metadata_file", None)
    delta_location = getattr(src, "delta_table_location", None)
    out: list[HealthItem] = []
    for p in sorted(profiles, key=lambda x: x.ref.label):
        if p.error:
            continue
        metadata = iceberg_file(p.ref) if iceberg_file is not None else None
        delta = delta_location(p.ref) if delta_location is not None else None
        parts: list[tuple[str, tuple[int, int | None]]]
        if metadata is not None:
            literal = src.dialect.literal(metadata)
            sql = f"SELECT file_path, content, status, record_count FROM iceberg_metadata({literal})"
            kind, compact = "Iceberg", "Compact the partition into at most four files"
        elif delta is not None:
            literal = src.dialect.literal(delta)
            sql = f"SELECT partitions, cardinality FROM delta_list_files({literal})"
            kind, compact = "Delta", "Compact the partition into at most four files (OPTIMIZE)"
        else:
            continue
        try:
            rows = src.query(sql)
        except SourceError as e:
            # One table whose files cannot be listed does not cost the others their items.
            log.warning("health.failed small_files of %s: %s", p.ref.label, e)
            continue
        parts = list(_partitions(rows).items()) if metadata is not None else _delta_partitions(rows)
        for partition, (files, records) in sorted(parts, key=lambda x: x[0]):
            if files <= SMALL_FILES_LIMIT:
                continue
            where = f"in partition {partition}" if partition != WHOLE_TABLE else "in the whole table"
            counted = "." if records is None else f", {records:,} records in them."
            out.append(
                HealthItem(
                    type="store.small_files",
                    asset=p.ref.label,
                    summary=f"{kind} table {p.ref.label} has {files} data files {where}.",
                    evidence=f"{files} data files {where} of the newest version{counted}",
                    next_step=f"{compact}, and have the writer produce fewer, larger files.",
                )
            )
    return _sorted(out)


#: `delta_list_files` gives this as the record count of a file whose log entry has no
#: statistics: the largest UBIGINT, not NULL.
DELTA_NO_COUNT = 2**64 - 1
#: A partition value is shown up to this length.
PARTITION_VALUE_MAX = 40


def _delta_partitions(rows: list[tuple[Any, ...]]) -> list[tuple[str, tuple[int, int | None]]]:
    """Live data files and records per partition of a Delta table, from `delta_list_files`:
    the partition as shown, its files and its records.

    The records of a partition are None when the log holds no count for one of its files.
    Partitions are told apart by their full values, so two that are shown alike (long values
    with one beginning) stay two entries."""
    out: dict[tuple[tuple[str, str], ...], tuple[int, int | None]] = {}
    for values, records in rows:
        key = tuple((str(k), str(v)) for k, v in values.items()) if isinstance(values, dict) else ()
        files, have = out.get(key, (0, 0))
        unknown = records is None or int(records) >= DELTA_NO_COUNT
        total = None if have is None or unknown else have + int(records)
        out[key] = (files + 1, total)
    return [(_delta_partition_of(dict(key)), counts) for key, counts in out.items()]


def _delta_partition_of(values: Any) -> str:
    """`column=value, column=value` as DuckDB hands the partition values over: a dict in the
    order of the column names (not the table's own order), a missing value as the text `NULL`.

    A value is data: it is shown on one line and up to `PARTITION_VALUE_MAX` characters."""
    if not isinstance(values, dict) or not values:
        return WHOLE_TABLE
    return ", ".join(f"{_one_line(k)}={_one_line(v)}" for k, v in values.items())


def _one_line(value: Any) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in str(value))
    return text if len(text) <= PARTITION_VALUE_MAX else text[: PARTITION_VALUE_MAX - 1] + "…"


def _partitions(rows: list[tuple[Any, ...]]) -> dict[str, tuple[int, int]]:
    """Data files and records per partition: the path between `/data/` and the file's name.

    A manifest entry the snapshot deleted (`status = 'DELETED'`) is not a live file: after a
    compaction the old files are still listed there and must not be counted."""
    out: dict[str, tuple[int, int]] = {}
    for path, content, status, records in rows:
        if str(content or "").upper() != "DATA" or str(status or "").upper() == "DELETED":
            continue
        partition = _partition_of(str(path))
        files, have = out.get(partition, (0, 0))
        out[partition] = (files + 1, have + int(records or 0))
    return out


def _partition_of(path: str) -> str:
    # The last `/data/` is the table's own: a location like `/opt/data/...` is not its data folder.
    rest = path.rsplit("/data/", 1)[1] if "/data/" in path else path
    folder = rest.rsplit("/", 1)[0] if "/" in rest else ""
    return folder or WHOLE_TABLE


def _sorted(items: list[HealthItem]) -> list[HealthItem]:
    return sorted(items, key=lambda h: (h.asset, h.column or "", h.type))

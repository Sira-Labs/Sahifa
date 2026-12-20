"""Entity resolution with Splink (spec 042, check 27).

A table of records — customers, suppliers, contacts — is linked with Splink's
Fellegi–Sunter model: the table's identifying columns are compared on each candidate pair
the blocking rules put together, and the model is fitted unsupervised
(expectation-maximisation on DuckDB) on the sample itself. A pair whose match probability
reaches `THRESHOLD` is a probable duplicate pair; the rows of one cluster of links are one
entity written more than once.

The module is pure: it reads no source. `resolve` takes the rows it is given (the scan reads
them, `scan.NearDuplicates`), so the same rows always give the same links.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .models import ColumnProfile, LogicalType

log = logging.getLogger(__name__)

#: The columns a linkage compares, at most: the most distinct ones, as an identifier tells
#: rows apart.
MAX_COLUMNS = 5
#: Rows read for the linkage: a blocking rule's candidate pairs grow with the square of its
#: largest block, so a table with more rows is linked on its first MATCH_ROWS rows.
MATCH_ROWS = 2_000
#: Rows fewer than this cannot fit a model: nothing is linked.
MIN_ROWS = 30
#: Match probability from which a pair of rows is a probable duplicate.
THRESHOLD = 0.9
#: Characters of the normalised value a blocking rule groups by.
BLOCK_CHARS = 3
#: Largest block a blocking rule may have — a block of n rows makes n(n-1)/2 pairs.
MAX_BLOCK = 250
#: Blocking rules (columns) that generate the candidate pairs, at most.
MAX_BLOCKING = 4
#: The seed of the u estimation: the same sample gives the same model.
SEED = 1
#: Characters of each value shown in an example.
SHOWN = 40
#: Characters of a header column of the linkage's own table.
_UID = "sahifa_uid"
_COLUMN = "sahifa_c{}"
_BLOCK = "sahifa_b{}"


@dataclass(frozen=True)
class Link:
    """A linked pair of rows: their ids in the order read, and what the model said of it."""

    left: int
    right: int
    weight: float
    probability: float


@dataclass(frozen=True)
class Cluster:
    """Rows that are one entity written more than once, and the strongest link between them."""

    ids: tuple[int, ...]
    left: int
    right: int
    weight: float


@dataclass(frozen=True)
class Resolution:
    """What a linkage found on the rows read."""

    rows: int
    columns: tuple[str, ...]
    links: tuple[Link, ...] = ()
    clusters: tuple[Cluster, ...] = ()
    table: tuple[tuple[Any, ...], ...] = ()

    @property
    def duplicates(self) -> int:
        """Rows that repeat another row: every member of a cluster but the first."""
        return sum(len(c.ids) - 1 for c in self.clusters)

    def examples(self, limit: int = 5) -> list[tuple[str, int]]:
        """The strongest link of each of the first clusters, written out with its match
        weight, and the number of rows that share the record (`semantics.mask` masks the
        whole text when a compared column is personal)."""
        values = {int(row[0]): row[1:] for row in self.table}
        out: list[tuple[str, int]] = []
        for cluster in self.clusters[:limit]:
            left, right = values.get(cluster.left), values.get(cluster.right)
            if left is None or right is None:
                continue
            out.append(
                (
                    f"{_record(left)} ≈ {_record(right)} (match weight {cluster.weight:.1f})",
                    len(cluster.ids),
                )
            )
        return out


def _record(values: Sequence[Any]) -> str:
    """One row as an example shows it: its values, each cut at SHOWN characters."""
    shown = [str(v).strip()[:SHOWN] for v in values if v is not None and str(v).strip()]
    return " | ".join(shown) if shown else "no value"


def matching_columns(columns: Sequence[ColumnProfile]) -> list[ColumnProfile]:
    """The columns a linkage may compare: the text columns whose values tell rows apart,
    most distinct first, at most MAX_COLUMNS."""
    found = [
        c
        for c in columns
        if c.logical_type == LogicalType.TEXT and (c.distinct or 0) >= 2 and c.non_null >= 2
    ]
    found.sort(key=lambda c: (-(c.distinct or 0), c.name))
    return found[:MAX_COLUMNS]


def normalise(value: Any) -> str | None:
    """A value as the model compares it: lower case, runs of whitespace as one space."""
    if value is None:
        return None
    return " ".join(str(value).split()).lower()


def blocking_columns(columns: Sequence[str], values: Mapping[str, Sequence[str | None]]) -> list[str]:
    """The columns whose first BLOCK_CHARS characters are a usable blocking key: every block
    has at most MAX_BLOCK rows, and at least one block holds two rows or more."""
    out: list[str] = []
    for c in columns:
        blocks: dict[str, int] = {}
        for v in values[c]:
            if v is None:
                continue
            key = v[:BLOCK_CHARS]
            blocks[key] = blocks.get(key, 0) + 1
        if blocks and max(blocks.values()) <= MAX_BLOCK and any(n > 1 for n in blocks.values()):
            out.append(c)
    return out[:MAX_BLOCKING]


def resolve(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> Resolution:
    """Link the rows read — each `(uid, value of each column)` — with Splink on DuckDB."""
    cols = tuple(str(c) for c in columns)
    table = tuple(tuple(r) for r in rows)
    if len(cols) < 2 or len(table) < MIN_ROWS:
        return Resolution(len(table), cols, table=table)
    normalised = {c: [normalise(r[i + 1]) for r in table] for i, c in enumerate(cols)}
    blocking = blocking_columns(cols, normalised)
    if not blocking:
        return Resolution(len(table), cols, table=table)
    links = _predict(cols, table, normalised, blocking)
    clusters = _clusters(links)
    return Resolution(len(table), cols, tuple(links), tuple(clusters), table)


def header_names(cols: Sequence[str]) -> tuple[str, list[str], list[str]]:
    """The linkage's own column names — a source column can have any name, and none of them
    may meet "sahifa_uid" or the blocking keys. Identifiers are case-insensitive, so the
    names are compared without case: a column `Sahifa_Uid` meets `sahifa_uid`."""
    taken = {c.lower() for c in cols}
    uid = _UID
    while uid.lower() in taken:
        uid += "_"
    taken.add(uid.lower())
    names, blocks = [], []
    for i in range(len(cols)):
        name = _COLUMN.format(i)
        while name.lower() in taken or name.lower() == uid.lower():
            name += "_"
        names.append(name)
        taken.add(name.lower())
        block = _BLOCK.format(i)
        while block.lower() in taken:
            block += "_"
        blocks.append(block)
        taken.add(block.lower())
    return uid, names, blocks


def _predict(
    cols: Sequence[str],
    table: Sequence[tuple[Any, ...]],
    normalised: Mapping[str, Sequence[str | None]],
    blocking: Sequence[str],
) -> list[Link]:
    """Fit the model on the rows and return the linked pairs, the strongest first."""
    import pyarrow as pa
    from splink import DuckDBAPI, Linker, SettingsCreator, block_on
    from splink.comparison_library import JaroWinklerAtThresholds

    uid, names, blocks = header_names(cols)
    data: dict[str, list[Any]] = {uid: [int(r[0]) for r in table]}
    for col, name in zip(cols, names, strict=True):
        data[name] = list(normalised[col])
    blocking_names: list[str] = []
    for col in blocking:
        i = list(cols).index(col)
        data[blocks[i]] = [None if v is None else v[:BLOCK_CHARS] for v in normalised[col]]
        blocking_names.append(blocks[i])
    frame = pa.table(data)
    api = DuckDBAPI()
    registered = api.register(frame, dataset_display_name="sahifa_rows")
    settings = SettingsCreator(
        link_type="dedupe_only",
        comparisons=[JaroWinklerAtThresholds(name, [0.9, 0.7]) for name in names],
        blocking_rules_to_generate_predictions=[block_on(name) for name in blocking_names],
        unique_id_column_name=uid,
    )
    n = len(table)
    max_pairs = min(999_999, n * (n - 1) // 2)

    def fitted() -> Any:
        """A fresh linker with the u estimate, ready for one EM pass."""
        candidate = Linker(registered, settings, log_level="ERROR")
        candidate.training.estimate_u_using_random_sampling(max_pairs=max_pairs, seed=SEED)
        return candidate

    # The EM pass trains on a blocking rule, the finest blocks first (most distinct keys).
    # A rule whose prefix is almost constant — "+49" for a phone column, "DE…" for an IBAN —
    # yields pairs that share no other evidence, and the pass can drive a level's m below what a
    # double can hold (a level no match reaches): Splink then refuses the parameters. Try the
    # next rule in a fresh linker, and if every rule fails, keep the comparison levels' default
    # m values with the estimated u.
    order = sorted(
        blocking_names,
        key=lambda name: len({key for key in data[name] if key is not None}),
        reverse=True,
    )
    linker = None
    for name in order:
        candidate = fitted()
        try:
            candidate.training.estimate_parameters_using_expectation_maximisation(block_on(name))
        except Exception:  # Splink raises ValueError when a level's m underflows; DuckDB too
            log.info("near_duplicates.em_failed %s", name, exc_info=True)
            continue
        linker = candidate
        break
    if linker is None:
        log.warning(
            "near_duplicates.em_fallback %s: every EM pass failed, default m kept",
            ";".join(blocking_names),
        )
        linker = fitted()
    predicted = linker.inference.predict(threshold_match_probability=THRESHOLD)
    out: list[Link] = []
    for record in predicted.as_record_list():
        left, right = int(record[f"{uid}_l"]), int(record[f"{uid}_r"])
        out.append(
            Link(
                left=min(left, right),
                right=max(left, right),
                weight=float(record["match_weight"]),
                probability=float(record["match_probability"]),
            )
        )
    out.sort(key=lambda link: (-link.weight, link.left, link.right))
    return out


def _clusters(links: Sequence[Link]) -> list[Cluster]:
    """The connected groups of linked rows, the strongest link's weight first."""
    parent: dict[int, int] = {}

    def root(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for link in links:
        a, b = root(link.left), root(link.right)
        if a != b:
            parent[max(a, b)] = min(a, b)
    members: dict[int, list[int]] = {}
    for x in parent:
        members.setdefault(root(x), []).append(x)
    strongest: dict[int, Link] = {}
    for link in links:
        group = root(link.left)
        if group not in strongest or link.weight > strongest[group].weight:
            strongest[group] = link
    out = [
        Cluster(
            ids=tuple(sorted(ids)),
            left=strongest[group].left,
            right=strongest[group].right,
            weight=strongest[group].weight,
        )
        for group, ids in members.items()
        if len(ids) > 1
    ]
    out.sort(key=lambda cluster: (-cluster.weight, cluster.ids))
    return out

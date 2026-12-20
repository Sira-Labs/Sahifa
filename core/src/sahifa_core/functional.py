"""Approximate functional dependencies mined from a sample (spec 041, check 22).

A functional dependency X → A holds when any two rows that agree on X agree on A. Mined from
data it is never exact: a few rows usually break it. The search is HyFD-style on a sample —
first candidate the agreeing rows of one- and two-column determinants, then keep the minimal
ones — and judges each candidate by the share of the rows it applies to that break it (the
G1 error of the profiler literature).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any

from . import europe, semantics
from .models import ColumnProfile

#: Rows read from the table for the search.
SAMPLE_ROWS = 1000
#: At most this many columns are searched; a wide table is searched on its coarsest columns.
MAX_COLUMNS = 8
#: A column with more distinct values is too fine-grained to be a determinant or dependent.
MAX_DISTINCT = 500
#: Determinants of one or two columns are searched; wider ones are out of scope.
MAX_DETERMINANT = 2
#: A candidate must apply to at least this many rows.
MIN_ROWS = 30
#: At most this share of the rows a candidate applies to may break it.
MAX_VIOLATION_SHARE = 0.02
#: A table proposes at most this many dependencies, strongest first.
MAX_PROPOSALS = 5


@dataclass(frozen=True)
class Candidate:
    """One approximate dependency found in the sample."""

    determinant: tuple[str, ...]
    dependent: str
    rows: int  # rows of the sample with no null in any of the candidate's columns
    violations: int  # rows that do not carry their determinant group's most frequent value
    groups: int  # distinct determinant values among those rows

    @property
    def confidence(self) -> float:
        return 1.0 - self.violations / self.rows if self.rows else 0.0


def dependency_columns(columns: Sequence[ColumnProfile]) -> list[ColumnProfile]:
    """The columns a dependency search may use, in search order.

    Not personal (by name or inferred semantic type), not constant, not unique, between 2 and
    `MAX_DISTINCT` distinct values and at least `MIN_ROWS` non-null rows. Ordered by (distinct
    values, name) so the choice does not depend on the table's column order; at most
    `MAX_COLUMNS` are kept."""
    out: list[ColumnProfile] = []
    for col in columns:
        if col.distinct is None or col.non_null < MIN_ROWS:
            continue
        if col.distinct < 2 or col.distinct > MAX_DISTINCT or col.distinct >= col.non_null:
            continue
        if europe.is_personal_column(col) or col.semantic_type in semantics.PERSONAL:
            continue
        out.append(col)
    out.sort(key=lambda c: (c.distinct or 0, c.name))
    return out[:MAX_COLUMNS]


def _rank(c: Candidate) -> tuple[float, int, int, tuple[str, ...], str]:
    return (-c.confidence, len(c.determinant), c.violations, c.determinant, c.dependent)


def discover(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[Candidate]:
    """The approximate dependencies of `rows` (one tuple per row, in `columns` order).

    Determinants of one column are searched first, then of two columns; a pair is skipped for
    a dependent that one of its columns already determines. Rows with a null in a determinant
    column or in the dependent are outside that candidate. A candidate is kept when at least
    `MIN_ROWS` rows apply, its distinct determinant values are at most half of the rows counted
    (so the determinant repeats), determinant and dependent both hold at least two distinct
    values, and at most `MAX_VIOLATION_SHARE` of the rows break it. Sorted strongest first
    (`_rank`)."""
    if len(columns) < 2 or len(rows) < MIN_ROWS:
        return []
    names = list(columns)
    width = len(names)
    values = [[row[i] for row in rows] for i in range(width)]
    usable = [i for i in range(width) if sum(1 for v in values[i] if v is not None) >= MIN_ROWS]
    found: list[Candidate] = []
    minimal: dict[int, set[tuple[int, ...]]] = {}
    for size in range(1, MAX_DETERMINANT + 1):
        for det in combinations(usable, size):
            groups: dict[tuple[Any, ...], list[int]] = {}
            for i, row in enumerate(rows):
                key = tuple(row[c] for c in det)
                if any(v is None for v in key):
                    continue
                groups.setdefault(key, []).append(i)
            if len(groups) < 2:
                continue
            for dep in usable:
                if dep in det:
                    continue
                if any(set(part) <= set(det) for part in minimal.get(dep, ())):
                    continue
                dep_values = values[dep]
                total = breaking = used = 0
                distinct_dep: set[Any] = set()
                for idx in groups.values():
                    counts: dict[Any, int] = {}
                    for i in idx:
                        v = dep_values[i]
                        if v is not None:
                            counts[v] = counts.get(v, 0) + 1
                    if not counts:
                        continue
                    used += 1
                    total += sum(counts.values())
                    if len(distinct_dep) < 2:
                        distinct_dep |= set(counts)
                    if len(counts) > 1:
                        breaking += sum(counts.values()) - max(counts.values())
                if total < MIN_ROWS or used < 2 or len(distinct_dep) < 2:
                    continue
                if used > total / 2:
                    continue
                if breaking > total * MAX_VIOLATION_SHARE:
                    continue
                cand = Candidate(
                    determinant=tuple(names[c] for c in det),
                    dependent=names[dep],
                    rows=total,
                    violations=breaking,
                    groups=used,
                )
                found.append(cand)
                minimal.setdefault(dep, set()).add(tuple(det))
    found.sort(key=_rank)
    return found

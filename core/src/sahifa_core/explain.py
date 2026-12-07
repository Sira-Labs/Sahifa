"""Where a check's failing rows cluster (spec 030).

For a finding, the rows of its table are split by the values of another column, and each
segment's share of the failing rows is compared with its share of all rows (MacroBase DIFF,
one attribute at a time). A segment explains a finding when it holds most of the failing rows,
fails far more often than the table as a whole, and holds more of them than chance would put
there. At most one segment is named: the one with the largest share of the failing rows
(Data X-Ray's preference for the fewest features that cover the errors).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

# A segment explains a finding from these marks on.
MIN_SUPPORT = 0.5  # share of the failing rows that lie in the segment
MIN_LIFT = 2.0  # failure rate in the segment against the failure rate of all rows
MIN_FAILED = 5  # failing rows in the segment
ALPHA = 0.001  # chance is ruled out at one in a thousand, over all segments looked at


@dataclass(frozen=True)
class Segment:
    """The rows with one value of one column: how many a check evaluated and how many failed."""

    column: str
    value: str | None
    failed: int
    rows: int


@dataclass(frozen=True)
class Cluster:
    """A segment that explains a finding, with the numbers behind it."""

    segment: Segment
    failed: int  # failing rows in all segments
    rows: int  # evaluated rows in all segments

    @property
    def support(self) -> float:
        return self.segment.failed / self.failed

    @property
    def lift(self) -> float:
        return (self.segment.failed / self.segment.rows) / (self.failed / self.rows)


def binomial_tail(k: int, n: int, p: float) -> float:
    """P(X >= k) for X ~ Binomial(n, p): how often chance alone puts k or more of n failing
    rows into a segment that holds the share p of all rows."""
    if k <= 0:
        return 1.0
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    log_p, log_q = math.log(p), math.log1p(-p)
    total = 0.0
    for i in range(k, n + 1):
        log_term = (
            math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q
        )
        term = math.exp(log_term)
        total += term
        # Past the mode the terms only fall: stop when one no longer adds anything (also when
        # it has underflowed to zero, which a comparison with the total alone would miss).
        if i > n * p and term <= total * 1e-15:
            break
    return min(1.0, total)


def cluster(segments: Sequence[Segment]) -> Cluster | None:
    """The segment of one column that explains the failing rows, or None.

    `segments` are all values of the column, so their sums are the check's evaluated and
    failing rows on that column's non-missing and missing values alike."""
    failed, rows = sum(s.failed for s in segments), sum(s.rows for s in segments)
    if failed < MIN_FAILED or rows <= failed:
        return None
    best: Cluster | None = None
    for s in segments:
        if s.failed < MIN_FAILED or s.rows >= rows:
            continue
        found = Cluster(segment=s, failed=failed, rows=rows)
        if found.support < MIN_SUPPORT or found.lift < MIN_LIFT:
            continue
        if binomial_tail(s.failed, failed, s.rows / rows) >= ALPHA / len(segments):
            continue
        if best is None or (found.support, found.lift) > (best.support, best.lift):
            best = found
    return best


def clearest(found: Sequence[Cluster]) -> Cluster | None:
    """Of the clusters of several columns, the one that holds most of the failing rows; among
    equals the one that stands out most."""
    return max(found, key=lambda c: (c.support, c.lift), default=None)

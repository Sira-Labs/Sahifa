"""The connector protocol every source implements (docs/architecture/03-system-architecture.md)."""

from __future__ import annotations

import contextlib
import logging
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Literal, Self

from ..models import AssetInfo, AssetRef, SourceAccess
from ..sql import Dialect

log = logging.getLogger("sahifa_core.connectors")


@dataclass(frozen=True)
class Relation:
    """A sampled view of one asset that later queries select from.

    `prefix` is prepended to every query (a CTE on engines where the sample cannot be
    materialised in a read-only session); `ref` is what follows `FROM`. `full` is the whole
    asset, used where a check must see every row (foreign-key parents, freshness).
    """

    asset: AssetRef
    ref: str
    full: str
    prefix: str = ""
    method: str = "full"

    def query(self, body: str) -> str:
        return self.prefix + body


class Connector(ABC):
    """A read-only handle on one source."""

    kind: Literal["duckdb", "postgres"]
    dialect: Dialect
    label: str

    def __init__(self) -> None:
        self.queries = 0

    @abstractmethod
    def list_assets(self) -> list[AssetRef]: ...

    @abstractmethod
    def describe(self, ref: AssetRef) -> AssetInfo: ...

    @abstractmethod
    def count_rows(self, ref: AssetRef, info: AssetInfo) -> tuple[int, bool]:
        """Population size and whether it is exact (False: a planner estimate)."""

    @abstractmethod
    def sample(self, ref: AssetRef, rows: int, seed: int, population: int) -> Relation:
        """Draw the scan's sample of `rows` rows (0: every row) reproducibly from `seed`."""

    def full_ref(self, ref: AssetRef) -> str:
        """What follows FROM to read every row of `ref`."""
        return self.dialect.table(ref)

    def view_definition(self, ref: AssetRef) -> str | None:
        """The SQL of a view, for column lineage (spec 044); None when the source cannot tell."""
        return None

    @abstractmethod
    def _execute(self, sql: str) -> list[tuple[Any, ...]]: ...

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        self.queries += 1
        log.debug("query", extra={"sql": sql})
        return self._execute(sql)

    @contextlib.contextmanager
    def time_limit(self) -> Iterator[None]:
        """While the block runs, a statement that takes longer than the session's statement
        timeout is stopped (`SourceError`). For statements a person wrote (spec 034). The
        default does nothing: an engine with a statement timeout of its own enforces it on
        every statement."""
        yield

    def release(self, relation: Relation) -> None:  # noqa: B027 - optional hook
        """Free what `sample` created; the default does nothing."""

    def access_report(self) -> SourceAccess:
        """What this login or process may do on the source (spec 021); `unknown` by default."""
        return SourceAccess(verdict="unknown", reason=f"no access check for {self.kind} sources")

    def iceberg_metadata_file(self, ref: AssetRef) -> str | None:
        """The metadata file an Iceberg table is read at (spec 032); None for any other asset
        (spec 045: the store health item `store.small_files` lists its data files)."""
        return None

    def delta_table_location(self, ref: AssetRef) -> str | None:
        """Where the Delta table behind an asset lies (spec 057); None for any other asset
        (`store.small_files` lists its data files)."""
        return None

    @abstractmethod
    def close(self) -> None: ...

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

"""Column lineage, and a finding's root cause followed upstream (spec 044).

Edges run from an upstream column to the column of a view or model that takes its value from
it. Three sources feed the edges: the SQL of views the source defines (read during a scan),
dbt model SQL (`ref`, `source`, `this`) and OpenLineage `columnLineage` events. The SQL is
parsed with SQLGlot; nothing from the data is kept, only column names and the SQL projection
that computes a column (no literal from the data is ever part of a view's projection text, and
the text is truncated anyway).
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .errors import SahifaError
from .models import (
    AssetLineage,
    AssetRef,
    ColumnRef,
    LineageEdge,
    UpstreamColumn,
    label_of,
)

MAX_EXPRESSION_CHARS = 300
MAX_HOPS = 8
STAR = "*"
MAX_OPENLINEAGE_EVENTS = 1000

ModelSource = Literal["view", "dbt"]


class LineageError(SahifaError):
    """SQL, Jinja or an event that cannot be turned into lineage edges."""


def _short(text: str) -> str:
    """A single line of SQL, cut at the expression limit."""
    line = " ".join(text.split())
    if len(line) <= MAX_EXPRESSION_CHARS:
        return line
    return line[: MAX_EXPRESSION_CHARS - 1].rstrip() + "…"


# -- the parser --------------------------------------------------------------------------------


@dataclass
class _Source:
    """What one FROM item offers: its columns and the upstream columns they come from."""

    base: AssetRef | None = None
    # Lower-case column name → the upstream columns it derives from.
    outputs: dict[str, list[ColumnRef]] = field(default_factory=dict)
    # Column names in order, for `*`.
    names: list[str] = field(default_factory=list)
    # Origins of `*` when the columns are unknown: one `*` column of the base table.
    wildcard: list[ColumnRef] = field(default_factory=list)

    def origin_of(self, column: str) -> list[ColumnRef]:
        key = column.lower()
        if key in self.outputs:
            return list(self.outputs[key])
        if self.base is not None and self.wildcard:
            # An unknown table: the column is named as written and is its own origin.
            return [ColumnRef(namespace=self.base.namespace, asset=self.base.name, column=column)]
        return []

    def star(self) -> list[tuple[str, list[ColumnRef]]]:
        """The `*` of this source: (column name, origins), in order."""
        if self.wildcard:
            return [(STAR, list(self.wildcard))]
        return [(name, list(self.outputs.get(name.lower(), []))) for name in self.names]


@dataclass
class _Out:
    """One output column of a query, before it becomes edges of the view."""

    name: str
    origins: list[ColumnRef]
    expression: str | None = None


@dataclass
class _Query:
    outputs: list[_Out]

    def names(self) -> list[str]:
        return [o.name for o in self.outputs]

    def origin_map(self) -> dict[str, list[ColumnRef]]:
        return _origin_map(self.outputs)


def _unique(refs: Iterable[ColumnRef]) -> list[ColumnRef]:
    out: list[ColumnRef] = []
    seen: set[tuple[str, str, str]] = set()
    for ref in refs:
        if ref.key not in seen:
            seen.add(ref.key)
            out.append(ref)
    return out


def _origin_map(outputs: Sequence[_Out]) -> dict[str, list[ColumnRef]]:
    """Output column name (lower-case) → the upstream columns it derives from."""
    out: dict[str, list[ColumnRef]] = {}
    for o in outputs:
        key = o.name.lower()
        out[key] = _unique([*out.get(key, []), *o.origins])
    return out


def _renamed(outputs: list[_Out], alias: exp.Expression | None) -> list[_Out]:
    """Apply an alias column list (`WITH x(y) AS …`, `(SELECT …) AS x(y)`) by position."""
    columns = list(alias.args.get("columns") or []) if isinstance(alias, exp.TableAlias) else []
    if not columns:
        return outputs
    names = [c.name for c in columns]
    return [
        _Out(names[i] if i < len(names) else o.name, o.origins, o.expression) for i, o in enumerate(outputs)
    ]


def _named(outputs: list[_Out], given: Sequence[str] | None) -> list[_Out]:
    """Name the outputs by position when the source told us the view's columns."""
    if given and len(outputs) == 1 and outputs[0].name == STAR:
        # `SELECT *` over a table the scan does not know: every known column of the view
        # derives from that table's `*`.
        return [_Out(name, list(outputs[0].origins), outputs[0].expression) for name in given]
    if given is not None and len(given) == len(outputs):
        return [
            _Out(name=name, origins=o.origins, expression=o.expression)
            for name, o in zip(given, outputs, strict=True)
        ]
    named: list[_Out] = []
    for i, o in enumerate(outputs):
        named.append(_Out(name=o.name or f"column_{i + 1}", origins=o.origins, expression=o.expression))
    return named


class _Parser:
    """Turns one SQL statement (or dbt model) into the lineage of one asset."""

    def __init__(
        self,
        asset: AssetRef,
        dialect: str,
        columns: Sequence[str] | None,
        known: Mapping[str, Sequence[str]] | None,
        source: ModelSource,
    ) -> None:
        self.asset = asset
        self.dialect = dialect
        self.columns = list(columns) if columns else None
        self.known = {k.lower(): list(v) for k, v in (known or {}).items()}
        self.source = source

    # -- table references ------------------------------------------------------------------

    def table_ref(self, table: exp.Table) -> AssetRef:
        name = table.name
        namespace = ".".join(p for p in (table.catalog, table.db) if p)
        if self.dialect == "duckdb" and namespace == "main":
            # `main.orders` is explicitly the empty namespace's table, not the view's schema.
            return AssetRef(namespace="", name=name)
        if not namespace:
            for candidate in dict.fromkeys((self.asset.namespace, "")):
                if label_of(candidate, name).lower() in self.known:
                    return AssetRef(namespace=candidate, name=name)
            # Neither the view's schema nor the empty namespace has it: the empty one.
            return AssetRef(namespace="", name=name)
        return AssetRef(namespace=namespace, name=name)

    def base_source(self, ref: AssetRef) -> _Source:
        columns = self.known.get(ref.label.lower())
        if columns:
            return _Source(
                base=ref,
                outputs={
                    c.lower(): [ColumnRef(namespace=ref.namespace, asset=ref.name, column=c)] for c in columns
                },
                names=list(columns),
            )
        return _Source(base=ref, wildcard=[ColumnRef(namespace=ref.namespace, asset=ref.name, column=STAR)])

    # -- queries ---------------------------------------------------------------------------

    def query(
        self,
        node: exp.Expression,
        ctes: dict[str, _Source],
        given: Sequence[str] | None = None,
        outer: Sequence[tuple[str | None, _Source]] = (),
    ) -> _Query:
        if isinstance(node, exp.Subquery):
            return self.query(node.this, ctes, given, outer)
        if isinstance(node, exp.Union):
            return self._union(node, ctes, given, outer)
        if isinstance(node, exp.Paren):
            return self.query(node.this, ctes, given, outer)
        if not isinstance(node, exp.Select):
            raise LineageError(f"not a SELECT: {node.key}")
        local = self._with(node, ctes)
        sources = self._sources_of(node, local)
        outputs: list[_Out] = []
        for projection in node.expressions:
            outputs.extend(self._projection(projection, sources, local, outer))
        return _Query(_named(outputs, given))

    def _with(self, node: exp.Select | exp.Union, ctes: dict[str, _Source]) -> dict[str, _Source]:
        """The CTEs of a query, in scope for it: earlier CTEs are visible to later ones."""
        local = dict(ctes)
        with_ = node.args.get("with_")
        if with_ is None:
            return local
        recursive = bool(with_.args.get("recursive"))
        for cte in with_.expressions:
            name = cte.alias_or_name
            if recursive:
                # A recursive CTE reads itself: an empty binding of itself until it is defined.
                local[name.lower()] = _Source()
            outputs = _renamed(self.query(cte.this, local).outputs, cte.args.get("alias"))
            local[name.lower()] = _Source(outputs=_origin_map(outputs), names=[o.name for o in outputs])
        return local

    def _union(
        self,
        node: exp.Union,
        ctes: dict[str, _Source],
        given: Sequence[str] | None,
        outer: Sequence[tuple[str | None, _Source]] = (),
    ) -> _Query:
        """A UNION's columns are its branches' columns by position; a branch of unknown width
        (`SELECT *` over a table the scan does not know) applies to every position."""
        local = self._with(node, ctes)
        results = [self.query(branch, local, outer=outer) for branch in _branches(node)]

        def unknown_width(result: _Query) -> bool:
            return len(result.outputs) == 1 and result.outputs[0].name == STAR

        known = [r for r in results if not unknown_width(r)]
        lead = known[0] if known else results[0]
        width = max((len(r.outputs) for r in known), default=1)
        names = lead.names()
        if given is not None and len(given) == width:
            names = list(given)
        outputs: list[_Out] = []
        for i in range(width):
            name = names[i] if i < len(names) and names[i] else f"column_{i + 1}"
            for result in results:
                if unknown_width(result):
                    src = result.outputs[0]
                elif i < len(result.outputs):
                    src = result.outputs[i]
                else:
                    continue
                # One output per branch: each edge keeps the expression of the branch it
                # comes from (a plain copy is None, `lower(b)` stays `lower(b)`).
                outputs.append(_Out(name, list(src.origins), src.expression))
        return _Query(outputs)

    def _sources_of(self, node: exp.Select, ctes: dict[str, _Source]) -> list[tuple[str | None, _Source]]:
        items: list[exp.Expression] = []
        from_ = node.args.get("from_")
        if from_ is not None:
            items.append(from_.this)
        for join in node.args.get("joins") or []:
            items.append(join.this)
        sources: list[tuple[str | None, _Source]] = []
        for item in items:
            sources.extend(self._from_item(item, ctes))
        return sources

    def _from_item(self, item: exp.Expression, ctes: dict[str, _Source]) -> list[tuple[str | None, _Source]]:
        """One FROM or JOIN item; DuckDB's `FROM (a JOIN b …)` is a join group, not a query."""
        if isinstance(item, exp.Paren):
            return self._from_item(item.this, ctes)
        if isinstance(item, exp.Subquery):
            inner = item.this
            if isinstance(inner, exp.Paren):
                inner = inner.this
            if isinstance(inner, exp.Select | exp.Union):
                outputs = _renamed(self.query(inner, ctes).outputs, item.args.get("alias"))
                alias = item.alias_or_name.lower() or None
                return [(alias, _Source(outputs=_origin_map(outputs), names=[o.name for o in outputs]))]
            return self._from_item(inner, ctes)
        if isinstance(item, exp.Table):
            if not isinstance(item.this, exp.Identifier):
                # A table function (`generate_series`, `read_csv`, `unnest`): there is no asset
                # behind it, so it adds no source — and no edge to an asset with an empty name.
                return []
            name = item.name
            if not item.db and not item.catalog and name.lower() in ctes:
                source = ctes[name.lower()]
            else:
                source = self.base_source(self.table_ref(item))
            out: list[tuple[str | None, _Source]] = [(item.alias_or_name.lower() or None, source)]
            for join in item.args.get("joins") or []:
                out.extend(self._from_item(join.this, ctes))
            return out
        return []

    # -- projections -----------------------------------------------------------------------

    def _projection(
        self,
        projection: exp.Expression,
        sources: list[tuple[str | None, _Source]],
        ctes: dict[str, _Source],
        outer: Sequence[tuple[str | None, _Source]] = (),
    ) -> list[_Out]:
        if isinstance(projection, exp.Star):
            out: list[_Out] = []
            for _alias, source in sources:
                out.extend(_Out(name, origins) for name, origins in source.star())
            return out
        if isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
            key = projection.table.lower()
            for alias, source in sources:
                if alias == key:
                    return [_Out(name, origins) for name, origins in source.star()]
            return [_Out(STAR, [])]
        if isinstance(projection, exp.Column):
            return [_Out(projection.name, self._column(projection, sources, outer))]
        if isinstance(projection, exp.Alias) and isinstance(projection.this, exp.Column):
            return [_Out(projection.alias, self._column(projection.this, sources, outer))]
        origins: list[ColumnRef] = []
        columns, nested = self._projection_parts(projection)
        for column in columns:
            origins.extend(self._column(column, sources, outer))
        for subquery in nested:
            # A scalar subquery's columns belong to its own FROM, not to the outer sources.
            resolved = self.query(subquery, ctes, outer=sources)
            for output in resolved.outputs:
                origins.extend(output.origins)
        inner = projection.this if isinstance(projection, exp.Alias) else projection
        name = projection.alias if isinstance(projection, exp.Alias) else ""
        return [_Out(name, _unique(origins), _short(inner.sql(dialect=self.dialect or None)))]

    def _projection_parts(self, projection: exp.Expression) -> tuple[list[exp.Column], list[exp.Expression]]:
        """The columns of a projection in this query's scope, and the nested queries in it."""
        columns: list[exp.Column] = []
        nested: list[exp.Expression] = []
        stack: list[exp.Expression] = [projection]
        while stack:
            node = stack.pop()
            if isinstance(node, exp.Column):
                columns.append(node)
                continue
            if isinstance(node, exp.Subquery | exp.Select | exp.Union):
                nested.append(node)
                continue
            stack.extend(node.iter_expressions())
        columns.reverse()
        nested.reverse()
        return columns, nested

    def _column(
        self,
        column: exp.Column,
        sources: list[tuple[str | None, _Source]],
        outer: Sequence[tuple[str | None, _Source]] = (),
    ) -> list[ColumnRef]:
        found = self._lookup(column, sources)
        if found or not outer:
            return found
        # A correlated reference: the name the inner query does not provide comes from outside.
        return self._lookup(column, outer)

    def _lookup(self, column: exp.Column, sources: Sequence[tuple[str | None, _Source]]) -> list[ColumnRef]:
        if column.table:
            key = column.table.lower()
            for alias, source in sources:
                if alias == key:
                    return source.origin_of(column.name)
            return []
        name = column.name
        lower = name.lower()
        for _alias, source in sources:
            if lower in source.outputs:
                return list(source.outputs[lower])
        if len(sources) == 1:
            return sources[0][1].origin_of(name)
        # No source declares the column: every source that could hold it.
        found: list[ColumnRef] = []
        for _alias, source in sources:
            found.extend(source.origin_of(name))
        return _unique(found)


def _branches(node: exp.Union) -> Iterable[exp.Expression]:
    """The SELECTs of a UNION, nested ones and parentheses flattened."""
    for side in (node.this, node.expression):
        inner = side
        while isinstance(inner, exp.Subquery | exp.Paren):
            inner = inner.this
        if isinstance(inner, exp.Union):
            yield from _branches(inner)
        else:
            yield inner


def _read(dialect: str) -> str | None:
    return dialect or None


def _parse(
    asset: AssetRef,
    sql: str,
    dialect: str,
    columns: Sequence[str] | None,
    known: Mapping[str, Sequence[str]] | None,
    source: ModelSource,
) -> AssetLineage:
    parser = _Parser(asset, dialect, columns, known, source)
    try:
        tree = sqlglot.parse_one(sql, read=_read(dialect))
    except SqlglotError as e:
        raise LineageError(f"cannot parse the SQL of {asset.label}: {str(e)[:200]}") from e
    except RecursionError as e:
        raise LineageError(f"the SQL of {asset.label} nests too deeply to parse") from e
    node = tree
    if isinstance(node, exp.Create):
        node = node.expression
    if node is None or not isinstance(node, exp.Select | exp.Union | exp.Subquery):
        raise LineageError(f"the SQL of {asset.label} is not a SELECT")
    try:
        result = parser.query(node, {}, given=parser.columns)
    except RecursionError as e:
        raise LineageError(f"the SQL of {asset.label} nests too deeply to parse") from e
    edges: list[LineageEdge] = []
    seen: set[tuple[str, str, str, str, str, str]] = set()
    references: dict[tuple[str, str], AssetRef] = {}
    for out in result.outputs:
        for upstream in out.origins:
            if (
                upstream.namespace.lower() == asset.namespace.lower()
                and upstream.asset.lower() == asset.name.lower()
            ):
                continue  # the view itself, through a CTE or `{{ this }}`
            downstream = ColumnRef(namespace=asset.namespace, asset=asset.name, column=out.name)
            edge = LineageEdge(
                upstream=upstream, downstream=downstream, expression=out.expression, source=source
            )
            if edge.key in seen:
                continue
            seen.add(edge.key)
            edges.append(edge)
            references.setdefault(
                (upstream.namespace, upstream.asset),
                AssetRef(namespace=upstream.namespace, name=upstream.asset),
            )
    edges.sort(key=lambda e: (e.downstream.column, e.downstream.key, e.upstream.key))
    return AssetLineage(
        asset=asset,
        edges=edges,
        references=sorted(references.values(), key=lambda r: r.label),
        source=source,
    )


def parse_view(
    asset: AssetRef,
    sql: str,
    *,
    dialect: str = "",
    columns: Sequence[str] | None = None,
    known: Mapping[str, Sequence[str]] | None = None,
) -> AssetLineage:
    """Lineage from a view's SQL: a SELECT, a CREATE VIEW … AS SELECT, or a UNION.

    `columns` are the view's columns in order (from the source's catalog), `known` maps an
    asset label to its column names so that `*` and `alias.*` expand."""
    return _parse(asset, sql, dialect, columns, known, "view")


# -- dbt model SQL -------------------------------------------------------------------------------

_JINJA_OPEN = re.compile(r"\{\{|\{%|\{#")
_JINJA_CLOSER = {"{{": "}}", "{%": "%}", "{#": "#}"}
_JINJA_THIS = re.compile(r"this\s*$")
_JINJA_REF = re.compile(r"ref\s*\((.*)\)\s*$", re.DOTALL)
_JINJA_SOURCE = re.compile(r"source\s*\((.*)\)\s*$", re.DOTALL)
_JINJA_CONFIG = re.compile(r"config\s*\(.*\)\s*$", re.DOTALL)
_JINJA_BRANCH = re.compile(r"(else|elif|for|endfor)\b")
_STRING_LITERAL = re.compile(r"'([^']*)'|\"([^\"]*)\"")


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal_args(inner: str, call: str) -> list[str]:
    """The arguments of `ref(...)`/`source(...)`, each a quoted string literal.

    `ref(var('x'))` or any other expression is a LineageError: the string inside it is not a
    table name, and an edge guessed from it would be wrong."""
    if not inner.strip():
        return []
    args: list[str] = []
    for raw in inner.split(","):
        part = raw.strip()
        literal = _STRING_LITERAL.fullmatch(part)
        if literal is None:
            raise LineageError(f"{call}() takes string literals only, not {_short(part)[:60]}")
        args.append(literal.group(1) if literal.group(1) is not None else literal.group(2))
    return args


def _jinja_expression(inner: str, model: str, table: Callable[[str], str]) -> str:
    """One `{{ … }}` expression as SQL; anything unknown is a LineageError."""
    if _JINJA_THIS.match(inner):
        return table(model)
    ref = _JINJA_REF.match(inner)
    if ref is not None:
        args = _literal_args(ref.group(1), "ref")
        if not args:
            raise LineageError("ref() needs a model name")
        return table(args[-1])  # ref('package', 'model')
    source = _JINJA_SOURCE.match(inner)
    if source is not None:
        args = _literal_args(source.group(1), "source")
        if len(args) < 2:
            raise LineageError("source() needs a source name and a table")
        return f"{_quoted(args[0])}.{_quoted(args[1])}"
    if _JINJA_CONFIG.match(inner):
        return ""
    raise LineageError(f"unsupported Jinja expression: {_short(inner)[:60]}")


def dbt_sql(sql: str, model: str, namespace: str = "") -> str:
    """A dbt model's SQL with its Jinja turned into SQL.

    `ref('m')` is `"m"` in the model's own namespace (a project's models share their schema),
    `source('s', 't')` is `"s"."t"`, `this` is the model, `config(...)`, comments and `{% … %}`
    control blocks are removed. Any other `{{ … }}` is a LineageError: guessing what it means
    would guess an edge. One left-to-right pass over the text: the cost is linear in the input,
    and an opener that is never closed fails at once instead of rescanning to the end."""

    def table(target: str) -> str:
        if namespace and "." not in target:
            return f"{_quoted(namespace)}.{_quoted(target)}"
        return _quoted(target)

    pieces: list[str] = []
    pos = 0
    while True:
        opener = _JINJA_OPEN.search(sql, pos)
        if opener is None:
            pieces.append(sql[pos:])
            break
        pieces.append(sql[pos : opener.start()])
        start = opener.group(0)
        end = sql.find(_JINJA_CLOSER[start], opener.end())
        if end < 0:
            raise LineageError(f"unterminated Jinja {start} expression: {_short(sql[opener.start() :])[:60]}")
        inner = sql[opener.end() : end].strip()
        if inner.startswith("-"):  # whitespace control: `{{-` / `-}}`
            inner = inner[1:].lstrip()
        if inner.endswith("-"):
            inner = inner[:-1].rstrip()
        if start == "{#":
            pass  # a comment
        elif start == "{%":
            if _JINJA_BRANCH.match(inner):
                # Both branches of `if/else` or the body of `for` would stay in the SQL; a
                # compiled-in guess at which one is taken is a wrong edge.
                raise LineageError(f"unsupported Jinja block: {_short(inner)[:60]}")
        else:
            pieces.append(_jinja_expression(inner, model, table))
        pos = end + len(_JINJA_CLOSER[start])
    return "".join(pieces)


def parse_dbt(
    model: str,
    sql: str,
    *,
    namespace: str = "",
    dialect: str = "",
    columns: Sequence[str] | None = None,
    known: Mapping[str, Sequence[str]] | None = None,
) -> AssetLineage:
    """Lineage of a dbt model: the model is the downstream asset, `ref`/`source` its tables."""
    asset = AssetRef(namespace=namespace, name=model, kind="table")
    return _parse(asset, dbt_sql(sql, model, namespace), dialect, columns, known, "dbt")


# -- OpenLineage -------------------------------------------------------------------------------


def _dataset_parts(name: str) -> tuple[str, str]:
    """`db.schema.table` → (schema, table): Sahifa's assets are a namespace and a name."""
    parts = [p for p in name.replace('"', "").split(".") if p]
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    return "", parts[0] if parts else name


def _ol_column(dataset: str, column: str) -> ColumnRef:
    namespace, asset = _dataset_parts(dataset)
    return ColumnRef(namespace=namespace, asset=asset, column=column)


def _ol_name(dataset: Mapping[str, Any]) -> str:
    name = dataset.get("name")
    if not isinstance(name, str) or not name.strip():
        raise LineageError("an OpenLineage dataset needs a name")
    return name.strip()


def _openlineage(
    events: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> tuple[list[LineageEdge], list[tuple[str, str]]]:
    """Edges from OpenLineage RunEvents' `columnLineage` facets on their output datasets, and
    the (namespace, asset) of every output dataset that carries the facet — with or without
    fields, so a facet with no fields clears the dataset's earlier edges.

    Datasets without the facet are ignored; a field without `inputFields` adds nothing."""
    items: Sequence[Any] = [events] if isinstance(events, Mapping) else list(events)
    if len(items) > MAX_OPENLINEAGE_EVENTS:
        raise LineageError(f"at most {MAX_OPENLINEAGE_EVENTS} OpenLineage events at once")
    edges: list[LineageEdge] = []
    datasets: list[tuple[str, str]] = []
    seen: set[tuple[str, str, str, str, str, str]] = set()
    for event in items:
        if not isinstance(event, Mapping):
            raise LineageError("an OpenLineage event must be an object")
        outputs = event.get("outputs", [])
        if not isinstance(outputs, list):
            raise LineageError("an OpenLineage event's outputs must be a list")
        for dataset in outputs:
            if not isinstance(dataset, Mapping):
                raise LineageError("an OpenLineage dataset must be an object")
            facets = dataset.get("facets", {})
            if not isinstance(facets, Mapping):
                continue
            facet = facets.get("columnLineage")
            if not isinstance(facet, Mapping):
                continue
            fields = facet.get("fields", {})
            if not isinstance(fields, Mapping):
                raise LineageError("columnLineage.fields must be an object")
            downstream_name = _ol_name(dataset)
            target = _dataset_parts(downstream_name)
            if target not in datasets:
                datasets.append(target)
            for out_column, spec in fields.items():
                if not isinstance(spec, Mapping):
                    raise LineageError("a columnLineage field must be an object")
                inputs = spec.get("inputFields", [])
                if not isinstance(inputs, list):
                    raise LineageError("inputFields must be a list")
                raw_expression = spec.get("transformationDescription")
                expression = (
                    _short(raw_expression)
                    if isinstance(raw_expression, str) and raw_expression.strip()
                    else None
                )
                downstream = _ol_column(downstream_name, str(out_column))
                for input_field in inputs:
                    if not isinstance(input_field, Mapping):
                        raise LineageError("an inputField must be an object")
                    up_name, up_column = input_field.get("name"), input_field.get("field")
                    if not isinstance(up_name, str) or not isinstance(up_column, str) or not up_column:
                        continue
                    edge = LineageEdge(
                        upstream=_ol_column(up_name.strip(), up_column),
                        downstream=downstream,
                        expression=expression,
                        source="openlineage",
                    )
                    if edge.key in seen:
                        continue
                    seen.add(edge.key)
                    edges.append(edge)
    return edges, datasets


def openlineage_edges(events: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> list[LineageEdge]:
    return _openlineage(events)[0]


def openlineage_datasets(events: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """The (namespace, asset) of every output dataset an event carries a `columnLineage`
    facet for — also one whose fields are empty, whose earlier edges an import clears."""
    return _openlineage(events)[1]


# -- following the chain upstream ---------------------------------------------------------------


def _index(
    edges: Sequence[LineageEdge],
) -> tuple[dict[tuple[str, str, str], list[ColumnRef]], dict[tuple[str, str], list[ColumnRef]]]:
    """Edges by their downstream column, and by their downstream asset for `*` edges."""
    by_column: dict[tuple[str, str, str], list[ColumnRef]] = {}
    by_star: dict[tuple[str, str], list[ColumnRef]] = {}
    for edge in edges:
        d = edge.downstream
        if d.column == STAR:
            key = (d.namespace.lower(), d.asset.lower())
            by_star.setdefault(key, []).append(edge.upstream)
        else:
            by_column.setdefault(d.key, []).append(edge.upstream)
    return by_column, by_star


def _upstreams(
    by_column: dict[tuple[str, str, str], list[ColumnRef]],
    by_star: dict[tuple[str, str], list[ColumnRef]],
    ref: ColumnRef,
) -> list[ColumnRef]:
    found = [*by_column.get(ref.key, [])]
    found.extend(by_star.get((ref.namespace.lower(), ref.asset.lower()), []))
    return _unique(found)


def upstream_of(
    starts: Sequence[ColumnRef],
    edges: Sequence[LineageEdge],
    *,
    max_hops: int = MAX_HOPS,
) -> list[UpstreamColumn]:
    """Every column the `starts` derive from, following `edges` upstream.

    A column is listed once (the shortest path is kept); roots first, then by depth. A cycle
    ends the path, and no path goes further than `max_hops` edges."""
    by_column, by_star = _index(edges)
    visited: set[tuple[str, str, str]] = {s.key for s in starts}
    found: dict[tuple[str, str, str], UpstreamColumn] = {}
    queue: deque[tuple[ColumnRef, int, list[str]]] = deque((s, 0, [s.label]) for s in starts)
    while queue:
        ref, depth, path = queue.popleft()
        if depth >= max_hops:
            continue
        for up in _upstreams(by_column, by_star, ref):
            if up.key in visited:
                continue
            visited.add(up.key)
            # A root is a column no edge leaves; the walk only continues along unvisited ones.
            above = [] if up.column == STAR else _upstreams(by_column, by_star, up)
            entry = UpstreamColumn(column=up, depth=depth + 1, path=[*path, up.label], root=not above)
            found[up.key] = entry
            if any(u.key not in visited for u in above):
                queue.append((up, depth + 1, entry.path))
    return sorted(found.values(), key=lambda u: (not u.root, -u.depth, u.column.label))

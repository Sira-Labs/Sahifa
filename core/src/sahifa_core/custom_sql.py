"""The condition of a custom check (`sah.custom_sql`, spec 034, ADR-0018).

A person writes a condition that is true for a failing row, as it would stand after `WHERE`.
Sahifa never sends that text to a source. It parses the text, accepts only the constructs
listed here, resolves every table to an asset of the scanned source, and sends the SQL it
renders itself from what it parsed, with every identifier quoted. What is not on the list
(a function, a statement, a file, a setting) is refused by name.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from . import semantics
from .errors import UsageError
from .models import AssetRef
from .sql import Dialect

TYPE = "sah.custom_sql"
MAX_LENGTH = 2000
MAX_NODES = 400
# The row under test; the scan selects from the asset under this alias.
ROW = "s"

_BINARY = frozenset({"this", "expression"})
_UNARY = frozenset({"this"})
_MANY = frozenset({"this", "expressions"})

COMPARISONS: tuple[type[exp.Expr], ...] = (
    exp.EQ,
    exp.NEQ,
    exp.LT,
    exp.LTE,
    exp.GT,
    exp.GTE,
    exp.NullSafeEQ,
    exp.NullSafeNEQ,
)

# Every construct a condition may hold, with the arguments it may carry. A construct or an
# argument that is not here is refused: a new SQLGlot that parses something differently fails
# a condition, it does not let one through.
SHAPES: dict[type[exp.Expr], frozenset[str]] = {
    # logic and comparison
    exp.And: _BINARY,
    exp.Or: _BINARY,
    exp.Not: _UNARY,
    exp.Paren: _UNARY,
    **dict.fromkeys(COMPARISONS, _BINARY),
    exp.Is: frozenset({"this", "expression", "negate"}),
    exp.Between: frozenset({"this", "low", "high"}),
    exp.In: frozenset({"this", "expressions", "query"}),
    exp.Like: frozenset({"this", "expression", "negate"}),
    exp.ILike: frozenset({"this", "expression", "negate"}),
    exp.Escape: _BINARY,
    exp.RegexpLike: _BINARY,
    exp.RegexpILike: _BINARY,
    exp.Case: frozenset({"this", "ifs", "default"}),
    exp.If: frozenset({"this", "true"}),
    exp.Tuple: frozenset({"expressions"}),
    # values
    exp.Column: frozenset({"this", "table"}),
    exp.Identifier: frozenset({"this", "quoted"}),
    exp.Literal: frozenset({"this", "is_string"}),
    exp.Boolean: _UNARY,
    exp.Null: frozenset(),
    exp.Star: frozenset(),
    exp.Var: _UNARY,
    exp.Interval: frozenset({"this", "unit"}),
    exp.CurrentDate: frozenset(),
    exp.CurrentTimestamp: frozenset(),
    # arithmetic
    exp.Add: _BINARY,
    exp.Sub: _BINARY,
    exp.Mul: _BINARY,
    exp.Div: frozenset({"this", "expression", "typed", "safe"}),
    exp.Mod: _BINARY,
    exp.Neg: _UNARY,
    exp.Abs: _UNARY,
    exp.Round: frozenset({"this", "decimals"}),
    exp.Floor: _UNARY,
    exp.Ceil: _UNARY,
    exp.Sign: _UNARY,
    exp.Greatest: frozenset({"this", "expressions", "ignore_nulls"}),
    exp.Least: frozenset({"this", "expressions", "ignore_nulls"}),
    # text
    exp.Lower: _UNARY,
    exp.Upper: _UNARY,
    exp.Length: _UNARY,
    exp.Trim: frozenset({"this", "expression", "position"}),
    exp.Substring: frozenset({"this", "start", "length"}),
    exp.Left: _BINARY,
    exp.Right: _BINARY,
    exp.Replace: frozenset({"this", "expression", "replacement"}),
    exp.StrPosition: frozenset({"this", "substr"}),
    exp.StartsWith: _BINARY,
    exp.DPipe: frozenset({"this", "expression", "safe"}),
    exp.Concat: frozenset({"expressions", "safe", "coalesce"}),
    exp.Coalesce: _MANY,
    exp.Nullif: _BINARY,
    # types and dates
    exp.Cast: frozenset({"this", "to"}),
    exp.TryCast: frozenset({"this", "to", "safe"}),
    exp.DataType: frozenset({"this", "expressions"}),
    exp.DataTypeParam: _UNARY,
    exp.Extract: _BINARY,
    exp.TimestampTrunc: frozenset({"this", "unit"}),
    # other tables of the source
    exp.Exists: _UNARY,
    exp.Subquery: _UNARY,
    exp.Select: frozenset({"expressions", "from_", "joins", "where", "group", "having", "distinct"}),
    exp.Distinct: frozenset({"expressions"}),
    exp.From: _UNARY,
    exp.Join: frozenset({"this", "on", "using", "kind", "side"}),
    exp.Where: _UNARY,
    exp.Group: frozenset({"expressions"}),
    exp.Having: _UNARY,
    exp.Table: frozenset({"this", "db", "alias"}),
    exp.TableAlias: _UNARY,
    exp.Count: frozenset({"this", "big_int"}),
    exp.Sum: _UNARY,
    exp.Avg: _UNARY,
    exp.Min: _UNARY,
    exp.Max: _UNARY,
}

TYPES = frozenset(
    {
        exp.DataType.Type.TEXT,
        exp.DataType.Type.VARCHAR,
        exp.DataType.Type.CHAR,
        exp.DataType.Type.SMALLINT,
        exp.DataType.Type.INT,
        exp.DataType.Type.BIGINT,
        exp.DataType.Type.FLOAT,
        exp.DataType.Type.DOUBLE,
        exp.DataType.Type.DECIMAL,
        exp.DataType.Type.BOOLEAN,
        exp.DataType.Type.DATE,
        exp.DataType.Type.TIME,
        exp.DataType.Type.TIMESTAMP,
        exp.DataType.Type.TIMESTAMPTZ,
        exp.DataType.Type.TIMESTAMPNTZ,
    }
)
UNITS = frozenset(
    {
        *("YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND"),
        *("YEARS", "MONTHS", "WEEKS", "DAYS", "HOURS", "MINUTES", "SECONDS"),
        *("DOW", "DOY", "EPOCH", "ISODOW", "ISOYEAR"),
    }
)
WORDS: dict[type[exp.Expr], dict[str, frozenset[str]]] = {
    exp.Join: {"kind": frozenset({"INNER", "CROSS"}), "side": frozenset({"LEFT", "RIGHT", "FULL"})},
    exp.Trim: {"position": frozenset({"BOTH", "LEADING", "TRAILING"})},
}
# Where a `SELECT` may stand: it reads other tables for the row under test, nothing else.
SELECT_PARENTS: tuple[type[exp.Expr], ...] = (exp.Exists, exp.Subquery, exp.In)
NAME = re.compile(r"[^\x00-\x1f\x7f]{1,200}")


@dataclass(frozen=True)
class Table:
    """An asset of the source as a condition may refer to it."""

    ref: AssetRef
    # column name → semantic type (None when the scan recognised none)
    columns: Mapping[str, str | None]


@dataclass(frozen=True)
class Compiled:
    """A condition Sahifa accepted, as the SQL it sends."""

    sql: str
    # Columns of the asset under test the condition reads, sorted.
    columns: list[str] = field(default_factory=list)
    # Labels of the other assets it reads.
    tables: list[str] = field(default_factory=list)


class PersonalColumnError(UsageError):
    """The condition compares a personal column with a fixed value (its count would say
    whether that value is in the data)."""


def _name(node: exp.Expr) -> str:
    """What a person would call the construct, for the refusal."""
    if isinstance(node, exp.Anonymous):
        return f"the function {str(node.this)[:40]}"
    if isinstance(node, exp.Func):
        return f"the function {node.sql_name()[:40]}"
    words = re.sub(r"(?<!^)(?=[A-Z])", " ", type(node).__name__).lower()
    return f"“{words}”"


def _where(error: Exception) -> str:
    """Line and column of a parse error, when the parser gives them; its own words quote the
    text with terminal codes and are not shown."""
    found = getattr(error, "errors", None) or [{}]
    line, col = found[0].get("line"), found[0].get("col")
    return f" (line {line}, column {col})" if isinstance(line, int) and isinstance(col, int) else ""


def _fold(identifier: exp.Identifier) -> str:
    """An unquoted name as the engines read it; a quoted one as written."""
    name = str(identifier.this)
    return name if identifier.args.get("quoted") else name.lower()


def _parse(text: str, dialect: Dialect) -> exp.Expr:
    if not isinstance(text, str) or not text.strip():
        raise UsageError("the condition is empty")
    if len(text) > MAX_LENGTH:
        raise UsageError(f"the condition is longer than {MAX_LENGTH} characters")
    if "\x00" in text:
        raise UsageError("the condition contains a NUL character")
    try:
        parsed = sqlglot.parse(text, read=dialect.sqlglot_name)
    except (SqlglotError, RecursionError, ValueError) as e:
        raise UsageError(f"the condition is not SQL Sahifa can read{_where(e)}") from e
    if len(parsed) != 1 or parsed[0] is None:
        raise UsageError("write one condition, without a semicolon")
    root = parsed[0]
    if isinstance(root, exp.Query | exp.Command | exp.DDL | exp.DML):
        raise UsageError(
            "write the condition that is true for a failing row (what follows WHERE), not a statement"
        )
    return root


def _check_shapes(root: exp.Expr) -> None:
    nodes = 0
    for node in root.walk():
        nodes += 1
        if nodes > MAX_NODES:
            raise UsageError("the condition is too long to check")
        allowed = SHAPES.get(type(node))
        if allowed is None:
            raise UsageError(f"{_name(node)} is not on the list of what a condition may use")
        if node.comments:
            node.comments = None
        for key, value in node.args.items():
            if value is None or value is False or value == []:
                continue
            if key not in allowed:
                raise UsageError(
                    f"{_name(node)} is used in a form a condition may not use ({key.rstrip('_')})"
                )
            text = key == "this" and isinstance(node, exp.Identifier | exp.Literal | exp.Var)
            # A word of the grammar (LEFT, LEADING): only the ones listed.
            listed = WORDS.get(type(node), {}).get(key, frozenset())
            if isinstance(value, str) and not text and value.upper() not in listed:
                raise UsageError(f"{_name(node)} is used in a form a condition may not use ({key})")
        if isinstance(node, exp.Select) and not isinstance(node.parent, SELECT_PARENTS):
            raise UsageError("a SELECT may only stand in EXISTS (…), IN (…) or as a value in brackets")
        if isinstance(node, exp.DataType) and node.this not in TYPES:
            raise UsageError(f"the type {node.sql()[:40]} is not on the list of what a condition may use")
        if isinstance(node, exp.Var) and str(node.this).upper() not in UNITS:
            raise UsageError(f"“{str(node.this)[:40]}” is not a unit of time a condition may use")
        if isinstance(node, exp.Identifier | exp.Literal) and not isinstance(node.this, str):
            raise UsageError("the condition holds a name or value Sahifa cannot read")
        if isinstance(node, exp.Identifier | exp.Literal) and "\x00" in node.this:
            raise UsageError("the condition contains a NUL character")
        if isinstance(node, exp.Star) and not isinstance(node.parent, exp.Count):
            raise UsageError("* may only stand in count(*)")
        if isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier):
            raise UsageError("a table is named by its name, as the source lists it")


def _resolve_tables(root: exp.Expr, asset: Table, tables: Mapping[str, Table]) -> dict[str, Table]:
    """Point every table of the condition at an asset of the source. Returns the assets read,
    by the alias their columns are qualified with."""
    by_name: dict[str, list[Table]] = {}
    for table in tables.values():
        by_name.setdefault(table.ref.name.lower(), []).append(table)
    used: dict[str, Table] = {}
    for node in list(root.find_all(exp.Table)):
        name, schema = node.this, node.args.get("db")
        if schema is not None:
            wanted = [
                t
                for t in by_name.get(str(name.this).lower(), [])
                if _same(schema, t.ref.namespace) and _same(name, t.ref.name)
            ]
        else:
            wanted = [t for t in by_name.get(str(name.this).lower(), []) if _same(name, t.ref.name)]
            # A bare name is first looked for next to the table under test.
            near = [t for t in wanted if t.ref.namespace == asset.ref.namespace]
            wanted = near or wanted
        shown = f"{schema.this}.{name.this}" if schema is not None else str(name.this)
        if not wanted:
            raise UsageError(f"the source has no table {shown[:80]} that Sahifa scans")
        if len(wanted) > 1:
            raise UsageError(f"more than one table is called {shown[:80]}; write it with its schema")
        found = wanted[0]
        alias = node.args.get("alias")
        qualifier = _fold(alias.this) if alias is not None else _fold(name)
        fresh = exp.Table(
            this=exp.to_identifier(found.ref.name, quoted=True),
            db=exp.to_identifier(found.ref.namespace, quoted=True) if found.ref.namespace else None,
            alias=exp.TableAlias(this=exp.to_identifier(qualifier, quoted=True)),
        )
        node.replace(fresh)
        used[qualifier] = found
    return used


def _same(identifier: exp.Identifier, actual: str) -> bool:
    written = str(identifier.this)
    return written == actual if identifier.args.get("quoted") else written.lower() == actual.lower()


def _inside_select(node: exp.Expr) -> bool:
    return node.find_ancestor(exp.Select) is not None


def _resolve_columns(root: exp.Expr, asset: Table, used: Mapping[str, Table]) -> list[str]:
    """Give every column the spelling the source has, and its qualifier the spelling of the
    alias. Returns the columns of the asset under test that the condition reads."""
    read: list[str] = []
    for node in list(root.find_all(exp.Column)):
        name = node.this
        if not isinstance(name, exp.Identifier):
            raise UsageError("a column is named by its name")
        qualifier = node.args.get("table")
        inner = _inside_select(node)
        if qualifier is not None:
            alias = _fold(qualifier)
            if alias == ROW and ROW not in used:
                owners = [asset]
            elif alias in used:
                owners = [used[alias]]
            else:
                raise UsageError(
                    f"“{str(qualifier.this)[:40]}” names no table of the condition; the row under "
                    f"test is “{ROW}”"
                )
            qualifier.replace(exp.to_identifier(alias, quoted=True))
        else:
            owners = [*used.values(), asset] if inner else [asset]
        spellings = {c for owner in owners for c in owner.columns if _same(name, c)}
        if not spellings:
            where = " or ".join(dict.fromkeys(o.ref.label for o in owners))
            raise UsageError(f"{where[:120]} has no column {str(name.this)[:80]}")
        if len(spellings) > 1:
            raise UsageError(
                f'more than one column is spelled like {str(name.this)[:80]}; write it in "double quotes"'
            )
        actual = spellings.pop()
        name.replace(exp.to_identifier(actual, quoted=True))
        mine = owners == [asset] or (
            qualifier is None and all(actual not in t.columns for t in used.values())
        )
        if mine and qualifier is None:
            # Said outright, so that no table read later in the condition can take the name.
            node.set("table", exp.to_identifier(ROW, quoted=True))
        if mine and actual not in read:
            read.append(actual)
    for join in root.find_all(exp.Join):
        for shared in join.args.get("using") or []:
            if isinstance(shared, exp.Identifier):
                shared.set("quoted", True)
    return sorted(read)


def _is_personal(column: exp.Column, asset: Table, used: Mapping[str, Table]) -> bool:
    name = str(column.this.this)
    return any(
        table.columns.get(name) in semantics.PERSONAL
        for table in (asset, *used.values())
        if name in table.columns
    )


def _check_personal(root: exp.Expr, asset: Table, used: Mapping[str, Table]) -> None:
    """A personal column may be tested for being there, measured by its length, and compared
    with other columns. Compared with a fixed value, the count of failing rows would answer
    "is this person in the data?"."""
    tests = (*COMPARISONS, exp.In, exp.Like, exp.ILike, exp.RegexpLike, exp.RegexpILike, exp.Between, exp.Is)
    for column in root.find_all(exp.Column):
        if not _is_personal(column, asset, used):
            continue
        node: exp.Expr | None = column
        measured = False
        while node is not None and not isinstance(node, tests):
            measured = measured or isinstance(node, exp.Length)
            if isinstance(node, exp.Case | exp.If):
                break
            node = node.parent
        if measured or node is None or isinstance(node, exp.Is):
            continue
        if isinstance(node, exp.Case | exp.If) or node.find(exp.Literal) is not None:
            raise PersonalColumnError(
                f"{str(column.this.this)[:80]} holds personal data: a condition may test it for being "
                "empty, measure its length or compare it with another column, not with a fixed value"
            )


def compile_condition(text: str, dialect: Dialect, asset: Table, tables: Mapping[str, Table]) -> Compiled:
    """Check a condition and render the SQL that stands for it. `tables` are the assets of the
    source by label (the asset under test among them). Raises `UsageError` with the reason a
    person can act on."""
    root = _parse(text, dialect)
    _check_shapes(root)
    used = _resolve_tables(root, asset, tables)
    columns = _resolve_columns(root, asset, used)
    _check_personal(root, asset, used)
    try:
        sql = root.sql(dialect=dialect.sqlglot_name, identify=True, comments=False)
    except (SqlglotError, ValueError) as e:
        raise UsageError("the condition cannot be written for this source") from e
    others = list(dict.fromkeys(t.ref.label for t in used.values() if t.ref.label != asset.ref.label))
    return Compiled(sql=sql, columns=columns, tables=others)


def name_problem(name: object) -> str | None:
    """Why a custom check cannot have this name, or None."""
    if not isinstance(name, str) or not name.strip():
        return "a custom check needs a name"
    if name != name.strip() or not NAME.fullmatch(name) or len(name) > 80:
        return "the name is at most 80 characters on one line, without spaces at its ends"
    return None

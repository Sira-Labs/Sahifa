"""The condition of a custom check (`sah.custom_sql`, spec 034, ADR-0018).

A person writes a condition that is true for a failing row, as it would stand after `WHERE`.
Sahifa never sends that text to a source. It parses the text, accepts only the constructs
listed here, resolves every table to an asset of the scanned source, and sends the SQL it
renders itself from what it parsed, with every identifier quoted. What is not on the list
(a function, a statement, a file, a setting) is refused by name.
"""

from __future__ import annotations

import re
import unicodedata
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
AGGREGATES: tuple[type[exp.Expression], ...] = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)
NUMBER = re.compile(r"(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
# Where a `SELECT` may stand: it reads other tables for the row under test, nothing else.
SELECT_PARENTS: tuple[type[exp.Expr], ...] = (exp.Exists, exp.Subquery, exp.In)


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


def _check_shapes(root: exp.Expr, dialect: Dialect) -> None:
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
        if isinstance(node, exp.TryCast) and dialect.name != "duckdb":
            raise UsageError("TRY_CAST is not available on this source; use CAST")
        if isinstance(node, AGGREGATES) and node.find_ancestor(exp.Select) is None:
            raise UsageError(
                f"{_name(node)} counts over rows and may only stand in a SELECT in brackets; the "
                "condition itself is about one row"
            )
        if (
            isinstance(node, exp.Literal)
            and not node.args.get("is_string")
            and not NUMBER.fullmatch(node.this)
        ):
            raise UsageError(f"“{node.this[:40]}” is not a number Sahifa can read")
        if isinstance(node, exp.DataTypeParam) and not (
            isinstance(node.this, exp.Literal) and not node.this.args.get("is_string")
        ):
            raise UsageError("a type's length or precision is a number")
        if isinstance(node, exp.Subquery) and isinstance(node.parent, exp.From | exp.Join):
            raise UsageError("a SELECT may not stand after FROM or JOIN; name a table of the source")


def _selects(node: exp.Expr) -> list[exp.Select]:
    """The SELECTs a node stands in, innermost first."""
    found: list[exp.Select] = []
    inner = node.find_ancestor(exp.Select)
    while inner is not None:
        found.append(inner)
        inner = inner.find_ancestor(exp.Select)
    return found


@dataclass(frozen=True)
class _Read:
    """A table as one SELECT of the condition reads it."""

    table: Table
    # The alias Sahifa writes. Never the one that was typed: engines fold and cut names in
    # their own ways, and a typed alias could then stand for another table than the one checked.
    alias: str


# The tables each SELECT of a condition reads, by the alias a person qualified them with
# (compared without regard to capitals or quotes).
Scopes = dict[int, dict[str, _Read]]
MAX_ALIAS = 63


def _resolve_tables(root: exp.Expr, asset: Table, tables: Mapping[str, Table]) -> Scopes:
    """Point every table of the condition at an asset of the source."""
    by_name: dict[str, list[Table]] = {}
    for table in tables.values():
        by_name.setdefault(table.ref.name.lower(), []).append(table)
    scopes: Scopes = {}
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
        typed = alias.this if alias is not None else name
        if not isinstance(typed, exp.Identifier):
            raise UsageError("a table is given another name with one word")
        qualifier = _alias(typed)
        owner = node.find_ancestor(exp.Select)
        if owner is None:
            raise UsageError("a table may only stand after FROM or JOIN")
        scope = scopes.setdefault(id(owner), {})
        if qualifier == ROW:
            raise UsageError(f"“{ROW}” is the row under test; give the table {shown[:80]} another name")
        if qualifier in scope:
            raise UsageError(f"two tables of one SELECT are called {qualifier[:40]}; give one another name")
        written = f"t{sum(len(tables_of) for tables_of in scopes.values()) + 1}"
        scope[qualifier] = _Read(found, written)
        node.replace(
            exp.Table(
                this=exp.to_identifier(found.ref.name, quoted=True),
                db=exp.to_identifier(found.ref.namespace, quoted=True) if found.ref.namespace else None,
                alias=exp.TableAlias(this=exp.to_identifier(written, quoted=True)),
            )
        )
    return scopes


def _alias(identifier: exp.Identifier) -> str:
    """The name a person calls a table by, as it is compared: without regard to capitals,
    whether quoted or not (the engines differ there, so Sahifa takes the strict reading)."""
    name = str(identifier.this)
    if not name or len(name.encode()) > MAX_ALIAS:
        raise UsageError(f"a table's other name is at most {MAX_ALIAS} characters")
    return name.lower()


def _same(identifier: exp.Identifier, actual: str) -> bool:
    written = str(identifier.this)
    return written == actual if identifier.args.get("quoted") else written.lower() == actual.lower()


def _spelling(name: exp.Identifier, owners: list[Table]) -> str:
    """The column `name` stands for, as the source spells it."""
    spellings = {c for owner in owners for c in owner.columns if _same(name, c)}
    if not spellings:
        where = " or ".join(dict.fromkeys(o.ref.label for o in owners))
        raise UsageError(f"{where[:120]} has no column {str(name.this)[:80]}")
    if len(spellings) > 1:
        raise UsageError(
            f'more than one column is spelled like {str(name.this)[:80]}; write it in "double quotes"'
        )
    return spellings.pop()


# The tables a column of the condition can belong to, by the column node.
Owners = dict[int, list[Table]]


def _resolve_columns(root: exp.Expr, asset: Table, scopes: Scopes) -> tuple[list[str], Owners]:
    """Bind every column as SQL binds names (in the innermost SELECT that has it, else in the
    row under test), give it the spelling the source has and qualify it with the alias Sahifa
    wrote. After this no name is left for an engine to bind in its own way. Returns the
    columns of the asset under test that the condition reads."""
    read: list[str] = []
    owners_of: Owners = {}
    for node in list(root.find_all(exp.Column)):
        name = node.this
        if not isinstance(name, exp.Identifier):
            raise UsageError("a column is named by its name")
        qualifier = node.args.get("table")
        around = [scopes.get(id(select), {}) for select in _selects(node)]
        found: _Read | None = None
        if qualifier is not None:
            alias = _alias(qualifier)
            found = next((scope[alias] for scope in around if alias in scope), None)
            if found is None and alias != ROW:
                raise UsageError(
                    f"“{str(qualifier.this)[:40]}” names no table the condition reads there; the row "
                    f"under test is “{ROW}”"
                )
        else:
            for scope in around:
                having = [r for r in scope.values() if any(_same(name, c) for c in r.table.columns)]
                if len(having) > 1:
                    raise UsageError(
                        f"{str(name.this)[:80]} is a column of more than one table read there; write "
                        "it with its table's name"
                    )
                if having:
                    found = having[0]
                    break
        owner = asset if found is None else found.table
        actual = _spelling(name, [owner])
        name.replace(exp.to_identifier(actual, quoted=True))
        node.set("table", exp.to_identifier(ROW if found is None else found.alias, quoted=True))
        owners_of[id(node)] = [owner]
        if found is None and actual not in read:
            read.append(actual)
    for join in root.find_all(exp.Join):
        inside = [r.table for r in scopes.get(id(join.find_ancestor(exp.Select)), {}).values()]
        for shared in list(join.args.get("using") or []):
            if isinstance(shared, exp.Identifier):
                shared.replace(exp.to_identifier(_spelling(shared, inside), quoted=True))
    return sorted(read), owners_of


def _bare(node: exp.Expr | None) -> bool:
    """A column as it is, in brackets or in one case: nothing a fixed value could hide in."""
    while isinstance(node, exp.Paren | exp.Lower | exp.Upper):
        node = node.this
    return isinstance(node, exp.Column)


def _in_columns(test: exp.In) -> bool:
    """`column IN (SELECT column …)`: no fixed value on either side."""
    query = test.args.get("query")
    query = query.this if isinstance(query, exp.Subquery) else query
    return (
        isinstance(query, exp.Select)
        and not test.expressions
        and _bare(test.this)
        and all(_bare(e) for e in query.expressions)
    )


def _personal_use_allowed(column: exp.Column) -> bool:
    node: exp.Expr = column
    parent = node.parent
    while isinstance(parent, exp.Paren):
        node, parent = parent, parent.parent
    if isinstance(parent, exp.Length):
        return True
    if isinstance(parent, exp.Is):
        return isinstance(parent.expression, exp.Null)
    if isinstance(parent, exp.Group | exp.Count) or (
        isinstance(parent, exp.Distinct) and isinstance(parent.parent, exp.Count)
    ):
        return True
    while isinstance(parent, exp.Paren | exp.Lower | exp.Upper):
        node, parent = parent, parent.parent
    if isinstance(parent, COMPARISONS):
        return _bare(parent.this) and _bare(parent.expression)
    if isinstance(parent, exp.In):
        return _in_columns(parent)
    if isinstance(parent, exp.Select) and node in parent.expressions:
        # Selected: for EXISTS it says nothing; for IN both sides must be columns.
        outer = parent.parent.parent if isinstance(parent.parent, exp.Subquery) else parent.parent
        return isinstance(outer, exp.Exists) or (isinstance(outer, exp.In) and _in_columns(outer))
    return False


def _check_personal(root: exp.Expr, owners_of: Owners) -> None:
    """A personal column may be tested for being there, measured by its length, and compared
    with other columns. Anything else could hold a fixed value, and the count of failing rows
    would then answer "is this person in the data?". Only the uses listed here pass."""
    for column in root.find_all(exp.Column):
        name = str(column.this.this)
        personal = any(t.columns.get(name) in semantics.PERSONAL for t in owners_of.get(id(column), []))
        if personal and not _personal_use_allowed(column):
            raise PersonalColumnError(
                f"{name[:80]} holds personal data: a condition may test it with IS NULL, measure it "
                "with length(…) or compare it with another column, and nothing else"
            )


def compile_condition(text: str, dialect: Dialect, asset: Table, tables: Mapping[str, Table]) -> Compiled:
    """Check a condition and render the SQL that stands for it. `tables` are the assets of the
    source by label (the asset under test among them). Raises `UsageError` with the reason a
    person can act on."""
    root = _parse(text, dialect)
    _check_shapes(root, dialect)
    scopes = _resolve_tables(root, asset, tables)
    columns, owners_of = _resolve_columns(root, asset, scopes)
    _check_personal(root, owners_of)
    try:
        sql = root.sql(dialect=dialect.sqlglot_name, identify=True, comments=False)
    except (SqlglotError, ValueError, RecursionError) as e:
        raise UsageError("the condition cannot be written for this source") from e
    read = {r.table.ref.label for scope in scopes.values() for r in scope.values()}
    return Compiled(
        sql=sql, columns=columns, tables=sorted(label for label in read if label != asset.ref.label)
    )


def name_problem(name: object) -> str | None:
    """Why a custom check cannot have this name, or None."""
    if not isinstance(name, str) or not name.strip():
        return "a custom check needs a name"
    hidden = any(unicodedata.category(ch) in ("Zl", "Zp", "Cc", "Cf") for ch in name)
    if name != name.strip() or hidden or len(name) > 80:
        return "the name is at most 80 characters on one line, without spaces at its ends"
    return None

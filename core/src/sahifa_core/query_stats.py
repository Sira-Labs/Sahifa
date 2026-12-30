"""What the statements of a Postgres source filter on (spec 059, ADR-0022).

`pg_stat_statements` keeps, per user and statement, how often it ran. A statement text is read
here only to be parsed: what leaves this module is table and column names with counts. A text
can hold values (the server does not replace the constants of every statement), so no text is
stored, logged, shown or put into an error.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

#: A statement longer than this is not parsed: its filters are not worth the time.
TEXT_MAX = 20_000

#: (schema, table) of the scan's tables, each with its column names.
Tables = Mapping[tuple[str, str], frozenset[str]]
#: (schema, table, column)
Target = tuple[str, str, str]

# A comparison an index on the column can serve when the other side is a value.
_COMPARISONS = (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
# The statements that can filter rows. Anything else (SET, VACUUM, ALTER ROLE … PASSWORD '…')
# is not handed to the parser at all.
_READS = frozenset({"select", "with", "update", "delete", "insert", "merge"})
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
# Functions whose value changes from row to row: a comparison with one is no index lookup.
# `all` is here because SQLGlot reads `= ALL ($1)` as a function call: that comparison has to
# hold for every element, which no index lookup answers.
_VOLATILE = frozenset({"random", "clock_timestamp", "timeofday", "nextval", "all"})
# What a tree SQLGlot built in an unexpected shape can raise while it is walked. A statement
# this module cannot read must never fail a scan, so these count as "not parsed".
_UNREADABLE = (SqlglotError, RecursionError, ValueError, AttributeError, IndexError, KeyError, TypeError)


@dataclass(frozen=True)
class Statement:
    """One row of `pg_stat_statements`: the text, its calls and the time they took."""

    text: str
    calls: int
    total_ms: float


@dataclass
class FilterUse:
    """How much one column of one table is filtered on. `bare` says that a statement named the
    table without its schema, so that its search path, unknown here, chose the table."""

    statements: int = 0
    calls: int = 0
    total_ms: float = 0.0
    bare: bool = False


def filter_use(
    statements: Iterable[Statement], tables: Tables, shared: frozenset[str] = frozenset()
) -> tuple[dict[Target, FilterUse], int]:
    """Per column of the scan's tables: the statements that filter on it, with their calls and
    time; and how many statements could not be read (not SQL this parser knows, or too long).

    A statement counts once per column, however often it names it, and once however many
    logins ran it: the statistics hold one row per login for the same text. `shared` holds the
    table names more than one relation of the database has; such a name is taken only with
    its schema."""
    merged: dict[str, list[float]] = {}
    for statement in statements:
        sums = merged.setdefault(statement.text, [0, 0.0])
        sums[0] += statement.calls
        sums[1] += statement.total_ms
    out: dict[Target, FilterUse] = {}
    unread = 0
    for text, (calls, total_ms) in merged.items():
        targets = _filters(text, tables, shared)
        if targets is None:
            unread += 1
            continue
        for target, bare in targets.items():
            use = out.setdefault(target, FilterUse())
            use.statements += 1
            use.calls += int(calls)
            use.total_ms += total_ms
            use.bare = use.bare or bare
    return out, unread


def filters(text: str, tables: Tables, shared: frozenset[str] = frozenset()) -> set[Target] | None:
    """The columns of the scan's tables one statement compares with a value in a `WHERE` or
    `JOIN … ON`: `column = $1`, `<`, `>`, `BETWEEN`, `IN (values)`, each a condition of its own
    joined by `AND`. None when the text cannot be parsed.

    Left out, because one index on the column would not serve them: a condition under `OR` or
    `NOT`, a column inside a function or a cast, `LIKE`, a comparison of two columns, and
    `IN (SELECT …)`. A column is taken only when the statement says which table it belongs to:
    by its qualifier, or because one table of that `FROM` alone has a column of that name.
    A condition in the `ON` of an outer join is left out too: it does not narrow the rows of
    the side the join keeps."""
    found = _filters(text, tables, shared)
    return None if found is None else set(found)


def _filters(text: str, tables: Tables, shared: frozenset[str]) -> dict[Target, bool] | None:
    """`filters`, with for each column whether its table was named without a schema."""
    if len(text) > TEXT_MAX:
        return None
    if _first_word(text) not in _READS:
        return {}
    try:
        # error_message_context=0: SQLGlot otherwise repeats part of the text in its errors
        # and in the warning it logs for syntax it does not know.
        tree = sqlglot.parse_one(text, read="postgres", error_message_context=0)
        return _walk(tree, tables, shared)
    except _UNREADABLE:
        return None


def _walk(tree: object, tables: Tables, shared: frozenset[str]) -> dict[Target, bool] | None:
    if not isinstance(tree, exp.Expression):
        return None
    # A name defined by WITH is not a table of the source, whatever it is called.
    ctes = {_fold(cte.args["alias"].this) for cte in tree.find_all(exp.CTE) if cte.args.get("alias")}
    found: dict[Target, bool] = {}
    for node in tree.find_all(exp.Select, exp.Update, exp.Delete):
        sources, bare = _sources(node, tables, ctes, shared)
        if not sources:
            continue
        for condition in _conditions(node):
            column = _filtered_column(condition)
            if column is None:
                continue
            target = _resolve(column, sources, tables)
            if target is not None:
                found[target] = found.get(target, False) or target[:2] in bare
    return found


def _first_word(text: str) -> str:
    """The keyword a statement starts with, after white space, opening brackets and comments
    in any order; a block comment can hold another, as in Postgres."""
    i, n = 0, len(text)
    while i < n:
        if text[i].isspace() or text[i] == "(":
            i += 1
        elif text.startswith("--", i):
            end = text.find("\n", i)
            i = n if end < 0 else end + 1
        elif text.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            break
    word = re.match(r"[A-Za-z]+", text[i:])
    return word[0].lower() if word else ""


def _fold(identifier: exp.Expression | None) -> str:
    """A name as Postgres reads it: as written when quoted; otherwise with A to Z in lower case
    and every other letter as it is (`Ä` stays `Ä`, as in a UTF-8 database)."""
    if identifier is None:
        return ""
    name = identifier.name if isinstance(identifier, exp.Identifier) else str(identifier.this)
    quoted = isinstance(identifier, exp.Identifier) and bool(identifier.args.get("quoted"))
    return name if quoted else name.translate(_ASCII_LOWER)


def _sources(
    node: exp.Expression, tables: Tables, ctes: set[str], shared: frozenset[str]
) -> tuple[dict[str, tuple[str, str] | None], set[tuple[str, str]]]:
    """The tables one SELECT, UPDATE or DELETE reads, by the name its columns use (the alias,
    else the table's name); and those of them it names without a schema. A name that stands
    for something else than a table of the scan (a subquery, a function, a CTE, an unknown or
    ambiguous table) maps to None, so that a column qualified with it is not taken for another
    table's."""
    items: list[exp.Expression] = []
    if isinstance(node, exp.Select):
        from_ = node.args.get("from_") or node.args.get("from")
        if from_ is not None:
            items.append(from_.this)
        items += [join.this for join in node.args.get("joins") or []]
    else:
        items.append(node.this)
        from_ = node.args.get("from_") or node.args.get("from")
        if from_ is not None:
            items.append(from_.this)
    out: dict[str, tuple[str, str] | None] = {}
    bare: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, exp.Expression):
            continue
        alias = item.args.get("alias")
        if not isinstance(item, exp.Table) or not isinstance(item.this, exp.Identifier):
            if alias is not None:
                out[_fold(alias.this)] = None
            continue
        name = _fold(item.this)
        schema = _fold(item.args.get("db")) if item.args.get("db") is not None else None
        key = _fold(alias.this) if alias is not None else name
        # `orders AS o(a, b)` renames the columns by position: `o.a` is then not the column
        # called `a`, and which one it is the catalog would have to say.
        renamed = alias is not None and bool(alias.args.get("columns"))
        if item.args.get("catalog") is not None or (schema is None and name in ctes) or renamed:
            out[key] = None
            continue
        table = _table(schema, name, tables, shared)
        out[key] = table
        if table is not None and schema is None:
            bare.add(table)
    return out, bare


def _table(schema: str | None, name: str, tables: Tables, shared: frozenset[str]) -> tuple[str, str] | None:
    """The scan's table a statement names. Without a schema the statement's search path
    decides, which is not known here: the name is taken when one table of the scan has it and
    no other relation of the database does (`shared`)."""
    if schema is not None:
        return (schema, name) if (schema, name) in tables else None
    if name in shared:
        return None
    matches = [key for key in tables if key[1] == name]
    return matches[0] if len(matches) == 1 else None


def _conditions(node: exp.Expression) -> list[exp.Expression]:
    """The conditions of a statement's `WHERE` and `JOIN … ON` that all have to hold: the
    operands of its top-level `AND`s."""
    roots: list[exp.Expression] = []
    where = node.args.get("where")
    if where is not None:
        roots.append(where.this)
    for join in node.args.get("joins") or []:
        on = join.args.get("on")
        # LEFT, RIGHT, FULL: the condition decides which rows match, not which are read.
        if on is not None and not join.args.get("side"):
            roots.append(on)
    out: list[exp.Expression] = []
    stack = roots
    while stack:
        current = stack.pop()
        while isinstance(current, exp.Paren):
            current = current.this
        if isinstance(current, exp.And):
            stack += [current.this, current.expression]
        elif current is not None:
            out.append(current)
    return out


def _is_value(node: exp.Expression | None) -> bool:
    """Whether an operand names no column and runs no query: a parameter, a constant, or an
    expression of them."""
    if not isinstance(node, exp.Expression):
        return False
    if node.find(exp.Column, exp.Select, exp.Subquery, exp.All, exp.Rand, exp.Uuid) is not None:
        return False
    return not any(f.name.lower() in _VOLATILE for f in node.find_all(exp.Anonymous))


def _filtered_column(condition: exp.Expression) -> exp.Column | None:
    """The bare column a condition compares with a value, if that is what the condition is."""
    if isinstance(condition, _COMPARISONS):
        left, right = condition.this, condition.expression
        if isinstance(left, exp.Column) and _is_value(right):
            return left
        if isinstance(right, exp.Column) and _is_value(left):
            return right
        return None
    if isinstance(condition, exp.Between):
        column = condition.this
        if isinstance(column, exp.Column) and _is_value(condition.args.get("low")):
            return column if _is_value(condition.args.get("high")) else None
        return None
    if isinstance(condition, exp.In):
        column = condition.this
        values = condition.args.get("expressions") or []
        if condition.args.get("query") is not None or not values:
            return None
        if isinstance(column, exp.Column) and all(_is_value(v) for v in values):
            return column
    return None


def _resolve(
    column: exp.Column, sources: Mapping[str, tuple[str, str] | None], tables: Tables
) -> Target | None:
    if not isinstance(column.this, exp.Identifier) or column.args.get("db") is not None:
        return None
    name = _fold(column.this)
    qualifier = column.args.get("table")
    if qualifier is not None:
        table = sources.get(_fold(qualifier))
        if table is None or name not in tables[table]:
            return None
        return (*table, name)
    # Without a qualifier the column belongs to whichever source has it. When a source is not
    # a table of the scan, its columns are not known, and the column may be its own.
    if any(table is None for table in sources.values()):
        return None
    owners = {table for table in sources.values() if table is not None and name in tables[table]}
    if len(owners) != 1:
        return None
    return (*owners.pop(), name)

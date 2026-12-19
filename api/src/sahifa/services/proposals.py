"""Rule proposals from a table's profile (spec 040, S9-2).

The model sees only the sanitized profile (`services.llm.asset_messages`) and answers with a
JSON list of proposed checks. This module holds the fixed set of proposable catalogue types,
Sahifa's task text for the model, the parser of the answer and the per-type validation.

Nothing here touches the database or sends a request: the router loads the profile, calls the
gateway and stores the valid drafts. A proposal is never SQL: a type outside `PROPOSABLE`, a
parameter outside its rule, a column the table lacks or any free text other than the bounded
reasoning is refused.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sahifa_core.profile import pattern_regex

# The most proposals one answer may bring; later entries are skipped as `too_many`.
MAX_PROPOSALS = 20
REASONING_MAX = 1000
STRING_MAX = 200
VALUES_MAX = 50
PATTERNS_MAX = 5
LENGTH_MAX = 1_000_000
SEVERITIES = ("low", "medium", "high", "critical")

# The catalogue's self-contained rule checks: no SQL, no other table, no measured values.
# Param-less types first, then the typed ones; the order is the prompt's order too.
PARAM_LESS = (
    "sah.not_null",
    "sah.not_blank",
    "sah.unique",
    "sah.whitespace",
    "sah.non_printing",
    "sah.future_dates",
    "sah.implausible_dates",
)
WITH_PARAMS: dict[str, str] = {
    "sah.range": '{"min": number, "max": number} — finite numbers, min < max',
    "sah.length": '{"min": int, "max": int} — whole numbers, 0 <= min <= max',
    "sah.accepted_values": '{"values": [string, ...]} — 1 to 50 allowed values',
    "sah.pattern": (
        '{"patterns": ["<shape>", ...]} — 1 to 5 value shapes, not regular expressions: '
        "A = any letter, 9 = any digit, {5+} after A or 9 = five or more of it, "
        'every other character literal (e.g. "AAA-9999" or "AA-999999-999")'
    ),
}
PROPOSABLE: tuple[str, ...] = (*PARAM_LESS, *WITH_PARAMS)
PROPOSABLE_SET = frozenset(PROPOSABLE)

# Why an entry of the answer was not stored (spec 040, behaviour 1).
SKIP_REASONS = (
    "invalid_proposal",
    "unknown_column",
    "not_proposable",
    "personal_column",
    "invalid_params",
    "already_exists",
    "too_many",
)


class ProposalAnswerError(ValueError):
    """The answer is not the JSON of proposals this module expects (the route answers 422)."""


@dataclass(frozen=True)
class Draft:
    """One validated proposal, ready to become a `proposed` check and its reasoning row."""

    type: str
    column: str
    params: dict[str, Any]
    severity: str
    reasoning: str


def _types_block() -> str:
    lines = [f"- {name}: no parameters" for name in PARAM_LESS]
    lines += [f"- {name}: {params}" for name, params in WITH_PARAMS.items()]
    return "\n".join(lines)


PROPOSE_TASK = (
    "The JSON below is the profile of one table: its columns with their types, semantic "
    "types and measures, and masked example values. Propose data-quality rules for this table "
    "that a data steward could approve: rules on columns whose name, type or semantic type "
    "suggests a constraint (for example a missing-value rule on an identifier, an "
    "accepted-value set on a status column, a range on an amount, a length or a pattern on a "
    "code). Use only the profile; never ask for raw values.\n\n"
    'Answer with JSON and nothing else, in this shape: {"proposals": [{"column": "<a column '
    'name of the table>", "type": "<one of the types below>", "params": {...}, "severity": '
    '"low" | "medium" | "high" | "critical" or null, "reasoning": "<one or two sentences '
    'why this rule fits this column>"}]}\n\n'
    "Allowed types and their params:\n"
    f"{_types_block()}\n\n"
    f"Use only these types and propose no SQL. At most {MAX_PROPOSALS} proposals; propose "
    "nothing rather than a rule the profile does not support."
)


def parse_answer(text: str) -> list[Any]:
    """The entries of the model's answer: `{"proposals": [...]}` or a bare JSON array.

    A surrounding Markdown code fence is dropped. Anything else raises `ProposalAnswerError`.
    """
    body = text.strip()
    if body.startswith("```"):
        lines = body.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        body = "\n".join(lines).strip()
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as e:
        raise ProposalAnswerError("the answer is not JSON of proposed rules") from e
    if isinstance(payload, dict):
        entries = payload.get("proposals")
        if not isinstance(entries, list):
            raise ProposalAnswerError("the answer's JSON has no proposals list")
        return entries
    if isinstance(payload, list):
        return payload
    raise ProposalAnswerError("the answer is not JSON of proposed rules")


def _number(value: Any) -> int | float | None:
    """A finite int or float the range's SQL can hold; None for booleans, strings, NaN,
    infinities and integers too large to become a float."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        try:
            as_float = float(value)
        except OverflowError:
            return None
        return value if math.isfinite(as_float) else None
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def _text(value: Any, *, limit: int = STRING_MAX) -> str | None:
    """A non-empty string without NUL characters, at most `limit` characters; None otherwise.

    The string is kept as given: an accepted value or a pattern shape compares literally, so
    its spaces matter. Trimming only decides whether it is empty.
    """
    if not isinstance(value, str) or "\x00" in value:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate (a cut-off escape) is no literal value
        return None
    if not value.strip() or len(value) > limit:
        return None
    return value


def _shape(value: Any) -> str | None:
    """A `sah.pattern` value shape, or None when the check's evaluator (`pattern_regex`)
    cannot compile it."""
    item = _text(value)
    if item is None:
        return None
    try:
        re.compile(pattern_regex(item, "[A-Za-z]"))
    except (re.error, OverflowError):
        return None
    return item


def normalize_params(check_type: str, raw: Any) -> dict[str, Any] | None:
    """The type's parameters normalized, or None when they break the type's rule."""
    if check_type in PARAM_LESS:
        return {}
    if not isinstance(raw, Mapping):
        return None
    if check_type == "sah.range":
        low, high = _number(raw.get("min")), _number(raw.get("max"))
        if low is None or high is None or not low < high:
            return None
        return {"min": low, "max": high}
    if check_type == "sah.length":
        low, high = raw.get("min"), raw.get("max")
        if isinstance(low, bool) or isinstance(high, bool):
            return None
        if not isinstance(low, int) or not isinstance(high, int):
            return None
        if not 0 <= low <= high <= LENGTH_MAX:
            return None
        return {"min": low, "max": high}
    if check_type == "sah.accepted_values":
        values = raw.get("values")
        if not isinstance(values, list) or not 1 <= len(values) <= VALUES_MAX:
            return None
        accepted: list[str] = []
        for value in values:
            item = _text(value)
            if item is None or item in accepted:
                return None
            accepted.append(item)
        return {"values": accepted}
    if check_type == "sah.pattern":
        patterns = raw.get("patterns")
        if not isinstance(patterns, list) or not 1 <= len(patterns) <= PATTERNS_MAX:
            return None
        compiled: list[str] = []
        for pattern in patterns:
            item = _shape(pattern)
            if item is None:
                return None
            if item not in compiled:
                compiled.append(item)
        return {"patterns": compiled}
    return None


def personal_columns(columns: Iterable[tuple[str, str, str | None]]) -> set[str]:
    """The names of a table's personal columns, from (name, logical type, semantic type): the
    semantic type is in the personal set, or the name is a VAT or national-ID column."""
    from sahifa_core import europe, semantics

    return {
        name
        for name, logical_type, semantic_type in columns
        if semantic_type in semantics.PERSONAL
        or europe.personal_column_names(name, logical_type, semantic_type)
    }


def validate(
    entry: Any,
    *,
    columns: set[str] | frozenset[str],
    personal: set[str] | frozenset[str] = frozenset(),
) -> Draft | str:
    """One answer entry as a `Draft`, or the skip reason as a string (spec 040, behaviour 1).

    `personal` is the names of the table's personal columns (semantic type in the personal
    set, or named like a VAT or national-ID column); a value check on one of them is refused
    here, as the contract import refuses it, because the scan would never evaluate it.
    """
    from sahifa_core.checks import BY_TYPE, VALUE_CHECKS

    if not isinstance(entry, Mapping):
        return "invalid_proposal"
    column = entry.get("column")
    check_type = entry.get("type")
    reasoning = entry.get("reasoning")
    if not isinstance(column, str) or not column or not isinstance(check_type, str):
        return "invalid_proposal"
    if not isinstance(reasoning, str):
        return "invalid_proposal"
    text = reasoning.replace("\x00", "").strip()[:REASONING_MAX]
    # A lone surrogate (a cut-off escaped character in the answer) cannot be stored as UTF-8.
    text = text.encode("utf-8", "replace").decode("utf-8")
    if not text.strip():
        return "invalid_proposal"
    if column not in columns:
        return "unknown_column"
    if check_type not in PROPOSABLE_SET:
        return "not_proposable"
    if check_type in VALUE_CHECKS and column in personal:
        return "personal_column"
    params = normalize_params(check_type, entry.get("params"))
    if params is None:
        return "invalid_params"
    klass = BY_TYPE.get(check_type)
    if klass is None:  # the catalogue is the source of the table; refuse what it does not know
        return "not_proposable"
    severity = entry.get("severity")
    if severity is None:
        severity = klass.severity.value
    elif isinstance(severity, str) and severity.lower() in SEVERITIES:
        severity = severity.lower()
    else:
        return "invalid_proposal"
    return Draft(type=check_type, column=column, params=params, severity=severity, reasoning=text)

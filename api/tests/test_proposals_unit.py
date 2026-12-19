"""Rule proposals without a database (spec 040): the answer's parser and the type rules."""

from __future__ import annotations

import json

import pytest

from sahifa.services import proposals
from sahifa.services.proposals import Draft, ProposalAnswerError, parse_answer, validate

COLUMNS = {"id", "name", "status", "amount"}


def test_parse_answer_accepts_object_list_and_fences() -> None:
    entry = {"column": "id", "type": "sah.not_null", "reasoning": "ids are required"}
    assert parse_answer(json.dumps({"proposals": [entry]})) == [entry]
    assert parse_answer(json.dumps([entry])) == [entry]
    assert parse_answer("```json\n" + json.dumps({"proposals": [entry]}) + "\n```") == [entry]
    assert parse_answer('  {"proposals": []}  ') == []


@pytest.mark.parametrize(
    "text",
    ["", "ok", "not json", "{}", '{"proposals": "none"}', '{"other": []}', "42", "null", "[" * 100000],
)
def test_parse_answer_refuses_other_shapes(text: str) -> None:
    with pytest.raises(ProposalAnswerError):
        parse_answer(text)


def test_proposal_params_are_validated_per_type() -> None:
    def params(check_type: str, raw: object) -> object:
        return proposals.normalize_params(check_type, raw)

    assert params("sah.not_null", {"anything": 1}) == {}
    assert params("sah.range", {"min": 0, "max": 100}) == {"min": 0, "max": 100}
    assert params("sah.range", {"min": 0.5, "max": 2.5}) == {"min": 0.5, "max": 2.5}
    assert params("sah.range", {"min": 5, "max": 1}) is None
    assert params("sah.range", {"min": 1}) is None
    assert params("sah.range", {"min": "1", "max": "5"}) is None
    assert params("sah.range", {"min": True, "max": 5}) is None
    assert params("sah.range", {"min": 1, "max": float("inf")}) is None
    assert params("sah.length", {"min": 1, "max": 10}) == {"min": 1, "max": 10}
    assert params("sah.length", {"min": -1, "max": 10}) is None
    assert params("sah.length", {"min": 10, "max": 1}) is None
    assert params("sah.length", {"min": 1.5, "max": 10}) is None
    assert params("sah.accepted_values", {"values": ["a", "b"]}) == {"values": ["a", "b"]}
    assert params("sah.accepted_values", {"values": []}) is None
    assert params("sah.accepted_values", {"values": ["a", "a"]}) is None
    assert params("sah.accepted_values", {"values": ["a", ""]}) is None
    assert params("sah.accepted_values", {"values": ["x" * 201]}) is None
    assert params("sah.accepted_values", {"values": [str(n) for n in range(51)]}) is None
    assert params("sah.accepted_values", {"values": ["a\x00b"]}) is None
    # An accepted value is compared literally: its spaces stay; only spaces alone are no value.
    assert params("sah.accepted_values", {"values": [" a", "b "]}) == {"values": [" a", "b "]}
    assert params("sah.accepted_values", {"values": ["   "]}) is None
    # Beyond a float: the range's SQL writes its bounds as numbers.
    assert params("sah.range", {"min": 0, "max": 10**400}) is None
    assert params("sah.range", {"min": -(10**400), "max": 0}) is None
    # `sah.pattern` takes the profile's value shapes (`A` letter, `9` digit, `{5+}`), not
    # regular expressions; a shape the evaluator cannot compile is no shape.
    assert params("sah.pattern", {"patterns": ["AAA-9999"]}) == {"patterns": ["AAA-9999"]}
    assert params("sah.pattern", {"patterns": ["A{5+}@A{5+}.AAA", "99/99/9999"]}) == {
        "patterns": ["A{5+}@A{5+}.AAA", "99/99/9999"]
    }
    assert params("sah.pattern", {"patterns": ["AA AA"]}) == {"patterns": ["AA AA"]}
    assert params("sah.pattern", {"patterns": ["{5+}"]}) is None
    assert params("sah.pattern", {"patterns": ["   "]}) is None
    assert params("sah.pattern", {"patterns": []}) is None
    assert params("sah.pattern", {"patterns": ["AAA"] * 6}) is None
    assert params("sah.custom_sql", {"sql": "1=1"}) is None


def test_proposal_drops_unknown_columns_and_types() -> None:
    good = {"column": "name", "type": "sah.pattern", "params": {"patterns": ["AAA-9999"]}, "reasoning": "n"}
    draft = validate(good, columns=COLUMNS)
    assert isinstance(draft, Draft)
    assert draft.type == "sah.pattern" and draft.column == "name" and draft.severity == "medium"
    missing = good | {"column": "nope"}
    assert validate(missing, columns=COLUMNS) == "unknown_column"
    custom = {"column": "name", "type": "sah.custom_sql", "params": {"sql": "1=1"}, "reasoning": "r"}
    assert validate(custom, columns=COLUMNS) == "not_proposable"
    baseline = {
        "column": "name",
        "type": "sah.accepted_values",
        "params": {"values": ["A"]},
        "reasoning": "r",
    }
    assert isinstance(validate(baseline, columns=COLUMNS), Draft)
    bad_params = {"column": "amount", "type": "sah.range", "params": {"min": 9, "max": 1}, "reasoning": "r"}
    assert validate(bad_params, columns=COLUMNS) == "invalid_params"
    assert validate("nope", columns=COLUMNS) == "invalid_proposal"
    assert validate({"column": "name", "type": "sah.not_null"}, columns=COLUMNS) == "invalid_proposal"
    no_reason = {"column": "name", "type": "sah.not_null", "reasoning": "   "}
    assert validate(no_reason, columns=COLUMNS) == "invalid_proposal"
    bad_severity = good | {"severity": "urgent"}
    assert validate(bad_severity, columns=COLUMNS) == "invalid_proposal"
    high = validate(good | {"severity": "HIGH"}, columns=COLUMNS)
    assert isinstance(high, Draft) and high.severity == "high"
    # A literal NUL in the column name is not a column of the table.
    assert validate(good | {"column": "a\x00b"}, columns=COLUMNS) == "unknown_column"
    # A lone surrogate in a value or a shape cannot be stored (the insert would fail as a 500).
    surrogate_values = {
        "column": "name",
        "type": "sah.accepted_values",
        "params": {"values": ["\ud83d"]},
        "reasoning": "r",
    }
    assert validate(surrogate_values, columns=COLUMNS) == "invalid_params"
    surrogate_shape = good | {"params": {"patterns": ["AAA\ud83d"]}}
    assert validate(surrogate_shape, columns=COLUMNS) == "invalid_params"


def test_a_value_check_on_a_personal_column_is_skipped() -> None:
    personal = {"email"}
    columns = COLUMNS | personal
    pattern = {
        "column": "email",
        "type": "sah.pattern",
        "params": {"patterns": ["A{5+}@A{5+}.AAA"]},
        "reasoning": "r",
    }
    accepted = {
        "column": "email",
        "type": "sah.accepted_values",
        "params": {"values": ["a@example.org"]},
        "reasoning": "r",
    }
    assert validate(pattern, columns=columns, personal=personal) == "personal_column"
    assert validate(accepted, columns=columns, personal=personal) == "personal_column"
    # A check that states no value, or one on another column, is stored as before.
    not_null = {"column": "email", "type": "sah.not_null", "reasoning": "r"}
    assert isinstance(validate(not_null, columns=columns, personal=personal), Draft)
    elsewhere = pattern | {"column": "name"}
    assert isinstance(validate(elsewhere, columns=columns, personal=personal), Draft)


def test_proposal_reasoning_is_bounded() -> None:
    entry = {"column": "id", "type": "sah.not_null", "reasoning": "x" * 5000}
    draft = validate(entry, columns=COLUMNS)
    assert isinstance(draft, Draft)
    assert len(draft.reasoning) == proposals.REASONING_MAX
    nul = {"column": "id", "type": "sah.not_null", "reasoning": "a\x00b"}
    cleaned = validate(nul, columns=COLUMNS)
    assert isinstance(cleaned, Draft) and cleaned.reasoning == "ab"
    # A lone surrogate from a cut-off escape is replaced, not left to fail the UTF-8 insert.
    broken = {"column": "id", "type": "sah.not_null", "reasoning": "broken \ud83d emoji"}
    fixed = validate(broken, columns=COLUMNS)
    assert isinstance(fixed, Draft) and fixed.reasoning == "broken ? emoji"


def test_the_prompt_lists_every_proposable_type() -> None:
    for check_type in proposals.PROPOSABLE:
        assert check_type in proposals.PROPOSE_TASK
    assert "sah_not" not in proposals.PROPOSE_TASK and "sah.custom_sql" not in proposals.PROPOSE_TASK
    assert str(proposals.MAX_PROPOSALS) in proposals.PROPOSE_TASK

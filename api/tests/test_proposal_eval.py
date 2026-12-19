"""The evaluation set for rule proposals and its precision target (spec 043, S9-3).

No database and no model: the recorded answers are judged against the synthetic shop.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import pytest

from sahifa.evals import proposals as evaluation
from sahifa.evals.proposals import TARGET, Twins, judge, main, messages_of, recorded_answers, tables
from sahifa.services import llm
from sahifa.services.llm import Completion


@pytest.fixture(scope="module")
def twins(tmp_path_factory: pytest.TempPathFactory) -> Twins:
    return evaluation.write_twins(tmp_path_factory.mktemp("twins"))


def entry(column: str, kind: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"column": column, "type": kind, "params": params or {}, "reasoning": "because"}


def answer(*entries: dict[str, Any]) -> str:
    return json.dumps({"proposals": list(entries)})


def test_the_recorded_answers_meet_the_precision_target(twins: Twins) -> None:
    """The number CI measures: of the proposals Sahifa would store, the share that are true
    rules of the clean data."""
    model, answers = recorded_answers()
    result = judge(twins, answers, model=model)
    assert set(answers) == set(tables(twins)), "every table of the set has a recorded answer"
    assert result.unreadable == []
    assert len(result.stored) >= 20
    assert result.precision is not None and result.precision >= TARGET, evaluation.render(result)
    assert result.passed
    verdicts = {(e.table, e.column, e.type): e.verdict for e in result.entries}
    # The mistakes the set holds on purpose are judged as what they are.
    assert verdicts["customers", "name", "sah.unique"] == "wrong"  # names repeat
    assert verdicts["products", "category", "sah.accepted_values"] == "wrong"  # a list too short
    assert verdicts["products", "title", "sah.pattern"] == "wrong"  # a regular expression, not a shape
    assert verdicts["products", "stock", "sah.range"] == "unknown_column"
    assert verdicts["products", "price", "sah.custom_sql"] == "not_proposable"
    assert verdicts["customers", "email", "sah.pattern"] == "personal_column"
    assert verdicts["invoices", "vat_id", "sah.pattern"] == "personal_column"
    assert verdicts["orders", "status", "sah.accepted_values"] == "already_exists"
    assert verdicts["products", "sku", "sah.unique"] == "correct"
    # Precision is of what is stored: skipped entries are in neither count.
    assert result.correct + 3 == len(result.stored)
    assert result.caught >= 1


def test_a_stored_proposal_is_judged_by_the_clean_data(twins: Twins) -> None:
    result = judge(
        twins,
        {
            "products": answer(
                entry("sku", "sah.unique"),
                entry("category", "sah.unique"),  # five categories for twenty products
                entry("price", "sah.range", {"min": 0, "max": 1}),  # no price is that low
                entry("title", "sah.future_dates"),  # a date check on text cannot run
            )
        },
    )
    by_column = {(e.column, e.type): e for e in result.entries}
    assert by_column["sku", "sah.unique"].verdict == "correct"
    assert by_column["sku", "sah.unique"].clean_failed == 0
    assert by_column["category", "sah.unique"].verdict == "wrong"
    assert (by_column["category", "sah.unique"].clean_failed or 0) > 0
    assert by_column["price", "sah.range"].verdict == "wrong"
    cannot_run = by_column["title", "sah.future_dates"]
    assert cannot_run.verdict == "wrong" and cannot_run.clean_failed is None
    assert result.precision == 0.25 and not result.passed


def test_a_correct_proposal_that_finds_a_planted_fault_is_counted_as_a_catch(twins: Twins) -> None:
    result = judge(twins, {"customers": answer(entry("email", "sah.unique"))})
    (only,) = result.entries
    assert (only.verdict, only.clean_failed, only.caught) == ("correct", 0, True)
    assert result.precision == 1.0 and result.caught == 1
    # One table of five is not the set: the number stands, the result does not pass.
    assert result.unanswered == ["events", "invoices", "orders", "products"] and not result.passed


def test_nothing_stored_is_no_precision_and_an_unreadable_answer_fails(twins: Twins) -> None:
    nothing = judge(twins, {"products": answer(entry("nope", "sah.unique"))})
    assert nothing.precision is None and not nothing.passed
    assert [e.verdict for e in nothing.entries] == ["unknown_column"]
    unreadable = judge(twins, {"products": "I would propose a uniqueness rule on sku.", "orders": "[]"})
    assert unreadable.unreadable == ["products"] and not unreadable.passed
    assert judge(twins, {}).precision is None
    with pytest.raises(ValueError, match="the set has no table prodcts"):
        judge(twins, {"prodcts": "[]"})
    # More than the route stores, a duplicate in the answer and an entry that is no object.
    many = answer(
        *[entry("sku", "sah.unique")] * 2, "text", *[entry("id", "sah.range", {"min": 1, "max": 9e9})] * 20
    )
    verdicts = [e.verdict for e in judge(twins, {"products": many}).entries]
    assert verdicts[:4] == ["correct", "already_exists", "invalid_proposal", "correct"]
    assert verdicts.count("too_many") == 3


def test_the_prompt_is_the_routes_prompt_and_holds_no_raw_personal_value(twins: Twins) -> None:
    messages = messages_of(twins, "customers")
    assert [m["role"] for m in messages] == ["system", "user"]
    assert messages[0]["content"] == llm.SYSTEM_PROMPT
    body = messages[1]["content"]
    assert body.startswith(evaluation.proposals.PROPOSE_TASK)
    context = evaluation.context_of(twins, "customers")
    assert [c["name"] for c in context["columns"]][:3] == ["id", "name", "email"]
    assert all(set(c["measures"]) <= llm.SAFE_MEASURES for c in context["columns"])
    with (twins.faulty / "customers.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for column in ("email", "iban", "phone", "name"):
        values = {r[column] for r in rows if len(r[column] or "") >= 8}
        assert values and not [v for v in values if v in body], column


def test_the_command_judges_the_recorded_set(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "precision 0." in out and f"target {TARGET:.2f}" in out and "| products | sku |" in out

    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps({"model": "careless", "answers": {"products": answer(entry("category", "sah.unique"))}})
    )
    assert main(["--answers", str(bad), "--json"]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert (printed["model"], printed["precision"], printed["passed"]) == ("careless", 0.0, False)

    assert printed["unanswered"] == ["customers", "events", "invoices", "orders"]

    assert main(["--answers", str(tmp_path / "missing.json")]) == 2
    assert "cannot read" in capsys.readouterr().err
    nested = tmp_path / "nested.json"
    nested.write_text("[" * 100_000)
    assert main(["--answers", str(nested)]) == 2
    assert "cannot read" in capsys.readouterr().err
    misspelt = tmp_path / "misspelt.json"
    misspelt.write_text(json.dumps({"answers": {"prodcts": "[]"}}))
    assert main(["--answers", str(misspelt)]) == 2
    assert "the set has no table prodcts" in capsys.readouterr().err
    for wrong in (["--record", str(tmp_path / "x.json")], ["--live", "--answers", str(bad)]):
        with pytest.raises(SystemExit):
            main(wrong)
    capsys.readouterr()


def test_live_asks_the_gateway_once_per_table_and_records_the_answers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)  # no `.env` of a developer's checkout is read
    for name in ("SAHIFA_LLM_BASE_URL", "SAHIFA_LLM_MODEL", "SAHIFA_LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert main(["--live"]) == 2
    assert "not configured" in capsys.readouterr().err

    monkeypatch.setenv("SAHIFA_LLM_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("SAHIFA_LLM_MODEL", "eval-model")
    asked: list[str] = []
    broken = [""]

    async def fake(settings: Any, messages: list[dict[str, str]], **_: Any) -> Completion:
        table = json.loads(messages[1]["content"].split("Table profile (JSON):\n", 1)[1])["asset"]["name"]
        asked.append(table)
        text = answer(entry("sku", "sah.unique")) if table == "products" else '{"proposals": []}'
        if table == broken[0]:
            raise llm.LlmCallError("the endpoint answered HTTP 500")
        return Completion(text=text, tokens_in=10, tokens_out=5)

    monkeypatch.setattr(llm, "post_completion", fake)
    kept = tmp_path / "answers.json"
    assert main(["--live", "--record", str(kept)]) == 0
    assert "Rule proposals of eval-model: precision 1.00" in capsys.readouterr().out
    assert sorted(asked) == ["customers", "events", "invoices", "orders", "products"]
    recorded = json.loads(kept.read_text())
    assert recorded["model"] == "eval-model" and set(recorded["answers"]) == set(asked)
    # What was recorded is judged the same way from the file.
    assert main(["--answers", str(kept)]) == 0
    capsys.readouterr()

    # A failure part of the way: what was answered before it is kept, nothing is judged.
    broken[0] = "invoices"
    partial = tmp_path / "partial.json"
    assert main(["--live", "--record", str(partial)]) == 2
    assert "could not be asked: the endpoint answered HTTP 500" in capsys.readouterr().err
    assert sorted(json.loads(partial.read_text())["answers"]) == ["customers", "events"]
    assert main(["--live", "--record", str(tmp_path / "no" / "such" / "folder.json")]) == 2
    assert "cannot write" in capsys.readouterr().err

    # Settings that do not validate: the field is named, its value (a password) is not.
    monkeypatch.setenv("SAHIFA_LLM_BASE_URL", "https://user:hunter2@llm.example.test/v1")
    assert main(["--live"]) == 2
    err = capsys.readouterr().err
    assert "llm_base_url" in err and "hunter2" not in err


def test_the_recorded_answers_ship_with_the_package() -> None:
    """Tracked by git and inside the package: a folder named `data` is ignored here."""
    import subprocess
    from importlib import resources

    found = resources.files("sahifa.evals").joinpath("recorded", evaluation.RECORDED)
    assert found.is_file()
    root = Path(__file__).resolve().parents[2]
    if (root / ".git").exists():
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "api/src/sahifa/evals/recorded/proposal_answers.json"],
            cwd=root,
            capture_output=True,
            check=False,
        )
        assert tracked.returncode == 0, "the recorded answers are not committed"

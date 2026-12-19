"""Rule proposals from a table's profile with the database (spec 040).

The LLM endpoint is faked (`services.llm.post_completion`), so nothing leaves the test process.
The shop tests scan the faulty shop through the API, ask for proposals for its `customers`
table and read back the stored checks and reasoning.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sahifa_core.synth import write_shop
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from sahifa import main
from sahifa.db import WORKSPACES, Database
from sahifa.db.migrate import upgrade
from sahifa.db.models import RuleProposal
from sahifa.services import llm
from sahifa.settings import Settings

from .conftest import CSRF, DB_URL, needs_db, owner_engine
from .tenancy import add_member, default_workspace, make_tree, make_workspace, sql
from .test_checks import asset_id, connect, make_asset, make_connection, scan

pytestmark = [needs_db, pytest.mark.usefixtures("drops_workspaces")]
LLM_URL = "https://llm.example.org/v1"
LLM_MODEL = "model-1"
LLM_KEY = "k7x2q"


@dataclass
class Fake:
    """Stands in for `llm.post_completion`: records each call and answers `text`."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    fail: str | None = None
    text: str = "ok"
    tokens_in: int = 12
    tokens_out: int = 1

    async def __call__(
        self, settings: Settings, messages: list[dict[str, str]], *, max_tokens: int | None = None
    ) -> llm.Completion:
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        if self.fail is not None:
            raise llm.LlmCallError(self.fail)
        return llm.Completion(text=self.text, tokens_in=self.tokens_in, tokens_out=self.tokens_out)


@pytest.fixture
def owner() -> Iterator[Engine]:
    assert DB_URL
    upgrade(DB_URL)
    engine = owner_engine()
    ws = default_workspace(engine)
    sql(engine, "DELETE FROM llm_requests WHERE workspace_id = :w", w=ws)
    sql(engine, "DELETE FROM llm_budgets WHERE workspace_id = :w", w=ws)
    sql(engine, "DELETE FROM rule_proposals WHERE workspace_id = :w", w=ws)
    yield engine
    sql(engine, "DELETE FROM llm_requests WHERE workspace_id = :w", w=ws)
    sql(engine, "DELETE FROM llm_budgets WHERE workspace_id = :w", w=ws)
    sql(engine, "DELETE FROM rule_proposals WHERE workspace_id = :w", w=ws)
    engine.dispose()


@pytest.fixture
async def configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: Engine
) -> AsyncIterator[tuple[AsyncClient, Fake]]:
    """A dev-mode app with the gateway set to a fake endpoint."""
    assert DB_URL
    fake = Fake()
    monkeypatch.setattr(llm, "post_completion", fake)
    settings = Settings(
        database_url=DB_URL,
        data_dir=tmp_path,
        commit="test",
        llm_base_url=LLM_URL,
        llm_model=LLM_MODEL,
        llm_api_key=SecretStr(LLM_KEY),
    )
    app = main.create_app(settings)
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://t", headers=CSRF) as c,
    ):
        yield c, fake


async def _scanned_customers(
    client: AsyncClient, owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str, str]:
    """A scanned faulty shop: the default workspace, the `customers` id and the connection id."""
    ws = default_workspace(owner)
    shop = tmp_path / "shop"
    write_shop(shop, rows=1000)
    cid = await connect(client, monkeypatch, shop)
    await scan(client, cid)
    aid = await asset_id(client, cid, "customers")
    await client.put(f"/api/workspaces/{ws}/llm/budget", json={"monthly_tokens": 100000})
    return ws, aid, cid


def _proposal(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "column": "id",
        "type": "sah.range",
        "params": {"min": 1, "max": 1_000_000},
        "severity": "high",
        "reasoning": "Ids are positive keys within a bounded range.",
    }
    return entry | overrides


async def test_propose_stores_proposed_checks_with_reasoning(
    configured: tuple[AsyncClient, Fake],
    owner: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake = configured
    ws, aid, _cid = await _scanned_customers(client, owner, tmp_path, monkeypatch)
    before = len((await client.get("/api/checks", params={"asset_id": aid})).json())
    fake.text = json.dumps(
        {
            "proposals": [
                _proposal(),
                {
                    "column": "country",
                    "type": "sah.pattern",
                    "params": {"patterns": ["AA"]},
                    "reasoning": "A country code is two letters.",
                },
            ]
        }
    )
    answer = await client.post(f"/api/assets/{aid}/proposals")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["ok"] is True and body["asset_id"] == aid and body["model"] == LLM_MODEL
    assert body["tokens_in"] == 12 and body["tokens_out"] == 1 and body["tokens_used"] == 13
    assert body["skipped"] == []
    assert [p["type"] for p in body["proposals"]] == ["sah.range", "sah.pattern"]
    first, second = body["proposals"]
    assert first["column"] == "id" and first["status"] == "proposed"
    assert first["title"] == "Outside the observed range" and first["dimension"] == "accuracy"
    assert first["kind"] == "baseline" and first["severity"] == "high"
    assert first["params"] == {"min": 1, "max": 1_000_000}
    assert first["reasoning"] == "Ids are positive keys within a bounded range."
    assert first["model"] == LLM_MODEL and first["created_by"] == "dev"
    assert second["column"] == "country" and second["title"] == "Unusual value shape"
    assert second["severity"] == "medium"

    # The prompt is the sanitized profile: the task text and the JSON part, no other data.
    prompt = fake.calls[0]["messages"][1]["content"]
    assert prompt.startswith("The JSON below is the profile of one table")
    assert "sah.pattern" in prompt and "sah.custom_sql" not in prompt
    context = json.loads(prompt.split("Table profile (JSON):\n", 1)[1])
    assert context["asset"]["name"] == "customers"
    assert set(context) <= {"connection", "asset", "columns", "examples", "columns_truncated"}

    # Stored as checks of origin suggested, with their events, proposals and audit entries.
    listed = (await client.get("/api/checks", params={"asset_id": aid})).json()
    assert len(listed) == before + 2
    suggested = {c["key"]: c for c in listed if c["origin"] == "suggested"}
    key = "sah.range:customers:id"
    assert set(suggested) == {key, "sah.pattern:customers:country"}
    assert suggested[key]["id"] == first["check_id"]
    assert suggested[key]["status"] == "proposed" and suggested[key]["version"] == 1
    assert suggested[key]["params"] == {"min": 1, "max": 1_000_000}
    events = (await client.get(f"/api/checks/{first['check_id']}/events")).json()
    assert [(e["action"], e["actor"], e["from_status"], e["to_status"]) for e in events] == [
        ("created", "dev", None, "proposed")
    ]
    assert events[0]["params_after"] == {"min": 1, "max": 1_000_000}
    audits = sql(
        owner,
        "SELECT action, object_type, summary, after FROM audit_events WHERE object_id = :c",
        c=first["check_id"],
    )
    assert len(audits) == 1
    assert audits[0][0] == "check.propose" and audits[0][1] == "check"
    assert audits[0][2] == "Proposed “Outside the observed range” on customers.id"
    assert audits[0][3] == {"status": "proposed", "version": 1}

    # GET lists the stored proposals with the reasoning; a later answer comes first.
    got = (await client.get(f"/api/assets/{aid}/proposals")).json()["items"]
    assert {p["check_id"] for p in got} == {first["check_id"], second["check_id"]}
    assert {p["reasoning"] for p in got} == {
        "Ids are positive keys within a bounded range.",
        "A country code is two letters.",
    }
    fake.text = json.dumps(
        {
            "proposals": [
                {
                    "column": "id",
                    "type": "sah.accepted_values",
                    "params": {"values": ["1", "2"]},
                    "reasoning": "Ids start at one.",
                }
            ]
        }
    )
    later = await client.post(f"/api/assets/{aid}/proposals")
    assert later.status_code == 200, later.text
    third = later.json()["proposals"][0]["check_id"]
    got = (await client.get(f"/api/assets/{aid}/proposals")).json()["items"]
    assert got[0]["check_id"] == third and got[0]["reasoning"] == "Ids start at one."
    assert {p["check_id"] for p in got[1:]} == {first["check_id"], second["check_id"]}

    ledger = (await client.get(f"/api/workspaces/{ws}/llm/requests")).json()["items"]
    assert [(r["purpose"], r["status"], r["tokens_in"]) for r in ledger] == [("rule_proposal", "ok", 12)] * 2
    assert "Ids are positive keys" not in json.dumps(ledger)


async def test_propose_skips_bad_duplicate_and_extra_proposals(
    configured: tuple[AsyncClient, Fake],
    owner: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake = configured
    _ws, aid, _cid = await _scanned_customers(client, owner, tmp_path, monkeypatch)
    fake.text = json.dumps(
        {
            "proposals": [
                _proposal(),
                _proposal(column="nope"),
                _proposal(type="sah.custom_sql", params={"sql": "1=1"}),
                _proposal(params={"min": 5, "max": 1}),
                _proposal(reasoning="the same rule again"),
                {"column": "email", "type": "sah.not_null", "reasoning": "already generated"},
                {
                    "column": "email",
                    "type": "sah.pattern",
                    "params": {"patterns": ["A{5+}@A{5+}.AAA"]},
                    "reasoning": "a value check on a personal column",
                },
                {"column": "id", "type": "sah.range", "params": {"min": 1, "max": 9}},
                "a string, not an object",
            ]
        }
    )
    answer = await client.post(f"/api/assets/{aid}/proposals")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert [p["type"] for p in body["proposals"]] == ["sah.range"]
    assert body["proposals"][0]["column"] == "id"
    assert body["skipped"] == [
        {"index": 1, "reason": "unknown_column"},
        {"index": 2, "reason": "not_proposable"},
        {"index": 3, "reason": "invalid_params"},
        {"index": 4, "reason": "already_exists"},
        {"index": 5, "reason": "already_exists"},
        {"index": 6, "reason": "personal_column"},
        {"index": 7, "reason": "invalid_proposal"},
        {"index": 8, "reason": "invalid_proposal"},
    ]
    stored = sql(owner, "SELECT count(*) FROM rule_proposals WHERE asset_id = :a", a=aid)[0][0]
    assert stored == 1

    # A second answer with 21 entries: the 21st is too many, the rest already exist.
    fake.text = json.dumps({"proposals": [_proposal() for _ in range(21)]})
    again = await client.post(f"/api/assets/{aid}/proposals")
    assert again.status_code == 200, again.text
    second = again.json()
    assert second["proposals"] == []
    assert second["skipped"][-1] == {"index": 20, "reason": "too_many"}
    assert all(s["reason"] == "already_exists" for s in second["skipped"][:20])
    assert sql(owner, "SELECT count(*) FROM rule_proposals WHERE asset_id = :a", a=aid)[0][0] == 1


async def test_unreadable_answer_stores_nothing_and_answers_422(
    configured: tuple[AsyncClient, Fake],
    owner: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake = configured
    ws, aid, _cid = await _scanned_customers(client, owner, tmp_path, monkeypatch)
    before = len((await client.get("/api/checks", params={"asset_id": aid})).json())
    fake.text = "Sure! Here are some ideas: make the id column not null."
    answer = await client.post(f"/api/assets/{aid}/proposals")
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"] == "unreadable_proposals"
    assert "message" in answer.json()
    assert (await client.get(f"/api/assets/{aid}/proposals")).json()["items"] == []
    assert len((await client.get("/api/checks", params={"asset_id": aid})).json()) == before
    ledger = (await client.get(f"/api/workspaces/{ws}/llm/requests")).json()["items"]
    assert [(r["purpose"], r["status"]) for r in ledger] == [("rule_proposal", "ok")]
    # Nothing of the answer's text was stored anywhere.
    assert sql(owner, "SELECT count(*) FROM rule_proposals WHERE asset_id = :a", a=aid)[0][0] == 0
    assert "make the id column" not in json.dumps(ledger)


async def test_propose_respects_budget_and_configuration(
    configured: tuple[AsyncClient, Fake],
    owner: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake = configured
    ws, aid, _cid = await _scanned_customers(client, owner, tmp_path, monkeypatch)
    await client.put(f"/api/workspaces/{ws}/llm/budget", json={"monthly_tokens": 0})
    fake.text = json.dumps({"proposals": [_proposal()]})
    empty = await client.post(f"/api/assets/{aid}/proposals")
    assert empty.status_code == 429 and empty.json()["detail"] == "llm_budget_exhausted"
    assert fake.calls == []
    assert (await client.get(f"/api/assets/{aid}/proposals")).json()["items"] == []
    assert sql(owner, "SELECT count(*) FROM llm_requests WHERE workspace_id = :w", w=ws)[0][0] == 0

    await client.put(f"/api/workspaces/{ws}/llm/budget", json={"monthly_tokens": 100000})
    fake.fail = "the endpoint answered HTTP 500"
    failed = await client.post(f"/api/assets/{aid}/proposals")
    assert failed.status_code == 502 and failed.json()["detail"] == "llm_unavailable"
    assert (await client.get(f"/api/assets/{aid}/proposals")).json()["items"] == []
    ledger = (await client.get(f"/api/workspaces/{ws}/llm/requests")).json()["items"]
    assert [(r["purpose"], r["status"], r["error"]) for r in ledger] == [
        ("rule_proposal", "error", "the endpoint answered HTTP 500")
    ]


async def test_not_configured_answers_503(client: AsyncClient, owner: Engine) -> None:
    cid = make_connection(owner)
    aid = make_asset(owner, cid, f"t-{uuid.uuid4().hex[:8]}")
    answer = await client.post(f"/api/assets/{aid}/proposals")
    assert answer.status_code == 503 and answer.json()["detail"] == "llm_not_configured"
    assert sql(owner, "SELECT count(*) FROM rule_proposals WHERE asset_id = :a", a=aid)[0][0] == 0
    missing = await client.post(f"/api/assets/{uuid.uuid4()}/proposals")
    assert missing.status_code == 404


async def test_a_table_moved_during_the_call_is_refused(
    owner: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The editor role is checked again on the workspace that would receive the check: a table
    an org admin moved while the gateway was answering is refused when the caller is no editor
    there, and nothing is stored."""
    from .fake_idp import FakeIdp
    from .test_auth_flow import ADMIN, ALLOWED, Env, auth_settings, browser, sign_in

    idp = FakeIdp()
    app = main.create_app(
        auth_settings(tmp_path, llm_base_url=LLM_URL, llm_model=LLM_MODEL, llm_api_key=SecretStr(LLM_KEY)),
        oidc=idp.client(),
    )
    env = Env(idp=idp, app=app, make=None, owner=owner)
    shop = tmp_path / "shop"
    write_shop(shop, rows=1000)
    calls = {"n": 0}
    other = {"id": ""}

    async def move_meanwhile(
        settings: Settings, messages: list[dict[str, str]], *, max_tokens: int | None = None
    ) -> llm.Completion:
        calls["n"] += 1
        sql(owner, "UPDATE assets SET workspace_id = :w WHERE id = :a", w=other["id"], a=aid)
        return llm.Completion(text=json.dumps({"proposals": [_proposal()]}), tokens_in=3, tokens_out=1)

    async with LifespanManager(app), browser(app) as admin, browser(app) as ana:
        await sign_in(env, admin, email=ADMIN)
        await sign_in(env, ana, email=ALLOWED)
        add_member(owner, default_workspace(owner), ALLOWED, "editor")
        cid = await connect(admin, monkeypatch, shop)
        await scan(admin, cid)
        aid = await asset_id(admin, cid, "customers")
        other["id"] = make_workspace(owner)
        add_member(owner, other["id"], ALLOWED, "viewer")
        sql(
            owner,
            "INSERT INTO llm_budgets (workspace_id, monthly_tokens, updated_by)"
            " SELECT id, 100000, 'test' FROM workspaces WHERE is_default"
            " ON CONFLICT (workspace_id) DO UPDATE SET monthly_tokens = 100000",
        )
        monkeypatch.setattr(llm, "post_completion", move_meanwhile)
        answer = await ana.post(f"/api/assets/{aid}/proposals")
        assert answer.status_code == 403, answer.text
        assert answer.json()["detail"] == "forbidden_role"
        assert calls["n"] == 1
    assert sql(owner, "SELECT count(*) FROM rule_proposals WHERE asset_id = :a", a=aid)[0][0] == 0
    suggested = "SELECT count(*) FROM checks WHERE asset_id = :a AND origin = 'suggested'"
    assert sql(owner, suggested, a=aid)[0][0] == 0
    # Put the table back under its connection's workspace, as the move left it behind.
    sql(
        owner,
        "UPDATE assets SET workspace_id = (SELECT id FROM workspaces WHERE is_default) WHERE id = :a",
        a=aid,
    )


async def test_approved_proposal_runs_and_scores_on_the_next_scan(
    configured: tuple[AsyncClient, Fake],
    owner: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake = configured
    _ws, aid, cid = await _scanned_customers(client, owner, tmp_path, monkeypatch)
    fake.text = json.dumps({"proposals": [_proposal()]})
    answer = await client.post(f"/api/assets/{aid}/proposals")
    assert answer.status_code == 200, answer.text
    check_id = answer.json()["proposals"][0]["check_id"]
    key = "sah.range:customers:id"

    def customers_of(report: dict[str, Any]) -> dict[str, Any]:
        return next(a for a in report["assets"] if a["ref"]["name"] == "customers")

    # A proposal is evaluated (named in the report) but does not score yet.
    report = await scan(client, cid)
    customers = customers_of(report)
    result = next(r for r in customers["checks"] if r["spec"]["id"] == key)
    assert result["spec"]["status"] == "proposed" and result["evaluated"] > 0
    before = customers["score"]["dimensions"]["accuracy"]["checks"]
    assert result["spec"]["id"] not in {f["check_id"] for f in report["findings"]}

    # Approve through the lifecycle route; the next scan evaluates it as active and scores it.
    approved = await client.post(f"/api/checks/{check_id}/approve", json={"version": 1})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "active" and approved.json()["origin"] == "suggested"
    report = await scan(client, cid)
    customers = customers_of(report)
    active = next(r for r in customers["checks"] if r["spec"]["id"] == key)
    assert active["spec"]["status"] == "active" and active["spec"]["origin"] == "suggested"
    assert active["spec"]["params"] == {"min": 1, "max": 1_000_000}
    assert active["evaluated"] > 0
    assert customers["score"]["dimensions"]["accuracy"]["checks"] == before + 1
    stored = (await client.get("/api/checks", params={"asset_id": aid})).json()
    row = next(c for c in stored if c["id"] == check_id)
    assert row["status"] == "active" and row["last_scan_id"] == report["scan_id"]
    assert row["params"] == {"min": 1, "max": 1_000_000}


async def test_proposals_are_scoped_by_workspace(owner: Engine) -> None:
    """Row-level security of spec 040: the proposals are visible in their workspace only."""
    assert DB_URL
    a, b = make_workspace(owner), make_workspace(owner)
    tree_a, tree_b = make_tree(owner, a), make_tree(owner, b)
    # The trigger filled the workspace from the asset.
    for ws, tree in ((a, tree_a), (b, tree_b)):
        filled = sql(owner, "SELECT workspace_id FROM rule_proposals WHERE id = :id", id=tree["proposal"])
        assert str(filled[0][0]) == ws
    db = Database(DB_URL)
    try:
        async with db.sessions() as s:
            s.info[WORKSPACES] = (uuid.UUID(a),)
            assert set((await s.scalars(select(RuleProposal.id))).all()) == {uuid.UUID(tree_a["proposal"])}
        async with db.sessions() as s:
            s.info[WORKSPACES] = (uuid.UUID(a), uuid.UUID(b))
            assert len((await s.scalars(select(RuleProposal.id))).all()) == 2
        async with db.sessions() as s:
            s.info[WORKSPACES] = (uuid.UUID(a),)
            with pytest.raises(DBAPIError, match="row-level security"):
                await s.execute(
                    text(
                        "INSERT INTO rule_proposals (id, asset_id, check_id, reasoning, model,"
                        " created_by) VALUES (gen_random_uuid(), :asset, :check, 'why', 'm', 'test')"
                    ),
                    {"asset": tree_b["asset"], "check": fresh_check(owner, tree_b["asset"])},
                )
    finally:
        await db.dispose()


def fresh_check(owner: Engine, asset: str) -> str:
    """Another check of `asset`, for a proposal row of its own."""
    check = str(uuid.uuid4())
    sql(
        owner,
        "INSERT INTO checks (id, asset_id, key, type, column_name, dimension, severity, kind, origin,"
        " status, params) VALUES (:id, :asset, :key, 'sah.range', 'c', 'accuracy', 'high', 'baseline',"
        " 'generated', 'active', '{}'::jsonb)",
        id=check,
        asset=asset,
        key=f"fresh:{check}",
    )
    return check

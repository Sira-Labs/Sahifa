"""The LLM gateway with the database (spec 039): the budget, the ledger, and what leaves.

The endpoint is faked (`services.llm.post_completion`), so no request leaves the test process.
The shop tests use the faulty shop, scan it through the API and read the prompt the gateway
would send.
"""

from __future__ import annotations

import csv
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sahifa_core.semantics import mask
from sahifa_core.synth import write_shop
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from sahifa import main
from sahifa.db import WORKSPACES, Database
from sahifa.db.migrate import upgrade
from sahifa.db.models import LlmBudget, LlmRequest
from sahifa.services import llm
from sahifa.settings import Settings

from .conftest import CSRF, DB_URL, needs_db, owner_engine
from .tenancy import default_workspace, make_workspace, sql
from .test_checks import asset_id, connect, scan

pytestmark = needs_db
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
    yield engine
    sql(engine, "DELETE FROM llm_requests WHERE workspace_id = :w", w=ws)
    sql(engine, "DELETE FROM llm_budgets WHERE workspace_id = :w", w=ws)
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


def _base(ws: str) -> str:
    return f"/api/workspaces/{ws}/llm"


def _ledger_row(
    owner: Engine, workspace: str, *, status: str, tokens_in: int, tokens_out: int, at: datetime
) -> None:
    sql(
        owner,
        "INSERT INTO llm_requests (id, workspace_id, actor, purpose, model, tokens_in, tokens_out,"
        " status, error, created_at) VALUES (:id, :w, 'dev', 'connection_test', :m, :i, :o, :s, :e, :at)",
        id=str(uuid.uuid4()),
        w=workspace,
        m=LLM_MODEL,
        i=tokens_in,
        o=tokens_out,
        s=status,
        e="the endpoint answered HTTP 500" if status == "error" else None,
        at=at,
    )


async def test_status_budget_and_audit(configured: tuple[AsyncClient, Fake], owner: Engine) -> None:
    client, fake = configured
    ws = default_workspace(owner)
    base = _base(ws)

    empty = await client.get(base)
    assert empty.status_code == 200, empty.text
    body = empty.json()
    assert body["configured"] is True and body["model"] == LLM_MODEL
    assert body["monthly_tokens"] == 0 and body["tokens_used"] == 0 and body["tokens_remaining"] == 0
    assert body["workspace"]["id"] == ws and body["role"] == "admin"
    assert body["resets_at"].startswith(llm.next_month(datetime.now(UTC)).strftime("%Y-%m-%dT00:00:00"))

    # Without a budget nothing is sent and nothing is recorded.
    refused = await client.post(f"{base}/test")
    assert refused.status_code == 429 and refused.json()["detail"] == "llm_budget_exhausted"
    assert fake.calls == []
    assert sql(owner, "SELECT count(*) FROM llm_requests WHERE workspace_id = :w", w=ws)[0][0] == 0

    # An admin sets the budget; the audit entry names the old and the new number.
    set1 = await client.put(f"{base}/budget", json={"monthly_tokens": 4242})
    assert set1.status_code == 200, set1.text
    assert set1.json()["monthly_tokens"] == 4242 and set1.json()["tokens_remaining"] == 4242
    assert (await client.put(f"{base}/budget", json={"monthly_tokens": -1})).status_code == 422
    assert (await client.put(f"{base}/budget", json={})).status_code == 422
    set2 = await client.put(f"{base}/budget", json={"monthly_tokens": 4343})
    assert set2.json()["monthly_tokens"] == 4343

    entries = sql(
        owner,
        "SELECT before, after FROM audit_events WHERE workspace_id = :w AND action = 'llm_budget.updated'"
        " ORDER BY at",
        w=ws,
    )
    assert [b["monthly_tokens"] for b, _ in entries[-2:]] == [0, 4242]
    assert [a["monthly_tokens"] for _, a in entries[-2:]] == [4242, 4343]

    # The schema's upper bound is a trillion tokens; the column (bigint) stores it.
    large = await client.put(f"{base}/budget", json={"monthly_tokens": 10**12})
    assert large.status_code == 200, large.text
    assert large.json()["monthly_tokens"] == 10**12
    assert (await client.get(base)).json()["monthly_tokens"] == 10**12
    set3 = await client.put(f"{base}/budget", json={"monthly_tokens": 4343})
    assert set3.json()["monthly_tokens"] == 4343
    later = sql(
        owner,
        "SELECT before, after FROM audit_events WHERE workspace_id = :w AND action = 'llm_budget.updated'"
        " ORDER BY at",
        w=ws,
    )
    assert [b["monthly_tokens"] for b, _ in later[-2:]] == [4343, 10**12]
    assert [a["monthly_tokens"] for _, a in later[-2:]] == [10**12, 4343]

    listed = await client.get(f"{base}/requests")
    assert listed.status_code == 200 and listed.json() == {"items": []}


async def test_connection_test_records_usage_and_answers(
    configured: tuple[AsyncClient, Fake], owner: Engine
) -> None:
    client, fake = configured
    ws = default_workspace(owner)
    base = _base(ws)
    await client.put(f"{base}/budget", json={"monthly_tokens": 1000})

    answer = await client.post(f"{base}/test")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["ok"] is True and body["model"] == LLM_MODEL and body["reply"] == "ok"
    assert (body["tokens_in"], body["tokens_out"]) == (12, 1)
    assert body["tokens_used"] == 13 and body["tokens_remaining"] == 987
    assert len(fake.calls) == 1
    assert fake.calls[0]["messages"] == llm.test_messages()
    assert fake.calls[0]["max_tokens"] == llm.TEST_MAX_TOKENS

    listed = (await client.get(f"{base}/requests")).json()["items"]
    assert len(listed) == 1
    row = listed[0]
    assert (row["actor"], row["purpose"], row["model"], row["status"], row["error"]) == (
        "dev",
        "connection_test",
        LLM_MODEL,
        "ok",
        None,
    )
    assert (row["tokens_in"], row["tokens_out"]) == (12, 1)
    assert (row["workspace"]["id"], row["role"]) == (ws, "admin")
    status = (await client.get(base)).json()
    assert status["tokens_used"] == 13 and status["tokens_remaining"] == 987
    # The key is in no answer and no ledger row.
    for text_body in (answer.text, (await client.get(f"{base}/requests")).text):
        assert LLM_KEY not in text_body


async def test_budget_refuses_at_the_limit_and_ignores_other_months_and_errors(
    configured: tuple[AsyncClient, Fake], owner: Engine
) -> None:
    client, fake = configured
    ws = default_workspace(owner)
    base = _base(ws)
    now = datetime.now(UTC)
    _ledger_row(
        owner, ws, status="ok", tokens_in=5000, tokens_out=0, at=llm.month_start(now) - timedelta(days=1)
    )
    _ledger_row(owner, ws, status="error", tokens_in=900, tokens_out=900, at=now)
    _ledger_row(owner, ws, status="ok", tokens_in=400, tokens_out=100, at=now)

    await client.put(f"{base}/budget", json={"monthly_tokens": 500})
    status = (await client.get(base)).json()
    assert status["tokens_used"] == 500 and status["tokens_remaining"] == 0
    # At the limit: refused before any request is sent, and nothing is recorded.
    refused = await client.post(f"{base}/test")
    assert refused.status_code == 429 and refused.json()["detail"] == "llm_budget_exhausted"
    assert fake.calls == []
    assert sql(owner, "SELECT count(*) FROM llm_requests WHERE workspace_id = :w", w=ws)[0][0] == 3

    # One more token of budget lets a request through, which is counted in full.
    await client.put(f"{base}/budget", json={"monthly_tokens": 501})
    ok = await client.post(f"{base}/test")
    assert ok.status_code == 200, ok.text
    assert ok.json()["tokens_used"] == 513 and ok.json()["tokens_remaining"] == 0
    # The next one is refused again.
    assert (await client.post(f"{base}/test")).status_code == 429
    assert len(fake.calls) == 1


async def test_failed_request_is_recorded_and_answers_502(
    configured: tuple[AsyncClient, Fake], owner: Engine
) -> None:
    client, fake = configured
    ws = default_workspace(owner)
    base = _base(ws)
    await client.put(f"{base}/budget", json={"monthly_tokens": 1000})
    fake.fail = "the endpoint answered HTTP 500"

    failed = await client.post(f"{base}/test")
    assert failed.status_code == 502 and failed.json()["detail"] == "llm_unavailable"
    items = (await client.get(f"{base}/requests")).json()["items"]
    assert len(items) == 1
    assert items[0]["status"] == "error" and items[0]["error"] == "the endpoint answered HTTP 500"
    assert (items[0]["tokens_in"], items[0]["tokens_out"]) == (0, 0)
    # An error row does not count against the budget.
    status = (await client.get(base)).json()
    assert status["tokens_used"] == 0 and status["tokens_remaining"] == 1000

    fake.fail = None
    again = await client.post(f"{base}/test")
    assert again.status_code == 200, again.text
    assert (await client.get(f"{base}/requests")).json()["items"][0]["status"] == "ok"
    assert len(fake.calls) == 2


async def test_not_configured_answers_503(client: AsyncClient, owner: Engine) -> None:
    ws = default_workspace(owner)
    base = _base(ws)
    status = await client.get(base)
    assert status.status_code == 200, status.text
    assert status.json()["configured"] is False and status.json()["model"] is None
    answer = await client.post(f"{base}/test")
    assert answer.status_code == 503 and answer.json()["detail"] == "llm_not_configured"
    assert sql(owner, "SELECT count(*) FROM llm_requests WHERE workspace_id = :w", w=ws)[0][0] == 0
    describe = await client.post(f"{base}/describe", json={"asset_id": str(uuid.uuid4())})
    assert describe.status_code == 404


async def test_describe_sends_only_the_profile_and_no_raw_value(
    configured: tuple[AsyncClient, Fake],
    owner: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake = configured
    ws = default_workspace(owner)
    base = _base(ws)
    shop = tmp_path / "shop"
    write_shop(shop, rows=1000)
    cid = await connect(client, monkeypatch, shop)
    await scan(client, cid)
    aid = await asset_id(client, cid, "customers")
    await client.put(f"{base}/budget", json={"monthly_tokens": 100000})

    # An occurrence as an older scan may have stored it: raw examples, and its SQL.
    raw_email = "secret.person@example.org"
    raw_iban = "DE89370400440532013000"
    sql(
        owner,
        "UPDATE finding_occurrences SET evidence = jsonb_set("
        "evidence, '{examples}', CAST(:ex AS jsonb), true)"
        " WHERE id = (SELECT id FROM finding_occurrences WHERE asset = 'customers' AND scan_id ="
        " (SELECT last_scan_id FROM assets WHERE id = :a) ORDER BY id LIMIT 1)",
        a=aid,
        ex=json.dumps([{"value": raw_email, "count": 2, "masked": False}, {"value": raw_iban, "count": 1}]),
    )

    answer = await client.post(f"{base}/describe", json={"asset_id": aid})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["ok"] is True and body["model"] == LLM_MODEL and body["asset_id"] == aid
    assert body["tokens_used"] == 13 and body["tokens_remaining"] == 100000 - 13
    assert len(fake.calls) == 1
    prompt: str = fake.calls[0]["messages"][1]["content"]
    assert llm.DESCRIBE_PROMPT in prompt

    # No raw value: not the ones written into the occurrence, not the shop's own emails.
    with (shop / "customers.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    emails = [r["email"] for r in rows if r["email"]]
    assert emails
    for secret in (raw_email, raw_iban, *emails[:100]):
        assert secret not in prompt
    assert mask(raw_email) in prompt and mask(raw_iban) in prompt

    # Only the whitelisted profile fields are in the JSON part.
    context = json.loads(prompt.split("Table profile (JSON):\n", 1)[1])
    assert set(context) <= {"connection", "asset", "columns", "examples", "columns_truncated"}
    assert context["asset"]["name"] == "customers" and context["connection"]["kind"] == "duckdb"
    names = [c["name"] for c in context["columns"]]
    assert names[:3] == ["id", "name", "email"]
    for column in context["columns"]:
        assert set(column) == {
            "name",
            "position",
            "declared_type",
            "type",
            "semantic_type",
            "role",
            "measures",
        }
        assert all(isinstance(v, int | float) for v in column["measures"].values())
    assert any(c["name"] == "email" and c["semantic_type"] == "email" for c in context["columns"])
    injected = [e for e in context["examples"] if e["value"] == mask(raw_email)]
    assert injected and injected[0]["count"] == 2 and injected[0]["column"]
    assert any(e["value"] == mask(raw_iban) for e in context["examples"])
    for example in context["examples"]:
        assert set(example) <= {"value", "count", "column"}
        # Every example comes out masked, whatever the stored `masked` flag said.
        assert mask(str(example["value"])) == example["value"]

    ledger = (await client.get(f"{base}/requests")).json()["items"]
    assert [(r["purpose"], r["status"]) for r in ledger] == [("asset_description", "ok")]

    # An asset the caller does not see is 404.
    missing = await client.post(f"{base}/describe", json={"asset_id": str(uuid.uuid4())})
    assert missing.status_code == 404

    # An asset of another workspace is 404 through this workspace's route too: the caller is
    # admin of A and only viewer in B, and the session sees both workspaces' rows. The budget
    # is written directly: a PUT through the route would audit, and audit rows block the
    # workspace's deletion (append-only).
    other = make_workspace(owner)
    sql(
        owner,
        "INSERT INTO llm_budgets (workspace_id, monthly_tokens, updated_by) VALUES (:w, 1000, 'test')",
        w=other,
    )
    try:
        crossed = await client.post(f"{_base(other)}/describe", json={"asset_id": aid})
        assert crossed.status_code == 404
        assert len(fake.calls) == 1
        assert (await client.get(f"{_base(other)}/requests")).json()["items"] == []
    finally:
        sql(owner, "DELETE FROM llm_budgets WHERE workspace_id = :w", w=other)
        sql(owner, "DELETE FROM workspaces WHERE id = :w", w=other)


async def test_llm_tables_are_scoped_by_workspace(owner: Engine) -> None:
    """Row-level security of spec 039: the budget and the ledger are per workspace."""
    assert DB_URL
    a, b = make_workspace(owner), make_workspace(owner)
    rows: dict[str, str] = {}
    for ws in (a, b):
        sql(
            owner,
            "INSERT INTO llm_budgets (workspace_id, monthly_tokens, updated_by) VALUES (:w, 111, 'test')",
            w=ws,
        )
        rid = str(uuid.uuid4())
        rows[ws] = rid
        sql(
            owner,
            "INSERT INTO llm_requests (id, workspace_id, actor, purpose, model, tokens_in, tokens_out,"
            " status) VALUES (:id, :w, 'test', 'connection_test', 'm', 1, 1, 'ok')",
            id=rid,
            w=ws,
        )
    db = Database(DB_URL)
    try:
        async with db.sessions() as s:
            s.info[WORKSPACES] = (uuid.UUID(a),)
            assert set((await s.scalars(select(LlmBudget.workspace_id))).all()) == {uuid.UUID(a)}
            assert set((await s.scalars(select(LlmRequest.id))).all()) == {uuid.UUID(rows[a])}
        async with db.sessions() as s:
            s.info[WORKSPACES] = (uuid.UUID(a), uuid.UUID(b))
            assert len((await s.scalars(select(LlmBudget.workspace_id))).all()) == 2
            assert len((await s.scalars(select(LlmRequest.id))).all()) == 2
        async with db.sessions() as s:
            s.info[WORKSPACES] = (uuid.UUID(a),)
            with pytest.raises(DBAPIError, match="row-level security"):
                await s.execute(
                    text(
                        "INSERT INTO llm_requests (id, workspace_id, actor, purpose, model, tokens_in,"
                        " tokens_out, status) VALUES (gen_random_uuid(), :w, 'test', 'connection_test',"
                        " 'm', 1, 1, 'ok')"
                    ),
                    {"w": b},
                )
    finally:
        await db.dispose()
        for ws in (a, b):
            sql(owner, "DELETE FROM workspaces WHERE id = :w", w=ws)

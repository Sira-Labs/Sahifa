"""The LLM gateway without a database (spec 039): settings, what may leave the install, and the
HTTP exchange.

The request side is faked like the alerts' webhook tests: `llm.httpx.AsyncClient` is replaced, so
nothing leaves the test process.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sahifa_core.semantics import mask

from sahifa.db.models import Asset, AssetColumn, Connection, FindingOccurrence
from sahifa.services import llm
from sahifa.services.llm import (
    Completion,
    LlmCallError,
    LlmNotConfiguredError,
    asset_context,
    chat_request,
    column_context,
    masked_example,
    parse_completion,
    post_completion,
    profile_messages,
)
from sahifa.services.llm import test_messages as connection_test_messages
from sahifa.settings import Settings, prod_problems

STRONG = "postgresql+psycopg://sahifa:a-long-enough-password@db:5432/sahifa"


def _column(name: str, **overrides: Any) -> AssetColumn:
    values: dict[str, Any] = {
        "asset_id": uuid.uuid4(),
        "name": name,
        "position": 2,
        "physical_type": "VARCHAR",
        "logical_type": "text",
        "semantic_type": "email",
        "role": "attribute",
    } | overrides
    return AssetColumn(**values)


def _occurrence(column: str | None, evidence: dict[str, Any]) -> FindingOccurrence:
    return FindingOccurrence(check_type="sah.not_blank", column_name=column, evidence=evidence)


# --- Settings ------------------------------------------------------------------------------


def test_settings_llm_configured() -> None:
    assert not Settings().llm_configured
    assert not Settings(llm_base_url="https://api.example.org/v1").llm_configured
    assert not Settings(llm_model="gpt-4o-mini").llm_configured
    configured = Settings(llm_base_url=" https://api.example.org/v1/ ", llm_model="gpt-4o-mini")
    assert configured.llm_configured
    assert configured.llm_base_url == "https://api.example.org/v1"
    assert configured.llm_chat_url == "https://api.example.org/v1/chat/completions"
    assert Settings(llm_base_url="   ").llm_base_url is None
    assert Settings(llm_api_key="  ").llm_api_key is None
    for bad in (
        "ftp://api.example.org/v1",
        "api.example.org/v1",
        "https://user:key@api.example.org/v1",
        "https://api.example.org/v1?x=1",
        "https://api.example.org/v1#frag",
        "https://[::1/v1",
    ):
        with pytest.raises(ValidationError):
            Settings(llm_base_url=bad)
    with pytest.raises(ValueError, match="SAHIFA_LLM_BASE_URL"):
        _ = Settings().llm_chat_url


def test_prod_refuses_llm_without_model_or_with_placeholder_key() -> None:
    base: dict[str, Any] = {"env": "prod", "database_url": STRONG, "access_gate": "basic-auth-at-proxy"}
    assert prod_problems(Settings(**base, llm_base_url="https://api.example.org/v1")) == [
        "SAHIFA_LLM_MODEL (missing while SAHIFA_LLM_BASE_URL is set)"
    ]
    placeholder = Settings(
        **base, llm_base_url="https://api.example.org/v1", llm_model="m", llm_api_key="changeme"
    )
    assert prod_problems(placeholder) == ["SAHIFA_LLM_API_KEY (placeholder)"]
    real = Settings(
        **base,
        llm_base_url="https://api.example.org/v1",
        llm_model="m",
        llm_api_key="lv9wq",
    )
    assert prod_problems(real) == []
    # A model without a base URL leaves the gateway off; nothing to refuse.
    assert prod_problems(Settings(**base, llm_model="m")) == []


# --- What leaves the install ---------------------------------------------------------------


def test_column_context_keeps_only_profile_fields_and_numbers() -> None:
    context = column_context(
        _column("email"),
        {
            "null_share": 0.02,
            "distinct_share": 0.97,
            "mean_length": 24,
            "junk": "a value someone put here",
            "flag": True,
            "nan": float("nan"),
            "inf": float("inf"),
            "nested": {"min": 1},
        },
    )
    assert context == {
        "name": "email",
        "position": 2,
        "declared_type": "VARCHAR",
        "type": "text",
        "semantic_type": "email",
        "role": "attribute",
        "measures": {"null_share": 0.02, "distinct_share": 0.97, "mean_length": 24.0},
    }
    assert column_context(_column("id", position=0, logical_type="integer"), {})["measures"] == {}


def test_examples_are_masked_even_when_stored_unmasked() -> None:
    secret = "secret.person@example.org"
    shown = masked_example(
        {"value": secret, "count": 3, "masked": False, "sql": "SELECT email FROM customers"}, "email"
    )
    assert shown == {"value": mask(secret), "count": 3, "column": "email"}
    assert secret not in json.dumps(shown)
    assert shown is not None and shown["value"].startswith("se") and shown["value"].endswith("rg")
    # Already masked stays the same; a short value becomes only dots.
    assert masked_example({"value": "an••••rg", "count": 1}, "email") == {
        "value": "an••••rg",
        "count": 1,
        "column": "email",
    }
    assert masked_example({"value": "abc", "count": 1}, "code") == {
        "value": "•••",
        "count": 1,
        "column": "code",
    }
    # Without a count or a column the key is absent, not null.
    assert masked_example({"value": secret}, None) == {"value": mask(secret)}
    assert masked_example({"value": None, "count": 2}, "email") is None
    assert masked_example({"value": "   ", "count": 2}, "email") is None
    assert masked_example({"count": 2}, "email") is None
    long = "x" * 500
    kept = masked_example({"value": long, "count": 1}, "notes")
    assert kept == {"value": mask("x" * 200), "count": 1, "column": "notes"}


def test_asset_messages_hold_no_unmasked_value() -> None:
    connection = Connection(name="shop", kind="duckdb")
    asset = Asset(namespace="", name="customers", kind="table", row_count=500)
    columns = [
        _column(
            "id", position=0, physical_type="BIGINT", logical_type="integer", semantic_type=None, role="key"
        ),
        _column("email", position=1),
        _column("iban", position=2, semantic_type="iban"),
    ]
    raw_email = "anna.beispiel@example.org"
    sql = f"SELECT email FROM customers WHERE email = '{raw_email}'"
    occurrences = [
        _occurrence(
            "email",
            {
                "check_id": "sah.not_blank:customers:email",
                "summary": f"1 row has an empty email ({raw_email})",
                "sql": sql,
                "examples": [{"value": raw_email, "count": 2, "masked": False}],
                "examples_skipped": False,
            },
        ),
        _occurrence("iban", {"examples": [{"value": "DE89370400440532013000", "count": 1, "masked": True}]}),
    ]
    context = asset_context(
        connection=connection,
        asset=asset,
        columns=columns,
        measures={"email": {"null_share": 0.02, "mean_length": 24.0}},
        occurrences=occurrences,
    )
    messages = profile_messages(context, task=llm.DESCRIBE_PROMPT)
    text = json.dumps(messages)
    for secret in (
        raw_email,
        "anna.beispiel",
        "DE89370400440532013000",
        "SELECT email",
        "has an empty email",
    ):
        assert secret not in text
    # The bullet is escaped in the JSON dump, so the masked form is checked in the message text.
    assert mask(raw_email) in messages[1]["content"]
    assert mask("DE89370400440532013000") in messages[1]["content"]
    assert "mean_length" in text
    assert context["examples"] == [
        {"value": mask(raw_email), "count": 2, "column": "email"},
        {"value": mask("DE89370400440532013000"), "count": 1, "column": "iban"},
    ]
    assert "sql" not in json.dumps(context)
    assert messages[0]["role"] == "system" and messages[1]["role"] == "user"
    assert llm.DESCRIBE_PROMPT in messages[1]["content"]


def test_only_non_value_measures_leave_the_install() -> None:
    # `min`, `max`, `mean` and the quantiles are literal values of the column (a phone number can
    # be the minimum, a salary the median): only shares and the mean length are copied.
    connection = Connection(name="shop", kind="duckdb")
    asset = Asset(namespace="", name="customers", kind="table", row_count=100)
    phone = _column(
        "phone", position=0, physical_type="BIGINT", logical_type="integer", semantic_type="phone", role=None
    )
    measures = {
        "null_share": 0.0,
        "distinct_share": 1.0,
        "blank_share": 0.0,
        "mean_length": 12.0,
        "mean": 4916011122233.0,
        "min": 4915112345678.0,
        "max": 4917698765432.0,
        "p50": 4916011122233.0,
    }
    context = asset_context(
        connection=connection, asset=asset, columns=[phone], measures={"phone": measures}, occurrences=[]
    )
    assert context["columns"][0]["measures"] == {
        "null_share": 0.0,
        "distinct_share": 1.0,
        "blank_share": 0.0,
        "mean_length": 12.0,
    }
    text = json.dumps(context)
    for raw in ("4915112345678", "4917698765432", "4916011122233"):
        assert raw not in text
    # `column_context` keeps only the whitelisted names of whatever the row holds.
    assert column_context(phone, measures)["measures"] == context["columns"][0]["measures"]


def test_asset_context_caps_columns_and_examples() -> None:
    connection = Connection(name="shop", kind="duckdb")
    asset = Asset(namespace="", name="wide", kind="table", row_count=10)
    columns = [_column(f"c{i}", position=i, semantic_type=None) for i in range(llm.MAX_COLUMNS + 1)]
    events = [_occurrence(None, {"examples": [{"value": f"value-{i:03d}-x", "count": 1} for i in range(60)]})]
    context = asset_context(
        connection=connection, asset=asset, columns=columns, measures={}, occurrences=events
    )
    assert len(context["columns"]) == llm.MAX_COLUMNS
    assert context["columns_truncated"] is True
    assert len(context["examples"]) == llm.MAX_EXAMPLES
    small = asset_context(
        connection=connection, asset=asset, columns=columns[:2], measures={}, occurrences=events[:1]
    )
    assert "columns_truncated" not in small


def test_test_messages_hold_no_value() -> None:
    messages = connection_test_messages()
    assert [m["role"] for m in messages] == ["system", "user"]
    assert llm.TEST_PROMPT in messages[1]["content"]


# --- The HTTP exchange ---------------------------------------------------------------------


def test_chat_request_body_and_headers() -> None:
    configured = Settings(
        llm_base_url="https://llm.example.org/v1/",
        llm_model="model-1",
        llm_api_key="k7x2q",
        llm_max_output_tokens=256,
    )
    url, headers, body = chat_request(configured, connection_test_messages())
    assert url == "https://llm.example.org/v1/chat/completions"
    assert headers["Authorization"] == "Bearer k7x2q"
    assert headers["Content-Type"] == "application/json"
    assert headers["User-Agent"].startswith("sahifa-llm/")
    assert body == {
        "model": "model-1",
        "messages": connection_test_messages(),
        "max_tokens": 256,
        "stream": False,
    }
    assert chat_request(configured, connection_test_messages(), max_tokens=16)[2]["max_tokens"] == 16
    no_key = Settings(llm_base_url="https://llm.example.org/v1", llm_model="model-1")
    assert "Authorization" not in chat_request(no_key, connection_test_messages())[1]
    with pytest.raises(LlmNotConfiguredError):
        chat_request(Settings(), connection_test_messages())


def test_parse_completion_reads_text_and_usage() -> None:
    full = parse_completion(
        {
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1},
        }
    )
    assert full == Completion(text="ok", tokens_in=12, tokens_out=1)
    bare = parse_completion({"choices": [{"message": {"content": "ok"}}]})
    assert bare.tokens_in == 0 and bare.tokens_out == 0
    odd = parse_completion(
        {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": "12", "completion_tokens": -3},
        }
    )
    assert odd.tokens_in == 0 and odd.tokens_out == 0
    # A count the endpoint reports beyond the ledger's bigint range is clamped, not a floor for
    # the insert after the call.
    huge = parse_completion(
        {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1e30, "completion_tokens": 3e10},
        }
    )
    assert huge.tokens_in == llm.TOKENS_MAX and huge.tokens_out == 30000000000


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        "text",
        {"choices": []},
        {"choices": [{}]},
        {"choices": [{"message": {}}]},
        {"choices": [{"message": {"content": None}}]},
        {"choices": [{"message": {"content": 12}}]},
    ],
)
def test_parse_completion_refuses_another_shape(payload: Any) -> None:
    with pytest.raises(LlmCallError, match="not a chat completion"):
        parse_completion(payload)


async def test_post_completion_maps_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    configured = Settings(llm_base_url="https://llm.example.org/v1", llm_model="model-1", llm_timeout_s=7)
    seen: dict[str, Any] = {}
    answer: dict[str, Any] = {}

    class FakeResponse:
        def __init__(self, status_code: int, payload: Any, bad_json: bool) -> None:
            self.status_code = status_code
            self._payload = payload
            self._bad_json = bad_json

        def json(self) -> Any:
            if self._bad_json:
                raise ValueError("not JSON")
            return self._payload

    class FakeClient:
        def __init__(self, timeout: float, **kwargs: Any) -> None:
            seen["timeout"] = timeout

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> FakeResponse:
            seen["url"], seen["headers"], seen["body"] = url, headers, json
            if answer["kind"] == "timeout":
                raise httpx.ReadTimeout("too slow")
            if answer["kind"] == "connect":
                raise httpx.ConnectError("refused")
            return FakeResponse(answer["status"], answer.get("payload"), answer.get("bad_json", False))

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)

    answer.update(
        kind="ok",
        status=200,
        payload={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 1},
        },
    )
    done = await post_completion(configured, connection_test_messages())
    assert done == Completion(text="ok", tokens_in=9, tokens_out=1)
    assert seen["timeout"] == 7
    assert seen["url"] == "https://llm.example.org/v1/chat/completions"
    assert seen["body"]["model"] == "model-1" and seen["body"]["stream"] is False

    answer.update(kind="http", status=500, payload=None)
    with pytest.raises(LlmCallError, match="HTTP 500"):
        await post_completion(configured, connection_test_messages())

    answer.update(kind="json", status=200, payload=None, bad_json=True)
    with pytest.raises(LlmCallError, match="not a chat completion"):
        await post_completion(configured, connection_test_messages())

    answer.update(kind="shape", status=200, payload={"ok": True}, bad_json=False)
    with pytest.raises(LlmCallError, match="not a chat completion"):
        await post_completion(configured, connection_test_messages())

    answer.update(kind="timeout")
    with pytest.raises(LlmCallError, match="within 7 s"):
        await post_completion(configured, connection_test_messages())

    answer.update(kind="connect")
    with pytest.raises(LlmCallError, match="could not be reached"):
        await post_completion(configured, connection_test_messages())

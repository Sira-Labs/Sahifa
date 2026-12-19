"""The LLM gateway (spec 039): an OpenAI-compatible endpoint, a budget per workspace, and one
rule for what leaves the install.

A workspace's admin sets a monthly token budget (`llm_budgets`); every request the gateway sends
is counted in `llm_requests` (tokens in and out, as the endpoint reported them) and a request is
refused when the month's `ok` rows already reach the budget.

The only prompt that carries data is built here: `asset_messages` loads a table's profile — the
column names, types, semantic types and the non-value measures of the latest `column_measures`
row (shares and the mean length; `min`, `max`, `mean` and the quantiles are values from the data
and stay in the install) — and the
examples of its findings, each value truncated and masked (`sahifa_core.semantics.mask`) whatever
the stored `masked` flag says. The SQL, the summaries and every other field of an occurrence are
not copied; the API key is sent only as the `Authorization` header and never stored or logged.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sahifa_core.semantics import mask
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import (
    Asset,
    AssetColumn,
    ColumnMeasure,
    Connection,
    FindingOccurrence,
    LlmBudget,
    LlmRequest,
)
from ..settings import Settings

SYSTEM_PROMPT = (
    "You are Sahifa's assistant for data quality. You see the profile of a table: column names, "
    "their types and statistical measures, and example values that are masked (only the first and "
    "last two characters remain). You never see raw values and must not ask for them. Answer "
    "only what is asked, in plain text."
)
TEST_PROMPT = "This is a connection test. Reply with the single word: ok."
DESCRIBE_PROMPT = (
    "The JSON below is the profile of one table. Write three short sentences a data steward can "
    "read: what the table seems to hold, which columns look like identifiers or personal data, "
    "and which columns have a concerning share of empty values. Use only the profile; do not "
    "invent values."
)
TEST_MAX_TOKENS = 16
TEST_REPLY_MAX = 200
MAX_COLUMNS = 200
MAX_EXAMPLES = 50
VALUE_MAX = 200
TEXT_MAX = 4000
ERROR_MAX = 500
# The measures that leave the install: shares of rows and the mean text length. `min`, `max`,
# `mean` and the quantiles are literal values from the data (a phone number can be the minimum,
# a salary the median), so they are not copied into a prompt (spec 039, Interface).
SAFE_MEASURES = frozenset({"null_share", "distinct_share", "blank_share", "mean_length"})
# The largest token count the ledger's columns (bigint) hold.
TOKENS_MAX = 2**63 - 1
NOT_CONFIGURED = "the LLM gateway is not configured: set SAHIFA_LLM_BASE_URL and SAHIFA_LLM_MODEL"


class LlmError(RuntimeError):
    """Base of the gateway's refusals and failures."""


class LlmNotConfiguredError(LlmError):
    """No base URL or no model is set (the route answers 503)."""


class LlmBudgetExceededError(LlmError):
    """The workspace's monthly token budget is used up (the route answers 429)."""


class LlmCallError(LlmError):
    """One request to the endpoint failed; the message names the failure and nothing else."""


@dataclass(frozen=True)
class Completion:
    """What the endpoint answered and the tokens it reported."""

    text: str
    tokens_in: int
    tokens_out: int


@dataclass(frozen=True)
class Status:
    """A workspace's gateway state (spec 039, `GET …/llm`)."""

    configured: bool
    model: str | None
    monthly_tokens: int
    tokens_used: int
    tokens_remaining: int
    resets_at: datetime


# --- What leaves the install ---------------------------------------------------------------


def _number(value: Any) -> float | None:
    """`value` as a finite float; None for anything else (text, booleans, NaN, infinity)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def column_context(column: AssetColumn, measures: Mapping[str, Any]) -> dict[str, Any]:
    """One column of the prompt: only the whitelisted profile fields and non-value measures."""
    numbers: dict[str, float] = {}
    for name, value in measures.items():
        if str(name) not in SAFE_MEASURES:
            continue
        number = _number(value)
        if number is not None:
            numbers[str(name)] = number
    return {
        "name": column.name,
        "position": column.position,
        "declared_type": column.physical_type,
        "type": column.logical_type,
        "semantic_type": column.semantic_type,
        "role": column.role,
        "measures": numbers,
    }


def masked_example(example: dict[str, Any], column: str | None) -> dict[str, Any] | None:
    """One example value as it may leave: masked, whatever its stored `masked` flag says."""
    raw = example.get("value")
    if raw is None:
        return None
    text = str(raw)[:VALUE_MAX]
    if not text.strip():
        return None
    out: dict[str, Any] = {"value": mask(text)}
    count = example.get("count")
    if isinstance(count, int) and not isinstance(count, bool):
        out["count"] = count
    if column:
        out["column"] = column
    return out


def example_list(rows: Iterable[tuple[str | None, Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """The masked examples of some occurrences' evidence, at most `MAX_EXAMPLES`."""
    out: list[dict[str, Any]] = []
    for column, evidence in rows:
        examples = evidence.get("examples")
        if not isinstance(examples, list):
            continue
        for example in examples:
            if len(out) >= MAX_EXAMPLES:
                return out
            if not isinstance(example, dict):
                continue
            shown = masked_example(example, column)
            if shown is not None:
                out.append(shown)
    return out


def asset_context(
    *,
    connection: Connection,
    asset: Asset,
    columns: Sequence[AssetColumn],
    measures: Mapping[str, Mapping[str, Any]],
    occurrences: Sequence[FindingOccurrence],
) -> dict[str, Any]:
    """The table profile that may leave the install (spec 039, Interface)."""
    shown = list(columns)[:MAX_COLUMNS]
    context: dict[str, Any] = {
        "connection": {"name": connection.name, "kind": connection.kind},
        "asset": {
            "namespace": asset.namespace,
            "name": asset.name,
            "kind": asset.kind,
            "rows": asset.row_count,
        },
        "columns": [column_context(c, measures.get(c.name) or {}) for c in shown],
    }
    if len(columns) > MAX_COLUMNS:
        context["columns_truncated"] = True
    context["examples"] = example_list((o.column_name, o.evidence or {}) for o in occurrences)
    return context


def profile_messages(context: Mapping[str, Any], *, task: str) -> list[dict[str, str]]:
    """Sahifa's instructions, then `task` (Sahifa's own words) and the context as JSON."""
    body = json.dumps(context, sort_keys=True, ensure_ascii=False)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"{task}\n\nTable profile (JSON):\n{body}"},
    ]


def test_messages() -> list[dict[str, str]]:
    """The connection test's prompt: Sahifa's own words, no value from any table."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": TEST_PROMPT},
    ]


# --- The HTTP exchange ---------------------------------------------------------------------


def _count(value: Any) -> int:
    """A token count the endpoint reported, clamped to the ledger's range; anything else is 0."""
    number = _number(value)
    return min(max(int(number), 0), TOKENS_MAX) if number is not None else 0


def chat_request(
    settings: Settings, messages: list[dict[str, str]], *, max_tokens: int | None = None
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """URL, headers and JSON body of one chat completions request.

    The key, when set, is only in the headers; `User-Agent` carries the commit like a webhook.
    """
    if not settings.llm_configured:
        raise LlmNotConfiguredError(NOT_CONFIGURED)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"sahifa-llm/{settings.commit}",
    }
    if settings.llm_api_key is not None:
        key = settings.llm_api_key.get_secret_value().strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
    body: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "max_tokens": max_tokens if max_tokens is not None else settings.llm_max_output_tokens,
        "stream": False,
    }
    return settings.llm_chat_url, headers, body


def parse_completion(payload: Any) -> Completion:
    """The answer's text and usage; anything but a chat completion is `LlmCallError`."""
    try:
        text = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise LlmCallError("the endpoint answered something that is not a chat completion") from e
    if not isinstance(text, str):
        raise LlmCallError("the endpoint answered something that is not a chat completion")
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        usage = {}
    return Completion(
        text=text,
        tokens_in=_count(usage.get("prompt_tokens")),
        tokens_out=_count(usage.get("completion_tokens")),
    )


async def post_completion(
    settings: Settings, messages: list[dict[str, str]], *, max_tokens: int | None = None
) -> Completion:
    """POST one chat completions request and read the answer."""
    url, headers, body = chat_request(settings, messages, max_tokens=max_tokens)
    timeout = settings.llm_timeout_s
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.post(url, headers=headers, json=body)
    except httpx.TimeoutException as e:
        raise LlmCallError(f"the endpoint did not answer within {timeout} s") from e
    except httpx.HTTPError as e:
        raise LlmCallError("the endpoint could not be reached") from e
    if not 200 <= response.status_code < 300:
        raise LlmCallError(f"the endpoint answered HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as e:
        raise LlmCallError("the endpoint answered something that is not a chat completion") from e
    return parse_completion(payload)


# --- Budget and ledger ---------------------------------------------------------------------


def month_start(at: datetime | None = None) -> datetime:
    """The first moment of `at`'s UTC calendar month."""
    now = (at or datetime.now(UTC)).astimezone(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month(at: datetime | None = None) -> datetime:
    """The first moment of the UTC month after `at`'s."""
    return (month_start(at) + timedelta(days=32)).replace(day=1)


async def budget_of(db: AsyncSession, workspace_id: uuid.UUID) -> int:
    """The workspace's monthly token budget; 0 without a row."""
    row = await db.get(LlmBudget, workspace_id)
    return row.monthly_tokens if row is not None else 0


async def tokens_used(db: AsyncSession, workspace_id: uuid.UUID, *, at: datetime | None = None) -> int:
    """The tokens of the workspace's `ok` rows since the first of the UTC month of `at`."""
    total = await db.scalar(
        select(func.coalesce(func.sum(LlmRequest.tokens_in + LlmRequest.tokens_out), 0)).where(
            LlmRequest.workspace_id == workspace_id,
            LlmRequest.status == "ok",
            LlmRequest.created_at >= month_start(at),
        )
    )
    return int(total or 0)


async def status_of(
    db: AsyncSession, settings: Settings, workspace_id: uuid.UUID, *, at: datetime | None = None
) -> Status:
    """What `GET …/llm` shows: the gateway's configuration and the workspace's budget."""
    now = at or datetime.now(UTC)
    budget = await budget_of(db, workspace_id)
    used = await tokens_used(db, workspace_id, at=now)
    return Status(
        configured=settings.llm_configured,
        model=settings.llm_model if settings.llm_configured else None,
        monthly_tokens=budget,
        tokens_used=used,
        tokens_remaining=max(budget - used, 0),
        resets_at=next_month(now),
    )


async def complete(
    db: AsyncSession,
    settings: Settings,
    *,
    workspace_id: uuid.UUID,
    actor: str,
    purpose: str,
    messages: list[dict[str, str]],
    max_tokens: int | None = None,
    at: datetime | None = None,
) -> Completion:
    """Send one request inside the workspace's budget and write its `llm_requests` row.

    The budget is checked before the call (`used >= budget` refuses) and the usage is counted
    after it: a call that crosses the limit is counted in full and the next one is refused. A
    failed call is recorded with its `error` and raises `LlmCallError`; an error row does not
    count against the budget. The row is committed here, so a failed call stays recorded when the
    route answers 502.
    """
    if not settings.llm_configured:
        raise LlmNotConfiguredError(NOT_CONFIGURED)
    now = at or datetime.now(UTC)
    budget = await budget_of(db, workspace_id)
    used = await tokens_used(db, workspace_id, at=now)
    if used >= budget:
        raise LlmBudgetExceededError(
            f"the workspace's monthly token budget is used up ({used} of {budget} tokens)"
        )
    model = settings.llm_model or ""
    try:
        done = await post_completion(settings, messages, max_tokens=max_tokens)
    except LlmCallError as e:
        db.add(
            LlmRequest(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                actor=actor,
                purpose=purpose,
                model=model,
                tokens_in=0,
                tokens_out=0,
                status="error",
                error=str(e)[:ERROR_MAX],
            )
        )
        await db.commit()
        raise
    db.add(
        LlmRequest(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            actor=actor,
            purpose=purpose,
            model=model,
            tokens_in=done.tokens_in,
            tokens_out=done.tokens_out,
            status="ok",
            error=None,
        )
    )
    await db.commit()
    return done


# --- A table's profile from the database ---------------------------------------------------


async def asset_context_of(
    db: AsyncSession, asset_id: uuid.UUID, *, workspace_id: uuid.UUID
) -> dict[str, Any]:
    """Load the whitelisted profile of one asset of `workspace_id` from its latest scan.

    `LookupError` when the asset is hidden or belongs to another workspace: the request session
    is scoped to all of the caller's workspaces, so the admin role of one workspace must not
    reach another workspace's table through this route.
    """
    asset = await db.get(Asset, asset_id)
    if asset is None or asset.workspace_id != workspace_id:
        raise LookupError("asset not found")
    connection = await db.get(Connection, asset.connection_id)
    if connection is None:
        raise LookupError("asset not found")
    columns = list(
        await db.scalars(
            select(AssetColumn)
            .where(AssetColumn.asset_id == asset_id)
            .order_by(AssetColumn.position, AssetColumn.name)
        )
    )
    measures: dict[str, dict[str, Any]] = {}
    occurrences: list[FindingOccurrence] = []
    if asset.last_scan_id is not None:
        rows = await db.execute(
            select(ColumnMeasure.column_name, ColumnMeasure.measures).where(
                ColumnMeasure.scan_id == asset.last_scan_id, ColumnMeasure.asset_id == asset_id
            )
        )
        measures = {name: dict(found or {}) for name, found in rows.all()}
        occurrences = list(
            await db.scalars(
                select(FindingOccurrence)
                .where(
                    FindingOccurrence.scan_id == asset.last_scan_id,
                    FindingOccurrence.asset == asset.label,
                )
                .order_by(
                    FindingOccurrence.column_name.nulls_last(),
                    FindingOccurrence.check_type,
                    FindingOccurrence.id,
                )
            )
        )
    return asset_context(
        connection=connection,
        asset=asset,
        columns=columns,
        measures=measures,
        occurrences=occurrences,
    )


async def asset_messages(
    db: AsyncSession, asset_id: uuid.UUID, *, workspace_id: uuid.UUID, task: str
) -> list[dict[str, str]]:
    """The prompt for a table's profile: `task` (Sahifa's own words) and the sanitized context."""
    return profile_messages(await asset_context_of(db, asset_id, workspace_id=workspace_id), task=task)

"""Uptime alerts (spec 052): the install probes its own `/healthz` and tells the operator.

`check_uptime` runs every minute (the worker's periodic task, or the inline API's loop) and
probes `<SAHIFA_PUBLIC_URL>/healthz` once per `SAHIFA_UPTIME_INTERVAL_MINUTES` (a tick up to
30 s early counts, so tick jitter does not stretch the interval). After
`SAHIFA_UPTIME_FAILURES` failed probes in a row one `uptime_down` webhook is sent to
`SAHIFA_OPS_WEBHOOK`; when a probe answers healthy again one `uptime_recovered` follows. The
state lives in the single `uptime_state` row; a webhook that fails to send is tried again at
the next probe.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db.models import UptimeState
from ..logging import get_logger
from ..settings import ACCESS_GATES, Settings
from .alerts import _post_webhook, sign

log = get_logger("sahifa.uptime")

PROBE_TIMEOUT_S = 5.0
DETAIL_CHARS = 300
STATE_ID = 1
_gate_logged = False


@dataclass
class UptimeRun:
    """What one run of `check_uptime` did."""

    checked: bool = False
    ok: bool | None = None
    alerts: int = 0


def gated(settings: Settings) -> bool:
    """The public `/healthz` answers only behind the basic-auth gate (spec 021, ADR-0021): an
    unauthenticated probe gets 401 there, so the probe stays off on such installs."""
    return settings.access_gate in ACCESS_GATES or settings.resolved_auth_mode == "proxy"


def configured(settings: Settings) -> bool:
    """The probe runs only when the webhook and the install's public URL are both set and the
    public `/healthz` is not behind the basic-auth gate (ADR-0021)."""
    return bool(settings.ops_webhook and settings.public_url) and not gated(settings)


def _log_gated_once() -> None:
    global _gate_logged
    if not _gate_logged:
        _gate_logged = True
        log.warning(
            "uptime.disabled",
            detail=(
                "the public /healthz is behind the basic-auth gate (SAHIFA_ACCESS_GATE); "
                "an unauthenticated probe would answer 401, so uptime alerts stay off"
            ),
        )


async def probe(
    public_url: str,
    timeout_s: float = PROBE_TIMEOUT_S,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, str]:
    """GET `<public_url>/healthz`: healthy when it answers 200 with status and database `ok`."""
    url = f"{public_url.rstrip('/')}/healthz"
    try:
        async with httpx.AsyncClient(
            timeout=timeout_s, follow_redirects=False, trust_env=False, transport=transport
        ) as client:
            response = await client.get(url)
    except httpx.HTTPError as e:
        return False, f"healthz unreachable: {e.__class__.__name__}"
    if response.status_code != 200:
        return False, f"healthz answered HTTP {response.status_code}"
    try:
        body = response.json()
    except ValueError:
        return False, "healthz did not answer JSON"
    if not isinstance(body, dict) or body.get("status") != "ok" or body.get("database") != "ok":
        detail = body.get("detail") if isinstance(body, dict) else "not a JSON object"
        return False, f"healthz reported status {detail or 'degraded'}"
    return True, "ok"


def payload_for(
    event: str,
    *,
    since: datetime | None,
    failures: int,
    detail: str | None,
    link: str,
) -> dict[str, Any]:
    """The webhook body of an `uptime_down` or `uptime_recovered` alert."""
    return {
        "event": event,
        "since": since.astimezone(UTC).isoformat() if since is not None else None,
        "failures": failures,
        "detail": detail,
        "link": link,
    }


def webhook_headers(settings: Settings, event: str, body: bytes) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"sahifa-ops/{settings.commit}",
        "X-Sahifa-Event": event,
    }
    if settings.ops_secret is not None:
        headers["X-Sahifa-Signature"] = sign(body, settings.ops_secret.get_secret_value())
    return headers


async def send_ops(settings: Settings, payload: dict[str, Any]) -> None:
    """POST the alert to `SAHIFA_OPS_WEBHOOK` (public hosts only, spec 035)."""
    if not settings.ops_webhook:
        raise RuntimeError("SAHIFA_OPS_WEBHOOK is not set")
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    headers = webhook_headers(settings, str(payload.get("event")), body)
    await _post_webhook(settings.ops_webhook, headers, body, PROBE_TIMEOUT_S)


LOCK_KEY = 0x75707469  # one check at a time across processes (worker and inline api)


async def _deliver(settings: Settings, payload: dict[str, Any], kind: str) -> bool:
    """Send one webhook; a failed send is logged and returns False so the caller retries it."""
    try:
        await send_ops(settings, payload)
    except Exception as e:
        log.warning("uptime.alert_failed", kind=kind, error=str(e)[:DETAIL_CHARS])
        return False
    return True


async def check_uptime(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    now: datetime | None = None,
    probe_fn: Any = None,
) -> UptimeRun:
    """One check: probe when due, update the state, alert once down and once recovered."""
    if not configured(settings):
        if settings.ops_webhook and settings.public_url:
            # Configured, but the gate hides /healthz: say so once, not every minute.
            _log_gated_once()
        return UptimeRun()
    now = now or datetime.now(UTC)
    run = UptimeRun()
    checker = probe_fn or probe
    async with sessions() as db:
        # Two API processes can probe at once: the transaction-level lock serialises the
        # check (state read to commit), so only the first sends the alert.
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})
        state = await db.get(UptimeState, STATE_ID)
        if state is None:
            state = UptimeState(id=STATE_ID, consecutive_failures=0, down_owed=False)
            db.add(state)
            await db.flush()
        if state.last_check_at is not None:
            # Ticks come once a minute with jitter: accept a tick up to 30 s early, while a tick
            # a full minute early still skips (no double probe).
            due = state.last_check_at + timedelta(minutes=settings.uptime_interval_minutes, seconds=-30)
            if now < due:
                await db.rollback()
                return run
        ok, detail = await checker(settings.public_url or "")
        detail = (detail or "")[:DETAIL_CHARS]
        run.checked, run.ok = True, ok
        link = (settings.public_url or "").rstrip("/")
        if ok:
            streak = state.consecutive_failures
            if state.down_owed and state.alerted_at is None:
                # The outage ended before its down alert went out: deliver it now, first.
                failures = max(state.alert_failures or 0, streak)
                payload = payload_for(
                    "uptime_down",
                    since=state.down_since,
                    failures=failures,
                    detail=state.detail,
                    link=link,
                )
                if await _deliver(settings, payload, "uptime_down"):
                    state.alerted_at, state.down_owed, state.alert_failures = now, False, failures
                    run.alerts += 1
                    log.warning(
                        "uptime.down",
                        failures=failures,
                        since=state.down_since.isoformat() if state.down_since else None,
                        detail=state.detail,
                    )
            if state.alerted_at is not None:
                since = state.down_since
                payload = payload_for(
                    "uptime_recovered",
                    since=since,
                    failures=max(state.alert_failures or 0, streak),
                    detail=state.detail,
                    link=link,
                )
                if await _deliver(settings, payload, "uptime_recovered"):
                    state.down_since, state.alerted_at, state.detail = None, None, None
                    state.down_owed, state.alert_failures = False, None
                    run.alerts += 1
                    log.info("uptime.recovered", since=since.isoformat() if since else None)
            elif not state.down_owed:
                # Healthy before the alert threshold: the transient streak leaves nothing behind.
                state.down_since, state.detail, state.alert_failures = None, None, None
            state.consecutive_failures = 0
            state.last_check_at = now
            state.last_ok_at = now
        else:
            state.consecutive_failures += 1
            if state.down_since is None:
                state.down_since = now
            state.last_check_at = now
            state.detail = detail
            if state.consecutive_failures >= settings.uptime_failures and state.alerted_at is None:
                state.down_owed = True
            if state.down_owed and state.alerted_at is None:
                failures = max(state.alert_failures or 0, state.consecutive_failures)
                state.alert_failures = failures
                payload = payload_for(
                    "uptime_down",
                    since=state.down_since,
                    failures=failures,
                    detail=detail,
                    link=link,
                )
                if await _deliver(settings, payload, "uptime_down"):
                    state.alerted_at, state.down_owed = now, False
                    run.alerts += 1
                    log.warning(
                        "uptime.down",
                        failures=failures,
                        since=state.down_since.isoformat() if state.down_since else None,
                        detail=detail,
                    )
            elif state.alerted_at is not None:
                state.alert_failures = max(state.alert_failures or 0, state.consecutive_failures)
        await db.commit()
    return run

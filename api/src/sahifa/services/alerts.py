"""Alerts (spec 035): an email or a webhook once per change, not once per scan.

A scan writes one `alert_deliveries` row per enabled channel and change — a finding opened or
reopened, or the store's score below the previous score and outside the new 95 % interval — in
the scan's own transaction (an outbox). `deliver_pending` sends the pending rows and retries a
failed attempt up to `SAHIFA_ALERT_ATTEMPTS` times, `SAHIFA_ALERT_RETRY_MINUTES` apart.

What leaves the install is built from the finding's summary, severity, asset, column and check
key and from scores: never an example, a value from the data or the SQL.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import smtplib
import socket
import ssl
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db.models import AlertChannel, AlertDelivery, Connection, Scan
from ..logging import get_logger
from ..settings import Settings
from .findings import Change

log = get_logger("sahifa.alerts")

# Spec 035: a webhook's signing secret is named by its environment variable, like a connection's.
ALERT_PREFIX = "SAHIFA_ALERT_"
WEBHOOK_TIMEOUT_S = 5.0
BATCH = 20
EMAIL_MAX = 320
_EMAIL = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class AlertError(ValueError):
    """A channel target or secret that cannot be used (the route answers 422)."""


class AlertSendError(RuntimeError):
    """One delivery failed; the message is stored on the delivery row and shown to nobody else."""


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def check_email(target: str) -> str:
    """A single plain email address, without control characters or a second recipient."""
    address = target.strip()
    if not address or len(address) > EMAIL_MAX or _CONTROL.search(address) or not _EMAIL.fullmatch(address):
        raise AlertError("target must be one email address")
    return address


def check_webhook(target: str) -> str:
    """An http(s) URL that is not an internal address literal or localhost.

    Literal IPs outside the global ranges and `localhost` are refused here; at delivery the
    host is resolved and refused too unless every address is global (`resolve_public`).
    """
    url = target.strip()
    if not url or _CONTROL.search(url) or len(url) > 2000:
        raise AlertError("target must be one http(s) URL")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        # A malformed authority such as `https://[::1` (no closing bracket) or a port over 65535.
        raise AlertError("target must be one http(s) URL") from e
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise AlertError("target must be one http(s) URL")
    if port is not None and not 1 <= port <= 65535:
        raise AlertError("target must be one http(s) URL")
    if parts.username is not None or parts.password is not None:
        raise AlertError("a webhook URL must not carry a user name or password")
    host = parts.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise AlertError("a webhook must not point at localhost")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return url
    if not address.is_global:
        raise AlertError("a webhook must not point at a private, loopback or reserved address")
    return url


def check_target(kind: str, target: str) -> str:
    """The stored form of `target` for a channel of `kind`, or `AlertError`."""
    if kind == "email":
        return check_email(target)
    if kind == "webhook":
        return check_webhook(target)
    raise AlertError(f"unknown alert kind {kind!r}")


def check_secret_ref(secret_ref: str | None) -> str | None:
    """A webhook's secret is named by a `SAHIFA_ALERT_*` variable that is set on the server."""
    if secret_ref is None or not secret_ref.strip():
        return None
    name = secret_ref.strip()
    if not name.startswith(ALERT_PREFIX):
        raise AlertError(f"secret_ref must name an environment variable starting with {ALERT_PREFIX}")
    if not os.environ.get(name, "").strip():
        raise AlertError(f"{name} is not set on the server")
    return name


def score_drop(previous: dict[str, Any] | None, current: dict[str, Any]) -> bool:
    """Whether the store's score fell beyond its interval: the new 95 % interval's high is below
    the previous score. A scan without an interval (nothing scored) never alerts."""
    if not previous:
        return False
    before = _number(previous.get("overall"))
    high = _number(current.get("high"))
    if before is None or high is None:
        return False
    return high < before


def _finding_event(
    event: str, change: Change, connection: Connection, scan: Scan, link: str | None
) -> dict[str, Any]:
    f = change.finding
    return {
        "event": event,
        "connection": {"id": str(connection.id), "name": connection.name, "kind": connection.kind},
        "scan_id": str(scan.id),
        "finding": {
            "id": str(change.finding_id),
            "check": f.get("check_id"),
            "title": f.get("title"),
            "asset": f.get("asset"),
            "column": f.get("column"),
            "severity": f.get("severity"),
            "summary": f.get("summary"),
            "failed": f.get("failed"),
            "evaluated": f.get("evaluated"),
        },
        "link": link,
    }


def _score_event(
    previous: dict[str, Any], current: dict[str, Any], connection: Connection, scan: Scan, link: str | None
) -> dict[str, Any]:
    return {
        "event": "score_drop",
        "connection": {"id": str(connection.id), "name": connection.name, "kind": connection.kind},
        "scan_id": str(scan.id),
        "score": {
            "before": _number(previous.get("overall")),
            "before_low": _number(previous.get("low")),
            "before_high": _number(previous.get("high")),
            "after": _number(current.get("overall")),
            "low": _number(current.get("low")),
            "high": _number(current.get("high")),
        },
        "link": link,
    }


@dataclass(frozen=True)
class Pending:
    """One change to alert every enabled channel about."""

    event: str
    dedupe_key: str
    finding_id: uuid.UUID | None
    payload: dict[str, Any]


def changes_of(
    *,
    scan: Scan,
    connection: Connection,
    changes: list[Change],
    score: dict[str, Any],
    previous_score: dict[str, Any] | None,
    public_url: str | None,
) -> list[Pending]:
    """The changes of one finished scan that make an alert (spec 035)."""
    base = (public_url or "").rstrip("/")

    def link(path: str) -> str | None:
        return f"{base}{path}" if base else None

    out: list[Pending] = []
    for change in changes:
        event = "finding_opened" if change.action == "opened" else "finding_reopened"
        out.append(
            Pending(
                event=event,
                dedupe_key=f"finding:{change.finding_id}:{change.action}:{change.version}",
                finding_id=change.finding_id,
                payload=_finding_event(
                    event, change, connection, scan, link(f"/findings/{change.finding_id}")
                ),
            )
        )
    if score_drop(previous_score, score):
        payload = _score_event(previous_score or {}, score, connection, scan, link(f"/scans/{scan.id}"))
        out.append(
            Pending(event="score_drop", dedupe_key=f"score:{scan.id}", finding_id=None, payload=payload)
        )
    return out


async def queue_alerts(
    db: AsyncSession,
    *,
    scan: Scan,
    connection: Connection,
    changes: list[Change],
    score: dict[str, Any],
    previous_score: dict[str, Any] | None,
    public_url: str | None,
) -> int:
    """Write one pending delivery per enabled channel and change in the caller's transaction.

    The unique constraint on (channel, dedupe_key) makes a second write of the same change a
    no-op. Returns the number of rows inserted."""
    pending = changes_of(
        scan=scan,
        connection=connection,
        changes=changes,
        score=score,
        previous_score=previous_score,
        public_url=public_url,
    )
    if not pending:
        return 0
    channels = list(
        await db.scalars(
            select(AlertChannel).where(
                AlertChannel.workspace_id == scan.workspace_id, AlertChannel.enabled.is_(True)
            )
        )
    )
    inserted = 0
    for channel in channels:
        rows = [
            {
                "channel_id": channel.id,
                "scan_id": scan.id,
                "finding_id": item.finding_id,
                "event": item.event,
                "dedupe_key": item.dedupe_key,
                "payload": item.payload,
            }
            for item in pending
        ]
        result = await db.execute(
            insert(AlertDelivery)
            .values(rows)
            .on_conflict_do_nothing(constraint="uq_alert_deliveries_channel_dedupe")
            .returning(AlertDelivery.id)
        )
        inserted += len(result.all())
    return inserted


def email_subject(payload: dict[str, Any]) -> str:
    name = payload.get("connection", {}).get("name", "a connection")
    event = payload.get("event")
    if event == "score_drop":
        return f"Sahifa: score drop on {name}"
    if event == "finding_reopened":
        return f"Sahifa: finding returned on {name}"
    return f"Sahifa: new finding on {name}"


def email_text(payload: dict[str, Any]) -> str:
    """The plain-text body of an alert email; the same facts as the webhook JSON."""
    lines = [email_subject(payload), ""]
    finding = payload.get("finding") or {}
    score = payload.get("score") or {}
    connection = payload.get("connection", {}).get("name", "a connection")
    if payload.get("event") == "score_drop":
        lines.append(
            f"The store score of {connection} fell to {_fmt(score.get('after'))} "
            f"(95 % interval {_fmt(score.get('low'))} to {_fmt(score.get('high'))}), "
            f"below the previous score of {_fmt(score.get('before'))}."
        )
    else:
        where = (
            f"{finding.get('asset')}.{finding.get('column')}"
            if finding.get("column")
            else finding.get("asset")
        )
        lines.append(f"{where}: {finding.get('summary')}")
        lines.append(f"Severity: {finding.get('severity')}")
        if isinstance(finding.get("failed"), int) and isinstance(finding.get("evaluated"), int):
            lines.append(f"Failing rows: {finding['failed']} of {finding['evaluated']} evaluated")
        lines.append(f"Connection: {connection}")
    link = payload.get("link")
    if link:
        lines += ["", f"Open in Sahifa: {link}"]
    lines += ["", "You receive this because this workspace has an alert channel for this change."]
    return "\n".join(lines)


def _fmt(value: object) -> str:
    number = _number(value)
    return f"{number:.1f}" if number is not None else "?"


def sign(body: bytes, secret: str) -> str:
    """The `X-Sahifa-Signature` value: `sha256=` and the HMAC of the exact request body."""
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def webhook_body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def webhook_headers(
    settings: Settings, channel: AlertChannel, delivery: AlertDelivery, body: bytes
) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"sahifa-alerts/{settings.commit}",
        "X-Sahifa-Event": delivery.event,
        "X-Sahifa-Delivery": str(delivery.id),
    }
    if channel.secret_ref:
        secret = os.environ.get(channel.secret_ref, "")
        if not secret:
            raise AlertSendError(f"{channel.secret_ref} is not set on the server")
        headers["X-Sahifa-Signature"] = sign(body, secret)
    return headers


def _send_email(settings: Settings, target: str, subject: str, text: str) -> None:
    """Send one plain-text message through the configured SMTP server (in a thread)."""
    if not settings.smtp_host or not settings.smtp_from:
        raise AlertSendError("email is not configured: set SAHIFA_SMTP_HOST and SAHIFA_SMTP_FROM")
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = target
    message["Subject"] = subject
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(text)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_s) as smtp:
        if settings.smtp_starttls:
            # A context that verifies the certificate and the host name: without one, Python's
            # starttls() sends the credentials and the alert over an unauthenticated channel.
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            secret = settings.smtp_password.get_secret_value() if settings.smtp_password else ""
            smtp.login(settings.smtp_user, secret)
        smtp.send_message(message)


def resolve_public(host: str, port: int) -> list[str]:
    """The addresses a webhook host resolves to; refused unless every one is global.

    Loopback, private, link-local, multicast and reserved answers are refused, so a host name an
    admin points at the install's own network cannot be used to reach it."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise AlertSendError(f"the webhook host {host} did not resolve") from e
    addresses: list[str] = []
    for info in infos:
        raw = str(info[4][0]).split("%")[0]
        if not ipaddress.ip_address(raw).is_global:
            raise AlertSendError(f"the webhook host {host} resolves to a private or reserved address")
        addresses.append(raw)
    if not addresses:
        raise AlertSendError(f"the webhook host {host} did not resolve")
    return addresses


async def _post_webhook(url: str, headers: dict[str, str], body: bytes, timeout_s: float) -> None:
    """POST the JSON body to the channel's URL; any answer outside 2xx is a failed delivery.

    The host is resolved first and every address must be global; the request then goes to a
    resolved address itself, with the name in the `Host` header and in TLS's SNI (and host name
    verification), so a second DNS answer cannot move the destination between check and POST."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as e:
        raise AlertSendError("the webhook target is not a valid http(s) URL") from e
    if parts.scheme not in ("http", "https") or not host:
        raise AlertSendError("the webhook target is not a valid http(s) URL")
    addresses = await anyio.to_thread.run_sync(resolve_public, host, port)
    address = addresses[0]
    pinned_host = f"[{address}]" if ":" in address else address
    default_port = 443 if parts.scheme == "https" else 80
    pinned = f"{parts.scheme}://{pinned_host}:{port}{parts.path or '/'}"
    if parts.query:
        pinned += f"?{parts.query}"
    send_headers = {**headers, "Host": host if port == default_port else f"{host}:{port}"}
    extensions = {"sni_hostname": host} if parts.scheme == "https" else {}
    async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=False, trust_env=False) as client:
        response = await client.post(pinned, content=body, headers=send_headers, extensions=extensions)
    if not 200 <= response.status_code < 300:
        raise AlertSendError(f"the webhook answered HTTP {response.status_code}")


async def send(settings: Settings, channel: AlertChannel, delivery: AlertDelivery) -> None:
    """Deliver one alert through its channel."""
    if channel.kind == "email":
        payload = delivery.payload
        await anyio.to_thread.run_sync(
            _send_email, settings, channel.target, email_subject(payload), email_text(payload)
        )
        return
    body = webhook_body(delivery.payload)
    headers = webhook_headers(settings, channel, delivery, body)
    await _post_webhook(channel.target, headers, body, WEBHOOK_TIMEOUT_S)


@dataclass
class DeliveryRun:
    """What one run of the delivery job did."""

    sent: int = 0
    failed: int = 0
    gave_up: int = 0


async def deliver_pending(
    sessions: async_sessionmaker[AsyncSession], settings: Settings, *, now: datetime | None = None
) -> DeliveryRun:
    """Send the pending alerts that are due, each row locked while it is sent.

    A failed attempt is retried after `alert_retry_minutes`; after `alert_attempts` the delivery
    is marked failed with the last error. A row whose channel was switched off or deleted is
    marked failed instead of sent; a pending row already at the attempt limit (the setting was
    lowered) is marked failed without another try."""
    now = now or datetime.now(UTC)
    run = DeliveryRun()
    retry_after = timedelta(minutes=settings.alert_retry_minutes)
    async with sessions() as db:
        due = list(
            await db.scalars(
                select(AlertDelivery)
                .where(
                    AlertDelivery.status == "pending",
                    or_(
                        AlertDelivery.last_attempt_at.is_(None),
                        AlertDelivery.last_attempt_at <= now - retry_after,
                    ),
                )
                .order_by(AlertDelivery.created_at)
                .limit(BATCH)
                .with_for_update(skip_locked=True)
            )
        )
        for delivery in due:
            if delivery.attempts >= settings.alert_attempts:
                delivery.status = "failed"
                delivery.error = delivery.error or "the attempt limit was lowered; not tried again"
                run.gave_up += 1
                continue
            channel = await db.get(AlertChannel, delivery.channel_id)
            if channel is None:
                delivery.status = "failed"
                delivery.error = "the alert channel no longer exists"
                run.gave_up += 1
                continue
            if not channel.enabled:
                delivery.status = "failed"
                delivery.error = "the alert channel is disabled"
                run.gave_up += 1
                continue
            delivery.attempts += 1
            delivery.last_attempt_at = now
            try:
                await send(settings, channel, delivery)
            except Exception as e:
                delivery.error = str(e)[:500] or e.__class__.__name__
                run.failed += 1
                if delivery.attempts >= settings.alert_attempts:
                    delivery.status = "failed"
                    run.gave_up += 1
                    log.error("alert.failed", delivery_id=str(delivery.id), error=delivery.error)
                else:
                    log.warning(
                        "alert.retry",
                        delivery_id=str(delivery.id),
                        attempts=delivery.attempts,
                        error=delivery.error,
                    )
                continue
            delivery.status, delivery.sent_at, delivery.error = "sent", now, None
            run.sent += 1
            log.info("alert.sent", delivery_id=str(delivery.id), kind=channel.kind, change=delivery.event)
        await db.commit()
    return run

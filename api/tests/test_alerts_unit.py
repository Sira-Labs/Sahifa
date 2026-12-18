"""Alerts without a database (spec 035): targets, the score-drop rule, payloads and signatures."""

from __future__ import annotations

import hashlib
import hmac
import json
import ssl
import uuid
from typing import Any

import pytest

from sahifa.db.models import AlertChannel, AlertDelivery, Connection, Scan
from sahifa.services import alerts
from sahifa.services.alerts import (
    AlertError,
    AlertSendError,
    changes_of,
    check_secret_ref,
    check_target,
    email_subject,
    email_text,
    score_drop,
    sign,
    webhook_body,
    webhook_headers,
)
from sahifa.services.findings import Change
from sahifa.settings import Settings

FINDING: dict[str, Any] = {
    "check_id": "sah.not_blank:orders:email",
    "title": "email is not blank",
    "asset": "orders",
    "column": "email",
    "severity": "high",
    "summary": "3 rows have an empty email (3 of 100 evaluated)",
    "failed": 3,
    "evaluated": 100,
    "examples": [{"value": "a.person@example.org", "masked": True}],
}


def scan_and_connection() -> tuple[Scan, Connection]:
    scan = Scan(id=uuid.uuid4())
    connection = Connection(id=uuid.uuid4(), name="shop", kind="duckdb")
    return scan, connection


# --- Targets ------------------------------------------------------------------------------


def test_email_targets() -> None:
    assert check_target("email", "  ops@example.org ") == "ops@example.org"
    assert check_target("email", "data-team+alerts@sub.example.org") == "data-team+alerts@sub.example.org"
    for bad in (
        "",
        "ops",
        "ops@localhost",
        "ops@example",
        "two@example.org, other@example.org",
        "a@b.org\nBcc: evil@example.org",
    ):
        with pytest.raises(AlertError):
            check_target("email", bad)
    with pytest.raises(AlertError):
        check_target("email", "x" * 320 + "@example.org")


def test_webhook_targets() -> None:
    assert check_target("webhook", "https://hooks.example.org/sahifa") == "https://hooks.example.org/sahifa"
    assert check_target("webhook", "https://hooks.example.org") == "https://hooks.example.org"
    # A public IP literal is a normal host; internal, loopback and reserved ones are not.
    assert check_target("webhook", "https://8.8.8.8/hook") == "https://8.8.8.8/hook"
    for bad in (
        "ftp://hooks.example.org/x",
        "hooks.example.org/x",
        "http://user:pass@hooks.example.org/x",
        "http://localhost/x",
        "http://localhost./x",
        "http://api.localhost/x",
        "http://127.0.0.1:8080/x",
        "http://10.0.0.5/x",
        "http://192.168.1.10/x",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/x",
        "https://[::1",
        "https://hooks.example.org:99999/x",
        "https://hooks.example.org/x\r\nX-Evil: 1",
    ):
        with pytest.raises(AlertError):
            check_target("webhook", bad)


def test_secret_ref_names_a_variable_that_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    assert check_secret_ref(None) is None
    assert check_secret_ref("   ") is None
    with pytest.raises(AlertError, match="SAHIFA_ALERT_"):
        check_secret_ref("MY_SECRET")
    monkeypatch.delenv("SAHIFA_ALERT_TEST_SECRET", raising=False)
    with pytest.raises(AlertError, match="not set"):
        check_secret_ref("SAHIFA_ALERT_TEST_SECRET")
    monkeypatch.setenv("SAHIFA_ALERT_TEST_SECRET", "s3cret-value")
    assert check_secret_ref(" SAHIFA_ALERT_TEST_SECRET ") == "SAHIFA_ALERT_TEST_SECRET"


# --- Score drops --------------------------------------------------------------------------


def test_score_drop_is_beyond_the_new_interval() -> None:
    previous = {"overall": 90.0, "low": 88.0, "high": 92.0}
    assert score_drop(previous, {"overall": 70.0, "low": 67.0, "high": 73.0})
    assert score_drop(previous, {"overall": 82.0, "low": 79.0, "high": 89.9})
    # The new interval reaches the previous score: not beyond it.
    assert not score_drop(previous, {"overall": 82.0, "low": 79.0, "high": 90.0})
    assert not score_drop(previous, {"overall": 90.0, "low": 88.0, "high": 92.0})
    # Nothing to compare, nothing scored, or no interval: no alert.
    assert not score_drop(None, {"overall": 50.0, "low": 45.0, "high": 55.0})
    assert not score_drop({}, {"overall": 50.0, "low": 45.0, "high": 55.0})
    assert not score_drop({"overall": None}, {"overall": 50.0, "low": 45.0, "high": 55.0})
    assert not score_drop(previous, {"overall": 70.0})
    assert not score_drop(previous, {"overall": 70.0, "low": 67.0, "high": None})
    assert not score_drop({"overall": True}, {"overall": 70.0, "low": 67.0, "high": 73.0})


# --- What an alert says -------------------------------------------------------------------


def test_changes_of_one_alert_per_change_without_values() -> None:
    scan, connection = scan_and_connection()
    finding_id = uuid.uuid4()
    opened = Change(finding_id, "opened", 1, FINDING)
    pending = changes_of(
        scan=scan,
        connection=connection,
        changes=[opened],
        score={"overall": 70.0, "low": 67.0, "high": 73.0},
        previous_score={"overall": 90.0, "low": 88.0, "high": 92.0},
        public_url="https://sahifa.test/",
    )
    assert [(p.event, p.dedupe_key, p.finding_id) for p in pending] == [
        ("finding_opened", f"finding:{finding_id}:opened:1", finding_id),
        ("score_drop", f"score:{scan.id}", None),
    ]
    first = pending[0].payload
    assert first["event"] == "finding_opened"
    assert first["connection"] == {"id": str(connection.id), "name": "shop", "kind": "duckdb"}
    assert first["scan_id"] == str(scan.id)
    assert first["finding"]["check"] == FINDING["check_id"]
    assert first["finding"]["summary"] == FINDING["summary"]
    assert first["link"] == f"https://sahifa.test/findings/{finding_id}"
    assert "examples" not in first["finding"]
    assert "a.person@example.org" not in json.dumps(pending[0].payload)
    drop = pending[1].payload
    assert drop["score"] == {
        "before": 90.0,
        "before_low": 88.0,
        "before_high": 92.0,
        "after": 70.0,
        "low": 67.0,
        "high": 73.0,
    }
    assert drop["link"] == f"https://sahifa.test/scans/{scan.id}"


def test_changes_of_reopen_has_its_own_key_and_no_drop_no_score_alert() -> None:
    scan, connection = scan_and_connection()
    finding_id = uuid.uuid4()
    reopened = Change(finding_id, "reopened", 4, FINDING)
    pending = changes_of(
        scan=scan,
        connection=connection,
        changes=[reopened],
        score={"overall": 90.0, "low": 88.0, "high": 92.0},
        previous_score={"overall": 90.0, "low": 88.0, "high": 92.0},
        public_url=None,
    )
    assert [(p.event, p.dedupe_key) for p in pending] == [
        ("finding_reopened", f"finding:{finding_id}:reopened:4")
    ]
    assert pending[0].payload["link"] is None


def test_email_text_holds_the_same_facts_and_no_examples() -> None:
    scan, connection = scan_and_connection()
    finding_id = uuid.uuid4()
    change = Change(finding_id, "opened", 1, FINDING)
    payload = changes_of(
        scan=scan,
        connection=connection,
        changes=[change],
        score={"overall": 100.0, "low": 98.0, "high": 100.0},
        previous_score=None,
        public_url="https://sahifa.test",
    )[0].payload
    assert email_subject(payload) == "Sahifa: new finding on shop"
    text = email_text(payload)
    assert "orders.email: 3 rows have an empty email (3 of 100 evaluated)" in text
    assert "Severity: high" in text
    assert "Failing rows: 3 of 100 evaluated" in text
    assert f"https://sahifa.test/findings/{finding_id}" in text
    assert "a.person@example.org" not in text
    assert email_subject({"event": "finding_reopened", "connection": {"name": "shop"}}) == (
        "Sahifa: finding returned on shop"
    )
    dropped = {
        "event": "score_drop",
        "connection": {"name": "shop"},
        "score": {"before": 90.0, "after": 70.0, "low": 67.0, "high": 73.0},
        "link": None,
    }
    assert email_subject(dropped) == "Sahifa: score drop on shop"
    assert "fell to 70.0 (95 % interval 67.0 to 73.0), below the previous score of 90.0." in email_text(
        dropped
    )


# --- Webhooks -----------------------------------------------------------------------------


def test_webhook_body_is_stable_json_and_the_signature_covers_it(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"event": "finding_opened", "b": 2, "a": "ü"}
    body = webhook_body(payload)
    assert body == b'{"a":"\xc3\xbc","b":2,"event":"finding_opened"}'
    assert webhook_body(payload) == body
    secret = "s3cret-value"
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert sign(body, secret) == expected

    settings = Settings(commit="abc123")
    delivery = AlertDelivery(id=uuid.uuid4(), event="finding_opened", payload=payload)
    channel = AlertChannel(
        kind="webhook", target="https://hooks.example.org/x", secret_ref="SAHIFA_ALERT_TEST_SECRET"
    )
    monkeypatch.setenv("SAHIFA_ALERT_TEST_SECRET", secret)
    headers = webhook_headers(settings, channel, delivery, body)
    assert headers["X-Sahifa-Event"] == "finding_opened"
    assert headers["X-Sahifa-Delivery"] == str(delivery.id)
    assert headers["X-Sahifa-Signature"] == expected
    assert headers["User-Agent"] == "sahifa-alerts/abc123"

    # A channel without a signing secret sends no signature; a secret that vanished fails.
    plain = AlertChannel(kind="webhook", target="https://hooks.example.org/x", secret_ref=None)
    assert "X-Sahifa-Signature" not in webhook_headers(settings, plain, delivery, body)
    monkeypatch.delenv("SAHIFA_ALERT_TEST_SECRET")
    with pytest.raises(AlertSendError, match="not set"):
        webhook_headers(settings, channel, delivery, body)


# --- Email through SMTP -------------------------------------------------------------------


def _addr(ip: str, port: int) -> tuple[Any, ...]:
    family = 10 if ":" in ip else 2  # AF_INET6 / AF_INET
    return (family, 1, 6, "", (ip, port))


def test_resolve_public_refuses_any_non_global_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alerts.socket, "getaddrinfo", lambda *a, **k: [_addr("93.184.216.34", 443)])
    assert alerts.resolve_public("hooks.example.org", 443) == ["93.184.216.34"]
    # One private answer among global ones is enough to refuse the host.
    monkeypatch.setattr(
        alerts.socket,
        "getaddrinfo",
        lambda *a, **k: [_addr("93.184.216.34", 443), _addr("10.0.0.5", 443)],
    )
    with pytest.raises(AlertSendError, match="private or reserved"):
        alerts.resolve_public("hooks.example.org", 443)
    for ip in ("127.0.0.1", "192.168.1.1", "169.254.169.254", "::1"):
        monkeypatch.setattr(alerts.socket, "getaddrinfo", lambda *a, _ip=ip, **k: [_addr(_ip, 443)])
        with pytest.raises(AlertSendError, match="private or reserved"):
            alerts.resolve_public("hooks.example.org", 443)

    def broken(*args: object, **kwargs: object) -> list[Any]:
        raise alerts.socket.gaierror("name not known")

    monkeypatch.setattr(alerts.socket, "getaddrinfo", broken)
    with pytest.raises(AlertSendError, match="did not resolve"):
        alerts.resolve_public("hooks.example.org", 443)


async def test_post_webhook_pins_the_resolved_address_and_keeps_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class FakeResponse:
        status_code = 204

    class FakeClient:
        def __init__(self, timeout: float, **kwargs: Any) -> None:
            seen["client"] = kwargs

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def post(
            self,
            url: str,
            content: bytes,
            headers: dict[str, str],
            extensions: dict[str, Any] | None = None,
        ) -> FakeResponse:
            seen["url"], seen["headers"], seen["extensions"] = url, headers, extensions
            return FakeResponse()

    monkeypatch.setattr(alerts, "resolve_public", lambda host, port: ["93.184.216.34"])
    monkeypatch.setattr(alerts.httpx, "AsyncClient", FakeClient)
    await alerts._post_webhook(
        "https://hooks.example.org/sahifa?x=1", {"X-Sahifa-Event": "finding_opened"}, b"{}", 5.0
    )
    # The socket goes to the address that was checked, not to the name a second lookup might
    # answer; Host and TLS SNI carry the name so virtual hosting and certificate checks work.
    assert seen["url"] == "https://93.184.216.34:443/sahifa?x=1"
    assert seen["headers"]["Host"] == "hooks.example.org"
    assert seen["extensions"] == {"sni_hostname": "hooks.example.org"}
    assert seen["client"] == {"follow_redirects": False, "trust_env": False}

    await alerts._post_webhook("http://hooks.example.org:8080/x", {}, b"{}", 5.0)
    assert seen["url"] == "http://93.184.216.34:8080/x"
    assert seen["headers"]["Host"] == "hooks.example.org:8080"
    assert seen["extensions"] == {}


async def test_post_webhook_treats_any_non_2xx_answer_as_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        status_code = 500

    class FakeClient:
        def __init__(self, timeout: float, **kwargs: Any) -> None:
            self.timeout = timeout

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def post(
            self,
            url: str,
            content: bytes,
            headers: dict[str, str],
            extensions: dict[str, Any] | None = None,
        ) -> FakeResponse:
            assert url == "https://93.184.216.34:443/x"
            assert content == b"{}"
            assert headers["X-Sahifa-Event"] == "finding_opened"
            return FakeResponse()

    monkeypatch.setattr(alerts, "resolve_public", lambda host, port: ["93.184.216.34"])
    monkeypatch.setattr(alerts.httpx, "AsyncClient", FakeClient)
    with pytest.raises(AlertSendError, match="HTTP 500"):
        await alerts._post_webhook(
            "https://hooks.example.org/x", {"X-Sahifa-Event": "finding_opened"}, b"{}", 5.0
        )


def test_email_needs_a_configured_server() -> None:
    with pytest.raises(AlertSendError, match="SAHIFA_SMTP_HOST"):
        alerts._send_email(Settings(), "ops@example.org", "Subject", "Text")
    with pytest.raises(AlertSendError, match="SAHIFA_SMTP_HOST"):
        alerts._send_email(Settings(smtp_host="mail.example.org"), "ops@example.org", "Subject", "Text")


def test_email_is_sent_through_the_configured_smtp_server(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: dict[str, Any] = {}

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            sent["server"] = (host, port, timeout)

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *exc: object) -> None:
            sent["closed"] = True

        def starttls(self, context: Any = None) -> None:
            sent["tls"] = context

        def login(self, user: str, password: str) -> None:
            sent["login"] = (user, password)

        def send_message(self, message: Any) -> None:
            sent["message"] = message

    monkeypatch.setattr(alerts.smtplib, "SMTP", FakeSMTP)
    settings = Settings(
        smtp_host="mail.example.org",
        smtp_port=2525,
        smtp_from="Sahifa <sahifa@example.org>",
        smtp_user="sahifa",
        smtp_password="not-a-real-password",
        smtp_timeout_s=7,
    )
    alerts._send_email(settings, "ops@example.org", "Sahifa: new finding on shop", "Body text")
    assert sent["server"] == ("mail.example.org", 2525, 7)
    context = sent["tls"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    assert sent["closed"] is True
    assert sent["login"] == ("sahifa", "not-a-real-password")
    message = sent["message"]
    assert message["To"] == "ops@example.org"
    assert message["From"] == "Sahifa <sahifa@example.org>"
    assert message["Subject"] == "Sahifa: new finding on shop"
    assert message["Auto-Submitted"] == "auto-generated"
    assert message.get_content().strip() == "Body text"

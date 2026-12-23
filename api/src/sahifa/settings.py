"""Configuration from `SAHIFA_*` environment variables (specs 004 and 006).

No secret has a default. In `prod` the API refuses to start with placeholder passwords, with a
source connection whose password is a placeholder, and without a way to keep strangers out:
either the OIDC sign-in (spec 006, ADR-0010) or HTTP basic auth at the proxy.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

PLACEHOLDER_PASSWORDS = frozenset(
    {"sahifa", "changeme", "change-me", "password", "postgres", "secret", "example", "admin", "test"}
)
CONNECTION_PREFIX = "SAHIFA_CONN_"
ACCESS_GATES = ("basic-auth-at-proxy",)
SIGN_IN_METHODS = ("google", "github", "passkey")
AuthMode = Literal["oidc", "dev", "proxy"]
ScanExecution = Literal["inline", "queue"]
SESSION_SECRET_MIN = 32
CLIENT_SECRET_MIN = 16
S3_SECRET_MIN = 16
# Spec 052: the ops webhook's signing secret, like the other secrets in prod.
OPS_SECRET_MIN = 16
BACKUP_KEY_MIN = 16


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SAHIFA_", env_file=".env", extra="ignore")

    env: Literal["dev", "prod"] = "dev"
    role: Literal["api", "worker"] = "api"
    database_url: str = "postgresql+psycopg://sahifa:sahifa@localhost:5432/sahifa"
    migration_database_url: str | None = None
    # Spec 048 (Helm chart): when set, replaces the password of `database_url` and is
    # percent-encoded into the URL by SQLAlchemy's URL builder, so a Secret value with `@`
    # or `/` still parses (Kubernetes would expand `$(VAR)` verbatim).
    database_password: SecretStr | None = None
    data_dir: Path = Path("./data")
    public_url: str | None = None
    access_gate: str | None = None
    sample_rows: int = Field(default=100_000, ge=0)
    max_upload_mb: int = Field(default=200, ge=1)
    max_upload_files: int = Field(default=20, ge=1)
    # Spec 012: the whole upload request, all files together, and the free disk it must leave.
    max_upload_total_mb: int = Field(default=1024, ge=1)
    min_free_disk_mb: int = Field(default=1024, ge=0)
    # Spec 049: uploads go to this S3 location (`s3://bucket/prefix?credentials=…`) instead of
    # the local `data_dir/uploads`; blank keeps the local folder.
    uploads_s3: str = ""
    # Spec 051: encrypted backups go to this S3 location or to `backup_dir`, at most one of
    # the two; `backup_key` is the passphrase they are encrypted with (at least 16 chars).
    backup_s3: str = ""
    backup_dir: str = ""
    backup_key: SecretStr | None = None
    backup_keep: int = Field(default=14, ge=1)
    pg_dump: str = "pg_dump"
    pg_restore: str = "pg_restore"
    # Spec 012: token buckets per session or address; `rate_scans_per_hour` per user.
    rate_limits: bool = True
    rate_scans_per_hour: int = Field(default=60, ge=1)
    # Spec 012: `/api/docs` and `/api/openapi.json`; unset means on outside prod.
    api_docs: bool | None = None
    # Spec 008: `inline` runs scans in a thread of the api, `queue` defers them to the worker.
    scan_execution: ScanExecution = "inline"
    upload_ttl_days: int = Field(default=7, ge=1)
    max_concurrent_scans: int = Field(default=2, ge=1)
    reaper_stale_minutes: int = Field(default=10, ge=1)
    # Spec 010: a schedule whose runs come closer than this is refused.
    schedule_min_interval_minutes: int = Field(default=60, ge=1)
    duckdb_memory: str = "1GB"
    # Spec 013: Postgres sessions one scan uses to scan assets at once.
    scan_workers: int = Field(default=2, ge=1, le=8)
    statement_timeout_s: int = Field(default=60, ge=1)
    log_level: str = "info"
    commit: str = "unknown"

    # Spec 035: alert emails go through this SMTP server. Unset means email channels cannot be
    # delivered (webhooks still work); a channel's delivery records the reason.
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_from: str | None = None
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = True
    smtp_timeout_s: int = Field(default=10, ge=1, le=120)
    # Spec 035: minutes before a failed alert delivery is tried again, and how often in all.
    alert_retry_minutes: int = Field(default=5, ge=1)
    alert_attempts: int = Field(default=3, ge=1, le=10)
    # Spec 039: an OpenAI-compatible endpoint the gateway posts to (`<base>/chat/completions`).
    # Unset base URL or model means the gateway is off; the key is optional for self-hosted
    # endpoints and never leaves the server except as the Authorization header.
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: SecretStr | None = None
    llm_timeout_s: int = Field(default=30, ge=1, le=300)
    llm_max_output_tokens: int = Field(default=1024, ge=1, le=32768)
    # Spec 052: the install's own alerts webhook (uptime down and recovered) and its signing
    # secret; the health probe's interval and failure threshold; how many error events to keep.
    ops_webhook: str | None = None
    ops_secret: SecretStr | None = None
    uptime_interval_minutes: int = Field(default=5, ge=1, le=1440)
    uptime_failures: int = Field(default=3, ge=1, le=100)
    error_keep: int = Field(default=200, ge=10, le=10000)

    # Sign-in (spec 006). Unset `auth_mode` resolves to oidc in prod (proxy when the basic-auth
    # gate is declared) and dev elsewhere; see `resolved_auth_mode`.
    auth_mode: AuthMode | None = None
    oidc_issuer: str | None = None
    oidc_client_id: str = "sahifa-api"
    oidc_client_secret: SecretStr | None = None
    session_secret: SecretStr | None = None
    admin_email: str | None = None
    # Deprecated by invitations (spec 020): still honoured, removed in the next release.
    allowed_emails: str = ""
    # Spec 020: how long an invitation link works.
    invitation_ttl_days: int = Field(default=7, ge=1, le=90)
    # Spec 016: the organisation's name, shown in the header and stored on start.
    org_name: str = Field(default="Sahifa", min_length=1, max_length=200)
    sign_in_methods: str = ",".join(SIGN_IN_METHODS)
    session_idle: timedelta = timedelta(hours=12)
    session_absolute: timedelta = timedelta(days=30)

    @field_validator(
        "database_password",
        "auth_mode",
        "oidc_issuer",
        "oidc_client_secret",
        "session_secret",
        "admin_email",
        "smtp_host",
        "smtp_from",
        "smtp_user",
        "smtp_password",
        "llm_base_url",
        "llm_model",
        "llm_api_key",
        "ops_webhook",
        "ops_secret",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        """An empty variable (`SAHIFA_AUTH_MODE=` in a .env file) means unset."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("llm_base_url", mode="before")
    @classmethod
    def _llm_url(cls, value: object) -> object:
        """An http(s) base URL with a host and nothing else: no credentials, query or fragment."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        text = str(value).strip().rstrip("/")
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError as e:
            raise ValueError("llm_base_url must be an http(s) URL") from e
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError("llm_base_url must be an http(s) URL without credentials, query or fragment")
        return text

    @field_validator("ops_webhook")
    @classmethod
    def _ops_webhook(cls, value: str | None) -> str | None:
        """Spec 052: one http(s) URL, not localhost or a private address literal (spec 035)."""
        if value is None:
            return None
        from .services.alerts import AlertError, check_webhook

        try:
            return check_webhook(value)
        except AlertError as e:
            raise ValueError(f"SAHIFA_OPS_WEBHOOK: {e}") from e

    @field_validator("uploads_s3")
    @classmethod
    def _uploads_s3(cls, value: str) -> str:
        """Spec 049: blank, or an s3:// location the api can write to, its keys in the env."""
        text = value.strip()
        if not text:
            return ""
        from sahifa_core.errors import UsageError

        from .services.s3 import S3Uploads

        try:
            S3Uploads.from_url(text)
        except UsageError as e:
            raise ValueError(f"uploads_s3: {e}") from e
        return text

    @field_validator("backup_s3")
    @classmethod
    def _backup_s3(cls, value: str) -> str:
        """Spec 051: blank, or an s3:// location the backups can be written to."""
        text = value.strip()
        if not text:
            return ""
        from sahifa_core.errors import UsageError

        from .services.s3 import S3Uploads

        try:
            S3Uploads.from_url(text, what="backups")
        except UsageError as e:
            raise ValueError(f"backup_s3: {e}") from e
        return text

    @field_validator("backup_dir", mode="before")
    @classmethod
    def _backup_dir(cls, value: object) -> str:
        """Spec 051: blank, or a directory path on disk (kept as given, expanded later)."""
        return str(value).strip() if value is not None else ""

    @field_validator("session_idle", "session_absolute", mode="before")
    @classmethod
    def _duration(cls, value: object) -> object:
        """Accept `30s`, `15m`, `12h` and `30d` besides pydantic's own duration forms."""
        if isinstance(value, str) and (m := re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", value)):
            unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[m.group(2)]
            return timedelta(**{unit: int(m.group(1))})
        return value

    @field_validator("sign_in_methods")
    @classmethod
    def _methods(cls, value: str) -> str:
        """Only known methods, at least one, without duplicates."""
        methods = [m.strip().lower() for m in value.split(",") if m.strip()]
        unknown = sorted(set(methods) - set(SIGN_IN_METHODS))
        if unknown or not methods:
            raise ValueError(f"sign_in_methods must name some of {', '.join(SIGN_IN_METHODS)}; got {value!r}")
        return ",".join(dict.fromkeys(methods))

    @model_validator(mode="after")
    def _database_password_override(self) -> Settings:
        """Put `SAHIFA_DATABASE_PASSWORD` into `database_url`, percent-encoded (spec 048).

        A Helm Secret value can hold any character; the chart cannot encode it at render time
        (Kubernetes expands `$(VAR)` verbatim), so the URL is assembled here where SQLAlchemy
        quotes the password. `migration_url` falls back to `database_url` and carries it too.
        """
        if self.database_password is not None:
            self.database_url = _with_password(self.database_url, self.database_password.get_secret_value())
        return self

    @model_validator(mode="after")
    def _backup_target_and_key(self) -> Settings:
        """Spec 051: one backup target at most, and the passphrase is long enough when set."""
        if self.backup_s3 and self.backup_dir:
            raise ValueError("backup_s3 and backup_dir: set one backup target, not both")
        if self.backup_key is not None:
            value = self.backup_key.get_secret_value()
            if not value.strip():
                self.backup_key = None
            elif len(value) < BACKUP_KEY_MIN:
                raise ValueError(f"backup_key must be at least {BACKUP_KEY_MIN} characters")
        return self

    @property
    def backup_target(self) -> str:
        """The configured backup target: `backup_s3`, `backup_dir` or "" (spec 051)."""
        return self.backup_s3 or self.backup_dir

    @property
    def resolved_auth_mode(self) -> AuthMode:
        """The auth mode in force: the setting; unset, `oidc` in prod (or `proxy` when the
        basic-auth gate is declared, so installs from before spec 006 keep starting) and `dev`
        elsewhere."""
        if self.auth_mode is not None:
            return self.auth_mode
        if self.env != "prod":
            return "dev"
        return "proxy" if self.access_gate in ACCESS_GATES else "oidc"

    @property
    def enabled_sign_in_methods(self) -> tuple[str, ...]:
        """The sign-in methods the login page offers, in the configured order."""
        return tuple(self.sign_in_methods.split(","))

    @property
    def access_emails(self) -> frozenset[str]:
        """Lower-cased addresses that get access: the admin email and the allowed emails."""
        listed = [self.admin_email or "", *self.allowed_emails.split(",")]
        return frozenset(e.strip().lower() for e in listed if e.strip())

    def is_admin(self, email: str | None) -> bool:
        """Whether `email` is the configured admin address."""
        return bool(email and self.admin_email and email.strip().lower() == self.admin_email.strip().lower())

    def has_access(self, email: str | None) -> bool:
        """Whether a signed-in `email` may use this install (spec 006, behaviour 4)."""
        return bool(email) and (email or "").strip().lower() in self.access_emails

    @property
    def migration_url(self) -> str:
        return self.migration_database_url or self.database_url

    @property
    def docs_enabled(self) -> bool:
        """Whether the API docs are served: `api_docs`, or on outside prod when unset."""
        return self.api_docs if self.api_docs is not None else self.env != "prod"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def llm_configured(self) -> bool:
        """Spec 039: the gateway is on when a base URL and a model are set."""
        return bool(self.llm_base_url and self.llm_model)

    @property
    def llm_chat_url(self) -> str:
        """The chat completions URL; `None`-safe: callers check `llm_configured` first."""
        if not self.llm_base_url:
            raise ValueError("SAHIFA_LLM_BASE_URL is not set")
        return f"{self.llm_base_url.rstrip('/')}/chat/completions"


def connection_env() -> dict[str, str]:
    """Every `SAHIFA_CONN_<NAME>` variable, keyed by the variable name, empty ones skipped."""
    return {k: v for k, v in os.environ.items() if k.startswith(CONNECTION_PREFIX) and v.strip()}


def _with_password(url: str, password: str) -> str:
    """The URL with `password` as its password; SQLAlchemy percent-encodes it when rendering."""
    return make_url(url).set(password=password).render_as_string(hide_password=False)


def _placeholder_password(url: str) -> bool:
    try:
        password = urlsplit(url).password
    except ValueError:
        return True
    return not password or password.lower() in PLACEHOLDER_PASSWORDS or len(password) < 12


def _placeholder_secret(value: str | None, minimum: int) -> bool:
    """True for an empty, short or change-me style secret."""
    text = (value or "").strip()
    lowered = text.lower()
    return (
        len(text) < minimum
        or lowered in PLACEHOLDER_PASSWORDS
        or any(word in lowered for word in ("change-me", "changeme", "change_me", "placeholder"))
    )


def _oidc_problems(settings: Settings) -> list[str]:
    """Settings the OIDC sign-in needs in prod (spec 006)."""
    problems: list[str] = []
    url = urlsplit(settings.public_url or "")
    if url.scheme != "https" or not url.netloc or url.path not in ("", "/"):
        problems.append("SAHIFA_PUBLIC_URL (an https origin without a path)")
    if not (settings.oidc_issuer or "").startswith("https://"):
        problems.append("SAHIFA_OIDC_ISSUER (the realm's https URL)")
    secret = settings.oidc_client_secret.get_secret_value() if settings.oidc_client_secret else None
    if _placeholder_secret(secret, CLIENT_SECRET_MIN):
        problems.append("SAHIFA_OIDC_CLIENT_SECRET (missing, short or placeholder)")
    session = settings.session_secret.get_secret_value() if settings.session_secret else None
    if _placeholder_secret(session, SESSION_SECRET_MIN):
        problems.append(f"SAHIFA_SESSION_SECRET (missing, placeholder or under {SESSION_SECRET_MIN} chars)")
    if "@" not in (settings.admin_email or ""):
        problems.append("SAHIFA_ADMIN_EMAIL (the address that gets access)")
    return problems


def _auth_problems(settings: Settings) -> list[str]:
    """How prod keeps strangers out: the OIDC sign-in, or basic auth at the proxy (spec 006)."""
    mode = settings.resolved_auth_mode
    if mode == "dev":
        return ["SAHIFA_AUTH_MODE (dev is not allowed in prod: use oidc, or proxy behind basic auth)"]
    if mode == "proxy":
        if settings.access_gate not in ACCESS_GATES:
            return ["SAHIFA_ACCESS_GATE (proxy mode needs basic-auth-at-proxy, set once basic auth is on)"]
        return []
    problems = _oidc_problems(settings)
    if problems and settings.auth_mode is None:
        problems.append("SAHIFA_ACCESS_GATE (or, without sign-in, basic-auth-at-proxy once basic auth is on)")
    return problems


def prod_problems(settings: Settings) -> list[str]:
    """Reasons the settings are unsafe for production; empty when they are fine."""
    if settings.env != "prod":
        return []
    problems = []
    if _placeholder_password(settings.database_url):
        problems.append("SAHIFA_DATABASE_URL (missing, short or placeholder password)")
    if settings.migration_database_url and _placeholder_password(settings.migration_database_url):
        problems.append("SAHIFA_MIGRATION_DATABASE_URL (missing, short or placeholder password)")
    problems += _auth_problems(settings)
    problems += _llm_problems(settings)
    for name, url in connection_env().items():
        if url.startswith(("postgres://", "postgresql://")) and _placeholder_password(url):
            problems.append(f"{name} (missing, short or placeholder password)")
        problems += _s3_problems(name, url)
    if settings.uploads_s3:
        problems += _uploads_s3_problems(settings.uploads_s3)
    if settings.backup_s3:
        problems += _uploads_s3_problems(settings.backup_s3, name="SAHIFA_BACKUP_S3")
    if settings.backup_target:
        key = settings.backup_key.get_secret_value() if settings.backup_key else None
        if key is None or _placeholder_secret(key, BACKUP_KEY_MIN):
            problems.append("SAHIFA_BACKUP_KEY (missing, short or placeholder passphrase)")
    problems += _ops_problems(settings)
    return problems


def _ops_problems(settings: Settings) -> list[str]:
    """Spec 052: the ops webhook's signing secret, when set in prod, must not be a placeholder."""
    secret = settings.ops_secret.get_secret_value() if settings.ops_secret else None
    if secret is not None and _placeholder_secret(secret, OPS_SECRET_MIN):
        return [f"SAHIFA_OPS_SECRET (missing, placeholder or under {OPS_SECRET_MIN} chars)"]
    return []


def _uploads_s3_problems(url: str, name: str = "SAHIFA_UPLOADS_S3") -> list[str]:
    """Spec 049: the upload bucket set in prod must be usable, with a real secret key.
    Spec 051: the same for the backup bucket, whose setting is named by `name`."""
    from sahifa_core.connectors.remote import DEFAULT_CREDENTIALS
    from sahifa_core.connectors.remote import parse as parse_remote
    from sahifa_core.errors import UsageError

    try:
        access = parse_remote(url).access
    except UsageError as e:
        return [f"{name} ({e})"]
    if access is None or access.key_id is None or access.secret is None:
        return [f"{name} (needs S3 credentials: <PREFIX>_ACCESS_KEY_ID and _SECRET_ACCESS_KEY)"]
    if _placeholder_secret(access.secret, S3_SECRET_MIN):
        prefix = dict(parse_qsl(urlsplit(url).query)).get("credentials", DEFAULT_CREDENTIALS)
        return [f"{prefix}_SECRET_ACCESS_KEY of {name} (short or placeholder)"]
    return []


def _llm_problems(settings: Settings) -> list[str]:
    """Spec 039: an LLM endpoint set in prod must be usable and must not carry a placeholder key."""
    problems: list[str] = []
    if settings.llm_base_url and not settings.llm_model:
        problems.append("SAHIFA_LLM_MODEL (missing while SAHIFA_LLM_BASE_URL is set)")
    key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
    if settings.llm_configured and key is not None and _placeholder_secret(key, 1):
        problems.append("SAHIFA_LLM_API_KEY (placeholder)")
    return problems


def _s3_problems(name: str, url: str) -> list[str]:
    """An S3 source (spec 032, 057) whose secret key is a placeholder. A source that cannot be read
    at all is not a reason to refuse the start: its connection test says what is wrong."""
    if not url.startswith(("s3://", "iceberg:", "delta:")):
        return []  # before the import: most installs have no such source
    from sahifa_core.connectors.remote import DEFAULT_CREDENTIALS
    from sahifa_core.connectors.remote import parse as parse_remote
    from sahifa_core.errors import UsageError

    try:
        access = parse_remote(url).access
    except UsageError:
        return []
    if access is None or access.secret is None or not _placeholder_secret(access.secret, S3_SECRET_MIN):
        return []
    prefix = dict(parse_qsl(urlsplit(url).query)).get("credentials", DEFAULT_CREDENTIALS)
    return [f"{prefix}_SECRET_ACCESS_KEY of {name} (short or placeholder)"]


@lru_cache
def get_settings() -> Settings:
    return Settings()

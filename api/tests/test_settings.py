from __future__ import annotations

import pytest
from pydantic import ValidationError

from sahifa.settings import Settings, prod_problems

STRONG = "postgresql+psycopg://sahifa:3f9a1c0d8e7b6a5f4e3d2c1b@db:5432/sahifa"


def test_dev_has_no_problems() -> None:
    assert prod_problems(Settings(env="dev")) == []


def test_prod_refuses_placeholder_password() -> None:
    problems = prod_problems(
        Settings(
            env="prod",
            database_url="postgresql+psycopg://sahifa:sahifa@db/sahifa",
            access_gate="basic-auth-at-proxy",
        )
    )
    assert any("SAHIFA_DATABASE_URL" in p for p in problems)


def test_prod_needs_access_gate() -> None:
    assert any("SAHIFA_ACCESS_GATE" in p for p in prod_problems(Settings(env="prod", database_url=STRONG)))


def test_prod_refuses_placeholder_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAHIFA_CONN_SHOP", "postgresql://reader:secret@db/shop")
    problems = prod_problems(Settings(env="prod", database_url=STRONG, access_gate="basic-auth-at-proxy"))
    assert problems == ["SAHIFA_CONN_SHOP (missing, short or placeholder password)"]


def test_prod_refuses_placeholder_s3_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAHIFA_CONN_LAKE", "s3://lake/raw/?credentials=LAKE")
    monkeypatch.setenv("LAKE_ACCESS_KEY_ID", "AKIAEXAMPLEKEY")
    monkeypatch.setenv("LAKE_SECRET_ACCESS_KEY", "changeme")
    ok = Settings(env="prod", database_url=STRONG, access_gate="basic-auth-at-proxy")
    assert prod_problems(ok) == ["LAKE_SECRET_ACCESS_KEY of SAHIFA_CONN_LAKE (short or placeholder)"]
    monkeypatch.setenv("LAKE_SECRET_ACCESS_KEY", "long-" * 5)  # made up, and long enough
    assert prod_problems(ok) == []
    # A Delta table on S3 is held to the same rule (spec 057).
    monkeypatch.delenv("SAHIFA_CONN_LAKE")
    monkeypatch.setenv("SAHIFA_CONN_ORDERS", "delta:s3://lake/warehouse/orders?credentials=LAKE")
    monkeypatch.setenv("LAKE_SECRET_ACCESS_KEY", "changeme")
    assert prod_problems(ok) == ["LAKE_SECRET_ACCESS_KEY of SAHIFA_CONN_ORDERS (short or placeholder)"]


def test_prod_accepts_public_and_unreadable_s3_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SAHIFA_CONN_OPEN", "s3://open-data/files/")
    monkeypatch.setenv("SAHIFA_CONN_ODD", "s3://lake/raw/?credentials=MISSING")
    monkeypatch.setenv("SAHIFA_CONN_TABLE", "iceberg:/sources/warehouse/orders")
    ok = Settings(env="prod", database_url=STRONG, access_gate="basic-auth-at-proxy")
    assert prod_problems(ok) == []


def test_prod_ok() -> None:
    assert prod_problems(Settings(env="prod", database_url=STRONG, access_gate="basic-auth-at-proxy")) == []


OIDC = {
    "public_url": "https://sahifa.example.org",
    "oidc_issuer": "https://kc.example.org/realms/sahifa",
    "oidc_client_secret": "9c1f0e7d6b5a4c3b2a1f0e9d8c7b6a5f",
    "session_secret": "4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d9c8b7a6f5e",
    "admin_email": "owner@example.org",
}


def test_auth_mode_defaults() -> None:
    """dev outside prod; in prod oidc, or proxy when the basic-auth gate is declared."""
    assert Settings(env="dev").resolved_auth_mode == "dev"
    assert Settings(env="prod").resolved_auth_mode == "oidc"
    assert Settings(env="prod", access_gate="basic-auth-at-proxy").resolved_auth_mode == "proxy"
    assert (
        Settings(env="prod", auth_mode="oidc", access_gate="basic-auth-at-proxy").resolved_auth_mode == "oidc"
    )


def test_prod_oidc_ok() -> None:
    assert prod_problems(Settings(env="prod", database_url=STRONG, **OIDC)) == []
    assert prod_problems(Settings(env="prod", database_url=STRONG, auth_mode="oidc", **OIDC)) == []


def test_prod_refuses_dev_mode() -> None:
    problems = prod_problems(
        Settings(env="prod", database_url=STRONG, auth_mode="dev", access_gate="basic-auth-at-proxy")
    )
    assert problems == ["SAHIFA_AUTH_MODE (dev is not allowed in prod: use oidc, or proxy behind basic auth)"]


def test_prod_proxy_needs_the_gate() -> None:
    problems = prod_problems(Settings(env="prod", database_url=STRONG, auth_mode="proxy"))
    assert len(problems) == 1 and problems[0].startswith("SAHIFA_ACCESS_GATE")
    explicit = Settings(env="prod", database_url=STRONG, auth_mode="proxy", access_gate="basic-auth-at-proxy")
    assert prod_problems(explicit) == []


@pytest.mark.parametrize(
    ("field", "value", "named"),
    [
        ("public_url", None, "SAHIFA_PUBLIC_URL"),
        ("public_url", "http://sahifa.example.org", "SAHIFA_PUBLIC_URL"),
        ("public_url", "https://sahifa.example.org/app", "SAHIFA_PUBLIC_URL"),
        ("oidc_issuer", None, "SAHIFA_OIDC_ISSUER"),
        ("oidc_issuer", "http://kc.example.org/realms/sahifa", "SAHIFA_OIDC_ISSUER"),
        ("oidc_client_secret", None, "SAHIFA_OIDC_CLIENT_SECRET"),
        ("oidc_client_secret", "change-me-change-me-change-me", "SAHIFA_OIDC_CLIENT_SECRET"),
        ("session_secret", None, "SAHIFA_SESSION_SECRET"),
        ("session_secret", "too-short-0123456789", "SAHIFA_SESSION_SECRET"),
        ("session_secret", "placeholder-placeholder-placeholder-x", "SAHIFA_SESSION_SECRET"),
        ("admin_email", None, "SAHIFA_ADMIN_EMAIL"),
        ("admin_email", "", "SAHIFA_ADMIN_EMAIL"),
    ],
)
def test_prod_oidc_refuses_missing_or_placeholder(field: str, value: str | None, named: str) -> None:
    settings = Settings(env="prod", database_url=STRONG, auth_mode="oidc", **(OIDC | {field: value}))
    problems = prod_problems(settings)
    assert [p for p in problems if p.startswith(named)], problems
    assert len(problems) == 1


def test_prod_default_oidc_names_the_basic_auth_alternative() -> None:
    problems = prod_problems(Settings(env="prod", database_url=STRONG))
    assert any(p.startswith("SAHIFA_OIDC_ISSUER") for p in problems)
    assert any(p.startswith("SAHIFA_ACCESS_GATE") for p in problems)


def test_access_follows_admin_and_allowed_emails() -> None:
    s = Settings(admin_email="Owner@Example.org", allowed_emails=" ana@example.org, ,BO@example.org ")
    assert s.access_emails == {"owner@example.org", "ana@example.org", "bo@example.org"}
    assert s.has_access("OWNER@example.org") and s.has_access("bo@example.org")
    assert not s.has_access("eve@example.org") and not s.has_access(None) and not s.has_access("")
    assert s.is_admin("owner@example.org") and not s.is_admin("ana@example.org")
    assert not Settings().has_access("owner@example.org")


def test_durations_and_methods() -> None:
    from datetime import timedelta

    s = Settings(session_idle="30m", session_absolute="7d", sign_in_methods="passkey, google,passkey")
    assert s.session_idle == timedelta(minutes=30) and s.session_absolute == timedelta(days=7)
    assert s.enabled_sign_in_methods == ("passkey", "google")
    with pytest.raises(ValueError, match="sign_in_methods"):
        Settings(sign_in_methods="password")


def test_empty_variables_are_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """A .env file with `SAHIFA_AUTH_MODE=` and empty OIDC rows behaves as if they were absent."""
    for name in ("AUTH_MODE", "OIDC_ISSUER", "OIDC_CLIENT_SECRET", "SESSION_SECRET", "ADMIN_EMAIL"):
        monkeypatch.setenv(f"SAHIFA_{name}", "")
    s = Settings(env="prod", database_url=STRONG, access_gate="basic-auth-at-proxy")
    assert s.auth_mode is None and s.oidc_issuer is None and s.session_secret is None
    assert s.resolved_auth_mode == "proxy" and prod_problems(s) == []


def test_scan_workers_reach_the_core(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    """`SAHIFA_SCAN_WORKERS` sets the core's parallel sessions (spec 013)."""
    import uuid

    import sahifa_core.scan as core_scan

    from sahifa.services import scans

    seen = {}

    class Report:
        def model_dump(self, mode: str) -> dict[str, object]:
            return {}

    def fake_run_scan(source: object, options: core_scan.ScanOptions, **_: object) -> Report:
        seen["workers"] = options.workers
        return Report()

    monkeypatch.setattr(core_scan, "run_scan", fake_run_scan)
    monkeypatch.setenv("SAHIFA_SCAN_WORKERS", "3")
    scans._execute("postgresql://x/y", None, uuid.uuid4(), 100, Settings())
    assert seen == {"workers": 3}
    assert Settings().scan_workers == 3
    monkeypatch.delenv("SAHIFA_SCAN_WORKERS")
    assert Settings().scan_workers == 2
    with pytest.raises(ValueError):
        Settings(scan_workers=0)


def test_database_password_is_encoded_into_the_url() -> None:
    """Spec 048: SAHIFA_DATABASE_PASSWORD replaces the password of SAHIFA_DATABASE_URL, and
    SQLAlchemy percent-encodes it, so a Helm Secret value with @ or / still parses."""
    from sqlalchemy.engine import make_url

    pw = "a@b/c%d#e"
    settings = Settings(
        database_url="postgresql+psycopg://sahifa@db:5432/sahifa",
        database_password=pw,
    )
    url = make_url(settings.database_url)
    assert url.password == pw
    assert url.username == "sahifa"
    assert url.host == "db"
    assert url.database == "sahifa"
    assert pw not in settings.database_url
    assert make_url(settings.migration_url).password == pw


def test_blank_database_password_is_unset() -> None:
    from sqlalchemy.engine import make_url

    settings = Settings(
        database_url="postgresql+psycopg://sahifa@db:5432/sahifa",
        database_password="   ",
    )
    assert settings.database_password is None
    assert make_url(settings.database_url).password is None


def test_prod_judges_the_database_password_it_puts_into_the_url() -> None:
    ok = Settings(
        env="prod",
        database_url="postgresql+psycopg://sahifa:***@db:5432/sahifa",
        database_password="aaaaaaaaaaaa",
        access_gate="basic-auth-at-proxy",
    )
    assert prod_problems(ok) == []
    weak = Settings(
        env="prod",
        database_url="postgresql+psycopg://sahifa@db:5432/sahifa",
        database_password="short",
        access_gate="basic-auth-at-proxy",
    )
    assert any("SAHIFA_DATABASE_URL" in p for p in prod_problems(weak))


def test_uploads_s3_must_be_a_signed_location(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAHIFA_UPLOADS_ACCESS_KEY_ID", "AKIASAHIFATESTKEY")
    monkeypatch.setenv("SAHIFA_UPLOADS_SECRET_ACCESS_KEY", "a-real-looking-secret-value")
    url = "s3://lake/uploads?credentials=SAHIFA_UPLOADS"
    assert Settings(uploads_s3=url).uploads_s3 == url
    assert Settings(uploads_s3="  ").uploads_s3 == ""
    with pytest.raises(ValidationError):
        Settings(uploads_s3="https://s3.example.org/uploads")
    with pytest.raises(ValidationError):
        Settings(uploads_s3="s3://lake/uploads?credentials=SAHIFA_UPLOADS&bogus=1")
    with pytest.raises(ValidationError):
        Settings(uploads_s3="s3://lake/uploads/*.csv?credentials=SAHIFA_UPLOADS")
    monkeypatch.delenv("SAHIFA_UPLOADS_SECRET_ACCESS_KEY")
    with pytest.raises(ValidationError):
        Settings(uploads_s3=url)


def test_prod_refuses_placeholder_uploads_s3_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAHIFA_UPLOADS_ACCESS_KEY_ID", "AKIASAHIFATESTKEY")
    monkeypatch.setenv("SAHIFA_UPLOADS_SECRET_ACCESS_KEY", "changeme")
    url = "s3://lake/uploads?credentials=SAHIFA_UPLOADS"
    settings = Settings(env="prod", database_url=STRONG, access_gate="basic-auth-at-proxy", uploads_s3=url)
    assert prod_problems(settings) == [
        "SAHIFA_UPLOADS_SECRET_ACCESS_KEY of SAHIFA_UPLOADS_S3 (short or placeholder)"
    ]
    monkeypatch.setenv("SAHIFA_UPLOADS_SECRET_ACCESS_KEY", "a-real-looking-secret-value")
    good = Settings(env="prod", database_url=STRONG, access_gate="basic-auth-at-proxy", uploads_s3=url)
    assert prod_problems(good) == []


def test_ops_webhook_and_uptime_defaults() -> None:
    s = Settings()
    assert (s.ops_webhook, s.ops_secret, s.uptime_interval_minutes, s.uptime_failures, s.error_keep) == (
        None,
        None,
        5,
        3,
        200,
    )
    assert Settings(ops_webhook="https://hooks.example.org/ops").ops_webhook == (
        "https://hooks.example.org/ops"
    )
    assert Settings(ops_webhook="  ").ops_webhook is None
    for bad in (
        "not-a-url",
        "ftp://hooks.example.org/ops",
        "http://127.0.0.1:9000/ops",
        "http://localhost/ops",
        "https://user:pw@hooks.example.org/ops",
    ):
        with pytest.raises(ValidationError, match="SAHIFA_OPS_WEBHOOK"):
            Settings(ops_webhook=bad)
    with pytest.raises(ValidationError):
        Settings(uptime_failures=0)
    with pytest.raises(ValidationError):
        Settings(uptime_interval_minutes=0)
    with pytest.raises(ValidationError):
        Settings(error_keep=1)


def test_prod_refuses_placeholder_ops_secret() -> None:
    base = {"env": "prod", "database_url": STRONG, "access_gate": "basic-auth-at-proxy"}
    bad = Settings(**base, ops_secret="changeme")
    assert prod_problems(bad) == ["SAHIFA_OPS_SECRET (missing, placeholder or under 16 chars)"]
    short = Settings(**base, ops_secret="short-one")
    assert any("SAHIFA_OPS_SECRET" in p for p in prod_problems(short))
    good = Settings(**base, ops_secret="ops" + "-signing-" + "0123456789abcdef")
    assert prod_problems(good) == []


def test_backup_settings_default_to_off() -> None:
    settings = Settings(database_url=STRONG)
    assert settings.backup_target == ""
    assert settings.backup_key is None
    assert settings.backup_keep == 14
    assert settings.backup_s3 == "" and settings.backup_dir == ""


def test_backup_takes_one_target_only(monkeypatch: pytest.MonkeyPatch) -> None:
    # The credentials let the s3 field validator pass, so only the model validator can fail.
    monkeypatch.setenv("BACKUPS_ACCESS_KEY_ID", "k7x2q")
    monkeypatch.setenv("BACKUPS_SECRET_ACCESS_KEY", "v9m4p")
    with pytest.raises(ValidationError, match="set one backup target, not both"):
        Settings(database_url=STRONG, backup_dir="/backup", backup_s3="s3://lake/backups?credentials=BACKUPS")
    assert Settings(database_url=STRONG, backup_dir=" /backup ").backup_dir == "/backup"


def test_backup_key_needs_sixteen_characters() -> None:
    short = "fifteen-chars-x"
    with pytest.raises(ValidationError):
        Settings(database_url=STRONG, backup_dir="/backup", backup_key=short)
    settings = Settings(database_url=STRONG, backup_dir="/backup", backup_key="a passphrase of plenty")
    assert settings.backup_target == "/backup"
    assert settings.backup_key is not None


def test_backup_s3_must_be_a_signed_location(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKUPS_ACCESS_KEY_ID", "AKIASAHIFATESTKEY")
    monkeypatch.setenv("BACKUPS_SECRET_ACCESS_KEY", "a-real-looking-secret-value")
    url = "s3://lake/backups?credentials=BACKUPS"
    settings = Settings(backup_s3=url, backup_key="a passphrase of plenty")
    assert settings.backup_s3 == url
    assert settings.backup_target == url
    assert Settings(backup_s3="   ").backup_s3 == ""
    with pytest.raises(ValidationError):
        Settings(backup_s3="https://s3.example.org/backups")
    with pytest.raises(ValidationError):
        Settings(backup_s3="s3://lake/backups/*.enc?credentials=BACKUPS")
    with pytest.raises(ValidationError):
        Settings(backup_s3="s3://lake/backups?credentials=BACKUPS&bogus=1")
    monkeypatch.delenv("BACKUPS_SECRET_ACCESS_KEY")
    with pytest.raises(ValidationError):
        Settings(backup_s3=url)


def test_prod_refuses_backup_key_problems(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKUPS_ACCESS_KEY_ID", "AKIASAHIFATESTKEY")
    monkeypatch.setenv("BACKUPS_SECRET_ACCESS_KEY", "changeme")
    url = "s3://lake/backups?credentials=BACKUPS"
    settings = Settings(
        env="prod",
        database_url=STRONG,
        access_gate="basic-auth-at-proxy",
        backup_s3=url,
        backup_key="changeme-changeme",
    )
    assert prod_problems(settings) == [
        "BACKUPS_SECRET_ACCESS_KEY of SAHIFA_BACKUP_S3 (short or placeholder)",
        "SAHIFA_BACKUP_KEY (missing, short or placeholder passphrase)",
    ]
    monkeypatch.setenv("BACKUPS_SECRET_ACCESS_KEY", "a-real-looking-secret-value")
    good = Settings(
        env="prod",
        database_url=STRONG,
        access_gate="basic-auth-at-proxy",
        backup_s3=url,
        backup_key="a passphrase of plenty",
    )
    assert prod_problems(good) == []
    no_key = Settings(
        env="prod", database_url=STRONG, access_gate="basic-auth-at-proxy", backup_dir="/backup"
    )
    assert prod_problems(no_key) == ["SAHIFA_BACKUP_KEY (missing, short or placeholder passphrase)"]

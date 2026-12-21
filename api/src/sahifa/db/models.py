"""Tables of migrations 0001 (spec 004), 0002 (spec 006), 0003 (spec 007), 0004 (spec 008), 0005
(spec 009), 0006 (spec 010), 0007 (spec 011), 0008 (spec 016), 0009 (spec 018) and 0010 (spec 020).

Every workspace-owned table carries `workspace_id` under row-level security (spec 016). On all but
`connections` a database trigger fills it from the parent row, so the ORM never sets it there.

Procrastinate's own tables (migration 0004) are not mapped here; Alembic ignores them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    FetchedValue,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from . import Base

CONNECTION_KINDS = ("postgres", "duckdb", "upload")
SCAN_STATUSES = ("queued", "running", "succeeded", "failed")
SCAN_TRIGGERS = ("manual", "schedule")
SCHEDULE_OUTCOMES = ("queued", "skipped_running", "failed_to_queue", "invalid_schedule")
SIGN_IN_METHODS = ("google", "github", "passkey")
ROLES = ("viewer", "editor", "admin")
ASSET_KINDS = ("table", "view", "file")
CHECK_KINDS = ("rule", "baseline", "manual")
CHECK_ORIGINS = ("generated", "manual", "suggested", "declared")
CHECK_STATUSES = ("proposed", "active", "locked", "retired")
CHECK_ACTIONS = (
    "created",
    "regenerated",
    "approve",
    "reject",
    "lock",
    "unlock",
    "retire",
    "restore",
    # A data contract was imported (spec 033).
    "imported",
    # A person changed a custom check (spec 034).
    "edited",
)
FINDING_STATUSES = ("open", "acknowledged", "resolved", "muted")
# Alert channels and their outbox (spec 035).
ALERT_KINDS = ("email", "webhook")
# What triggers an alert: a finding opened or reopened, or the store's score dropping beyond its interval.
ALERT_EVENTS = ("finding_opened", "finding_reopened", "score_drop")
ALERT_STATUSES = ("pending", "sent", "failed")
# Error events (spec 052): an unexpected error in a request, or a job task that raised.
ERROR_SOURCES = ("api", "job")
# The scanner's actions (past tense), then people's (imperative), as for check events.
FINDING_ACTIONS = (
    "opened",
    "recurred",
    "auto_resolved",
    "reopened",
    "unmuted",
    "acknowledge",
    "resolve",
    "mute",
    "unmute",
    "reopen",
)
NOTE_MAX = 1000
# The LLM gateway's ledger (spec 039): what an OpenAI-compatible endpoint answered, in tokens.
LLM_STATUSES = ("ok", "error")
# Where a column lineage edge was read (spec 044): view SQL, dbt model SQL, OpenLineage.
LINEAGE_SOURCES = ("view", "dbt", "openlineage")


class Connection(Base):
    __tablename__ = "connections"
    __table_args__ = (CheckConstraint(f"kind IN {CONNECTION_KINDS}", name="ck_connections_kind"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_connections_workspace_id"), index=True
    )
    name: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[str] = mapped_column(String(20))
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    secret_ref: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Scan(Base):
    __tablename__ = "scans"
    __table_args__ = (
        CheckConstraint(f"status IN {SCAN_STATUSES}", name="ck_scans_status"),
        CheckConstraint(f"trigger IN {SCAN_TRIGGERS}", name="ck_scans_trigger"),
        Index("ix_scans_created", text("created_at DESC"), "id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_scans_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("connections.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20), server_default="queued")
    sample_rows: Mapped[int] = mapped_column(Integer)
    options: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    score: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    finding_counts: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    assets_count: Mapped[int | None] = mapped_column(Integer)
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    report_version: Mapped[int | None] = mapped_column(Integer)
    # The Procrastinate job that runs the scan in queue mode (spec 008); no foreign key, since
    # Procrastinate owns its table and may delete finished jobs.
    job_id: Mapped[int | None] = mapped_column(BigInteger)
    # Who started it: a person (`manual`) or the connection's schedule (spec 010).
    trigger: Mapped[str] = mapped_column(String(20), server_default="manual")
    # The process that ran it: `<commit>@<node>` of the worker, `api@<node>` inline (spec 050).
    worker: Mapped[str | None] = mapped_column(Text)


class ScanSchedule(Base):
    """A connection's schedule (spec 010): a 5-field cron read in an IANA time zone.

    `next_run_at` (UTC) is null while the schedule is disabled. `version` grows by one on every
    save by a person; the due-schedule job only moves `next_run_at` and the `last_*` columns."""

    __tablename__ = "scan_schedules"
    __table_args__ = (
        UniqueConstraint("connection_id", name="uq_scan_schedules_connection_id"),
        CheckConstraint(f"last_outcome IN {SCHEDULE_OUTCOMES}", name="ck_scan_schedules_last_outcome"),
        Index("ix_scan_schedules_enabled_next_run_at", "enabled", "next_run_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_scan_schedules_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("connections.id", ondelete="CASCADE"))
    cron: Mapped[str] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(Text, server_default="UTC")
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    # Null: the `SAHIFA_SAMPLE_ROWS` default at the time of each run.
    sample_rows: Mapped[int | None] = mapped_column(Integer)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_scan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scans.id", ondelete="SET NULL"))
    last_outcome: Mapped[str | None] = mapped_column(String(20))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Who saved it last: the email, `dev` or `proxy` (spec 007's actor).
    updated_by: Mapped[str] = mapped_column(Text)


class FindingOccurrence(Base):
    """One failing check in one scan, with its evidence (spec 004's per-scan findings, renamed by
    spec 009). `finding_id` links it to the finding across scans; null before migration 0005."""

    __tablename__ = "finding_occurrences"
    __table_args__ = (
        Index("ix_finding_occurrences_scan_severity", "scan_id", "severity"),
        Index("ix_finding_occurrences_check_type", "check_type"),
        Index("ix_finding_occurrences_finding_scan", "finding_id", "scan_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_finding_occurrences_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    scan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scans.id", ondelete="CASCADE"))
    finding_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("findings.id", ondelete="SET NULL"))
    check_type: Mapped[str] = mapped_column(String(100))
    asset: Mapped[str] = mapped_column(Text)
    column_name: Mapped[str | None] = mapped_column(Text)
    dimension: Mapped[str] = mapped_column(String(30))
    severity: Mapped[str] = mapped_column(String(20))
    evaluated: Mapped[int] = mapped_column(BigInteger)
    failed: Mapped[int] = mapped_column(BigInteger)
    ratio: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    summary: Mapped[str] = mapped_column(Text)
    next_step: Mapped[str] = mapped_column(Text)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))


class User(Base):
    """A person who signed in through the realm (spec 006): one identity (issuer, subject).

    Access comes from `memberships` (spec 016); the org admin is `SAHIFA_ADMIN_EMAIL`, read at
    each request.
    """

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("issuer", "subject", name="uq_users_issuer_subject"),
        CheckConstraint("email = lower(email)", name="ck_users_email_lower"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(Text, unique=True)
    display_name: Mapped[str] = mapped_column(Text)
    issuer: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_login_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuthSession(Base):
    """A signed-in browser (spec 006); the cookie holds a token, the table only its HMAC."""

    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint(f"sign_in_method IN {SIGN_IN_METHODS}", name="ck_sessions_sign_in_method"),
        Index("ix_sessions_user_id", "user_id"),
        Index("ix_sessions_idp_sid", "idp_sid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    id_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    sign_in_method: Mapped[str] = mapped_column(String(20))
    idp_sid: Mapped[str | None] = mapped_column(Text)
    id_token: Mapped[str | None] = mapped_column(Text)
    ip_address: Mapped[str | None] = mapped_column(INET)
    user_agent: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginFlow(Base):
    """A sign-in between `/api/auth/login` and the callback (10 minutes, single use)."""

    __tablename__ = "login_flows"

    id_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    state: Mapped[str] = mapped_column(Text)
    nonce: Mapped[str] = mapped_column(Text)
    code_verifier: Mapped[str] = mapped_column(Text)
    method: Mapped[str] = mapped_column(String(20))
    next_path: Mapped[str] = mapped_column("next", Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Asset(Base):
    """A table, view or file set of a connection, as the latest scan saw it (spec 007)."""

    __tablename__ = "assets"
    __table_args__ = (
        UniqueConstraint("connection_id", "namespace", "name", name="uq_assets_connection_namespace_name"),
        CheckConstraint(f"kind IN {ASSET_KINDS}", name="ck_assets_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_assets_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("connections.id", ondelete="CASCADE"))
    namespace: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20))
    row_count: Mapped[int | None] = mapped_column(BigInteger)
    last_scan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scans.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def label(self) -> str:
        """`namespace.name`, or the name alone; the core's `AssetRef.label`."""
        from sahifa_core.models import label_of

        return label_of(self.namespace, self.name)


class AssetColumn(Base):
    """A column of an asset; each scan replaces the asset's set."""

    __tablename__ = "columns"

    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_columns_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    position: Mapped[int] = mapped_column(Integer)
    physical_type: Mapped[str] = mapped_column(Text)
    logical_type: Mapped[str] = mapped_column(Text)
    semantic_type: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)


class Check(Base):
    """A check of an asset with its lifecycle status (ADR-0005); `key` is the core's `CheckSpec.id`.

    `version` grows by one on every change, by a person or the scanner, and guards both
    against lost updates."""

    __tablename__ = "checks"
    __table_args__ = (
        UniqueConstraint("asset_id", "key", name="uq_checks_asset_key"),
        CheckConstraint(f"status IN {CHECK_STATUSES}", name="ck_checks_status"),
        CheckConstraint(f"kind IN {CHECK_KINDS}", name="ck_checks_kind"),
        CheckConstraint(f"origin IN {CHECK_ORIGINS}", name="ck_checks_origin"),
        Index("ix_checks_asset_status", "asset_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_checks_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String(100))
    column_name: Mapped[str | None] = mapped_column(Text)
    columns: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    dimension: Mapped[str] = mapped_column(String(30))
    severity: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(20))
    origin: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))
    max_fail_ratio: Mapped[float] = mapped_column(Float, server_default=text("0"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    last_scan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scans.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CheckEvent(Base):
    """One change of a check: created or regenerated by the scanner (no user), or a person's action.

    Rows are only ever inserted; `actor` keeps who it was after the user is deleted."""

    __tablename__ = "check_events"
    __table_args__ = (
        CheckConstraint(f"action IN {CHECK_ACTIONS}", name="ck_check_events_action"),
        Index("ix_check_events_check_at", "check_id", "at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_check_events_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    check_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("checks.id", ondelete="CASCADE"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # Who, as text that outlives the user row: the email at the time, `scanner`, `dev` or `proxy`.
    actor: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(20))
    from_status: Mapped[str | None] = mapped_column(String(20))
    to_status: Mapped[str] = mapped_column(String(20))
    params_before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    params_after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class Finding(Base):
    """A failing check across scans (spec 009): at most one per check that is not resolved.

    `version` grows by one on every change, by a person or the scanner, like a check's."""

    __tablename__ = "findings"
    __table_args__ = (
        CheckConstraint(f"status IN {FINDING_STATUSES}", name="ck_findings_status"),
        Index(
            "uq_findings_check_unresolved",
            "check_id",
            unique=True,
            postgresql_where=text("status <> 'resolved'"),
        ),
        Index("ix_findings_check_id", "check_id"),
        Index("ix_findings_status_severity", "status", "severity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_findings_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    check_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("checks.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20))
    severity: Mapped[str] = mapped_column(String(20))
    occurrences: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    first_scan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scans.id", ondelete="SET NULL"))
    last_scan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scans.id", ondelete="SET NULL"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_scan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scans.id", ondelete="SET NULL"))
    muted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FindingEvent(Base):
    """One change of a finding: by the scanner (no user) or a person's action, with a note.

    Rows are only ever inserted; `actor` keeps who it was after the user is deleted."""

    __tablename__ = "finding_events"
    __table_args__ = (
        CheckConstraint(f"action IN {FINDING_ACTIONS}", name="ck_finding_events_action"),
        CheckConstraint(f"char_length(note) <= {NOTE_MAX}", name="ck_finding_events_note_length"),
        Index("ix_finding_events_finding_at", "finding_id", "at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_finding_events_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    finding_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("findings.id", ondelete="CASCADE"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # Who, as text that outlives the user row: the email at the time, `scanner`, `dev` or `proxy`.
    actor: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(20))
    from_status: Mapped[str | None] = mapped_column(String(20))
    to_status: Mapped[str] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(Text)


class ScoreRecord(Base):
    """A scan's score at one level (spec 011): the store (`asset_id` null) or one table.

    One row per level rather than per dimension: the history reads whole points, and a
    1,000-table scan writes 1,001 rows instead of seven times that. `connection_id` and
    `measured_at` (the scan's `finished_at`) are copied from the scan so that a history is one
    index range."""

    __tablename__ = "scores"
    __table_args__ = (
        Index("uq_scores_scan_store", "scan_id", unique=True, postgresql_where=text("asset_id IS NULL")),
        Index(
            "uq_scores_scan_asset",
            "scan_id",
            "asset_id",
            unique=True,
            postgresql_where=text("asset_id IS NOT NULL"),
        ),
        Index(
            "ix_scores_store_history",
            "connection_id",
            text("measured_at DESC"),
            postgresql_where=text("asset_id IS NULL"),
        ),
        Index("ix_scores_asset_history", "asset_id", text("measured_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_scores_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    scan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scans.id", ondelete="CASCADE"))
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("connections.id", ondelete="CASCADE"))
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 0-100; null when the level had nothing to evaluate.
    overall: Mapped[float | None] = mapped_column(Float)
    low: Mapped[float | None] = mapped_column(Float)
    high: Mapped[float | None] = mapped_column(Float)
    checks: Mapped[int] = mapped_column(Integer)
    # {dimension: {value, low, high, checks}}, as in the report's `Score.dimensions`.
    dimensions: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ColumnMeasure(Base):
    """What one scan measured on one column (spec 024): the profile's shares, mean, spread and
    quantiles, as `{name: number}`.

    One row per scan, table and column, with the measures in one JSON object: a scan of 1,000
    tables writes its columns' rows once, the set of measures can grow without a migration,
    and a column's history is one index range. `column_name` rather than a column id, because
    each scan replaces the `columns` rows."""

    __tablename__ = "column_measures"
    __table_args__ = (
        UniqueConstraint("scan_id", "asset_id", "column_name", name="uq_column_measures_scan_asset_column"),
        Index("ix_column_measures_history", "asset_id", "column_name", text("measured_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_column_measures_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    scan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scans.id", ondelete="CASCADE"), index=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), index=True
    )
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    column_name: Mapped[str] = mapped_column(Text)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Rows the profile read, rows in the table where the scan knows them, and whether the
    # profile stands on a sample.
    rows: Mapped[int] = mapped_column(BigInteger)
    population: Mapped[int | None] = mapped_column(BigInteger)
    sampled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    measures: Mapped[dict[str, float]] = mapped_column(JSONB)


class Organisation(Base):
    """The install (spec 016): exactly one row in R2, named by `SAHIFA_ORG_NAME` at start."""

    __tablename__ = "organisations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Workspace(Base):
    """A group of connections and the people who work on them (spec 016). One is the default:
    new `SAHIFA_CONN_*` connections and allowed emails land there."""

    __tablename__ = "workspaces"
    __table_args__ = (
        Index("uq_workspaces_org_name", "organisation_id", text("lower(name)"), unique=True),
        Index("uq_workspaces_default", "organisation_id", unique=True, postgresql_where=text("is_default")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organisation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    is_default: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Membership(Base):
    """A person's role in a workspace (spec 016). Org admins are not stored here."""

    __tablename__ = "memberships"
    __table_args__ = (
        CheckConstraint(f"role IN {ROLES}", name="ck_memberships_role"),
        Index("ix_memberships_user_id", "user_id"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class AuditEvent(Base):
    """A change a person made (spec 018): append-only, under row-level security; migration 0009
    refuses UPDATE and DELETE with a trigger."""

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_workspace_at", "workspace_id", text("at DESC")),
        Index("ix_audit_events_action", "action"),
        Index("ix_audit_events_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_audit_events_workspace_id")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    actor: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(40))
    object_type: Mapped[str] = mapped_column(String(20))
    object_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    summary: Mapped[str] = mapped_column(Text)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class Invitation(Base):
    """An invitation to a workspace by link (spec 020). Only the SHA-256 of the link's token is
    stored. Under row-level security: accepting reads it as the system, the token being the proof."""

    __tablename__ = "invitations"
    __table_args__ = (
        CheckConstraint(f"role IN {ROLES}", name="ck_invitations_role"),
        CheckConstraint("email = lower(email)", name="ck_invitations_email_lower"),
        # One open invitation per workspace and address; a new one revokes the old.
        Index(
            "uq_invitations_open",
            "workspace_id",
            "email",
            unique=True,
            postgresql_where=text("accepted_at IS NULL AND revoked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    email: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(20))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AlertChannel(Base):
    """Where a workspace's alerts go (spec 035): an email address or a webhook URL.

    A webhook's signing secret is never stored: `secret_ref` names the environment variable that
    holds it, like a connection's `secret_ref`. Under row-level security; the API sets the
    workspace."""

    __tablename__ = "alert_channels"
    __table_args__ = (
        CheckConstraint(f"kind IN {ALERT_KINDS}", name="ck_alert_channels_kind"),
        UniqueConstraint("workspace_id", "kind", "target", name="uq_alert_channels_workspace_kind_target"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_alert_channels_workspace_id"), index=True
    )
    kind: Mapped[str] = mapped_column(String(20))
    target: Mapped[str] = mapped_column(Text)
    secret_ref: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[str] = mapped_column(Text)


class AlertDelivery(Base):
    """One alert for one channel and one change (spec 035), an outbox row written with the scan.

    `dedupe_key` names the change; the unique constraint on (channel, dedupe_key) keeps a scan
    from alerting twice. The delivery job sends pending rows and retries a failed attempt a few
    times. The workspace comes from the scan by trigger. Under row-level security."""

    __tablename__ = "alert_deliveries"
    __table_args__ = (
        CheckConstraint(f"event IN {ALERT_EVENTS}", name="ck_alert_deliveries_event"),
        CheckConstraint(f"status IN {ALERT_STATUSES}", name="ck_alert_deliveries_status"),
        UniqueConstraint("channel_id", "dedupe_key", name="uq_alert_deliveries_channel_dedupe"),
        Index("ix_alert_deliveries_pending", "status", "last_attempt_at"),
        Index("ix_alert_deliveries_workspace_created", "workspace_id", text("created_at DESC")),
        Index("ix_alert_deliveries_scan_id", "scan_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_alert_deliveries_workspace_id"),
        index=True,
        server_default=FetchedValue(),
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("alert_channels.id", ondelete="CASCADE"))
    scan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("scans.id", ondelete="CASCADE"))
    finding_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("findings.id", ondelete="SET NULL"))
    event: Mapped[str] = mapped_column(String(30))
    dedupe_key: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(20), server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LlmBudget(Base):
    """A workspace's monthly token budget for the LLM gateway (spec 039).

    No row means 0: the gateway sends nothing until an admin sets a budget. Under row-level
    security; the API sets the workspace.
    """

    __tablename__ = "llm_budgets"
    __table_args__ = (CheckConstraint("monthly_tokens >= 0", name="ck_llm_budgets_monthly_tokens"),)

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_llm_budgets_workspace_id"),
        primary_key=True,
    )
    monthly_tokens: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_by: Mapped[str] = mapped_column(Text)


class LlmRequest(Base):
    """One request the gateway sent, and what the endpoint reported (spec 039): the ledger a
    workspace's budget is counted from. A prompt and an answer are never stored here — only the
    counts, the purpose and, for a failure, one sentence without the prompt or the key. Under
    row-level security; the API sets the workspace."""

    __tablename__ = "llm_requests"
    __table_args__ = (
        CheckConstraint(f"status IN {LLM_STATUSES}", name="ck_llm_requests_status"),
        CheckConstraint("tokens_in >= 0 AND tokens_out >= 0", name="ck_llm_requests_tokens"),
        Index("ix_llm_requests_workspace_created", "workspace_id", text("created_at DESC")),
        Index("ix_llm_requests_workspace_status_created", "workspace_id", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_llm_requests_workspace_id"),
        index=True,
    )
    actor: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(Text)
    tokens_in: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    tokens_out: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    status: Mapped[str] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RuleProposal(Base):
    """One rule the model proposed for a table (spec 040): the reasoning behind the proposed
    check it belongs to (the check itself is a `checks` row with status `proposed` and origin
    `suggested`). Workspace-owned through its asset; under row-level security."""

    __tablename__ = "rule_proposals"
    __table_args__ = (
        Index("ix_rule_proposals_workspace_id", "workspace_id"),
        Index("ix_rule_proposals_asset_created", "asset_id", text("created_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_rule_proposals_workspace_id"),
        server_default=FetchedValue(),
    )
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    check_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("checks.id", ondelete="CASCADE"), unique=True)
    reasoning: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApiToken(Base):
    """A read-only API token of one workspace (spec 046): only the SHA-256 of the token is
    stored, with the first 12 characters for lists. It acts as a viewer of `workspace_id` and
    is revoked by setting `revoked_at`. Under row-level security; the API sets the workspace."""

    __tablename__ = "api_tokens"
    __table_args__ = (
        Index("ix_api_tokens_workspace_id", "workspace_id"),
        Index("ix_api_tokens_workspace_created", "workspace_id", text("created_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_api_tokens_workspace_id"),
    )
    name: Mapped[str] = mapped_column(Text)
    prefix: Mapped[str] = mapped_column(Text)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_by: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LineageEdge(Base):
    """One column's value coming from another column (spec 044), per connection.

    `source` says where the edge was read: the SQL of a view (a scan replaces all view edges
    of its connection), a dbt model or an OpenLineage event (an import replaces the edges of
    the downstream assets it names). Workspace-owned through its connection; under
    row-level security."""

    __tablename__ = "lineage_edges"
    __table_args__ = (
        CheckConstraint(f"source IN {LINEAGE_SOURCES}", name="ck_lineage_edges_source"),
        UniqueConstraint(
            "connection_id",
            "source",
            "downstream_namespace",
            "downstream_asset",
            "downstream_column",
            "upstream_namespace",
            "upstream_asset",
            "upstream_column",
            name="uq_lineage_edges_edge",
        ),
        Index("ix_lineage_edges_workspace_id", "workspace_id"),
        Index("ix_lineage_edges_connection_id", "connection_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT", name="fk_lineage_edges_workspace_id"),
        server_default=FetchedValue(),
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("connections.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(20))
    downstream_namespace: Mapped[str] = mapped_column(Text, server_default="")
    downstream_asset: Mapped[str] = mapped_column(Text)
    downstream_column: Mapped[str] = mapped_column(Text)
    upstream_namespace: Mapped[str] = mapped_column(Text, server_default="")
    upstream_asset: Mapped[str] = mapped_column(Text)
    upstream_column: Mapped[str] = mapped_column(Text)
    expression: Mapped[str | None] = mapped_column(Text)
    scan_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("scans.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ErrorEvent(Base):
    """One cause of an error, with its count (spec 052): the API's unexpected errors and the
    failures of the job tasks. Instance-wide and not under row-level security: it holds no
    workspace's data — the type, the message (redacted), file and line frames, the method and
    the normalised path, the request reference and the commit, never a body, header or query.
    `fingerprint` names the cause (source, type, location, task) and is unique."""

    __tablename__ = "error_events"
    __table_args__ = (
        CheckConstraint(f"source IN {ERROR_SOURCES}", name="ck_error_events_source"),
        Index("ix_error_events_last_seen", text("last_seen_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(10))
    error_type: Mapped[str] = mapped_column(Text)
    task: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text)
    frames: Mapped[str] = mapped_column(Text)
    method: Mapped[str | None] = mapped_column(Text)
    path: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)
    commit: Mapped[str | None] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(Text, unique=True)
    count: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UptimeState(Base):
    """The health probe's streak and alert state (spec 052): one row, id 1."""

    __tablename__ = "uptime_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    down_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    detail: Mapped[str | None] = mapped_column(Text)
    down_owed: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    alert_failures: Mapped[int | None] = mapped_column(Integer)

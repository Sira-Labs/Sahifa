"""Response and request models of the HTTP API (specs 004, 007, 009, 010, 011 and 016)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sahifa_core.models import SourceAccess

T = TypeVar("T")
ROLE_PATTERN = r"^(viewer|editor|admin)$"


class WorkspaceRef(BaseModel):
    id: uuid.UUID
    name: str


class InWorkspace(BaseModel):
    """What every workspace-owned object carries (spec 016): its workspace and the caller's
    role there, so the web app can disable what the role does not allow."""

    workspace: WorkspaceRef | None = None
    role: str | None = None


class ScheduleSummary(BaseModel):
    """A connection's schedule in the connections list (spec 010)."""

    cron: str
    timezone: str
    enabled: bool
    next_run_at: datetime | None


class ConnectionOut(InWorkspace):
    id: uuid.UUID
    name: str
    kind: str
    config: dict[str, Any]
    secret_ref: str | None
    available: bool
    created_at: datetime
    schedule: ScheduleSummary | None = None


class ScheduleIn(BaseModel):
    """`PUT /api/connections/{id}/schedule`; `version` is required once a schedule exists."""

    cron: str = Field(min_length=1, max_length=200)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    enabled: bool = True
    sample_rows: int | None = Field(default=None, ge=0)
    version: int | None = Field(default=None, ge=1)


class ScheduleOut(InWorkspace):
    cron: str
    timezone: str
    enabled: bool
    sample_rows: int | None
    next_run_at: datetime | None
    # The stored next run, then the two after it (UTC); empty while disabled.
    next_runs: list[datetime]
    last_run_at: datetime | None
    last_scan_id: uuid.UUID | None
    last_outcome: str | None
    version: int
    updated_at: datetime
    updated_by: str


class ConnectionIn(BaseModel):
    name: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")
    kind: Literal["postgres", "duckdb"]
    secret_ref: str = Field(min_length=13, max_length=200)
    config: dict[str, Any] = Field(default_factory=dict)
    # Spec 016: required when the caller is admin of several workspaces.
    workspace_id: uuid.UUID | None = None


class ConnectionTest(BaseModel):
    ok: bool
    assets: int
    error: str | None = None
    # What the connection's login may do (spec 021); None when the test failed.
    access: SourceAccess | None = None


class ScanScore(BaseModel):
    overall: float | None
    low: float | None
    high: float | None


class ScanOut(InWorkspace):
    id: uuid.UUID
    connection_id: uuid.UUID
    connection_name: str
    connection_kind: str
    status: str
    # `manual` or `schedule` (spec 010).
    trigger: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None
    sample_rows: int
    score: ScanScore | None
    findings: dict[str, int]
    assets_count: int | None
    files: list[str] | None = None
    # The scan reads the demo shop (spec 022).
    demo: bool = False
    # The process that ran the scan: `<commit>@<node>` of a worker, `api@<node>` inline; null
    # while queued and on scans from before migration 0022 (spec 050).
    worker: str | None = None


class DemoScanIn(BaseModel):
    """Where the demo scan goes; needed only when the caller may upload to several workspaces."""

    workspace_id: uuid.UUID | None = None


class ScanIn(BaseModel):
    connection_id: uuid.UUID
    assets: list[str] | None = None
    sample_rows: int | None = Field(default=None, ge=0)


class Page(BaseModel, Generic[T]):
    items: list[T]
    next_cursor: str | None = None


class Items(BaseModel, Generic[T]):
    items: list[T]


class CheckCounts(BaseModel):
    proposed: int = 0
    active: int = 0
    locked: int = 0
    retired: int = 0


class ColumnOut(BaseModel):
    name: str
    position: int
    physical_type: str
    logical_type: str
    semantic_type: str | None
    role: str


class AssetOut(InWorkspace):
    id: uuid.UUID
    connection_id: uuid.UUID
    namespace: str
    name: str
    label: str
    kind: str
    row_count: int | None
    last_scan_id: uuid.UUID | None
    checks: CheckCounts


class AssetDetail(AssetOut):
    columns: list[ColumnOut]


class CheckOut(InWorkspace):
    id: uuid.UUID
    key: str
    type: str
    title: str
    column: str | None
    columns: list[str]
    params: dict[str, Any]
    dimension: str
    severity: str
    kind: str
    origin: str
    status: str
    max_fail_ratio: float
    version: int
    updated_at: datetime
    last_scan_id: uuid.UUID | None


class CheckActionIn(BaseModel):
    version: int = Field(ge=1)


class CustomCheckIn(BaseModel):
    """A custom check as a person writes it (spec 034). The condition is checked by the core."""

    name: str = Field(max_length=200)
    sql: str = Field(max_length=10_000)
    column: str | None = Field(default=None, max_length=1000)
    dimension: Literal["completeness", "validity", "accuracy", "consistency", "uniqueness", "currentness"] = (
        "validity"
    )
    severity: Literal["critical", "high", "medium", "low"] = "medium"
    max_fail_ratio: float = Field(default=0.0, ge=0, le=1)


class CustomCheckEdit(BaseModel):
    """What changes on a custom check; a field left out stays as it is."""

    version: int = Field(ge=1)
    sql: str | None = Field(default=None, max_length=10_000)
    column: str | None = Field(default=None, max_length=1000)
    dimension: (
        Literal["completeness", "validity", "accuracy", "consistency", "uniqueness", "currentness"] | None
    ) = None
    severity: Literal["critical", "high", "medium", "low"] | None = None
    max_fail_ratio: float | None = Field(default=None, ge=0, le=1)


class CheckEventOut(BaseModel):
    at: datetime
    actor: str
    action: str
    from_status: str | None
    to_status: str
    params_before: dict[str, Any] | None
    params_after: dict[str, Any] | None


class FindingCheck(BaseModel):
    id: uuid.UUID
    key: str
    type: str
    title: str
    status: str
    column: str | None


class FindingAsset(BaseModel):
    id: uuid.UUID
    label: str
    connection_id: uuid.UUID


class ExplanationOut(BaseModel):
    """Where a finding's failing rows cluster (specs 030 and 031): the rows with `value` in
    `column`. `support` is their share of the failing rows, `lift` their failure rate against
    the table's."""

    model_config = ConfigDict(strict=True)

    column: str
    value: str | None
    failed_in_segment: int = Field(ge=0)
    failed: int = Field(gt=0)
    rows_in_segment: int = Field(gt=0)
    rows: int = Field(gt=0)
    support: float = Field(ge=0, le=1, allow_inf_nan=False)
    lift: float = Field(ge=0, allow_inf_nan=False)
    text: str
    # The scan keeps the first characters of a long value; then `value` is that part.
    value_truncated: bool = False


class FindingLatest(BaseModel):
    """The finding's most recent occurrence."""

    scan_id: uuid.UUID
    summary: str
    failed: int
    evaluated: int
    ratio: float
    low: float
    high: float
    dimension: str
    explanation: ExplanationOut | None = None


class FindingOut(InWorkspace):
    id: uuid.UUID
    status: str
    severity: str
    occurrences: int
    first_seen_at: datetime
    last_seen_at: datetime
    muted_until: datetime | None
    version: int
    check: FindingCheck
    asset: FindingAsset
    latest: FindingLatest | None


class OccurrenceOut(BaseModel):
    scan_id: uuid.UUID
    at: datetime
    failed: int
    evaluated: int
    ratio: float
    low: float
    high: float
    summary: str
    examples: list[dict[str, Any]]
    sql: str | None
    next_step: str
    explanation: ExplanationOut | None = None


class FindingEventOut(BaseModel):
    at: datetime
    actor: str
    action: str
    from_status: str | None
    to_status: str
    note: str | None


class FindingDetail(FindingOut):
    occurrences_list: list[OccurrenceOut]
    events: list[FindingEventOut]


class FindingActionIn(BaseModel):
    version: int = Field(ge=1)
    # Plain text, stored as is and rendered as text; the table enforces the same limit.
    note: str | None = Field(default=None, max_length=1000)
    until: datetime | None = None


class HistoryPoint(BaseModel):
    """One successful scan's score at one level (spec 011)."""

    scan_id: uuid.UUID
    finished_at: datetime
    # `manual` or `schedule` (spec 010).
    trigger: str
    overall: float | None
    low: float | None
    high: float | None
    checks: int
    dimensions: dict[str, Any]


class History(BaseModel):
    points: list[HistoryPoint]


class MeasurePoint(BaseModel):
    """What one successful scan measured on a column (spec 024)."""

    scan_id: uuid.UUID
    finished_at: datetime
    # `manual` or `schedule` (spec 010).
    trigger: str
    # Rows the profile read; rows in the table where the scan knows them.
    rows: int
    population: int | None
    sampled: bool
    # {measure: number}; a measure the column does not have is absent.
    measures: dict[str, float]


class MeasureHistory(BaseModel):
    asset_id: uuid.UUID
    column: str
    points: list[MeasurePoint]


class MeasureInterval(BaseModel):
    """Where a reading is expected and the interval an ordinary one stays in (spec 025)."""

    expected: float
    low: float
    high: float
    # Past one-step-ahead errors the width stands on.
    scores: int
    # Only on the newest reading's interval: whether the reading is outside it.
    unusual: bool | None = None


class MeasureThreshold(BaseModel):
    # The newest scan's value; null when that scan did not have the measure.
    value: float | None
    # The newest reading against the scans before it; null while there are too few.
    newest: MeasureInterval | None
    # The interval for the next scan; null while there are too few.
    next: MeasureInterval | None
    # Scans of this measure that were read, and how many `next` needs; `newest` needs one more.
    scans: int
    scans_needed: int


class MeasureThresholds(BaseModel):
    asset_id: uuid.UUID
    column: str
    # The false-alarm rate the intervals are built for.
    rate: float
    # 7 when the newest scans are an unbroken daily series read with a weekly cycle, else null.
    period: int | None
    measures: dict[str, MeasureThreshold]


class WorkspaceOut(BaseModel):
    """A workspace with the caller's role and its size (spec 016)."""

    id: uuid.UUID
    name: str
    role: str
    is_default: bool
    connections: int
    members: int
    created_at: datetime


class WorkspaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^\S(.*\S)?$")


class MemberOut(BaseModel):
    user_id: uuid.UUID
    email: str
    display_name: str
    role: str
    last_login_at: datetime | None


class MemberIn(BaseModel):
    role: str = Field(pattern=ROLE_PATTERN)


class UserMatch(BaseModel):
    """A person who has signed in, to add as a member."""

    id: uuid.UUID
    email: str
    display_name: str


class MoveIn(BaseModel):
    workspace_id: uuid.UUID


# A plain shape check: the sign-in provider vouches for the address when it is accepted.
EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class InvitationIn(BaseModel):
    """An invitation to create (spec 020)."""

    email: str = Field(min_length=3, max_length=254, pattern=EMAIL_PATTERN)
    role: str = Field(pattern=ROLE_PATTERN)


class InvitationOut(BaseModel):
    """An invitation as admins list it: never with its link."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    email: str
    role: str
    created_at: datetime
    expires_at: datetime
    status: str  # open, accepted, revoked, expired
    accepted_at: datetime | None = None


class InvitationCreated(InvitationOut):
    """The answer to creating one: the only time the link is shown."""

    link: str


class TokenIn(BaseModel):
    token: str = Field(min_length=16, max_length=128)


class InvitationLookup(BaseModel):
    """What a link does, for the page that accepts it."""

    workspace: WorkspaceRef
    role: str
    email: str  # masked
    invited_by: str | None
    expires_at: datetime


class InvitationAccepted(BaseModel):
    workspace: WorkspaceRef
    role: str


class WorkspaceDeleteIn(BaseModel):
    """The workspace's name, repeated to confirm the deletion."""

    confirm: str = Field(min_length=1, max_length=100)


class AuditEntry(BaseModel):
    """One change a person made (spec 018)."""

    id: uuid.UUID
    at: datetime
    workspace: WorkspaceRef
    actor: str
    action: str
    object_type: str
    object_id: uuid.UUID
    summary: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None


class ContractSkipped(BaseModel):
    """A rule or property of an imported contract that did not become a check (spec 033)."""

    where: str
    reason: str


class ContractImportOut(BaseModel):
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: list[ContractSkipped] = Field(default_factory=list)


class AlertChannelIn(BaseModel):
    """`POST /api/alerts/channels` (spec 035): an email address or a webhook URL."""

    kind: Literal["email", "webhook"]
    target: str = Field(min_length=1, max_length=2000)
    # A webhook's HMAC secret is named by an environment variable (`SAHIFA_ALERT_*`), never sent.
    secret_ref: str | None = Field(default=None, max_length=200)
    enabled: bool = True
    # Required when the caller is admin of several workspaces.
    workspace_id: uuid.UUID | None = None


class AlertChannelPatch(BaseModel):
    """`PATCH /api/alerts/channels/{id}`: switch a channel on or off."""

    enabled: bool


class AlertChannelOut(InWorkspace):
    id: uuid.UUID
    kind: str
    target: str
    secret_ref: str | None
    enabled: bool
    created_at: datetime
    created_by: str


class AlertDeliveryOut(InWorkspace):
    """One alert for one channel and one change; its payload is not repeated in lists."""

    id: uuid.UUID
    channel_id: uuid.UUID
    scan_id: uuid.UUID
    finding_id: uuid.UUID | None
    event: str
    status: str
    attempts: int
    created_at: datetime
    last_attempt_at: datetime | None
    sent_at: datetime | None
    error: str | None


class ErrorEventOut(BaseModel):
    """One cause of an error with its count (spec 052): instance-wide, no workspace."""

    id: uuid.UUID
    source: str
    error_type: str
    task: str | None
    location: str
    message: str
    frames: str
    method: str | None
    path: str | None
    request_id: str | None
    commit: str | None
    count: int
    first_seen_at: datetime
    last_seen_at: datetime
    created_at: datetime


# --- The LLM gateway (spec 039) ------------------------------------------------------------


class LlmBudgetIn(BaseModel):
    """`PUT /api/workspaces/{workspace_id}/llm/budget`: the workspace's monthly token budget."""

    monthly_tokens: int = Field(ge=0, le=10**12)


class LlmStatusOut(InWorkspace):
    configured: bool
    model: str | None
    monthly_tokens: int
    tokens_used: int
    tokens_remaining: int
    resets_at: datetime


class LlmRequestOut(InWorkspace):
    """One ledger row: counts and the purpose, never a prompt or an answer."""

    id: uuid.UUID
    actor: str
    purpose: str
    model: str
    tokens_in: int
    tokens_out: int
    status: str
    error: str | None
    created_at: datetime


class LlmTestOut(InWorkspace):
    """The answer to a connection test: a fixed prompt, no value from any table."""

    ok: bool
    model: str
    reply: str
    tokens_in: int
    tokens_out: int
    tokens_used: int
    tokens_remaining: int


class LlmDescribeIn(BaseModel):
    """`POST /api/workspaces/{workspace_id}/llm/describe`: the table whose profile is sent."""

    asset_id: uuid.UUID


class LlmDescribeOut(InWorkspace):
    """The model's short description of a table's profile; nothing is stored but its tokens."""

    ok: bool
    model: str
    asset_id: uuid.UUID
    reply: str
    tokens_in: int
    tokens_out: int
    tokens_used: int
    tokens_remaining: int


class ProposalOut(InWorkspace):
    """One stored rule proposal: its proposed check (with the check's current status) and the
    model's reasoning (spec 040)."""

    check_id: uuid.UUID
    type: str
    title: str
    column: str
    params: dict[str, Any]
    dimension: str
    severity: str
    kind: str
    status: str
    reasoning: str
    model: str
    created_by: str
    created_at: datetime


class ProposalSkip(BaseModel):
    """An entry of the model's answer that was not stored, and why."""

    index: int
    reason: str


class ProposalRunOut(InWorkspace):
    """The answer to `POST …/proposals`: the stored proposals, the skips and the tokens."""

    ok: bool
    model: str
    asset_id: uuid.UUID
    proposals: list[ProposalOut]
    skipped: list[ProposalSkip]
    tokens_in: int
    tokens_out: int
    tokens_used: int
    tokens_remaining: int


class ApiTokenIn(BaseModel):
    """An API token to create (spec 046); the name is trimmed before its length is checked."""

    name: str = Field(min_length=1, max_length=100, pattern=r"^\S(.*\S)?$")
    workspace_id: uuid.UUID | None = None

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class ApiTokenOut(InWorkspace):
    """An API token as admins list it: never with the token or its hash."""

    id: uuid.UUID
    name: str
    prefix: str
    created_at: datetime
    created_by: str
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


class ApiTokenCreated(ApiTokenOut):
    """The answer to creating one: the only time the token is shown."""

    token: str


class LineageColumnOut(BaseModel):
    """One end of a lineage edge: the asset's namespace and name, and the column (spec 044)."""

    namespace: str
    asset: str
    column: str
    label: str


class LineageEdgeOut(InWorkspace):
    source: str
    upstream: LineageColumnOut
    downstream: LineageColumnOut
    expression: str | None = None
    scan_id: uuid.UUID | None = None


class LineageOut(InWorkspace):
    """`GET /api/connections/{id}/lineage`: the connection's stored edges, downstream first."""

    connection_id: uuid.UUID
    edges: list[LineageEdgeOut]


class DbtModelIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    sql: str = Field(min_length=1, max_length=200_000)


class DbtLineageIn(BaseModel):
    """`POST …/lineage/dbt`: dbt models as written, with their Jinja."""

    namespace: str = Field(default="", max_length=200)
    dialect: Literal["postgres", "duckdb"] = "postgres"
    models: list[DbtModelIn] = Field(min_length=1, max_length=200)


class LineageModelOut(BaseModel):
    """One model of an import: its edges, or why its SQL could not be read."""

    model: str
    edges: int
    error: str | None = None


class LineageIngestOut(InWorkspace):
    edges: int
    models: list[LineageModelOut] = Field(default_factory=list)


class UpstreamColumnOut(BaseModel):
    """An upstream column of a finding's column; `finding_id` names an open finding on it."""

    namespace: str
    asset: str
    column: str
    label: str
    depth: int
    root: bool
    path: list[str]
    finding_id: uuid.UUID | None = None
    finding_severity: str | None = None


class FindingLineageOut(InWorkspace):
    """`GET /api/findings/{id}/lineage`: where a finding's columns come from (spec 044)."""

    finding_id: uuid.UUID
    connection_id: uuid.UUID
    asset: str
    columns: list[str]
    upstream: list[UpstreamColumnOut] = Field(default_factory=list)
    message: str | None = None

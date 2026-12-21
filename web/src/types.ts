// Shapes of the API (spec 004). The report mirrors `ScanReport.model_dump(mode="json")` of
// core/src/sahifa_core/models.py: enums are their string values, datetimes ISO strings,
// scores on 0–100 (or null), check ratios and their intervals on 0–1 (pass share).

export type ScanStatus = "queued" | "running" | "succeeded" | "failed";
export type Severity = "critical" | "high" | "medium" | "low";
export type Dimension = "completeness" | "validity" | "accuracy" | "consistency" | "uniqueness" | "currentness";
export type LogicalType = "integer" | "decimal" | "boolean" | "text" | "date" | "timestamp" | "json" | "binary" | "other";
export type Role = "key" | "foreign_key" | "timestamp" | "measure" | "description" | "attribute";
export type CheckStatus = "proposed" | "active" | "locked" | "retired";
export type ConnectionKind = "postgres" | "duckdb" | "upload";

/** A keyset-paginated list. */
export type Page<T> = { items: T[]; next_cursor: string | null };

// --- Workspaces and roles (spec 016) ---------------------------------------------------------

export type WorkspaceRole = "viewer" | "editor" | "admin";

/** What every workspace-owned object carries: its workspace and the caller's role there. */
export type InWorkspace = { workspace?: { id: string; name: string } | null; role?: WorkspaceRole | null };

/** `GET /api/workspaces`: a workspace with the caller's role and its size. */
export type Workspace = {
  id: string;
  name: string;
  role: WorkspaceRole;
  is_default: boolean;
  connections: number;
  members: number;
  created_at: string;
};

export type Member = { user_id: string; email: string; display_name: string; role: WorkspaceRole; last_login_at: string | null };

/** An invitation as admins list it (spec 020); the link only comes with `InvitationCreated`. */
export type Invitation = {
  id: string;
  workspace_id: string;
  email: string;
  role: WorkspaceRole;
  created_at: string;
  expires_at: string;
  status: "open" | "accepted" | "revoked" | "expired";
  accepted_at: string | null;
};

export type InvitationCreated = Invitation & { link: string };

/** What a link does, for `/invite`; the email is masked. */
export type InvitationLookup = {
  workspace: { id: string; name: string };
  role: WorkspaceRole;
  email: string;
  invited_by: string | null;
  expires_at: string;
};

export type InvitationAccepted = { workspace: { id: string; name: string }; role: WorkspaceRole };

/** One change a person made (spec 018). */
export type AuditEntry = {
  id: string;
  at: string;
  workspace: { id: string; name: string };
  actor: string;
  action: string;
  object_type: string;
  object_id: string;
  summary: string;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
};

/** Filters of `GET /api/audit`: an action prefix (`check.`) and a person. */
export type AuditFilters = { action?: string; actor?: string };

/** A person who has signed in, to add as a member. */
export type UserMatch = { id: string; email: string; display_name: string };

export type Version = { version: string; commit: string; schema_revision: string };
export type Health = { status: "ok" | "degraded"; database: "ok" | "unavailable"; version: string };

export type Connection = InWorkspace & {
  id: string;
  name: string;
  kind: ConnectionKind;
  config: Record<string, unknown>;
  secret_ref: string | null;
  available: boolean;
  created_at: string;
  /** The connection's schedule (spec 010), or null. */
  schedule?: ScheduleSummary | null;
};

// --- Schedules (spec 010) ---------------------------------------------------------------

export type ScheduleOutcome = "queued" | "skipped_running" | "failed_to_queue" | "invalid_schedule";

/** A schedule as `GET /api/connections` lists it. */
export type ScheduleSummary = { cron: string; timezone: string; enabled: boolean; next_run_at: string | null };

/** `GET/PUT /api/connections/{id}/schedule`. Times are ISO strings in UTC; `next_runs` is empty
 * while the schedule is disabled. */
export type Schedule = ScheduleSummary & InWorkspace & {
  sample_rows: number | null;
  next_runs: string[];
  last_run_at: string | null;
  last_scan_id: string | null;
  last_outcome: ScheduleOutcome | null;
  version: number;
  updated_at: string;
  updated_by: string;
};

/** The body of `PUT /api/connections/{id}/schedule`; `version` once a schedule exists. */
export type ScheduleSave = { cron: string; timezone: string; enabled: boolean; sample_rows: number | null; version?: number };

export type ConnectionCreate = {
  name: string;
  kind: "postgres" | "duckdb";
  secret_ref: string;
  config: Record<string, unknown>;
};

/** Result of `POST /api/connections/{id}/test`. `assets` is a count or the asset names. */
/** What a source's login (or Sahifa's process, for files) may do (spec 021). */
export type SourceAccess = {
  verdict: "read_only" | "can_write" | "unknown";
  readable: number;
  unreadable: number;
  writable: string[];
  writable_count: number;
  can_create_in: string[];
  role_flags: string[];
  advice: string | null;
  reason: string | null;
};

export type ConnectionTest = {
  ok: boolean;
  assets: number | string[] | null;
  error: string | null;
  access?: SourceAccess | null;
};

export type FindingCounts = Record<Severity, number>;

export type ScanTrigger = "manual" | "schedule";

export type Scan = InWorkspace & {
  id: string;
  connection_id: string;
  connection_name: string;
  status: ScanStatus;
  /** Who started it (spec 010); absent from APIs before it. */
  trigger?: ScanTrigger;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  sample_rows: number | null;
  score: { overall: number | null; low: number | null; high: number | null } | null;
  findings: FindingCounts | null;
  assets_count: number | null;
  // Not in spec 004; shown when the API sends them (upload scans).
  connection_kind?: ConnectionKind;
  files?: string[];
  // The scan reads the demo shop (spec 022).
  demo?: boolean;
};

export type ScanCreate = { connection_id: string; assets?: string[]; sample_rows?: number };

// --- Report (core models) ---------------------------------------------------------------

export type AssetRef = { namespace: string; name: string; kind: "table" | "view" | "file" };

export type ForeignKey = { column: string; parent: AssetRef; parent_column: string };

export type ValueCount = { value: string | null; count: number; masked: boolean };

export type ColumnProfile = {
  name: string;
  position: number;
  physical_type: string;
  logical_type: LogicalType;
  role: Role;
  semantic_type: string | null;
  semantic_share: number | null;
  declared_not_null: boolean;
  rows: number;
  nulls: number;
  distinct: number | null;
  blanks: number | null;
  min: number | string | null;
  max: number | string | null;
  mean: number | null;
  stddev: number | null;
  quantiles: Record<string, number> | null;
  mad: number | null;
  zeros: number | null;
  negatives: number | null;
  min_length: number | null;
  max_length: number | null;
  mean_length: number | null;
  whitespace: number | null;
  non_printing: number | null;
  numeric_like: number | null;
  date_like: number | null;
  leading_zero_numbers: number | null;
  future: number | null;
  before_1900: number | null;
  after_2200: number | null;
  newest: string | null;
  top: ValueCount[];
  top_truncated: boolean;
  patterns: ValueCount[];
};

export type CheckSpec = {
  id: string;
  type: string;
  asset: AssetRef;
  column: string | null;
  columns: string[];
  params: Record<string, unknown>;
  dimension: Dimension;
  severity: Severity;
  kind: "rule" | "baseline" | "manual";
  status: CheckStatus;
  max_fail_ratio: number;
  origin: "generated" | "manual" | "suggested" | "declared";
};

export type CheckResult = {
  spec: CheckSpec;
  evaluated: number;
  failed: number;
  population: number;
  ratio: number;
  low: number;
  high: number;
  passed: boolean;
  summary: string;
  next_step: string;
  examples: ValueCount[];
  sql: string | null;
  truncated: boolean;
  /** Spec 013: no example query, past the per-table cap of failing checks. */
  examples_skipped?: boolean;
};

/** Where a finding's failing rows cluster (spec 030): the rows with `value` in `column`.
 * `support` is their share of the failing rows, `lift` their failure rate against the table's. */
export type Explanation = {
  column: string;
  value: string | null;
  /** The scan kept the first characters of a long value: `value` is that part. */
  value_truncated?: boolean;
  failed_in_segment: number;
  failed: number;
  rows_in_segment: number;
  rows: number;
  support: number;
  lift: number;
  text: string;
};

export type Finding = {
  /** Present on rows from `GET /api/scans/{id}/findings`. */
  id?: string;
  /** The finding across scans this occurrence belongs to (spec 009); null before migration 0005. */
  finding_id?: string | null;
  finding_status?: FindingStatus | null;
  check_id: string;
  check_type: string;
  title: string;
  asset: string;
  column: string | null;
  dimension: Dimension;
  severity: Severity;
  evaluated: number;
  failed: number;
  ratio: number;
  low: number;
  high: number;
  summary: string;
  next_step: string;
  examples: ValueCount[];
  sql: string | null;
  /** Spec 013: no example query, past the per-table cap of failing checks. */
  examples_skipped?: boolean;
  explanation?: Explanation | null;
};

export type HealthItem = {
  type: string;
  asset: string;
  column: string | null;
  summary: string;
  /** What the item was measured from (spec 045); absent in older reports. */
  evidence?: string | null;
  /** The step to take (spec 045); absent in older reports. */
  next_step?: string | null;
};

export type DimensionScore = { value: number; low: number; high: number; checks: number };

export type Score = {
  overall: number | null;
  low: number | null;
  high: number | null;
  dimensions: Partial<Record<Dimension, DimensionScore>>;
};

export type ColumnReport = { profile: ColumnProfile; score: Score };

export type AssetReport = {
  ref: AssetRef;
  population: number;
  population_exact: boolean;
  sample_rows: number;
  sampled: boolean;
  score: Score;
  columns: ColumnReport[];
  checks: CheckResult[];
  /** Saved checks that could not run this scan (report version 2, spec 007). */
  unevaluated?: UnevaluatedCheck[];
  time_series_candidate: boolean;
  error: string | null;
};

export type UnevaluatedCheck = { spec: CheckSpec; reason: "column_missing" | "parent_missing" | "unknown_type" | "cannot_run" | "personal_column" };

export type SourceInfo = { kind: "duckdb" | "postgres"; label: string };

export type ScanOptions = { sample_rows: number; seed: number };

export type ScanStats = {
  assets: number;
  assets_failed: number;
  columns: number;
  checks_active: number;
  checks_proposed: number;
  queries: number;
  duration_s: number;
};

export type ScanReport = {
  report_version: number;
  scan_id: string;
  started_at: string;
  finished_at: string;
  source: SourceInfo;
  options: ScanOptions;
  score: Score;
  assets: AssetReport[];
  findings: Finding[];
  health: HealthItem[];
  proposed: CheckResult[];
  /** Every reconciled check before evaluation (report version 2, spec 007). */
  checks?: CheckSpec[];
  stats: ScanStats;
  iso_25012: Partial<Record<Dimension, string>>;
  /** What the scan's login may do (spec 021); absent for uploads and older reports. */
  source_access?: SourceAccess | null;
};

/** Filters of `GET /api/scans/{id}/findings` and the findings page's search params. */
export type FindingFilters = { severity?: Severity; dimension?: Dimension; asset?: string };

// --- Assets and checks (spec 007) ---------------------------------------------------------

export type CheckCounts = Record<CheckStatus, number>;

/** An asset stored by the scans of a connection. */
export type Asset = InWorkspace & {
  id: string;
  connection_id: string;
  namespace: string;
  name: string;
  label: string;
  kind: "table" | "view" | "file";
  row_count: number | null;
  last_scan_id: string | null;
  checks: CheckCounts;
};

/** A stored check with its lifecycle status; `key` is the report's `CheckSpec.id`. */
export type StoredCheck = InWorkspace & {
  id: string;
  key: string;
  type: string;
  title: string;
  column: string | null;
  columns: string[];
  params: Record<string, unknown>;
  dimension: Dimension;
  severity: Severity;
  kind: "rule" | "baseline" | "manual";
  origin: "generated" | "manual" | "suggested" | "declared";
  status: CheckStatus;
  max_fail_ratio: number;
  version: number;
  updated_at: string;
  last_scan_id: string | null;
};

/** What a person sets on a custom rule (spec 034). */
export type CustomRule = {
  sql: string;
  column: string | null;
  dimension: Dimension;
  severity: Severity;
  max_fail_ratio: number;
};

export type CheckAction = "approve" | "reject" | "lock" | "unlock" | "retire" | "restore";

// --- Findings across scans (spec 009) ------------------------------------------------------

export type FindingStatus = "open" | "acknowledged" | "resolved" | "muted";
export type FindingAction = "acknowledge" | "resolve" | "mute" | "unmute" | "reopen";

/** One finding per failing check across scans, with its latest occurrence. */
export type StoredFinding = InWorkspace & {
  id: string;
  status: FindingStatus;
  severity: Severity;
  occurrences: number;
  first_seen_at: string;
  last_seen_at: string;
  muted_until: string | null;
  version: number;
  check: { id: string; key: string; type: string; title: string; status: CheckStatus; column: string | null };
  asset: { id: string; label: string; connection_id: string };
  latest: {
    scan_id: string;
    summary: string;
    failed: number;
    evaluated: number;
    ratio: number;
    low: number;
    high: number;
    dimension: Dimension;
    explanation?: Explanation | null;
  } | null;
};

/** One scan in which the finding's check failed, with its evidence. */
export type FindingOccurrence = {
  scan_id: string;
  at: string;
  failed: number;
  evaluated: number;
  ratio: number;
  low: number;
  high: number;
  summary: string;
  examples: ValueCount[];
  sql: string | null;
  next_step: string;
  explanation?: Explanation | null;
};

export type FindingEvent = {
  at: string;
  actor: string;
  action: "opened" | "recurred" | "auto_resolved" | "reopened" | "unmuted" | FindingAction;
  from_status: FindingStatus | null;
  to_status: FindingStatus;
  note: string | null;
};

export type StoredFindingDetail = StoredFinding & { occurrences_list: FindingOccurrence[]; events: FindingEvent[] };

/** Which statuses the findings page shows: those needing attention (open, acknowledged, muted:
 * the API's default), one status, or all of them. */
export type FindingsView = "attention" | FindingStatus | "all";

/** Search params of `/findings`. */
export type FindingsSearch = { status?: FindingsView; severity?: Severity; connection?: string };

/** Body of `POST /api/findings/{id}/{action}`. */
export type FindingChange = { note?: string; until?: string };

/** One successful scan's score at one level, from `GET …/history` (spec 011). */
/** What one successful scan measured on a column (spec 024). */
export type MeasurePoint = {
  scan_id: string;
  finished_at: string;
  trigger: ScanTrigger;
  /** Rows the profile read; rows in the table where the scan knows them. */
  rows: number;
  population: number | null;
  sampled: boolean;
  /** `{measure: number}`; a measure the column does not have is absent. */
  measures: Record<string, number>;
};

export type MeasureHistory = { asset_id: string; column: string; points: MeasurePoint[] };

/** Where a reading is expected (spec 025); `unusual` only on the interval the newest scan was judged by. */
export type MeasureInterval = { expected: number; low: number; high: number; scores: number; unusual?: boolean };

/** One measure's thresholds: the newest scan against the scans before it, and the next scan's interval. */
export type MeasureThreshold = {
  value: number | null;
  newest: MeasureInterval | null;
  next: MeasureInterval | null;
  scans: number;
  scans_needed: number;
};

export type MeasureThresholds = {
  asset_id: string;
  column: string;
  rate: number;
  period: number | null;
  measures: Record<string, MeasureThreshold>;
};

/** A stored table with its columns (`GET /api/assets/{id}`). */
export type AssetDetail = Asset & {
  columns: { name: string; position: number; physical_type: string; logical_type: string; semantic_type: string | null; role: string }[];
};

export type HistoryPoint = {
  scan_id: string;
  finished_at: string;
  trigger: ScanTrigger;
  overall: number | null;
  low: number | null;
  high: number | null;
  checks: number;
  dimensions: Partial<Record<Dimension, DimensionScore>>;
};

/** What importing a data contract did (spec 033). */
export interface ContractImport {
  created: number;
  updated: number;
  unchanged: number;
  skipped: { where: string; reason: string }[];
}

// --- Alerts (spec 035 API, spec 038 console) -------------------------------------------

/** A channel's kind: one email address or one http(s) webhook URL. */
export type AlertChannelKind = "email" | "webhook";

/** Where a workspace's alerts go (`GET /api/alerts/channels`). `secret_ref` names the
 * `SAHIFA_ALERT_*` variable holding a webhook's HMAC secret; its value never leaves the server. */
export type AlertChannel = InWorkspace & {
  id: string;
  kind: AlertChannelKind;
  target: string;
  secret_ref: string | null;
  enabled: boolean;
  created_at: string;
  created_by: string;
};

/** The body of `POST /api/alerts/channels`. */
export type AlertChannelCreate = {
  kind: AlertChannelKind;
  target: string;
  secret_ref?: string | null;
  enabled?: boolean;
  workspace_id?: string;
};

/** What an alert is about: a finding opened, a finding reopened, or the store's score dropped. */
export type AlertEvent = "finding_opened" | "finding_reopened" | "score_drop";

export type AlertDeliveryStatus = "pending" | "sent" | "failed";

/** One alert queued for one channel and one change (`GET /api/alerts/deliveries`). The payload
 * is not repeated here; the outbox keeps its secrets to itself. */
export type AlertDelivery = InWorkspace & {
  id: string;
  channel_id: string;
  scan_id: string;
  finding_id: string | null;
  event: string;
  status: string;
  attempts: number;
  created_at: string;
  last_attempt_at: string | null;
  sent_at: string | null;
  error: string | null;
};

export type AlertDeliveryFilters = { channel_id?: string; status_filter?: AlertDeliveryStatus };

// --- Column lineage (API of spec 044, console spec 053) --------------------------------------

/** One end of a lineage edge: the asset's namespace and name, and the column. */
export type LineageColumn = { namespace: string; asset: string; column: string; label: string };

/** One stored edge: the upstream column the downstream column derives from (spec 044). */
export type LineageEdge = {
  source: "view" | "dbt" | "openlineage";
  upstream: LineageColumn;
  downstream: LineageColumn;
  expression: string | null;
  scan_id: string | null;
};

/** `GET /api/connections/{id}/lineage`: every stored edge of the connection, downstream first. */
export type ConnectionLineage = InWorkspace & { connection_id: string; edges: LineageEdge[] };

/** One upstream column of a finding's column; `finding_id` names an open finding on it. */
export type UpstreamColumn = {
  namespace: string;
  asset: string;
  column: string;
  label: string;
  depth: number;
  root: boolean;
  path: string[];
  finding_id: string | null;
  finding_severity: Severity | null;
};

/** `GET /api/findings/{id}/lineage`: where a finding's columns come from (spec 044). */
export type FindingLineage = InWorkspace & {
  finding_id: string;
  connection_id: string;
  asset: string;
  columns: string[];
  upstream: UpstreamColumn[];
  message: string | null;
};

// Thin fetch wrapper with one typed function per route of specs 004, 007, 009, 010, 016 and 020. Every non-2xx answer
// becomes an ApiError carrying the API's `detail` as its message. Every request carries the
// CSRF header and the session cookie; a 401 sends the user to /login (spec 006).
import type {
  AlertChannel,
  AlertChannelCreate,
  AlertDelivery,
  AlertDeliveryFilters,
  Asset,
  AssetDetail,
  AuditEntry,
  AuditFilters,
  CheckAction,
  ContractImport,
  CustomRule,
  Connection,
  ConnectionCreate,
  ConnectionLineage,
  ConnectionTest,
  Explanation,
  Finding,
  FindingAction,
  FindingChange,
  FindingFilters,
  FindingLineage,
  FindingsSearch,
  Health,
  HistoryPoint,
  MeasureHistory,
  MeasureThresholds,
  Invitation,
  InvitationAccepted,
  InvitationCreated,
  InvitationLookup,
  Page,
  Scan,
  ScanCreate,
  ScanReport,
  Schedule,
  ScheduleSave,
  StoredCheck,
  StoredFinding,
  StoredFindingDetail,
  UserMatch,
  ValueCount,
  Version,
  Workspace,
  WorkspaceRole,
  Member,
} from "./types";

const HEADERS = { Accept: "application/json", "X-Sahifa-Request": "1" };

// Called on any 401: the router sends the user to /login with the current path (spec 006).
let onUnauthorized: (() => void) | null = null;

/** Register what happens when the session is missing or expired. */
export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

/** Where test users say what does not work (spec 023). */
export const FEEDBACK_URL = "https://github.com/Sira-Labs/Sahifa/issues/new/choose";
/** The note on what Sahifa reads, keeps and deletes (spec 023). */
export const DATA_NOTE_URL = "https://github.com/Sira-Labs/Sahifa/blob/main/docs/guides/your-data.md";

/** A failed request. `status` is 0 when the API could not be reached at all; `requestId` is
 * the answer's `X-Request-ID`, the reference the operator finds in the API's log (spec 023). */
export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly body: unknown = null,
    public readonly requestId: string | null = null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** Parsed JSON of a body, or null. */
function parseJson(body: string): unknown {
  try {
    return JSON.parse(body);
  } catch {
    return null;
  }
}

type ValidationItem = { loc?: (string | number)[]; msg?: string };

/** The server's `detail` as one line: a string, or FastAPI's validation list as `field: msg`. */
export function detailText(detail: unknown): string | null {
  if (typeof detail === "string") return detail || null;
  if (Array.isArray(detail)) {
    const parts = (detail as ValidationItem[]).map((item) => {
      const field = item.loc?.filter((p) => p !== "body").join(".");
      return field ? `${field}: ${item.msg ?? "invalid"}` : (item.msg ?? "invalid");
    });
    return parts.length ? parts.join("; ") : null;
  }
  if (detail && typeof detail === "object" && "message" in detail) return String((detail as { message: unknown }).message);
  return null;
}

// What to say when the API answered without a usable `detail`.
const STATUS_TEXT: Record<number, string> = {
  400: "The request was not accepted",
  401: "Your session has ended; sign in again",
  403: "This account has no access",
  404: "Not found",
  409: "The report is not ready yet",
  413: "The upload is too large",
  415: "This file type is not accepted",
  422: "The request was not valid",
  429: "Too many requests; wait a moment and try again",
  500: "The API failed while answering",
  502: "The API is not reachable behind the proxy",
  503: "The API is unavailable",
  504: "The API took too long to answer",
  507: "The server is low on disk space",
};

// What to do about a failed request, where the status says it (spec 022). Statuses that are
// missing here carry a message that already says what is wrong.
const STATUS_ADVICE: Record<number, string> = {
  0: "Check that the API is running and reachable (docker compose ps), then retry.",
  403: "Ask an admin of the workspace for the editor role, or pick another workspace.",
  413: "Split the files, or raise SAHIFA_MAX_UPLOAD_MB on the API.",
  415: "Accepted are CSV, TSV, Parquet and JSON lines; text files as UTF-8.",
  429: "Wait a minute, then retry.",
  500: "Retrying may work. If it does not, the API's log has the cause.",
  502: "The API is starting or down: check its container and its log, then retry.",
  503: "The API is starting or down: check its container and its log, then retry.",
  504: "The API is starting or down: check its container and its log, then retry.",
  507: "Free disk space on the server, or lower SAHIFA_UPLOAD_TTL_DAYS.",
};

/** The reference to show for `error`: the answer's request id when the API failed (500 and
 * above), where the operator has a log line to look up. Null for refused or invalid requests,
 * whose message is the answer. */
export function errorReference(error: unknown): string | null {
  return error instanceof ApiError && error.status >= 500 ? error.requestId : null;
}

/** One sentence on what to do about `error`, or null when its message says it all. */
export function errorAdvice(error: unknown): string | null {
  return error instanceof ApiError ? (STATUS_ADVICE[error.status] ?? null) : null;
}

/** Fallback message for a status without a usable body. */
export function statusMessage(status: number, statusText = ""): string {
  const known = STATUS_TEXT[status];
  return known ? `${known} (${status})` : `${status} ${statusText}`.trim();
}

/** Error text from a response body: a JSON `message` for people (403 `no_access`), else its
 * `detail`, else short plain text; HTML pages keep the fallback. */
export function errorMessage(body: string, fallback: string): string {
  try {
    const parsed = JSON.parse(body) as { detail?: unknown; message?: unknown } | null;
    if (typeof parsed?.message === "string" && parsed.message) return parsed.message;
    return detailText(parsed?.detail) ?? fallback;
  } catch {
    const text = body.trim();
    return text && !text.startsWith("<") ? text.slice(0, 300) : fallback;
  }
}

/** Fetch JSON; throws ApiError with the server's detail. A 401 also triggers the unauthorized
 * handler; 204 resolves to undefined. */
async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, { credentials: "same-origin", ...init, headers: { ...HEADERS, ...init.headers } });
  } catch {
    throw new ApiError(0, "Cannot reach the Sahifa API. Check your connection and try again.");
  }
  if (!res.ok) {
    const body = await res.text();
    if (res.status === 401) onUnauthorized?.();
    throw new ApiError(
      res.status,
      errorMessage(body, statusMessage(res.status, res.statusText)),
      parseJson(body),
      res.headers.get("X-Request-ID"),
    );
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

/** GET a JSON resource. */
export function apiGet<T>(path: string): Promise<T> {
  return request<T>(path);
}

/** Send a JSON body with an unsafe method. */
export function apiSend<T>(method: "POST" | "PUT" | "PATCH" | "DELETE", path: string, body?: unknown): Promise<T> {
  return request<T>(path, {
    method,
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

/** Query string from the defined parameters, with a leading `?` or empty. */
export function query(params: Record<string, string | number | undefined | null>): string {
  const q = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value !== undefined && value !== null && value !== "") q.set(key, String(value));
  const s = q.toString();
  return s ? `?${s}` : "";
}

const enc = encodeURIComponent;

type RawFinding = Partial<Finding> & {
  column_name?: string | null;
  evidence?: {
    examples?: ValueCount[];
    sql?: string | null;
    check_id?: string;
    title?: string;
    examples_skipped?: boolean;
    explanation?: Explanation | null;
  } | null;
};

/** A finding row as the page expects it. The findings table stores `column_name` and an
 * `evidence` object; the report embeds the core `Finding`. Both shapes are accepted. */
export function normalizeFinding(raw: RawFinding): Finding {
  const evidence = raw.evidence ?? {};
  const checkType = raw.check_type ?? "";
  return {
    id: raw.id,
    finding_id: raw.finding_id ?? null,
    finding_status: raw.finding_status ?? null,
    check_id: raw.check_id ?? evidence.check_id ?? checkType,
    check_type: checkType,
    title: raw.title ?? evidence.title ?? checkType,
    asset: raw.asset ?? "",
    column: raw.column ?? raw.column_name ?? null,
    dimension: raw.dimension ?? "validity",
    severity: raw.severity ?? "low",
    evaluated: raw.evaluated ?? 0,
    failed: raw.failed ?? 0,
    ratio: raw.ratio ?? 1,
    low: raw.low ?? raw.ratio ?? 1,
    high: raw.high ?? raw.ratio ?? 1,
    summary: raw.summary ?? "",
    next_step: raw.next_step ?? "",
    examples: raw.examples ?? evidence.examples ?? [],
    sql: raw.sql ?? evidence.sql ?? null,
    examples_skipped: raw.examples_skipped ?? evidence.examples_skipped ?? false,
    explanation: raw.explanation ?? evidence.explanation ?? null,
  };
}

const ALL_FINDING_STATUSES = ["open", "acknowledged", "resolved", "muted"] as const;

/** Query string of `GET /api/findings`. The default view sends no status: the API's default is
 * the findings needing attention (open, acknowledged, muted). */
export function findingsQuery(search: FindingsSearch, cursor?: string, limit = 50, workspaceId?: string): string {
  const q = new URLSearchParams();
  const view = search.status ?? "attention";
  if (view === "all") for (const s of ALL_FINDING_STATUSES) q.append("status", s);
  else if (view !== "attention") q.append("status", view);
  if (search.severity) q.append("severity", search.severity);
  if (search.connection) q.append("connection_id", search.connection);
  if (workspaceId) q.append("workspace_id", workspaceId);
  q.append("limit", String(limit));
  if (cursor) q.append("cursor", cursor);
  return `?${q.toString()}`;
}

/** Multipart body of an upload scan. */
export function uploadForm(files: File[], sampleRows?: number, workspaceId?: string): FormData {
  const form = new FormData();
  for (const file of files) form.append("files", file, file.name);
  if (sampleRows !== undefined) form.append("sample_rows", String(sampleRows));
  if (workspaceId) form.append("workspace_id", workspaceId);
  return form;
}

async function historyOrNull(path: string): Promise<HistoryPoint[] | null> {
  try {
    return (await apiGet<{ points: HistoryPoint[] }>(path)).points;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404 && (error.body as { detail?: unknown } | null)?.detail === "scan_not_in_history")
      return null;
    throw error;
  }
}

export const api = {
  health: () => apiGet<Health>("/healthz"),
  version: () => apiGet<Version>("/api/version"),

  listConnections: (workspaceId?: string) => apiGet<{ items: Connection[] }>(`/api/connections${query({ workspace_id: workspaceId })}`),
  getConnection: (id: string) => apiGet<Connection>(`/api/connections/${enc(id)}`),
  createConnection: (body: ConnectionCreate) => apiSend<Connection>("POST", "/api/connections", body),
  testConnection: (id: string) => apiSend<ConnectionTest>("POST", `/api/connections/${enc(id)}/test`),
  /** The connection's schedule, or null when it has none (404 `no_schedule`). */
  getSchedule: async (connectionId: string): Promise<Schedule | null> => {
    try {
      return await apiGet<Schedule>(`/api/connections/${enc(connectionId)}/schedule`);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404 && (error.body as { detail?: unknown } | null)?.detail === "no_schedule")
        return null;
      throw error;
    }
  },
  saveSchedule: (connectionId: string, body: ScheduleSave) =>
    apiSend<Schedule>("PUT", `/api/connections/${enc(connectionId)}/schedule`, body),
  deleteSchedule: (connectionId: string) => apiSend<void>("DELETE", `/api/connections/${enc(connectionId)}/schedule`),

  createScan: (body: ScanCreate) => apiSend<Scan>("POST", "/api/scans", body),
  uploadScan: (files: File[], sampleRows?: number, workspaceId?: string) =>
    request<Scan>("/api/scans/upload", { method: "POST", body: uploadForm(files, sampleRows, workspaceId) }),
  /** Scan the demo shop (spec 022); the workspace only when the person may upload to several. */
  demoScan: (workspaceId?: string) =>
    request<Scan>("/api/scans/demo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(workspaceId ? { workspace_id: workspaceId } : {}),
    }),
  listScans: (cursor?: string, limit = 25, workspaceId?: string) =>
    apiGet<Page<Scan>>(`/api/scans${query({ limit, cursor, workspace_id: workspaceId })}`),
  getScan: (id: string) => apiGet<Scan>(`/api/scans/${enc(id)}`),
  getReport: (id: string) => apiGet<ScanReport>(`/api/scans/${enc(id)}/report`),
  listFindings: async (id: string, filters: FindingFilters = {}) => {
    const page = await apiGet<{ items: RawFinding[] }>(
      `/api/scans/${enc(id)}/findings${query({ severity: filters.severity, dimension: filters.dimension, asset: filters.asset })}`,
    );
    return { items: page.items.map(normalizeFinding) };
  },

  listAssets: (connectionId: string, cursor?: string, limit = 200) =>
    apiGet<Page<Asset>>(`/api/assets${query({ connection_id: connectionId, limit, cursor })}`),
  /** The stored asset of a connection with this label, or null; walks the pages. */
  findAsset: async (connectionId: string, label: string): Promise<Asset | null> => {
    let cursor: string | undefined;
    do {
      const page = await api.listAssets(connectionId, cursor);
      const found = page.items.find((a) => a.label === label);
      if (found) return found;
      cursor = page.next_cursor ?? undefined;
    } while (cursor);
    return null;
  },
  /** The store's score history ending at `scanId` (spec 011), or null when that scan has no
   * store score (404 `scan_not_in_history`). */
  storeHistory: (connectionId: string, scanId: string) =>
    historyOrNull(`/api/connections/${enc(connectionId)}/history${query({ scan_id: scanId })}`),
  /** A table's score history ending at `scanId`, or null when that scan has no score for it. */
  assetHistory: (assetId: string, scanId: string) =>
    historyOrNull(`/api/assets/${enc(assetId)}/history${query({ scan_id: scanId })}`),
  getAsset: (assetId: string) => apiGet<AssetDetail>(`/api/assets/${enc(assetId)}`),
  /** What the last scans measured on one column of a table, oldest first (spec 024). */
  columnMeasures: (assetId: string, column: string) =>
    apiGet<MeasureHistory>(`/api/assets/${enc(assetId)}/measures${query({ column })}`),
  columnThresholds: (assetId: string, column: string) =>
    apiGet<MeasureThresholds>(`/api/assets/${enc(assetId)}/measures/thresholds${query({ column })}`),
  /** Where the asset's ODCS contract is downloaded (spec 033). */
  contractUrl: (assetId: string) => `/api/assets/${enc(assetId)}/contract`,
  /** Import a contract's rules as manual checks of the asset; the body is the YAML as it is. */
  importContract: (assetId: string, text: string) =>
    request<ContractImport>(`/api/assets/${enc(assetId)}/contract`, {
      method: "POST",
      headers: { "Content-Type": "application/yaml" },
      body: text,
    }),
  /** Write a custom rule for the asset (spec 034); a refusal is a 422 with the reason. */
  createCustomCheck: (assetId: string, rule: CustomRule & { name: string }) =>
    apiSend<StoredCheck>("POST", `/api/assets/${enc(assetId)}/checks`, rule),
  editCustomCheck: (check: Pick<StoredCheck, "id" | "version">, rule: CustomRule) =>
    apiSend<StoredCheck>("PATCH", `/api/checks/${enc(check.id)}`, { version: check.version, ...rule }),
  listChecks: (assetId: string) => apiGet<StoredCheck[]>(`/api/checks${query({ asset_id: assetId })}`),
  changeCheck: (check: Pick<StoredCheck, "id" | "version">, action: CheckAction) =>
    apiSend<StoredCheck>("POST", `/api/checks/${enc(check.id)}/${action}`, { version: check.version }),

  listStoredFindings: (search: FindingsSearch, cursor?: string, limit = 50, workspaceId?: string) =>
    apiGet<Page<StoredFinding>>(`/api/findings${findingsQuery(search, cursor, limit, workspaceId)}`),
  getStoredFinding: (id: string) => apiGet<StoredFindingDetail>(`/api/findings/${enc(id)}`),
  /** Where a finding's columns come from, followed upstream (API spec 044, console spec 053). */
  getFindingLineage: (findingId: string) => apiGet<FindingLineage>(`/api/findings/${enc(findingId)}/lineage`),
  /** A connection's stored lineage edges; an upload connection (404) has none, so null (spec 053). */
  connectionLineage: async (connectionId: string): Promise<ConnectionLineage | null> => {
    try {
      return await apiGet<ConnectionLineage>(`/api/connections/${enc(connectionId)}/lineage`);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  },
  changeFinding: (finding: Pick<StoredFinding, "id" | "version">, action: FindingAction, change: FindingChange = {}) =>
    apiSend<StoredFinding>("POST", `/api/findings/${enc(finding.id)}/${action}`, { version: finding.version, ...change }),

  listWorkspaces: () => apiGet<Workspace[]>("/api/workspaces"),
  createWorkspace: (name: string) => apiSend<Workspace>("POST", "/api/workspaces", { name }),
  renameWorkspace: (id: string, name: string) => apiSend<Workspace>("PATCH", `/api/workspaces/${enc(id)}`, { name }),
  listMembers: (id: string) => apiGet<Member[]>(`/api/workspaces/${enc(id)}/members`),
  putMember: (id: string, userId: string, role: WorkspaceRole) =>
    apiSend<Member>("PUT", `/api/workspaces/${enc(id)}/members/${enc(userId)}`, { role }),
  removeMember: (id: string, userId: string) => apiSend<void>("DELETE", `/api/workspaces/${enc(id)}/members/${enc(userId)}`),
  searchUsers: (q: string) => apiGet<UserMatch[]>(`/api/users${query({ q })}`),
  listAudit: (filters: AuditFilters, cursor?: string, workspaceId?: string, limit = 50) =>
    apiGet<Page<AuditEntry>>(
      `/api/audit${query({ action: filters.action, actor: filters.actor, workspace_id: workspaceId, cursor, limit })}`,
    ),
  moveConnection: (id: string, workspaceId: string) =>
    apiSend<Connection>("PUT", `/api/connections/${enc(id)}/workspace`, { workspace_id: workspaceId }),
  deleteWorkspace: (id: string, confirm: string) => apiSend<void>("DELETE", `/api/workspaces/${enc(id)}`, { confirm }),

  // Invitations (spec 020). Tokens travel in request bodies only, never in a URL.
  createInvitation: (workspaceId: string, email: string, role: WorkspaceRole) =>
    apiSend<InvitationCreated>("POST", `/api/workspaces/${enc(workspaceId)}/invitations`, { email, role }),
  listInvitations: (workspaceId: string) => apiGet<Invitation[]>(`/api/workspaces/${enc(workspaceId)}/invitations`),
  revokeInvitation: (id: string) => apiSend<void>("DELETE", `/api/invitations/${enc(id)}`),
  lookupInvitation: (token: string) => apiSend<InvitationLookup>("POST", "/api/invitations/lookup", { token }),
  acceptInvitation: (token: string) => apiSend<InvitationAccepted>("POST", "/api/invitations/accept", { token }),

  // Alerts (spec 035 API, spec 038 console). Channels are an admin's; deliveries a viewer's.
  listAlertChannels: (workspaceId?: string) =>
    apiGet<{ items: AlertChannel[] }>(`/api/alerts/channels${query({ workspace_id: workspaceId })}`),
  createAlertChannel: (body: AlertChannelCreate) => apiSend<AlertChannel>("POST", "/api/alerts/channels", body),
  setAlertChannelEnabled: (id: string, enabled: boolean) =>
    apiSend<AlertChannel>("PATCH", `/api/alerts/channels/${enc(id)}`, { enabled }),
  deleteAlertChannel: (id: string) => apiSend<void>("DELETE", `/api/alerts/channels/${enc(id)}`),
  listAlertDeliveries: (filters: AlertDeliveryFilters = {}) =>
    apiGet<{ items: AlertDelivery[] }>(
      `/api/alerts/deliveries${query({ channel_id: filters.channel_id, status_filter: filters.status_filter })}`,
    ),
};

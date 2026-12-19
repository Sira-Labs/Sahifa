import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState, type FormEvent } from "react";
import { api } from "../api";
import { Chip, type Tone } from "../components/Chips";
import { ErrorPanel } from "../components/ErrorPanel";
import { formatLocalTime } from "../format";
import type { AlertChannel, AlertChannelCreate, AlertChannelKind, AlertDelivery, AlertDeliveryStatus } from "../types";
import { VIEWER_REASON, allows, editableWorkspaces, useMe, useShowsWorkspaces, useWorkspaceFilter } from "../workspace";

/** Editing a channel is an admin's: an alert carries finding summaries out of the install. */
export const ADMIN_REASON = "Only a workspace admin can change alert channels.";

const EVENTS: Record<string, string> = {
  finding_opened: "Finding opened",
  finding_reopened: "Finding reopened",
  score_drop: "Score dropped",
};

const DELIVERY_STATUS: Record<string, { tone: Tone; label: string }> = {
  pending: { tone: "info", label: "Pending" },
  sent: { tone: "ok", label: "Sent" },
  failed: { tone: "bad", label: "Failed" },
};

/** Why a button is disabled: the admin who may change channels, or the viewer note (spec 016). */
function changeReason(role: AlertChannel["role"]): string | null {
  if (allows(role, "admin")) return null;
  return role === "editor" ? ADMIN_REASON : VIEWER_REASON;
}

function DeliveryChip({ status }: { status: string }) {
  const known = DELIVERY_STATUS[status];
  return <Chip tone={known?.tone ?? "muted"}>{known?.label ?? status}</Chip>;
}

/** The form that adds a channel: one email address or one webhook URL (spec 035). An admin of
 * several workspaces picks the one the channel belongs to; with one, the API picks it. */
function AddChannel({ adminOf }: { adminOf: { id: string; name: string; is_default: boolean }[] }) {
  const kindId = useId();
  const targetId = useId();
  const secretId = useId();
  const enabledId = useId();
  const workspaceId = useId();
  const client = useQueryClient();
  const filter = useWorkspaceFilter();
  const [kind, setKind] = useState<AlertChannelKind>("email");
  const [target, setTarget] = useState("");
  const [secret, setSecret] = useState("");
  const [enabled, setEnabled] = useState(true);
  const preferred = adminOf.find((w) => w.id === filter)?.id ?? adminOf.find((w) => w.is_default)?.id ?? adminOf[0]?.id ?? "";
  // Until the admin picks a workspace themselves, the header filter preselects it.
  const [picked, setPicked] = useState<string | null>(null);
  const chosen = picked && adminOf.some((w) => w.id === picked) ? picked : preferred;
  const create = useMutation({
    mutationFn: (body: AlertChannelCreate) => api.createAlertChannel(body),
    onSuccess: () => {
      setTarget("");
      setSecret("");
      setEnabled(true);
      void client.invalidateQueries({ queryKey: ["alert-channels"] });
      void client.invalidateQueries({ queryKey: ["alert-deliveries"] });
      void client.invalidateQueries({ queryKey: ["audit"] });
    },
  });

  function submit(e: FormEvent) {
    e.preventDefault();
    const trimmed = target.trim();
    if (!trimmed) return;
    const body: AlertChannelCreate = { kind, target: trimmed, enabled };
    if (adminOf.length > 1 && chosen) body.workspace_id = chosen;
    if (kind === "webhook" && secret.trim()) body.secret_ref = secret.trim();
    create.mutate(body);
  }

  // A failed submission's message belongs to the values it sent: editing any field clears it.
  // While a submission is pending the fields are disabled, so it keeps its message.
  function edited() {
    if (!create.isPending) create.reset();
  }
  const busy = create.isPending;

  return (
    <form className="card stack-sm" aria-label="Add an alert channel" onSubmit={submit}>
      <h2>Add a channel</h2>
      <p className="muted text-sm">
        An alert goes to every enabled channel of the workspace when a scan opens a finding, reopens a resolved
        one, or the store&apos;s score drops beyond its interval.
      </p>
      <div className="inline-form">
        <label htmlFor={kindId} className="field-label">
          Kind
        </label>
        <select
          id={kindId}
          className="input input-small"
          value={kind}
          disabled={busy}
          onChange={(e) => {
            setKind(e.target.value as AlertChannelKind);
            edited();
          }}
        >
          <option value="email">Email</option>
          <option value="webhook">Webhook</option>
        </select>
      </div>
      <div className="inline-form">
        <label htmlFor={targetId} className="field-label">
          {kind === "email" ? "Email address" : "Webhook URL"}
        </label>
        <input
          id={targetId}
          className="input"
          type={kind === "email" ? "email" : "url"}
          maxLength={2000}
          value={target}
          disabled={busy}
          placeholder={kind === "email" ? "ops@example.org" : "https://ops.example.org/hooks/sahifa"}
          onChange={(e) => {
            setTarget(e.target.value);
            edited();
          }}
        />
      </div>
      {kind === "webhook" && (
        <div className="inline-form">
          <label htmlFor={secretId} className="field-label">
            Signing secret variable (optional)
          </label>
          <input
            id={secretId}
            className="input"
            maxLength={200}
            value={secret}
            disabled={busy}
            placeholder="SAHIFA_ALERT_OPS"
            onChange={(e) => {
              setSecret(e.target.value);
              edited();
            }}
          />
          <p className="muted text-sm">
            The name of a <code>SAHIFA_ALERT_*</code> variable on the API, never the secret itself.
          </p>
        </div>
      )}
      {adminOf.length > 1 && (
        <div className="inline-form">
          <label htmlFor={workspaceId} className="field-label">
            Workspace
          </label>
          <select
            id={workspaceId}
            className="input input-small"
            value={chosen}
            disabled={busy}
            onChange={(e) => {
              setPicked(e.target.value);
              edited();
            }}
          >
            {adminOf.map((w) => (
              <option key={w.id} value={w.id}>
                {w.name}
              </option>
            ))}
          </select>
        </div>
      )}
      <div className="inline-form">
        <input
          id={enabledId}
          type="checkbox"
          checked={enabled}
          disabled={busy}
          onChange={(e) => {
            setEnabled(e.target.checked);
            edited();
          }}
        />
        <label htmlFor={enabledId}>Send alerts to this channel</label>
      </div>
      <div>
        <button type="submit" className="btn btn-primary btn-small" disabled={create.isPending || !target.trim()}>
          {create.isPending ? "Adding…" : "Add channel"}
        </button>
      </div>
      {create.isError && (
        <p role="alert" className="text-bad">
          {create.error.message}
        </p>
      )}
    </form>
  );
}

/** One channel row: switch it on or off, or remove it (admin); a viewer reads it, and the
 * buttons say why they are disabled. */
function ChannelRow({ channel, showWorkspace }: { channel: AlertChannel; showWorkspace: boolean }) {
  const client = useQueryClient();
  const reason = changeReason(channel.role);
  const done = () => {
    void client.invalidateQueries({ queryKey: ["alert-channels"] });
    void client.invalidateQueries({ queryKey: ["alert-deliveries"] });
    void client.invalidateQueries({ queryKey: ["audit"] });
  };
  const toggle = useMutation({
    mutationFn: () => api.setAlertChannelEnabled(channel.id, !channel.enabled),
    onSuccess: done,
  });
  const remove = useMutation({ mutationFn: () => api.deleteAlertChannel(channel.id), onSuccess: done });
  // The row shows one error at a time: the last action's. A mutation keeps its error until it
  // is reset, so starting one clears the other (review of #97).
  const startToggle = () => {
    remove.reset();
    toggle.mutate();
  };
  const startRemove = () => {
    toggle.reset();
    remove.mutate();
  };
  const error = toggle.error ?? remove.error;

  return (
    <tr>
      <th scope="row" data-label="Target" className="break-anywhere">
        {channel.target}
      </th>
      <td data-label="Kind">{channel.kind === "webhook" ? "Webhook" : "Email"}</td>
      <td data-label="Signing secret">
        {channel.secret_ref ? <code className="break-anywhere">{channel.secret_ref}</code> : "—"}
      </td>
      {showWorkspace && <td data-label="Workspace">{channel.workspace?.name ?? "—"}</td>}
      <td data-label="Status">
        <Chip tone={channel.enabled ? "ok" : "muted"} title={channel.enabled ? undefined : "Switched off"}>
          {channel.enabled ? "On" : "Off"}
        </Chip>
      </td>
      <td data-label="Added" className="num">
        {formatLocalTime(channel.created_at)}
      </td>
      <td data-label="Actions">
        <div className="row-actions">
          <button
            type="button"
            className="btn btn-small"
            disabled={reason !== null || toggle.isPending}
            title={reason ?? undefined}
            aria-label={`${channel.enabled ? "Switch off" : "Switch on"} ${channel.target}`}
            onClick={startToggle}
          >
            {channel.enabled ? "Switch off" : "Switch on"}
          </button>
          <button
            type="button"
            className="btn btn-small btn-quiet"
            disabled={reason !== null || remove.isPending}
            title={reason ?? undefined}
            aria-label={`Remove ${channel.target}`}
            onClick={startRemove}
          >
            Remove
          </button>
        </div>
        {error && (
          <p role="alert" className="text-bad text-sm">
            {error.message}
          </p>
        )}
      </td>
    </tr>
  );
}

/** `/alerts` (spec 038): a workspace's alert channels and what they sent. The channels are the
 * admin's to add, switch off and remove; a viewer reads them and the deliveries. */
export function Alerts() {
  const workspace = useWorkspaceFilter();
  const showWorkspace = useShowsWorkspaces();
  const me = useMe();
  const channelId = useId();
  const statusId = useId();
  const [deliveriesOf, setDeliveriesOf] = useState("");
  const [status, setStatus] = useState<AlertDeliveryStatus | "">("");
  const adminOf = editableWorkspaces(me.data).filter((w) => w.role === "admin");

  const channels = useQuery({
    queryKey: ["alert-channels", workspace ?? null],
    queryFn: () => api.listAlertChannels(workspace),
  });
  const items = channels.data?.items ?? [];
  // A channel filter that no longer exists (its channel was removed, or the header switched to
  // another workspace) is not applied: the select and the request must agree.
  const channelFilter = items.some((c) => c.id === deliveriesOf) ? deliveriesOf : "";
  const deliveries = useQuery({
    queryKey: ["alert-deliveries", workspace ?? null, channelFilter, status],
    queryFn: () =>
      api.listAlertDeliveries({
        channel_id: channelFilter || undefined,
        status_filter: status || undefined,
      }),
  });
  // The deliveries route has no workspace parameter (spec 035): narrow its 200 newest here.
  const sent = (deliveries.data?.items ?? []).filter((d) => !workspace || d.workspace?.id === workspace);
  // The narrowing dropped rows of other workspaces: the list is not complete for this workspace,
  // and the page says so instead of implying it is (spec 038 §4).
  const narrowed = Boolean(workspace) && (deliveries.data?.items.length ?? 0) > sent.length;
  const targetOf = new Map(items.map((c) => [c.id, c.target]));

  return (
    <section aria-labelledby="alerts-heading" className="stack">
      <div className="page-head">
        <div>
          <p className="eyebrow">Notifications</p>
          <h1 id="alerts-heading">Alerts</h1>
        </div>
      </div>
      <p className="muted lede">
        Where a workspace&apos;s alerts go: email addresses and webhook URLs. Each change is sent once to every
        enabled channel — a finding opened, a finding reopened, or the store&apos;s score below its interval. An
        alert carries the finding&apos;s summary, severity and check and the scores, never a value from the data.
      </p>

      {adminOf.length > 0 && <AddChannel adminOf={adminOf} />}

      {channels.isPending && <p role="status">Loading the channels…</p>}
      {channels.isError && (
        <ErrorPanel title="Could not load the alert channels" error={channels.error} onRetry={() => void channels.refetch()} />
      )}
      {channels.isSuccess && items.length === 0 && (
        <div className="card">
          <p className="font-semibold">No alert channels yet</p>
          <p className="muted">
            {adminOf.length > 0
              ? "Add an email address or a webhook URL above; the next change of a scan is sent to it."
              : "An admin of the workspace adds an email address or a webhook URL here."}
          </p>
        </div>
      )}
      {items.length > 0 && (
        <div className="table-card">
          <table className="rtable">
            <caption className="sr-only">Alert channels</caption>
            <thead>
              <tr>
                <th scope="col">Target</th>
                <th scope="col">Kind</th>
                <th scope="col">Signing secret</th>
                {showWorkspace && <th scope="col">Workspace</th>}
                <th scope="col">Status</th>
                <th scope="col">Added</th>
                <th scope="col">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {items.map((c) => (
                <ChannelRow key={c.id} channel={c} showWorkspace={showWorkspace} />
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div className="page-head" id="deliveries">
        <div>
          <h2>What was sent</h2>
        </div>
      </div>
      <p className="muted">The 200 most recent alerts, newest first. A failed alert is retried.</p>
      {narrowed && (
        <p className="muted" data-testid="workspace-narrowed">
          Only this workspace&apos;s alerts among the 200 most recent of all your workspaces are shown;
          alerts of this workspace older than those are not listed.
        </p>
      )}
      <div className="card filters" aria-label="Filter the deliveries">
        <div className="filter">
          <label htmlFor={channelId} className="field-label">
            Channel
          </label>
          <select
            id={channelId}
            className="input"
            value={channelFilter}
            onChange={(e) => setDeliveriesOf(e.target.value)}
          >
            <option value="">All channels</option>
            {items.map((c) => (
              <option key={c.id} value={c.id}>
                {c.target}
              </option>
            ))}
          </select>
        </div>
        <div className="filter">
          <label htmlFor={statusId} className="field-label">
            Status
          </label>
          <select
            id={statusId}
            className="input"
            value={status}
            onChange={(e) => setStatus(e.target.value as AlertDeliveryStatus | "")}
          >
            <option value="">All</option>
            <option value="pending">Pending</option>
            <option value="sent">Sent</option>
            <option value="failed">Failed</option>
          </select>
        </div>
      </div>

      {deliveries.isPending && <p role="status">Loading the deliveries…</p>}
      {deliveries.isError && (
        <ErrorPanel
          title="Could not load the deliveries"
          error={deliveries.error}
          onRetry={() => void deliveries.refetch()}
        />
      )}
      {deliveries.isSuccess && sent.length === 0 && (
        <p className="muted">{workspace || channelFilter || status ? "None of the 200 most recent alerts match." : "Nothing was sent yet."}</p>
      )}
      {sent.length > 0 && (
        <div className="table-card">
          <table className="rtable">
            <caption className="sr-only">Alerts, newest first</caption>
            <thead>
              <tr>
                <th scope="col">Created</th>
                <th scope="col">Event</th>
                <th scope="col">Channel</th>
                {showWorkspace && <th scope="col">Workspace</th>}
                <th scope="col">Status</th>
                <th scope="col">Attempts</th>
                <th scope="col">Sent</th>
                <th scope="col">Error</th>
              </tr>
            </thead>
            <tbody>
              {sent.map((d: AlertDelivery) => (
                <tr key={d.id}>
                  <td data-label="Created" className="num">
                    {formatLocalTime(d.created_at)}
                  </td>
                  <td data-label="Event">{EVENTS[d.event] ?? d.event}</td>
                  <td data-label="Channel" className="break-anywhere">
                    {targetOf.get(d.channel_id) ?? d.channel_id}
                  </td>
                  {showWorkspace && <td data-label="Workspace">{d.workspace?.name ?? "—"}</td>}
                  <td data-label="Status">
                    <DeliveryChip status={d.status} />
                  </td>
                  <td data-label="Attempts" className="num">
                    {d.attempts}
                  </td>
                  <td data-label="Sent" className="num">
                    {d.sent_at ? formatLocalTime(d.sent_at) : "—"}
                  </td>
                  {/* The error text can carry the remote side's answer: untrusted, as text. */}
                  <td data-label="Error" className="text-sm break-anywhere">
                    {d.error ? d.error : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

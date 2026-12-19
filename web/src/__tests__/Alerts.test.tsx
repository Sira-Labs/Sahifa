import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import type { Me } from "../auth";
import { ADMIN_REASON } from "../pages/Alerts";
import type { AlertChannel, AlertChannelCreate, AlertDelivery } from "../types";
import { VIEWER_REASON, setWorkspaceFilter } from "../workspace";
import { DEFAULT_WORKSPACE, ME, json, renderApp, stubFetch } from "./helpers";

const FINANCE = { id: "w0000000-0000-4000-8000-000000000002", name: "Finance", is_default: false };

const EMAIL_ID = "a0000000-0000-4000-8000-000000000001";
const HOOK_ID = "a0000000-0000-4000-8000-000000000002";

function channel(overrides: Partial<AlertChannel> = {}): AlertChannel {
  return {
    id: EMAIL_ID,
    kind: "email",
    target: "ops@example.org",
    secret_ref: null,
    enabled: true,
    created_at: "2026-12-18T09:00:00Z",
    created_by: "dev",
    workspace: { id: DEFAULT_WORKSPACE.id, name: DEFAULT_WORKSPACE.name },
    role: "admin",
    ...overrides,
  };
}

function hook(overrides: Partial<AlertChannel> = {}): AlertChannel {
  return channel({
    id: HOOK_ID,
    kind: "webhook",
    target: "https://ops.example.org/hooks/sahifa",
    secret_ref: "SAHIFA_ALERT_OPS",
    ...overrides,
  });
}

function delivery(overrides: Partial<AlertDelivery> = {}): AlertDelivery {
  return {
    id: "d0000000-0000-4000-8000-000000000001",
    channel_id: EMAIL_ID,
    scan_id: "5ca70000-0000-4000-8000-000000000001",
    finding_id: "f0000000-0000-4000-8000-000000000001",
    event: "finding_opened",
    status: "sent",
    attempts: 1,
    created_at: "2026-12-18T09:05:00Z",
    last_attempt_at: "2026-12-18T09:05:02Z",
    sent_at: "2026-12-18T09:05:02Z",
    error: null,
    workspace: { id: DEFAULT_WORKSPACE.id, name: DEFAULT_WORKSPACE.name },
    role: "admin",
    ...overrides,
  };
}

type Call = { method: string; url: string; body: unknown };

/** A fake alerts API: channels and deliveries change as the server would; every call is kept. */
function serve(
  initial: { channels?: AlertChannel[]; deliveries?: AlertDelivery[] } = {},
  opts: {
    me?: Me;
    failChannels?: boolean;
    failPatch?: boolean;
    failDelete?: boolean;
    onCreate?: (body: unknown) => Response | Promise<Response> | undefined;
  } = {},
) {
  let channels = initial.channels ?? [channel(), hook()];
  const deliveries = initial.deliveries ?? [delivery()];
  const calls: Call[] = [];
  const fetch = stubFetch((url, init) => {
    const method = init?.method ?? "GET";
    const body = init?.body ? (JSON.parse(String(init.body)) as unknown) : null;
    const [path, qs] = url.split("?");
    if (path === "/api/alerts/channels" || path?.startsWith("/api/alerts/channels/")) {
      calls.push({ method, url, body });
      if (path === "/api/alerts/channels" && method === "GET") {
        if (opts.failChannels) return json({ detail: "the database is unavailable" }, 503);
        const ws = new URLSearchParams(qs ?? "").get("workspace_id");
        return { items: channels.filter((c) => !ws || c.workspace?.id === ws) };
      }
      if (path === "/api/alerts/channels" && method === "POST") {
        const override = opts.onCreate?.(body);
        if (override) return override;
        const input = body as AlertChannelCreate;
        const created = channel({
          id: "a0000000-0000-4000-8000-000000000009",
          kind: input.kind,
          target: input.target,
          secret_ref: input.secret_ref ?? null,
          enabled: input.enabled ?? true,
          created_at: "2026-12-18T10:00:00Z",
        });
        channels = [...channels, created];
        return json(created, 201);
      }
      const id = path.split("/").pop();
      if (method === "PATCH") {
        if (opts.failPatch) return json({ detail: "only a workspace admin can change alert channels" }, 403);
        const enabled = (body as { enabled: boolean }).enabled;
        channels = channels.map((c) => (c.id === id ? { ...c, enabled } : c));
        return channels.find((c) => c.id === id)!;
      }
      if (method === "DELETE") {
        if (opts.failDelete) return json({ detail: "the channel could not be removed" }, 500);
        channels = channels.filter((c) => c.id !== id);
        return new Response(null, { status: 204 });
      }
    }
    if (path === "/api/alerts/deliveries") {
      calls.push({ method, url, body });
      const q = new URLSearchParams(qs ?? "");
      const channelId = q.get("channel_id");
      const status = q.get("status_filter");
      return {
        items: deliveries.filter((d) => (!channelId || d.channel_id === channelId) && (!status || d.status === status)),
      };
    }
    throw new Error(`unexpected ${method} ${url}`);
  }, { me: opts.me });
  return { fetch, calls };
}

beforeEach(() => setWorkspaceFilter(null));

describe("the alerts page (spec 038)", () => {
  it("lists the channels and what they sent, newest first, with the event and the status", async () => {
    serve({
      deliveries: [
        delivery(),
        delivery({
          id: "d0000000-0000-4000-8000-000000000002",
          channel_id: HOOK_ID,
          event: "score_drop",
          status: "failed",
          attempts: 3,
          sent_at: null,
          error: "HTTP 502 from the webhook",
        }),
      ],
    });
    renderApp("/alerts");

    const channels = await screen.findByRole("table", { name: "Alert channels" });
    const email = within(channels).getByRole("rowheader", { name: "ops@example.org" }).closest("tr")!;
    expect(within(email).getByText("Email")).toBeTruthy();
    expect(within(email).getByText("On")).toBeTruthy();
    const webhook = within(channels).getByRole("rowheader", { name: "https://ops.example.org/hooks/sahifa" }).closest("tr")!;
    expect(within(webhook).getByText("Webhook")).toBeTruthy();
    expect(within(webhook).getByText("SAHIFA_ALERT_OPS")).toBeTruthy();

    const sent = await screen.findByRole("table", { name: "Alerts, newest first" });
    const rows = within(sent).getAllByRole("row").filter((r) => r.closest("tbody"));
    expect(rows).toHaveLength(2);
    expect(rows[0]!.textContent).toContain("Finding opened");
    expect(rows[0]!.textContent).toContain("Sent");
    expect(rows[0]!.textContent).toContain("ops@example.org");
    expect(rows[1]!.textContent).toContain("Score dropped");
    expect(rows[1]!.textContent).toContain("Failed");
    expect(rows[1]!.textContent).toContain("3");
    expect(rows[1]!.textContent).toContain("HTTP 502 from the webhook");
    // The navigation reaches the page for every workspace member.
    expect(screen.getByRole("link", { name: "Alerts" })).toBeTruthy();
  });

  it("lets an admin add a webhook channel with its signing-secret variable", async () => {
    const { calls } = serve({ channels: [], deliveries: [] });
    renderApp("/alerts");
    const user = userEvent.setup();

    const form = await screen.findByRole("form", { name: "Add an alert channel" });
    // The secret field belongs to a webhook only.
    expect(within(form).queryByLabelText("Signing secret variable (optional)")).toBeNull();
    await user.selectOptions(within(form).getByRole("combobox", { name: "Kind" }), "webhook");
    await user.type(within(form).getByLabelText("Webhook URL"), "  https://ops.example.org/hooks/sahifa  ");
    await user.type(within(form).getByLabelText("Signing secret variable (optional)"), "SAHIFA_ALERT_OPS");
    await user.click(within(form).getByRole("button", { name: "Add channel" }));

    await waitFor(() => {
      const post = calls.find((c) => c.method === "POST");
      expect(post?.body).toEqual({
        kind: "webhook",
        target: "https://ops.example.org/hooks/sahifa",
        secret_ref: "SAHIFA_ALERT_OPS",
        enabled: true,
      });
    });
    const table = await screen.findByRole("table", { name: "Alert channels" });
    expect(within(table).getByRole("rowheader", { name: "https://ops.example.org/hooks/sahifa" })).toBeTruthy();
    // The form starts over for the next channel.
    expect((within(form).getByLabelText("Webhook URL") as HTMLInputElement).value).toBe("");
  });

  it("adds an email channel without a signing secret and can leave it switched off", async () => {
    const { calls } = serve({ channels: [], deliveries: [] });
    renderApp("/alerts");
    const user = userEvent.setup();

    const form = await screen.findByRole("form", { name: "Add an alert channel" });
    await user.type(within(form).getByLabelText("Email address"), "team@example.org");
    await user.click(within(form).getByLabelText("Send alerts to this channel"));
    await user.click(within(form).getByRole("button", { name: "Add channel" }));

    await waitFor(() => {
      const post = calls.find((c) => c.method === "POST");
      expect(post?.body).toEqual({ kind: "email", target: "team@example.org", enabled: false });
    });
    const table = await screen.findByRole("table", { name: "Alert channels" });
    const row = within(table).getByRole("rowheader", { name: "team@example.org" }).closest("tr")!;
    expect(within(row).getByText("Off")).toBeTruthy();
  });

  it("shows an admin's error from the API and leaves the form usable", async () => {
    serve(
      { channels: [], deliveries: [] },
      { onCreate: () => json({ detail: "an alert channel with this target exists in the workspace" }, 409) },
    );
    renderApp("/alerts");
    const user = userEvent.setup();

    const form = await screen.findByRole("form", { name: "Add an alert channel" });
    await user.type(within(form).getByLabelText("Email address"), "ops@example.org");
    await user.click(within(form).getByRole("button", { name: "Add channel" }));
    const alert = await within(form).findByRole("alert");
    expect(alert.textContent).toContain("an alert channel with this target exists in the workspace");
    expect((within(form).getByRole("button", { name: "Add channel" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("clears a failed submission's message when its input changes", async () => {
    serve(
      { channels: [], deliveries: [] },
      { onCreate: () => json({ detail: "an alert channel with this target exists in the workspace" }, 409) },
    );
    renderApp("/alerts");
    const user = userEvent.setup();

    const form = await screen.findByRole("form", { name: "Add an alert channel" });
    const target = within(form).getByLabelText("Email address") as HTMLInputElement;
    await user.type(target, "ops@example.org");
    await user.click(within(form).getByRole("button", { name: "Add channel" }));
    await within(form).findByRole("alert");
    // The message belongs to the address it was about: another address clears it.
    await user.type(target, "x");
    await waitFor(() => expect(within(form).queryByRole("alert")).toBeNull());
    expect(target.value).toBe("ops@example.orgx");
  });

  it("locks the form while a channel is being created and starts over once it is", async () => {
    let finish: (r: Response) => void = () => {};
    const pending = new Promise<Response>((resolve) => {
      finish = resolve;
    });
    serve({ channels: [], deliveries: [] }, { onCreate: () => pending });
    renderApp("/alerts");
    const user = userEvent.setup();

    const form = await screen.findByRole("form", { name: "Add an alert channel" });
    const target = within(form).getByLabelText("Email address") as HTMLInputElement;
    await user.type(target, "ops@example.org");
    await user.click(within(form).getByRole("button", { name: "Add channel" }));
    // While the request runs no field can be edited: a draft typed meanwhile would be
    // cleared by the success, which only knows the channel it sent.
    await waitFor(() => expect(target.disabled).toBe(true));
    expect((within(form).getByRole("combobox", { name: "Kind" }) as HTMLSelectElement).disabled).toBe(true);
    expect((within(form).getByLabelText("Send alerts to this channel") as HTMLInputElement).disabled).toBe(true);
    expect((within(form).getByRole("button", { name: "Adding…" }) as HTMLButtonElement).disabled).toBe(true);

    finish(
      json(
        channel({ id: "a0000000-0000-4000-8000-000000000009", target: "ops@example.org", created_at: "2026-12-18T10:00:00Z" }),
        201,
      ),
    );
    await waitFor(() => expect(target.value).toBe(""));
    expect(target.disabled).toBe(false);
    expect(within(form).getByRole("button", { name: "Add channel" })).toBeTruthy();
  });

  it("lets an admin switch a channel off and remove another", async () => {
    const { calls } = serve();
    renderApp("/alerts");
    const user = userEvent.setup();

    const table = await screen.findByRole("table", { name: "Alert channels" });
    await user.click(within(table).getByRole("button", { name: "Switch off ops@example.org" }));
    await waitFor(() => {
      const patch = calls.find((c) => c.method === "PATCH");
      expect(patch?.url).toBe(`/api/alerts/channels/${EMAIL_ID}`);
      expect(patch?.body).toEqual({ enabled: false });
    });
    const email = (await within(table).findByRole("rowheader", { name: "ops@example.org" })).closest("tr")!;
    await waitFor(() => expect(within(email).getByText("Off")).toBeTruthy());

    await user.click(within(table).getByRole("button", { name: "Remove https://ops.example.org/hooks/sahifa" }));
    await waitFor(() => {
      const del = calls.find((c) => c.method === "DELETE");
      expect(del?.url).toBe(`/api/alerts/channels/${HOOK_ID}`);
    });
    await waitFor(() =>
      expect(within(table).queryByRole("rowheader", { name: "https://ops.example.org/hooks/sahifa" })).toBeNull(),
    );
  });

  it("narrows the deliveries through the API by channel and status", async () => {
    const { calls } = serve({
      deliveries: [
        delivery(),
        delivery({
          id: "d0000000-0000-4000-8000-000000000002",
          channel_id: HOOK_ID,
          event: "finding_reopened",
          status: "failed",
          attempts: 2,
          sent_at: null,
          error: "timed out",
        }),
      ],
    });
    renderApp("/alerts");
    const user = userEvent.setup();

    await screen.findByRole("table", { name: "Alerts, newest first" });
    await user.selectOptions(screen.getByRole("combobox", { name: "Channel" }), HOOK_ID);
    await waitFor(() => expect(calls.some((c) => c.url.includes(`channel_id=${HOOK_ID}`))).toBe(true));
    await user.selectOptions(screen.getByRole("combobox", { name: "Status" }), "failed");
    await waitFor(() => expect(calls.some((c) => c.url.includes("status_filter=failed"))).toBe(true));

    const sent = screen.getByRole("table", { name: "Alerts, newest first" });
    const rows = within(sent).getAllByRole("row").filter((r) => r.closest("tbody"));
    expect(rows).toHaveLength(1);
    expect(rows[0]!.textContent).toContain("Finding reopened");
  });

  it("a viewer reads the channels and the deliveries, with the buttons disabled and the reason", async () => {
    const viewer: Me = {
      ...ME,
      admin: false,
      org_admin: false,
      workspaces: [{ ...DEFAULT_WORKSPACE, role: "viewer" }],
    };
    serve({ channels: [channel({ role: "viewer" })], deliveries: [delivery({ role: "viewer" })] }, { me: viewer });
    renderApp("/alerts");

    const table = await screen.findByRole("table", { name: "Alert channels" });
    expect(screen.queryByRole("form", { name: "Add an alert channel" })).toBeNull();
    for (const name of ["Switch off ops@example.org", "Remove ops@example.org"]) {
      const button = within(table).getByRole("button", { name });
      expect(button).toHaveProperty("disabled", true);
      expect(button.getAttribute("title")).toBe(VIEWER_REASON);
    }
    expect(await screen.findByRole("table", { name: "Alerts, newest first" })).toBeTruthy();
  });

  it("an editor cannot change channels either, and is told that an admin is needed", async () => {
    const editor: Me = {
      ...ME,
      admin: false,
      org_admin: false,
      workspaces: [{ ...DEFAULT_WORKSPACE, role: "editor" }],
    };
    serve({ channels: [channel({ role: "editor" })] }, { me: editor });
    renderApp("/alerts");

    const table = await screen.findByRole("table", { name: "Alert channels" });
    const button = within(table).getByRole("button", { name: "Remove ops@example.org" });
    expect(button).toHaveProperty("disabled", true);
    expect(button.getAttribute("title")).toBe(ADMIN_REASON);
    expect(screen.queryByRole("form", { name: "Add an alert channel" })).toBeNull();
  });

  it("names each item's workspace and narrows the deliveries to the chosen one", async () => {
    const FINANCE_CHANNEL = "a0000000-0000-4000-8000-000000000003";
    const ana: Me = {
      ...ME,
      admin: false,
      org_admin: false,
      workspaces: [
        { ...DEFAULT_WORKSPACE, role: "admin" },
        { ...FINANCE, role: "admin" },
      ],
    };
    setWorkspaceFilter(FINANCE.id);
    const { calls } = serve(
      {
        channels: [
          channel({
            id: FINANCE_CHANNEL,
            target: "finance@example.org",
            workspace: { id: FINANCE.id, name: FINANCE.name },
            role: "admin",
          }),
          channel({ target: "ops@example.org", workspace: { id: DEFAULT_WORKSPACE.id, name: "Default" } }),
        ],
        deliveries: [
          delivery({
            channel_id: FINANCE_CHANNEL,
            workspace: { id: FINANCE.id, name: FINANCE.name },
            role: "admin",
          }),
          delivery({
            id: "d0000000-0000-4000-8000-000000000002",
            workspace: { id: DEFAULT_WORKSPACE.id, name: "Default" },
          }),
        ],
      },
      { me: ana },
    );
    renderApp("/alerts");

    const table = await screen.findByRole("table", { name: "Alert channels" });
    const row = within(table).getByRole("rowheader", { name: "finance@example.org" }).closest("tr")!;
    expect(within(row).getByText("Finance")).toBeTruthy();
    expect(within(table).queryByRole("rowheader", { name: "ops@example.org" })).toBeNull();

    const sent = await screen.findByRole("table", { name: "Alerts, newest first" });
    const rows = within(sent).getAllByRole("row").filter((r) => r.closest("tbody"));
    expect(rows).toHaveLength(1);
    expect(rows[0]!.textContent).toContain("Finance");
    expect(rows[0]!.textContent).toContain("finance@example.org");

    // An admin of two workspaces names the one a new channel belongs to.
    const user = userEvent.setup();
    const form = screen.getByRole("form", { name: "Add an alert channel" });
    const workspaceSelect = within(form).getByRole("combobox", { name: "Workspace" }) as HTMLSelectElement;
    expect(workspaceSelect.value).toBe(FINANCE.id);
    await user.type(within(form).getByLabelText("Email address"), "new@example.org");
    await user.click(within(form).getByRole("button", { name: "Add channel" }));
    await waitFor(() => {
      const post = calls.find((c) => c.method === "POST");
      expect(post?.body).toEqual({
        kind: "email",
        target: "new@example.org",
        enabled: true,
        workspace_id: FINANCE.id,
      });
    });
  });

  it("says what is missing when nothing is configured and when the API fails", async () => {
    serve({ channels: [], deliveries: [] });
    const { unmount } = renderApp("/alerts");
    expect(await screen.findByText("No alert channels yet")).toBeTruthy();
    expect(await screen.findByText("Nothing was sent yet.")).toBeTruthy();
    unmount();

    serve({ channels: [], deliveries: [] }, { failChannels: true });
    renderApp("/alerts");
    expect(await screen.findByText("Could not load the alert channels")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });

  it("renders markup from an error as text", async () => {
    serve({
      deliveries: [delivery({ status: "failed", error: '<img src=x onerror=alert(1)>', sent_at: null })],
    });
    renderApp("/alerts");
    const sent = await screen.findByRole("table", { name: "Alerts, newest first" });
    expect(within(sent).getByText('<img src=x onerror=alert(1)>')).toBeTruthy();
    expect(sent.querySelector("img")).toBeNull();
  });

  it("drops the channel filter when the filtered channel is removed or the header workspace changes", async () => {
    const FINANCE_CHANNEL = "a0000000-0000-4000-8000-000000000003";
    const ana: Me = {
      ...ME,
      admin: false,
      org_admin: false,
      workspaces: [
        { ...DEFAULT_WORKSPACE, role: "admin" },
        { ...FINANCE, role: "admin" },
      ],
    };
    const { calls } = serve(
      {
        channels: [
          channel(),
          channel({
            id: FINANCE_CHANNEL,
            target: "finance@example.org",
            workspace: { id: FINANCE.id, name: FINANCE.name },
            role: "admin",
          }),
          hook(),
        ],
        deliveries: [
          delivery(),
          delivery({
            id: "d0000000-0000-4000-8000-000000000002",
            channel_id: HOOK_ID,
            event: "score_drop",
          }),
          delivery({
            id: "d0000000-0000-4000-8000-000000000003",
            channel_id: FINANCE_CHANNEL,
            workspace: { id: FINANCE.id, name: FINANCE.name },
            role: "admin",
          }),
        ],
      },
      { me: ana },
    );
    renderApp("/alerts");
    const user = userEvent.setup();

    await screen.findByRole("table", { name: "Alerts, newest first" });
    const channelSelect = () => screen.getByRole("combobox", { name: "Channel" }) as HTMLSelectElement;
    await user.selectOptions(channelSelect(), EMAIL_ID);
    await waitFor(() => expect(calls.some((c) => c.url.includes(`channel_id=${EMAIL_ID}`))).toBe(true));

    // Removing the filtered channel leaves the select on "All channels" and drops the filter.
    const table = screen.getByRole("table", { name: "Alert channels" });
    await user.click(within(table).getByRole("button", { name: "Remove ops@example.org" }));
    await waitFor(() => expect(channelSelect().value).toBe(""));
    await waitFor(() => {
      const last = calls.filter((c) => c.url.startsWith("/api/alerts/deliveries")).at(-1);
      expect(last?.url).not.toContain("channel_id=");
    });
    expect(screen.getByRole("table", { name: "Alerts, newest first" }).textContent).toContain("Score dropped");

    // A filter set on a channel of another workspace is dropped when the header switches.
    await user.selectOptions(channelSelect(), HOOK_ID);
    await waitFor(() => expect(calls.some((c) => c.url.includes(`channel_id=${HOOK_ID}`))).toBe(true));
    setWorkspaceFilter(FINANCE.id);
    await waitFor(() => expect(channelSelect().value).toBe(""));
    await waitFor(() => {
      const last = calls.filter((c) => c.url.startsWith("/api/alerts/deliveries")).at(-1);
      expect(last?.url).not.toContain("channel_id=");
    });
    const sent = screen.getByRole("table", { name: "Alerts, newest first" });
    const rows = within(sent).getAllByRole("row").filter((r) => r.closest("tbody"));
    expect(rows).toHaveLength(1);
    expect(rows[0]!.textContent).toContain("finance@example.org");
  });

  it("shows a failed toggle or removal on its row and leaves the other rows alone", async () => {
    serve({}, { failPatch: true, failDelete: true });
    renderApp("/alerts");
    const user = userEvent.setup();

    const table = await screen.findByRole("table", { name: "Alert channels" });
    const rowOf = (name: string) => within(table).getByRole("rowheader", { name }).closest("tr")!;
    await user.click(within(table).getByRole("button", { name: "Switch off ops@example.org" }));
    const email = rowOf("ops@example.org");
    expect((await within(email).findByRole("alert")).textContent).toContain("only a workspace admin can change");
    expect(within(rowOf("https://ops.example.org/hooks/sahifa")).queryByRole("alert")).toBeNull();

    await user.click(within(table).getByRole("button", { name: "Remove https://ops.example.org/hooks/sahifa" }));
    const hook = rowOf("https://ops.example.org/hooks/sahifa");
    expect((await within(hook).findByRole("alert")).textContent).toContain("could not be removed");
    expect(rowOf("ops@example.org")).toBeTruthy();
  });

  it("shows the error of the last action on a row, and a successful action clears it", async () => {
    const opts = { failPatch: true, failDelete: true };
    serve({}, opts);
    renderApp("/alerts");
    const user = userEvent.setup();
    const table = await screen.findByRole("table", { name: "Alert channels" });
    const row = () => within(table).getByRole("rowheader", { name: "ops@example.org" }).closest("tr")!;

    await user.click(within(table).getByRole("button", { name: "Switch off ops@example.org" }));
    expect((await within(row()).findByRole("alert")).textContent).toContain(
      "only a workspace admin can change",
    );

    // The removal fails too: the row shows the removal's error, not the earlier toggle's.
    await user.click(within(table).getByRole("button", { name: "Remove ops@example.org" }));
    await waitFor(() =>
      expect(within(row()).getByRole("alert").textContent).toContain("could not be removed"),
    );
    expect(within(row()).getByRole("alert").textContent).not.toContain("only a workspace admin");

    // A toggle that works clears the failed removal's error.
    opts.failPatch = false;
    await user.click(within(table).getByRole("button", { name: "Switch off ops@example.org" }));
    await waitFor(() => expect(within(row()).queryByRole("alert")).toBeNull());
  });

  it("says when the header workspace narrows the 200 most recent alerts of all workspaces", async () => {
    const FINANCE_CHANNEL = "a0000000-0000-4000-8000-000000000003";
    const ana: Me = {
      ...ME,
      admin: false,
      org_admin: false,
      workspaces: [
        { ...DEFAULT_WORKSPACE, role: "admin" },
        { ...FINANCE, role: "admin" },
      ],
    };
    setWorkspaceFilter(FINANCE.id);
    serve(
      {
        channels: [
          channel({
            id: FINANCE_CHANNEL,
            target: "finance@example.org",
            workspace: { id: FINANCE.id, name: FINANCE.name },
          }),
        ],
        deliveries: [
          delivery({
            channel_id: FINANCE_CHANNEL,
            workspace: { id: FINANCE.id, name: FINANCE.name },
          }),
          delivery({
            id: "d0000000-0000-4000-8000-000000000002",
            workspace: { id: DEFAULT_WORKSPACE.id, name: "Default" },
          }),
        ],
      },
      { me: ana },
    );
    const { unmount } = renderApp("/alerts");
    // The API answered with rows of both workspaces: the page drops the other one's rows and
    // says the list is not complete for this workspace.
    const notice = await screen.findByTestId("workspace-narrowed");
    expect(notice.textContent).toContain(
      "Only this workspace's alerts among the 200 most recent of all your workspaces are shown",
    );
    await screen.findByRole("table", { name: "Alerts, newest first" });
    unmount();

    // Nothing dropped: every row belongs to the chosen workspace, so no notice is shown.
    serve(
      {
        channels: [
          channel({
            id: FINANCE_CHANNEL,
            target: "finance@example.org",
            workspace: { id: FINANCE.id, name: FINANCE.name },
          }),
        ],
        deliveries: [
          delivery({
            channel_id: FINANCE_CHANNEL,
            workspace: { id: FINANCE.id, name: FINANCE.name },
          }),
        ],
      },
      { me: ana },
    );
    renderApp("/alerts");
    await screen.findByRole("table", { name: "Alerts, newest first" });
    expect(screen.queryByTestId("workspace-narrowed")).toBeNull();
  });

  it("says when a filter matches none of the 200 most recent alerts", async () => {
    serve();
    renderApp("/alerts");
    const user = userEvent.setup();

    await screen.findByRole("table", { name: "Alerts, newest first" });
    await user.selectOptions(screen.getByRole("combobox", { name: "Status" }), "pending");
    expect(await screen.findByText("None of the 200 most recent alerts match.")).toBeTruthy();
  });
});

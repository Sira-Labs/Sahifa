import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Asset, StoredCheck } from "../types";
import { SCAN_ID, json, makeReport, makeScan, renderApp, stubFetch } from "./helpers";

const ASSET_ID = "a0000000-0000-4000-8000-000000000001";
const ASSET: Asset = {
  id: ASSET_ID,
  connection_id: makeScan().connection_id,
  namespace: "",
  name: "orders",
  label: "orders",
  kind: "file",
  row_count: 5000,
  last_scan_id: SCAN_ID,
  checks: { proposed: 0, active: 1, locked: 0, retired: 0 },
};
const RULE: StoredCheck = {
  id: "c9",
  key: "sah.custom_sql:orders:Paid orders are shipped",
  type: "sah.custom_sql",
  title: "Paid orders are shipped",
  column: null,
  columns: ["status"],
  params: { name: "Paid orders are shipped", sql: "status = 'paid' AND shipped_at IS NULL" },
  dimension: "consistency",
  severity: "high",
  kind: "rule",
  origin: "manual",
  status: "active",
  max_fail_ratio: 0.02,
  version: 3,
  updated_at: "2026-12-16T06:00:13Z",
  last_scan_id: SCAN_ID,
};

/** A fake API; `answer` is what a create or edit returns. */
function serve(answer: StoredCheck | Response, checks: StoredCheck[] = []) {
  const sent: { method: string; url: string; body: unknown }[] = [];
  let lists = 0;
  stubFetch((url, init) => {
    if (url === `/api/scans/${SCAN_ID}`) return makeScan();
    if (url === `/api/scans/${SCAN_ID}/report`) return makeReport();
    if (url.startsWith("/api/assets?")) return { items: [ASSET], next_cursor: null };
    if (url.startsWith(`/api/assets/${ASSET_ID}/history`)) return { points: [] };
    if (url === `/api/checks?asset_id=${ASSET_ID}`) {
      lists += 1;
      return checks;
    }
    if (init?.method === "POST" || init?.method === "PATCH") {
      sent.push({ method: init.method, url, body: JSON.parse(String(init.body)) });
      return answer;
    }
    throw new Error(`unexpected ${init?.method ?? "GET"} ${url}`);
  });
  return { sent, lists: () => lists };
}

async function open() {
  renderApp(`/scans/${SCAN_ID}/assets/orders`);
  return screen.findByRole("heading", { name: "Custom rules" });
}

describe("Custom rules of a table (spec 034)", () => {
  it("writes a rule and reloads the checks", async () => {
    const api = serve(RULE);
    await open();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Add a custom rule" }));
    const form = screen.getByRole("form", { name: "Add a custom rule" });
    await user.type(within(form).getByLabelText("Name"), "Paid orders are shipped");
    await user.type(within(form).getByLabelText("Condition that is true for a failing row"), "status = 'paid'");
    await user.selectOptions(within(form).getByLabelText("Severity"), "high");
    await user.clear(within(form).getByLabelText("Failing rows tolerated (%)"));
    await user.type(within(form).getByLabelText("Failing rows tolerated (%)"), "2");
    const before = api.lists();
    await user.click(within(form).getByRole("button", { name: "Add rule" }));

    await waitFor(() => expect(screen.queryByRole("form", { name: "Add a custom rule" })).toBeNull());
    expect(api.sent).toEqual([
      {
        method: "POST",
        url: `/api/assets/${ASSET_ID}/checks`,
        body: {
          name: "Paid orders are shipped",
          sql: "status = 'paid'",
          column: null,
          dimension: "validity",
          severity: "high",
          max_fail_ratio: 0.02,
        },
      },
    ]);
    expect(api.lists()).toBeGreaterThan(before);
  });

  it("shows why a condition was refused and keeps what was typed", async () => {
    serve(json({ detail: "the function read_text is not on the list of what a condition may use" }, 422));
    await open();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Add a custom rule" }));
    const form = screen.getByRole("form", { name: "Add a custom rule" });
    await user.type(within(form).getByLabelText("Name"), "Files");
    const condition = within(form).getByLabelText("Condition that is true for a failing row") as HTMLTextAreaElement;
    await user.type(condition, "read_text('x') is null");
    await user.click(within(form).getByRole("button", { name: "Add rule" }));
    expect((await screen.findByRole("alert")).textContent).toBe(
      "The rule was not saved: the function read_text is not on the list of what a condition may use",
    );
    expect(condition.value).toBe("read_text('x') is null");
  });

  it("does not send a tolerance that is no percentage", async () => {
    const api = serve(RULE);
    await open();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Add a custom rule" }));
    const form = screen.getByRole("form", { name: "Add a custom rule" });
    await user.type(within(form).getByLabelText("Name"), "A rule");
    await user.type(within(form).getByLabelText("Condition that is true for a failing row"), "1 = 1");
    await user.clear(within(form).getByLabelText("Failing rows tolerated (%)"));
    await user.type(within(form).getByLabelText("Failing rows tolerated (%)"), "150");
    expect(within(form).getByText("A number from 0 to 100.")).toBeTruthy();
    expect((within(form).getByRole("button", { name: "Add rule" }) as HTMLButtonElement).disabled).toBe(true);
    expect(api.sent).toEqual([]);
  });

  it("shows a rule by its name and condition and edits it with its version", async () => {
    const api = serve({ ...RULE, version: 4 }, [RULE]);
    await open();
    const item = await screen.findByRole("listitem", { name: /Paid orders are shipped/ });
    expect(within(item).getByText("status = 'paid' AND shipped_at IS NULL")).toBeTruthy();
    const user = userEvent.setup();
    await user.click(within(item).getByRole("button", { name: "Edit" }));
    const form = within(item).getByRole("form", { name: "Edit Paid orders are shipped" });
    expect((within(form).getByLabelText("Name") as HTMLInputElement).disabled).toBe(true);
    expect((within(form).getByLabelText("Failing rows tolerated (%)") as HTMLInputElement).value).toBe("2");
    const condition = within(form).getByLabelText("Condition that is true for a failing row");
    await user.clear(condition);
    await user.type(condition, "status = 'paid'");
    await user.click(within(form).getByRole("button", { name: "Save rule" }));
    await waitFor(() => expect(api.sent.length).toBe(1));
    expect(api.sent[0]).toEqual({
      method: "PATCH",
      url: "/api/checks/c9",
      body: {
        version: 3,
        sql: "status = 'paid'",
        column: null,
        dimension: "consistency",
        severity: "high",
        max_fail_ratio: 0.02,
      },
    });
  });

  it("keeps a tolerance nobody touched as it is stored", async () => {
    const api = serve({ ...RULE, version: 4 }, [{ ...RULE, max_fail_ratio: 0.0000004 }]);
    await open();
    const item = await screen.findByRole("listitem", { name: /Paid orders are shipped/ });
    const user = userEvent.setup();
    await user.click(within(item).getByRole("button", { name: "Edit" }));
    const form = within(item).getByRole("form", { name: "Edit Paid orders are shipped" });
    await user.selectOptions(within(form).getByLabelText("Severity"), "low");
    await user.click(within(form).getByRole("button", { name: "Save rule" }));
    await waitFor(() => expect(api.sent.length).toBe(1));
    expect(api.sent[0]!.body).toMatchObject({ severity: "low", max_fail_ratio: 0.0000004 });
  });

  it("saves the version the form was opened with and says when it is stale", async () => {
    const current = { ...RULE };
    const sent: unknown[] = [];
    stubFetch((url, init) => {
      if (url === `/api/scans/${SCAN_ID}`) return makeScan();
      if (url === `/api/scans/${SCAN_ID}/report`) return makeReport();
      if (url.startsWith("/api/assets?")) return { items: [ASSET], next_cursor: null };
      if (url.startsWith(`/api/assets/${ASSET_ID}/history`)) return { points: [] };
      if (url === `/api/checks?asset_id=${ASSET_ID}`) return [{ ...current }];
      if (init?.method === "PATCH") {
        sent.push(JSON.parse(String(init.body)));
        return json({ detail: "stale_version", version: 4, message: "Someone changed this check; reload it and try again." }, 409);
      }
      throw new Error(`unexpected ${init?.method ?? "GET"} ${url}`);
    });
    const { client } = renderApp(`/scans/${SCAN_ID}/assets/orders`);
    const item = await screen.findByRole("listitem", { name: /Paid orders are shipped/ });
    const user = userEvent.setup();
    await user.click(within(item).getByRole("button", { name: "Edit" }));
    // Someone else saves version 4 and the list reloads under the open form.
    current.version = 4;
    current.params = { ...RULE.params, sql: "status = 'paid' AND shipped_at IS NULL AND amount > 0" };
    await client.invalidateQueries({ queryKey: ["checks", ASSET_ID] });
    await screen.findByText("status = 'paid' AND shipped_at IS NULL AND amount > 0");
    const form = screen.getByRole("form", { name: "Edit Paid orders are shipped" });
    await user.click(within(form).getByRole("button", { name: "Save rule" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Someone changed this rule while you were editing it.");
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ version: 3, sql: "status = 'paid' AND shipped_at IS NULL" });
  });

  it("lets a viewer read the rules but not write them", async () => {
    serve(RULE, [{ ...RULE, role: "viewer" }]);
    await open();
    const item = await screen.findByRole("listitem", { name: /Paid orders are shipped/ });
    expect((within(item).getByRole("button", { name: "Edit" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Add a custom rule" }) as HTMLButtonElement).disabled).toBe(true);
  });
});

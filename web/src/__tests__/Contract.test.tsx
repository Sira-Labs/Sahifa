import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { Asset, ContractImport, StoredCheck } from "../types";
import { SCAN_ID, json, makeReport, makeScan, renderApp, stubFetch } from "./helpers";

const ASSET_ID = "a0000000-0000-4000-8000-000000000001";
const CONTRACT_URL = `/api/assets/${ASSET_ID}/contract`;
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
const CHECK: StoredCheck = {
  id: "c1",
  key: "sah.not_null:orders:id",
  type: "sah.not_null",
  title: "Missing values",
  column: "id",
  columns: [],
  params: {},
  dimension: "completeness",
  severity: "high",
  kind: "rule",
  origin: "generated",
  status: "active",
  max_fail_ratio: 0,
  version: 1,
  updated_at: "2026-12-14T06:00:13Z",
  last_scan_id: SCAN_ID,
};

/** A fake API; `answer` is what the import returns. */
function serve(answer: ContractImport | Response, check: Partial<StoredCheck> = {}) {
  const sent: { body: string; type: string | null }[] = [];
  let lists = 0;
  stubFetch((url, init) => {
    if (url === `/api/scans/${SCAN_ID}`) return makeScan();
    if (url === `/api/scans/${SCAN_ID}/report`) return makeReport();
    if (url.startsWith("/api/assets?")) return { items: [ASSET], next_cursor: null };
    if (url.startsWith(`/api/assets/${ASSET_ID}/history`)) return { points: [] };
    if (url === `/api/checks?asset_id=${ASSET_ID}`) {
      lists += 1;
      return [{ ...CHECK, ...check }];
    }
    if (url === CONTRACT_URL && init?.method === "POST") {
      sent.push({ body: String(init.body), type: new Headers(init.headers).get("Content-Type") });
      return answer;
    }
    throw new Error(`unexpected ${init?.method ?? "GET"} ${url}`);
  });
  return { sent, lists: () => lists };
}

async function open() {
  renderApp(`/scans/${SCAN_ID}/assets/orders`);
  return screen.findByRole("heading", { name: "Data contract" });
}

const FILE = new File(["apiVersion: v3.1.0\nkind: DataContract\n"], "orders.odcs.yaml", { type: "application/yaml" });

describe("The data contract of a table (spec 033)", () => {
  it("offers the contract as a download", async () => {
    serve({ created: 0, updated: 0, unchanged: 0, skipped: [] });
    await open();
    const link = screen.getByRole("link", { name: "Download contract" });
    expect(link.getAttribute("href")).toBe(CONTRACT_URL);
    expect(link.hasAttribute("download")).toBe(true);
  });

  it("imports a file as it is and says what happened, with what was skipped", async () => {
    const api = serve({
      created: 2,
      updated: 1,
      unchanged: 4,
      skipped: [{ where: "column status, rule 3", reason: "sql rules are not read yet (custom SQL checks)" }],
    });
    await open();
    const before = api.lists();
    await userEvent.setup().upload(screen.getByLabelText("Contract file"), FILE);

    const status = await screen.findByText(/Contract imported: 2 checks created, 1 updated, 4 unchanged\./);
    expect(api.sent).toEqual([{ body: "apiVersion: v3.1.0\nkind: DataContract\n", type: "application/yaml" }]);
    const result = status.closest('[role="status"]') as HTMLElement;
    expect(within(result).getByText("1 rule was not imported:")).toBeTruthy();
    expect(within(result).getByRole("listitem").textContent).toBe(
      "column status, rule 3: sql rules are not read yet (custom SQL checks)",
    );
    await waitFor(() => expect(api.lists()).toBeGreaterThan(before));
  });

  it("shows why a file was refused", async () => {
    serve(json({ detail: "not a data contract: kind is not DataContract" }, 422));
    await open();
    await userEvent.setup().upload(screen.getByLabelText("Contract file"), FILE);
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The contract was not imported: not a data contract: kind is not DataContract");
    expect(screen.queryByText(/Contract imported/)).toBeNull();
  });

  it("refuses a file over 1 MB before sending it", async () => {
    const api = serve({ created: 0, updated: 0, unchanged: 0, skipped: [] });
    await open();
    const big = new File(["x".repeat(1_000_001)], "big.yaml");
    await userEvent.setup().upload(screen.getByLabelText("Contract file"), big);
    expect((await screen.findByRole("alert")).textContent).toContain("A contract is at most 1 MB.");
    expect(api.sent).toEqual([]);
  });

  it("lets a viewer download but not import", async () => {
    serve({ created: 0, updated: 0, unchanged: 0, skipped: [] }, { role: "viewer" });
    await open();
    expect(screen.getByRole("link", { name: "Download contract" })).toBeTruthy();
    expect((screen.getByRole("button", { name: "Import contract" }) as HTMLButtonElement).disabled).toBe(true);
  });
});

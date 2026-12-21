import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { FindingLineage, StoredFindingDetail } from "../types";
import { json, renderApp, stubFetch } from "./helpers";

const CONN = "c0000000-0000-4000-8000-000000000001";
const FID = "f-1";
const UP = "f0000000-0000-4000-8000-000000000009";

const finding: StoredFindingDetail = {
  id: FID,
  status: "open",
  severity: "high",
  occurrences: 1,
  first_seen_at: "2026-10-01T06:00:13Z",
  last_seen_at: "2026-10-01T06:00:13Z",
  muted_until: null,
  version: 1,
  check: {
    id: "k-1",
    key: "sah.not_null:v_orders:email",
    type: "sah.not_null",
    title: "Missing values",
    status: "active",
    column: "email",
  },
  asset: { id: "a1", label: "v_orders", connection_id: CONN },
  latest: {
    scan_id: "5ca70000-0000-4000-8000-000000000001",
    summary: "120 orders have no email.",
    failed: 120,
    evaluated: 5000,
    ratio: 0.976,
    low: 0.971,
    high: 0.98,
    dimension: "completeness",
  },
  occurrences_list: [],
  events: [],
};

function lineage(overrides: Partial<FindingLineage> = {}): FindingLineage {
  return {
    finding_id: FID,
    connection_id: CONN,
    asset: "v_orders",
    columns: ["email"],
    upstream: [
      {
        namespace: "analytics",
        asset: "v_customers",
        column: "mail",
        label: "analytics.v_customers.mail",
        depth: 1,
        root: false,
        path: ["v_orders.email", "analytics.v_customers.mail"],
        finding_id: null,
        finding_severity: null,
      },
      {
        namespace: "public",
        asset: "customers",
        column: "email",
        label: "public.customers.email",
        depth: 2,
        root: true,
        path: ["v_orders.email", "analytics.v_customers.mail", "public.customers.email"],
        finding_id: UP,
        finding_severity: "critical",
      },
    ],
    message: null,
    ...overrides,
  };
}

function serve(lineageAnswer: () => unknown) {
  return stubFetch((url) => {
    if (url === `/api/findings/${FID}`) return finding;
    if (url === `/api/findings/${FID}/lineage`) return lineageAnswer();
    throw new Error(`unexpected ${url}`);
  });
}

describe("Root cause upstream on the finding page (spec 053)", () => {
  it("shows the upstream columns, the root and the open finding on it", async () => {
    serve(() => lineage());
    renderApp(`/findings/${FID}`);

    const panel = await screen.findByRole("region", { name: "Root cause upstream" });
    await within(panel).findByText("public.customers.email");
    const rows = within(panel).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    expect(rows[0]!.textContent).toContain("analytics.v_customers.mail");
    expect(rows[0]!.textContent).toContain("1");
    expect(rows[0]!.textContent).toContain("v_orders.email → analytics.v_customers.mail");
    expect(within(rows[0]!).queryByText("root")).toBeNull();
    expect(within(rows[0]!).queryByRole("link")).toBeNull();

    expect(rows[1]!.textContent).toContain("public.customers.email");
    expect(rows[1]!.textContent).toContain("2");
    expect(within(rows[1]!).getByText("root")).toBeTruthy();
    const link = within(rows[1]!).getByRole("link", { name: /Open critical finding/ });
    expect(link.getAttribute("href")).toBe(`/findings/${UP}`);
  });

  it("shows the API's message when there is no lineage to show", async () => {
    serve(() => lineage({ upstream: [], message: "the check is on the whole table, not on a column" }));
    renderApp(`/findings/${FID}`);

    const panel = await screen.findByRole("region", { name: "Root cause upstream" });
    await waitFor(() => expect(panel.textContent).toContain("the check is on the whole table, not on a column"));
    expect(within(panel).queryByRole("table")).toBeNull();
  });

  it("shows an error with Retry beside the finding, and recovers", async () => {
    let fail = true;
    serve(() => (fail ? json({ detail: "lineage unavailable" }, 503) : lineage()));
    const user = userEvent.setup();
    renderApp(`/findings/${FID}`);

    expect(await screen.findByRole("article", { name: /High finding/ })).toBeTruthy();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Could not load the lineage");
    expect(alert.textContent).toContain("lineage unavailable");
    fail = false;
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    const panel = await screen.findByRole("region", { name: "Root cause upstream" });
    expect(within(panel).getAllByRole("row")).toHaveLength(3);
  });
});

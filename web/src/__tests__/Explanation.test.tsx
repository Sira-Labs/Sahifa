import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { normalizeFinding } from "../api";
import { ExplanationNote, formatLift, segmentValue } from "../components/ExplanationNote";
import type { Explanation, StoredFinding } from "../types";
import { SCAN_ID, makeFinding, makeReport, renderApp, stubFetch } from "./helpers";

const EXPLANATION: Explanation = {
  column: "country",
  value: "FR",
  failed_in_segment: 23,
  failed: 25,
  rows_in_segment: 150,
  rows: 1000,
  support: 0.92,
  lift: 6.1333,
  text: "92.0 % of the failing rows (23 of 25) have country = FR; rows with it fail 6.1 times as often as the table as a whole.",
};

describe("where failing rows cluster (spec 031)", () => {
  it("writes the lift with one decimal below ten and none above", () => {
    expect(formatLift(6.1333)).toBe("6.1×");
    expect(formatLift(2)).toBe("2×");
    expect(formatLift(37.6)).toBe("38×");
  });

  it("names the segment with its support and its lift", () => {
    render(<ExplanationNote explanation={EXPLANATION} />);
    const note = screen.getByText("Where the failing rows are").closest("div")!;
    expect(note.textContent).toContain("92.0 % of the failing rows have country = FR.");
    const facts = within(note).getAllByRole("term").map((t) => [t.textContent, t.nextElementSibling?.textContent]);
    expect(facts).toEqual([
      ["Support", "92.0 % · 23 of 25 failing rows"],
      ["Lift", "6.1× · 15.3 % of these rows fail, 2.5 % of all"],
    ]);
  });

  it("says so when the segment is the rows without a value, and renders the value as text", () => {
    const { unmount } = render(<ExplanationNote explanation={{ ...EXPLANATION, value: null }} />);
    expect(screen.getByText("country = no value")).toBeTruthy();
    unmount();
    render(<ExplanationNote explanation={{ ...EXPLANATION, value: "<img src=x onerror=alert(1)>" }} />);
    expect(screen.getByText("country = <img src=x onerror=alert(1)>")).toBeTruthy();
    expect(document.querySelector("img")).toBeNull();
  });

  it("names empty text, and leaves the rates out when a count is missing", () => {
    expect(segmentValue("")).toBe("empty text");
    expect(segmentValue("  ")).toBe("empty text");
    expect(segmentValue(null)).toBe("no value");
    expect(segmentValue("FR")).toBe("FR");
    render(<ExplanationNote explanation={{ ...EXPLANATION, rows_in_segment: 0 }} />);
    const lift = screen.getByText("Lift").nextElementSibling!;
    expect(lift.textContent).toBe("6.1×");
    expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
  });

  it("marks a value the scan cut, and no other", () => {
    const { unmount } = render(<ExplanationNote explanation={{ ...EXPLANATION, value: "x".repeat(200), value_truncated: true }} />);
    expect(screen.getByText(`country = ${"x".repeat(200)}…`)).toBeTruthy();
    unmount();
    render(<ExplanationNote explanation={{ ...EXPLANATION, value: "x".repeat(200), value_truncated: false }} />);
    expect(screen.getByText(`country = ${"x".repeat(200)}`)).toBeTruthy();
  });

  it("shows nothing for a finding without an explanation", () => {
    const { container } = render(
      <>
        <ExplanationNote explanation={null} />
        <ExplanationNote explanation={undefined} />
      </>,
    );
    expect(container.textContent).toBe("");
  });

  it("reads the explanation from a report's finding and from a stored row's evidence", () => {
    expect(normalizeFinding({ check_type: "sah.x", explanation: EXPLANATION }).explanation).toEqual(EXPLANATION);
    expect(normalizeFinding({ check_type: "sah.x", evidence: { explanation: EXPLANATION } }).explanation).toEqual(EXPLANATION);
    expect(normalizeFinding({ check_type: "sah.x" }).explanation).toBeNull();
  });

  it("shows it on a scan's finding, and only there where there is one", async () => {
    const explained = makeFinding({ summary: "25 of 1,000 values are not valid IBANs.", explanation: EXPLANATION });
    const plain = makeFinding({ summary: "Spread evenly.", explanation: null });
    stubFetch((url) => {
      if (url === `/api/scans/${SCAN_ID}/report`) return makeReport({ findings: [explained, plain] });
      if (url.startsWith(`/api/scans/${SCAN_ID}/findings`)) return { items: [explained, plain] };
      throw new Error(`unexpected ${url}`);
    });
    renderApp(`/scans/${SCAN_ID}/findings`);
    const card = (await screen.findByText("25 of 1,000 values are not valid IBANs.")).closest("article")!;
    expect(within(card).getByText("Where the failing rows are")).toBeTruthy();
    expect(within(card).getByText("country = FR")).toBeTruthy();
    expect(screen.getAllByText("Where the failing rows are")).toHaveLength(1);
  });

  it("shows it on a stored finding and on its occurrences", async () => {
    const stored: StoredFinding = {
      id: "f1",
      status: "open",
      severity: "high",
      occurrences: 2,
      first_seen_at: "2026-10-01T06:00:13Z",
      last_seen_at: "2026-10-03T06:00:13Z",
      muted_until: null,
      version: 1,
      role: "admin",
      workspace: { id: "w1", name: "Default" },
      check: { id: "k1", key: "sah.semantic_format:customers:iban", type: "sah.semantic_format", title: "Invalid format", status: "active", column: "iban" },
      asset: { id: "a1", label: "customers", connection_id: "c1" },
      latest: {
        scan_id: SCAN_ID,
        summary: "25 of 1,000 values are not valid IBANs.",
        failed: 25,
        evaluated: 1000,
        ratio: 0.975,
        low: 0.96,
        high: 0.98,
        dimension: "validity",
        explanation: EXPLANATION,
      },
    } as StoredFinding;
    const occurrence = {
      scan_id: SCAN_ID,
      at: "2026-10-03T06:00:13Z",
      failed: 25,
      evaluated: 1000,
      ratio: 0.975,
      low: 0.96,
      high: 0.98,
      summary: "25 of 1,000 values are not valid IBANs.",
      examples: [],
      sql: null,
      next_step: "",
    };
    stubFetch((url) => {
      if (url.startsWith("/api/findings?")) return { items: [stored], next_cursor: null };
      if (url.startsWith("/api/connections")) return [];
      if (url === "/api/findings/f1") {
        return {
          ...stored,
          occurrences_list: [
            { ...occurrence, explanation: EXPLANATION },
            { ...occurrence, scan_id: "older", at: "2026-10-01T06:00:13Z", explanation: null },
          ],
          events: [],
        };
      }
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    renderApp("/findings");
    const card = (await screen.findByRole("heading", { name: "25 of 1,000 values are not valid IBANs." })).closest("article")!;
    expect(within(card).getAllByText("country = FR")).toHaveLength(1);
    await user.click(within(card).getByRole("button", { name: "Show history" }));
    const occurrences = await within(card).findByRole("region", { name: "Occurrences" });
    // The newest occurrence has it, the older one (from before the scan explained) has not.
    expect(within(occurrences).getAllByText("country = FR")).toHaveLength(1);
    expect(within(occurrences).getAllByRole("listitem")).toHaveLength(2);
  });
});

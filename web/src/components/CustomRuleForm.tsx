import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useId, useState, type FormEvent } from "react";
import { ApiError, api } from "../api";
import type { Dimension, Severity, StoredCheck } from "../types";

const DIMENSIONS: Dimension[] = ["completeness", "validity", "accuracy", "consistency", "uniqueness", "currentness"];
const SEVERITIES: Severity[] = ["critical", "high", "medium", "low"];

export const CUSTOM_TYPE = "sah.custom_sql";
/** The API reads at most this many characters of a condition. */
export const CONDITION_MAX = 2000;

export const STALE_RULE = "Someone changed this rule while you were editing it. Cancel, then edit the rule as it is now.";

function stale(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409 && (error.body as { detail?: unknown } | null)?.detail === "stale_version";
}

function percent(ratio: number): string {
  return String(Math.round(ratio * 1e6) / 1e4);
}

/** Write a custom rule for a table, or edit one (spec 034). The condition is checked by the
 * API; its refusal is shown in its own words. */
export function CustomRuleForm({
  assetId,
  columns,
  check,
  onDone,
}: {
  assetId: string;
  columns: string[];
  check?: StoredCheck;
  onDone: () => void;
}) {
  const id = useId();
  const client = useQueryClient();
  const [name, setName] = useState(check ? String(check.params.name ?? "") : "");
  const [sql, setSql] = useState(check ? String(check.params.sql ?? "") : "");
  const [column, setColumn] = useState(check?.column ?? "");
  const [dimension, setDimension] = useState<Dimension>(check?.dimension ?? "validity");
  const [severity, setSeverity] = useState<Severity>(check?.severity ?? "medium");
  const [tolerance, setTolerance] = useState(check ? percent(check.max_fail_ratio) : "0");
  // What the form was opened with. The list may reload under an open form: the draft is of
  // this version (a newer one makes the save a conflict), and a tolerance nobody touched is
  // sent as stored, not as the rounded number shown.
  const [opened] = useState(check ? { id: check.id, version: check.version, ratio: check.max_fail_ratio, shown: tolerance } : null);

  const share = Number(tolerance.replace(",", "."));
  const toleranceOk = tolerance.trim() !== "" && Number.isFinite(share) && share >= 0 && share <= 100;
  const save = useMutation({
    mutationFn: () => {
      const ratio = opened && tolerance === opened.shown ? opened.ratio : share / 100;
      const rule = { sql, column: column || null, dimension, severity, max_fail_ratio: ratio };
      return opened ? api.editCustomCheck(opened, rule) : api.createCustomCheck(assetId, { name: name.trim(), ...rule });
    },
    onSuccess: async () => {
      await client.invalidateQueries({ queryKey: ["checks", assetId] });
      onDone();
    },
  });

  function submit(e: FormEvent) {
    e.preventDefault();
    if (toleranceOk && sql.trim() && (check || name.trim())) save.mutate();
  }

  return (
    <form className="stack-sm" onSubmit={submit} aria-label={check ? `Edit ${name}` : "Add a custom rule"}>
      <div className="field">
        <label htmlFor={`${id}-name`} className="field-label">
          Name
        </label>
        <input
          id={`${id}-name`}
          className="input"
          value={name}
          maxLength={80}
          required
          disabled={!!check}
          onChange={(e) => setName(e.target.value)}
        />
        {check && <p className="muted text-sm">A rule keeps its name; write a new rule for another one.</p>}
      </div>
      <div className="field">
        <label htmlFor={`${id}-sql`} className="field-label">
          Condition that is true for a failing row
        </label>
        <textarea
          id={`${id}-sql`}
          className="input"
          rows={4}
          value={sql}
          maxLength={CONDITION_MAX}
          required
          spellCheck={false}
          aria-describedby={`${id}-sql-help`}
          onChange={(e) => setSql(e.target.value)}
        />
        <p id={`${id}-sql-help`} className="muted text-sm">
          What would follow WHERE, for example <code>status = &apos;paid&apos; AND shipped_at IS NULL</code> or{" "}
          <code>NOT EXISTS (SELECT 1 FROM customers c WHERE c.id = customer_id)</code>. Sahifa checks it against a list of
          what a condition may use and writes the SQL it sends itself.
        </p>
      </div>
      <div className="field">
        <label htmlFor={`${id}-column`} className="field-label">
          Show failing rows by (optional)
        </label>
        <select id={`${id}-column`} className="input" value={column} onChange={(e) => setColumn(e.target.value)}>
          <option value="">No examples</option>
          {columns.map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </select>
      </div>
      <div className="field">
        <label htmlFor={`${id}-dimension`} className="field-label">
          Dimension
        </label>
        <select id={`${id}-dimension`} className="input" value={dimension} onChange={(e) => setDimension(e.target.value as Dimension)}>
          {DIMENSIONS.map((d) => (
            <option key={d} value={d}>
              {d}
            </option>
          ))}
        </select>
      </div>
      <div className="field">
        <label htmlFor={`${id}-severity`} className="field-label">
          Severity
        </label>
        <select id={`${id}-severity`} className="input" value={severity} onChange={(e) => setSeverity(e.target.value as Severity)}>
          {SEVERITIES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </div>
      <div className="field">
        <label htmlFor={`${id}-tolerance`} className="field-label">
          Failing rows tolerated (%)
        </label>
        <input
          id={`${id}-tolerance`}
          className="input"
          inputMode="decimal"
          value={tolerance}
          aria-invalid={!toleranceOk}
          aria-describedby={toleranceOk ? undefined : `${id}-tolerance-error`}
          onChange={(e) => setTolerance(e.target.value)}
        />
        {!toleranceOk && (
          <p id={`${id}-tolerance-error`} className="field-error">
            A number from 0 to 100.
          </p>
        )}
      </div>
      {save.isError && (
        <p role="alert" className="text-bad break-anywhere">
          The rule was not saved: {stale(save.error) ? STALE_RULE : save.error.message}
        </p>
      )}
      <div className="row-actions">
        <button type="submit" className="btn btn-small btn-primary" disabled={save.isPending || !toleranceOk}>
          {save.isPending ? "Saving…" : check ? "Save rule" : "Add rule"}
        </button>
        <button type="button" className="btn btn-small" onClick={onDone} disabled={save.isPending}>
          Cancel
        </button>
      </div>
    </form>
  );
}

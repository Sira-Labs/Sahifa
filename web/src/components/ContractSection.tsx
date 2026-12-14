import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";
import { api } from "../api";
import { VIEWER_REASON } from "../workspace";

/** Text contracts are small; the API refuses more than this, so say it before the upload. */
export const CONTRACT_MAX_BYTES = 1_000_000;

function count(n: number, word: string): string {
  return `${n} ${word}`;
}

/** The table's data contract (ODCS v3, spec 033): download it, or import one as manual checks. */
export function ContractSection({ assetId, readOnly }: { assetId: string; readOnly: boolean }) {
  const client = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const load = useMutation({
    mutationFn: async (file: File) => {
      if (file.size > CONTRACT_MAX_BYTES) throw new Error("A contract is at most 1 MB.");
      return api.importContract(assetId, await file.text());
    },
    onSuccess: () => client.invalidateQueries({ queryKey: ["checks", assetId] }),
    onSettled: () => {
      if (input.current) input.current.value = "";
    },
  });
  const result = load.data;

  return (
    <div className="stack-sm">
      <h3>Data contract</h3>
      <p className="muted text-sm">
        The columns and the active and locked checks of this table as an Open Data Contract Standard (ODCS) file. Importing a
        contract turns its rules into checks that scans keep as they are.
      </p>
      <div className="row-actions">
        <a className="btn btn-small" href={api.contractUrl(assetId)} download>
          Download contract
        </a>
        <button
          type="button"
          className="btn btn-small"
          disabled={readOnly || load.isPending}
          title={readOnly ? VIEWER_REASON : undefined}
          onClick={() => input.current?.click()}
        >
          {load.isPending ? "Importing…" : "Import contract"}
        </button>
        <input
          ref={input}
          type="file"
          accept=".yaml,.yml,.json"
          aria-label="Contract file"
          hidden
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) load.mutate(file);
          }}
        />
      </div>
      {load.isError && (
        <p role="alert" className="text-bad">
          The contract was not imported: {load.error.message}
        </p>
      )}
      {result && (
        <div role="status" className="stack-sm">
          <p>
            Contract imported: {count(result.created, "checks created")}, {count(result.updated, "updated")},{" "}
            {count(result.unchanged, "unchanged")}.
          </p>
          {result.skipped.length > 0 && (
            <>
              <p className="text-warn">
                {result.skipped.length === 1 ? "1 rule was not imported:" : `${result.skipped.length} rules were not imported:`}
              </p>
              <ul className="text-sm">
                {result.skipped.map((s, i) => (
                  <li key={i} className="break-anywhere">
                    <strong>{s.where}</strong>: {s.reason}
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}
    </div>
  );
}

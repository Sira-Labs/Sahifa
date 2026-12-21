import { useId } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { api } from "../api";
import { assetLabel } from "../format";
import type { LineageEdge } from "../types";
import { ErrorPanel } from "./ErrorPanel";

/** Upstream columns shown in one table; the rest is one line (spec 053). */
const SHOWN = 200;

function Loading() {
  return <p role="status">Loading the lineage…</p>;
}

/** Where a finding's values come from: the chain of upstream columns, the columns at the
 * source and any open finding on them (API spec 044, console spec 053). Read-only. */
export function FindingLineagePanel({ findingId }: { findingId: string }) {
  const headingId = useId();
  const query = useQuery({
    queryKey: ["finding-lineage", findingId],
    queryFn: () => api.getFindingLineage(findingId),
  });
  const data = query.data;
  const shown = data ? data.upstream.slice(0, SHOWN) : [];
  const more = data ? data.upstream.length - shown.length : 0;

  return (
    <section aria-labelledby={headingId} className="card stack-sm">
      <h2 id={headingId}>Root cause upstream</h2>
      {query.isPending && <Loading />}
      {query.isError && (
        <ErrorPanel title="Could not load the lineage" error={query.error} onRetry={() => void query.refetch()} />
      )}
      {data && data.message && <p className="muted">{data.message}</p>}
      {data && !data.message && (
        <>
          <div className="table-card">
            <table className="rtable">
              <caption className="sr-only">Upstream columns of {data.asset}, the source first</caption>
              <thead>
                <tr>
                  <th scope="col">Column</th>
                  <th scope="col">Depth</th>
                  <th scope="col">Path</th>
                  <th scope="col">Finding there</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((u) => (
                  <tr key={`${u.namespace}.${u.asset}.${u.column}`}>
                    <th scope="row" className="break-anywhere">
                      <code>{u.label}</code>
                      {u.root && (
                        <>
                          {" "}
                          <span className="tag">root</span>
                        </>
                      )}
                    </th>
                    <td className="num">{u.depth}</td>
                    <td className="break-anywhere text-sm">{u.path.join(" → ")}</td>
                    <td>
                      {u.finding_id ? (
                        <Link to="/findings/$findingId" params={{ findingId: u.finding_id }}>
                          Open {u.finding_severity ?? "open"} finding
                        </Link>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {more > 0 && <p className="muted text-sm">+ {more} more</p>}
        </>
      )}
    </section>
  );
}

function EdgeRow({ edge }: { edge: LineageEdge }) {
  return (
    <tr>
      <th scope="row" className="break-anywhere">
        <code>{edge.downstream.column}</code>
      </th>
      <td className="break-anywhere">
        <code>{edge.upstream.label}</code>
      </td>
      <td className="break-anywhere">
        {edge.expression ? <code>{edge.expression}</code> : <span className="muted">copied unchanged</span>}
      </td>
      <td>
        <span className="tag">{edge.source}</span>
      </td>
    </tr>
  );
}

/** How a view's columns are computed: each edge's upstream column, SQL expression and source
 * (view, dbt or OpenLineage), read from the connection's stored lineage (spec 053). */
export function AssetLineageSection({ connectionId, asset }: { connectionId: string; asset: string }) {
  const headingId = useId();
  const query = useQuery({
    queryKey: ["lineage", connectionId],
    queryFn: () => api.connectionLineage(connectionId),
  });
  // Only the edges whose downstream asset is this view, downstream column first, then upstream.
  const edges = (query.data?.edges ?? [])
    .filter((e) => assetLabel({ namespace: e.downstream.namespace, name: e.downstream.asset, kind: "view" }) === asset)
    .sort(
      (a, b) =>
        a.downstream.column.localeCompare(b.downstream.column) ||
        a.upstream.label.localeCompare(b.upstream.label),
    );
  const shown = edges.slice(0, SHOWN);
  const more = edges.length - shown.length;

  return (
    <section aria-labelledby={headingId} className="stack">
      <h2 id={headingId}>Where the columns come from</h2>
      {query.isPending && <Loading />}
      {query.isError && (
        <ErrorPanel title="Could not load the lineage" error={query.error} onRetry={() => void query.refetch()} />
      )}
      {query.isSuccess && edges.length === 0 && <p className="muted">No column lineage recorded for this view.</p>}
      {query.isSuccess && edges.length > 0 && (
        <>
          <div className="table-card">
            <table className="rtable">
              <caption className="sr-only">Column lineage edges of {asset}</caption>
              <thead>
                <tr>
                  <th scope="col">Column</th>
                  <th scope="col">Comes from</th>
                  <th scope="col">Expression</th>
                  <th scope="col">Source</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((e, i) => (
                  <EdgeRow key={`${e.downstream.column}-${e.upstream.label}-${e.source}-${i}`} edge={e} />
                ))}
              </tbody>
            </table>
            {more > 0 && <p className="muted text-sm">+ {more} more</p>}
          </div>
        </>
      )}
    </section>
  );
}

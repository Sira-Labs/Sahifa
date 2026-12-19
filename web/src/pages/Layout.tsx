import { useQuery } from "@tanstack/react-query";
import { Link, Outlet } from "@tanstack/react-router";
import { useId, useState } from "react";
import { ApiError, DATA_NOTE_URL, FEEDBACK_URL, api } from "../api";
import { noAccessEmail, signOut, type Me } from "../auth";
import { BrandMark } from "../components/Brand";
import { ErrorPanel } from "../components/ErrorPanel";
import { versionLine } from "../format";
import { ThemeToggle } from "../components/ThemeToggle";
import { administers, setWorkspaceFilter, useMe, useWorkspaceFilter } from "../workspace";
import { NoAccess } from "./NoAccess";

const activeProps = { className: "is-active", "aria-current": "page" as const };

/** The header's workspace filter (spec 016), for a person who sees more than one workspace. */
function WorkspaceFilter({ me }: { me: Me }) {
  const id = useId();
  const value = useWorkspaceFilter();
  if (me.workspaces.length < 2) return null;
  return (
    <span className="workspace-filter">
      <label htmlFor={id} className="sr-only">
        Workspace
      </label>
      <select id={id} className="input input-small" value={value ?? ""} onChange={(e) => setWorkspaceFilter(e.target.value || null)}>
        <option value="">All workspaces</option>
        {me.workspaces.map((w) => (
          <option key={w.id} value={w.id}>
            {w.name}
          </option>
        ))}
      </select>
    </span>
  );
}

/** Page frame of the app: checks the session (spec 006), then the skip link, sticky header
 * with the mark, the organisation and the workspace filter (spec 016), navigation, account and
 * sign-out, the route, and in the footer the version, the feedback link and the data note (spec 023). A 401 goes to /login (the API client's handler); an address without access sees
 * "No access yet". In dev and proxy mode `/api/auth/me` always answers, so nothing changes.
 * `children` replaces the route outlet (the not-found page of unknown paths). */
export function Layout({ children }: { children?: React.ReactNode }) {
  const me = useMe();
  const version = useQuery({ queryKey: ["version"], queryFn: api.version, staleTime: 5 * 60_000, retry: false });
  const [signOutError, setSignOutError] = useState<string | null>(null);

  const denied = noAccessEmail(me.error);
  if (denied !== undefined) return <NoAccess email={denied} />;
  if (me.isPending || (me.error instanceof ApiError && me.error.status === 401)) {
    return (
      <p role="status" className="wrap main muted">
        Checking your session…
      </p>
    );
  }
  // The API failed or cannot be reached before any session was known: say so, instead of an
  // app whose every page fails. A later refetch that fails keeps the page and what is on it.
  if (me.isError && me.data === undefined) {
    return (
      <div className="wrap main">
        <ErrorPanel title="Sahifa could not check your session" error={me.error} onRetry={() => void me.refetch()} />
      </div>
    );
  }
  const signedIn = me.data?.mode === "oidc";

  return (
    <div className="app">
      <a href="#main" className="skip">
        Skip to content
      </a>
      <div className="topbar">
        <header className="wrap site-header">
          <div className="header-start">
            <Link to="/" className="brand" aria-label="Sahifa, scans">
              <BrandMark />
            </Link>
            {me.data?.organisation && <span className="org-name">{me.data.organisation}</span>}
            {me.data && <WorkspaceFilter me={me.data} />}
          </div>
          <nav aria-label="Main" className="nav">
            <Link to="/" activeOptions={{ exact: true }} className="nav-link" activeProps={activeProps}>
              Scans
            </Link>
            <Link to="/findings" className="nav-link" activeProps={activeProps}>
              Findings
            </Link>
            <Link to="/scans/new" className="nav-link" activeProps={activeProps}>
              New scan
            </Link>
            <Link to="/connections" className="nav-link" activeProps={activeProps}>
              Connections
            </Link>
            <Link to="/alerts" className="nav-link" activeProps={activeProps}>
              Alerts
            </Link>
            {administers(me.data) && (
              <>
                <Link to="/workspaces" className="nav-link" activeProps={activeProps}>
                  Workspaces
                </Link>
                <Link to="/audit" className="nav-link" activeProps={activeProps}>
                  Audit
                </Link>
              </>
            )}
            {signedIn && (
              <>
                <Link to="/settings/account" className="nav-link" activeProps={activeProps}>
                  Account
                </Link>
                <span className="nav-user" title={me.data?.user.email ?? undefined}>
                  {me.data?.user.display_name}
                </span>
                <button type="button" className="btn btn-small btn-quiet" onClick={() => signOut().catch((e: Error) => setSignOutError(e.message))}>
                  Sign out
                </button>
              </>
            )}
            <ThemeToggle />
          </nav>
        </header>
      </div>
      <main id="main" className="wrap main" tabIndex={-1}>
        {signOutError && (
          <p role="alert" className="text-bad">
            Could not sign out: {signOutError}
          </p>
        )}
        {children ?? <Outlet />}
      </main>
      <footer className="wrap site-footer">
        <span>Sahifa · data quality with honest intervals</span>
        <span className="footer-links">
          <a href={FEEDBACK_URL} target="_blank" rel="noreferrer">
            Feedback
          </a>
          <a href={DATA_NOTE_URL} target="_blank" rel="noreferrer">
            Your data
          </a>
        </span>
        <span className="num">
          {version.isPending && "Connecting to the API…"}
          {version.isError && "API unreachable"}
          {version.data && versionLine(version.data)}
        </span>
      </footer>
    </div>
  );
}

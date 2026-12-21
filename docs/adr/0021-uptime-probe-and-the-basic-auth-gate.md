# ADR-0021: The uptime probe stays off behind the basic-auth gate

- **Status:** Accepted
- **Date:** 2026-12-21
- **Deciders:** nightly run (ADR-0016), after the first review of spec 052
- **Amends:** the settings rule of spec 052 ("Probing is on only when `SAHIFA_OPS_WEBHOOK` and
  `SAHIFA_PUBLIC_URL` are both set")

## Context

Spec 052 probes `<SAHIFA_PUBLIC_URL>/healthz` without credentials and treats anything but a
200 with `{"status": "ok", "database": "ok"}` as a failure. On an install with the basic-auth
gate at the proxy (`SAHIFA_ACCESS_GATE=basic-auth-at-proxy` / `SAHIFA_AUTH_MODE=proxy`, spec
021) the proxy asks for the password on **every** path, `/healthz` and `/api/version`
included: the quickstart's web image (`deploy/caddy/edge-auth-basic.caddy`) and the CapRover
interim mode both do so, and the release workflow passes `BASIC_AUTH` to reach `/healthz`
during the deploy check. An unauthenticated probe there answers 401, so an operator of a
healthy gated install would get one `uptime_down` after `SAHIFA_UPTIME_FAILURES` probes and
never an `uptime_recovered`.

Alternatives considered:

- **Make `/healthz` public again behind the gate.** Spec 021 decided the opposite: the gate
  covers every path so that nothing about the install answers a stranger. Reopening `/healthz`
  would undo that and change the edge-auth snippets and the release check.
- **Probe with credentials** (a new `SAHIFA_OPS_PROBE_USER` / `_PASSWORD` pair or a token
  header). That adds a second secret per install, must work for the web image's bcrypt hash
  and for a proxy's own user file, and still fails when the operator rotates the password.
- **Probe the API directly** (an internal address). The worker does not know the api's
  address, and in inline mode the api probing itself cannot report its own death anyway.

## Decision

The probe is off on an install whose public `/healthz` is behind the basic-auth gate:
`settings.access_gate == "basic-auth-at-proxy"` or `settings.resolved_auth_mode == "proxy"`
(`uptime.gated`). `check_uptime` then probes nothing, writes no `uptime_state` row and sends
nothing; the first check logs one `uptime.disabled` warning so the operator knows why the
alerts they configured stay quiet. An external monitor (with the gate's credentials) remains
the backstop on those installs, as spec 052 already says.

## Consequences

- No false `uptime_down` on gated installs; installs with OIDC sign-in keep the probe.
- Gated installs have no built-in uptime alert; `.env.example` and the CapRover guide say so
  next to the settings.
- `deploy/caddy/edge-auth-basic.caddy`, the release check and spec 021 stay unchanged.

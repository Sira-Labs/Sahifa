# Sahifa — Backlog

Status legend: `[ ]` open, `[~]` in progress, `[x]` done. One spec per session; mark it here
and add one line per non-obvious decision below the entry (these are the session notes the
next session reads). Sprint priorities, actual dates and the forecast live in
`docs/roadmap/sprints.md`; the story ids there (`S1-2`) map to specs here.

## R0 — research and design (done 1–2 Oct 2026)

- [x] Research 01–04 (DataKitchen reference, landscape, methods, synthesis), name and
      repository chosen by the owner.
- [x] Vision, domain model and scoring, system architecture, frontend design, ADRs 0001–0013,
      check specification and catalogue, roadmap, sprint plan, specs 001–005, CapRover plan,
      product page design (`site/index.html`).

## Sprint 1 — first scan end to end (done 2 Oct 2026, PR #1)

- [x] **001 Repository scaffold, CI, release and deploy pipeline** — `docs/specs/001-repository-and-pipeline.md`
      - Images published to GHCR on 2 Oct (release run 2); `deploy-staging` skips until the owner
        sets `CAPROVER_SERVER` on the `staging` environment. Compose bundle not yet run end to end.
      - CapRover one-click template added (`deploy/caprover/one-click/sahifa.yml`); it names apps
        `<name>-db/-api/-web`, so staging from the template is `sahifa-stg-api`, not `sahifa-api-stg`.
- [x] **002 Connectors, sampling and column profiles** — `docs/specs/002-connectors-and-profiling.md`
      - Postgres samples are CTEs (`TABLESAMPLE BERNOULLI … REPEATABLE`): a read-only session cannot
        create temp tables. Views are sampled as their first rows, and the report says so.
      - Literals go through SQLGlot with NUL rejected; `standard_conforming_strings=on` is forced.
- [x] **003 The R1 checks, scoring with intervals, the report and the CLI** — `docs/specs/003-checks-scoring-report.md`
      - Baseline checks (pattern, accepted values, length, range, freshness) only propose on a first
        scan, so "every R1 check fires on the faulty shop" holds for the 15 rule checks; baselines
        are tested as proposed and unscored. Spec criterion to be reworded in the next spec PR.
      - Asset dimension = weighted mean of column scores × product of asset-level checks.
      - `sah.outliers` tolerance 1 %: the demo shop injects 2 % decimal-shift outliers.
- [x] **004 API: connections, scans and persistence** — `docs/specs/004-api-connections-and-scans.md`
      - Scans run in a thread (ADR-0009) until spec 008; findings rows carry evidence as jsonb.
      - `Scan` also returns `connection_kind` and `files` (the web app uses both).
- [x] **005 Web: scans, new scan, store report, asset report, findings** — `docs/specs/005-web-scans-and-report.md`
      - Built and tested (34 tests, layout checked at 390 and 1280 px); the live round trip waits
        for staging.
- [ ] S1-6 product page in `Sira-Labs/siralabs.github.io` (owner: access or merge).

## Sprint 2 — sign-in, checks lifecycle, worker, history

- [x] **006 Sign-in through Keycloak (BFF)** — `docs/specs/006-sign-in-keycloak-bff.md` (PRs #2, #3)
      - Ported from Tabayyun spec 013 (`sahifa.auth`); staging runs `oidc` since 2026-10-02 and the
        owner signed in with Google, GitHub and a passkey.
      - Access is `SAHIFA_ADMIN_EMAIL` plus `SAHIFA_ALLOWED_EMAILS`, computed per request, not stored.
      - Third auth mode `proxy`: in prod an unset mode resolves to `proxy` when
        `SAHIFA_ACCESS_GATE=basic-auth-at-proxy` is set, so today's staging keeps starting.
      - No SECURITY DEFINER login function and no identities table: one DB login, no RLS yet;
        `users` holds (issuer, subject); a known identity with another user's email gets 409.
      - Route ids under the new layout route are `/_app/...` (`getRouteApi` in four pages).
      - "Add a passkey" runs Keycloak's passkey registration (`kc_action`) after a fresh sign-in;
        the account console alone could not add a first passkey (spec 006, decision 7).
- [x] **007 Assets, columns and checks persisted; lifecycle actions** — `docs/specs/007-checks-persisted-lifecycle.md`
      - `ScanReport.checks` holds the reconciled specs before evaluation (evaluated copies): the
        freshness check writes its measured age into its params and would otherwise regenerate
        every scan. `report_version` is 2; version 1 reports still load and render.
      - Unevaluated reasons beyond `column_missing`: `parent_missing` (a saved foreign key whose
        parent table is gone) and `unknown_type`, so a stale saved check never fails the asset.
      - An inferred foreign key dropped for weak evidence is not persisted; a locked or manual one
        is always evaluated.
      - A scan regenerates `params`, `columns`, `severity` and `max_fail_ratio` of open generated
        checks; the event records the params. Unchanged checks only get `last_scan_id`, no version.
      - The persist step skips a check whose version differs from the one loaded at scan start,
        and the UPDATE repeats the guard (`WHERE version = loaded`); concurrent inserts use
        `ON CONFLICT DO NOTHING`. Assets that failed keep their old columns and row count.
      - `check_events.at` defaults to `clock_timestamp()` so events of one transaction order;
        `actor` is the email, `scanner`, `dev` or `proxy`; deleting a user keeps it.
      - 409 bodies carry `detail` (`stale_version`, `invalid_transition`), `version` or `status`
        and a `message` the web shows; the auth test fixture deletes users instead of truncating.
- [x] **008 Procrastinate worker, `sahifa-worker` app, reaper, upload clean-up** — `docs/specs/008-worker-reaper-cleanup.md`
      - `SAHIFA_SCAN_EXECUTION=inline` stays the default; CapRover switches to `queue` once the
        owner creates the worker app (checklist item 8). The compose bundle runs `queue` with a
        `worker` service.
      - Commit-then-defer, not a transactional enqueue (ADR-0009 update): Procrastinate has its
        own psycopg pool; a failed defer fails the scan, the reaper re-queues the rest.
      - Procrastinate pinned to 3.10.0; migration 0004 applies its `schema.sql` vendored next to
        it (MIT notice kept), so 0004 never changes; a test fails on a version bump.
      - The clean-up uses the existing `SAHIFA_UPLOAD_TTL_DAYS` (no `..._RETENTION_HOURS`, owner);
        folders map to scans through the connection name `upload-<folder>`.
      - Worker and reaper share one threshold (`SAHIFA_REAPER_STALE_MINUTES`, also Procrastinate's
        `stalled_worker_timeout`); a cancelled job marks its scan interrupted immediately.
      - `execute_scan` claims a scan with `SELECT ... FOR UPDATE` and runs only `queued` scans,
        for both modes, which makes the job idempotent.
      - The worker has its own one-click template (`sahifa-worker.yml`), since a CapRover template
        cannot make an app optional; the worker healthcheck looks for its process in `/proc`.
- [x] **009 Findings across scans: deduplication, occurrences, status** — `docs/specs/009-findings-across-scans.md`
      - Migration 0005 renames `findings` to `finding_occurrences` (indexes and constraints too);
        old occurrences keep `finding_id` null. Model `FindingOccurrence`, new `Finding`, `FindingEvent`.
      - "Evaluated and passed" comes from the report (a result on an asset without error, scoring,
        not a finding); retired, unevaluated and dropped checks have no result. No core change.
      - Linking reuses `persist_checks`' asset ids (new `Persisted.asset_ids`); a check retired
        during the scan keeps its finding and gets an unlinked occurrence (the person wins).
      - Concurrency: insert `ON CONFLICT DO NOTHING` on the partial unique index, reopen in a
        savepoint; either conflict retries as "recur". Every scanner change bumps `version`.
      - `muted_until` is cleared whenever a finding leaves `muted`; extra index on `check_id` for
        the reopen lookup; a blank note is stored as null.
      - Web: `/findings` with a single status select ("Needs attention" default), cards updated in
        place, "Show history" panel and `/findings/$id`; mute end is a date (end of that local day).
- [x] **010 Scheduled scans per connection** — `docs/specs/010-scheduled-scans.md` (S3 sources follow in R2, sprint 7)
      - Pending: the owner's staging check (a nightly schedule produces a scan the next morning).
      - DST follows the wall clock: croniter walks naive local times, zoneinfo maps them with
        fold=0 (a repeated time fires once, a skipped one after the jump); stored in UTC.
      - Minimum interval = smallest gap of the next 50 UTC fire times (nightly is 23 h in March).
      - `jobs.start_scan` is the one hand-off (runner or defer) for manual, uploaded and scheduled
        scans; `run_due_schedules` lives in `jobs.py` beside `reap` and takes `now` and the runner.
      - Due run: lock (`SKIP LOCKED`, 20), insert scans, move `next_run_at` past now, commit, then
        start; a failed defer sets `failed_to_queue` afterwards. Runs do not bump `version`.
      - Inline mode runs the due job at the start of every minute in the API (`main.py`).
      - `PUT` without `version` on an existing schedule (or with one when none exists) is 409.
      - croniter is typed `Any` (mypy override, no stubs); `tzdata` added so zoneinfo never
        depends on the image's `/usr/share/zoneinfo`.
      - Web: schedule in an expandable row per connection, a Schedule column, "scheduled" tag in
        the scans list; sample rows are not editable in the web (null keeps the setting).
- [x] **011 Score history per asset and store** — `docs/specs/011-score-history.md`
      - Pending: the owner's staging check (the store page of a connection with several scans).
      - One `scores` row per scan and level (store, or one asset) with the dimensions as JSON,
        not one per dimension (owner, 2026-10-03; domain model updated); no column level.
      - Written in `_succeed`'s transaction; `connection_id` and `measured_at` copied from the
        scan so a history is one index range; order (`measured_at`, `scan_id`), cut by `scan_id`.
      - Migration 0007 backfills from `scans.report` in SQL; report tables without an asset
        row are skipped.
      - Web: y-axis fitted to the scores shown (≥ 4 points, within 0–100) instead of 0–100,
        where scores at 98–99 were a flat line; points are HTML links over the SVG.

## Sprint 3 — hardening, staging, release 0.1

- [x] **012 Security baseline** — `docs/specs/012-security-baseline.md`, checklist in
      `docs/security/baseline.md`
      - The licence job found psycopg (LGPL-3.0): allowed by ADR-0015 (owner, 2026-10-03).
      - Rate limits key on the hashed session cookie, not the user id: they run before FastAPI
        reads an upload, where the user is unknown without a database lookup.
      - The size middleware replaces FastAPI's 400 for a cut-off body with its own 413.
      - uvicorn and Caddy trust `X-Forwarded-For` from private ranges only; before, the api saw
        CapRover's nginx as every client.
      - Follow-ups in the baseline: secret scanning and Caddy as non-root (sprint 4), limits
        shared across replicas (R3), signature check at deploy (R2).
      - Owner: raise `client_max_body_size` on `sahifa-web` to the upload limit (deploy/caprover.md).
- [x] **013 Performance run on a 1,000-table schema** — `docs/specs/013-performance-run.md`,
      numbers in `docs/architecture/performance.md`
      - 8 min 13 s with two workers (15 min 47 s with one), Postgres and scan pinned to 2 CPUs;
        before: did not finish (about 3 days extrapolated).
      - The cause was the foreign-key check: a text-cast NOT EXISTS inside the batched
        aggregate, O(sample x parent); now its own anti-join query, native comparison when
        the logical types match.
      - Workers on Postgres only (DuckDB samples are temp tables of one connection).
      - Regex guards dropped (3 %, and `\s` equivalence not certain); examples cap 10, not 5,
        since the demo shop has six findings on two tables.
      - Reports equal across worker counts apart from scan-time-relative values (freshness
        age, future dates).
- [ ] S3-3 Staging live, promote dry run to production. Staging is live; the dry run is deferred
      to the first production deploy (owner, 7 Oct), together with the owner's staging check.
- [x] **014 Accuracy benchmark** — `docs/specs/014-accuracy-benchmark.md`, table in
      `docs/checks/catalogue.md` ("Accuracy benchmark")
      - Fault list counted from the final rows, not from the injections: duplicated order keys
        leave invoices with an order id that no longer exists, and that counts.
      - Matching is by count per check, asset and column; checks report counts, not row ids.
      - `--rows` at least 2,500, so that products (rows / 50) reach the 50 rows baselines need.
      - The sampled scan uses each seed as its sample seed: the shop's faults sit at fixed
        rows, and one sample seed always saw or always missed the same ones (0 % against
        100 % for two neighbouring rows).
      - Baselines are locked, not just activated: an active generated check takes the new
        scan's parameters (spec 007), so it can never see drift.
      - Follow-up, sprint 5 (S5-1, S5-2): a locked `range` baseline fires on legitimate new
        data in 122 of 200 cases (continuous columns and timestamps); baselines from several
        scans, with a tolerance, and no upper bound on timestamps that grow.
      - Follow-up: interval coverage 85 % for `not_blank` (17 of 20 groups, 5 placeholders in
        1,000 rows, half of them sampled). Compare the Wilson interval with the
        finite-population correction against an exact hypergeometric interval for rare faults.
- [x] **015 Release 0.1** — `docs/specs/015-release-0-1.md`, tag `v0.1.0` (pre-release, 9 Oct)
      - The tag is on efd6f33, which includes the Dependabot updates of PR #26; kept, not moved,
        and the changelog lists those updates under 0.1.0.
      - Tagged with G1 partly open, by the owner's decision of 7 Oct: the promote dry run and
        the owner's staging check come with the first production deploy. The roadmap records
        what was met.
      - One version for core and api: a test asserts `/api/version` equals both
        `__version__`s, since the api ships the engine.
      - The owner published a GitHub pre-release with notes taken from the changelog.

## Sprint 4 — workspaces, roles, audit

- [x] **016 Workspaces, memberships and roles with row-level security** —
      `docs/specs/016-workspaces-and-roles.md` (S4-1, with member management from S4-3)
      - A superuser login bypasses row-level security even with `FORCE`; migration 0008 creates
        `sahifa_app` and every API transaction switches to it. Prod refuses to start (exit 4)
        when the login would bypass row-level security and cannot switch.
      - The scope is set per transaction from the session (`set_config(…, true)` at each
        begin), so mid-request commits keep it and pooled connections never leak it.
      - The org admin also names a workspace for new connections and uploads once there are
        several: nothing lands in the broad `Default` by accident.
      - An allowed email removed from every workspace comes back as an editor of `Default`
        until it leaves `SAHIFA_ALLOWED_EMAILS` (S4-3 retires the setting).
      - Tests that create workspaces delete them afterwards; the older tests assume one.
- [x] **017 Role matrix: every route against every role** — `docs/specs/017-role-matrix.md` (S4-2)
      - 32 workspace operations × 7 callers agree with spec 016's table; three meta-tests show the
        matrix fails without the role check, the workspace scope or the sign-in.
      - Every role check is now an `Access` method, so there is one way for a route to check a
        role and one place to switch them off in the meta-test.
      - A new route fails `test_every_route_is_classified` until it has a line in the matrix.
- [x] **018 Audit log of changes** — `docs/specs/018-audit-log.md` (S4-4)
      - One append-only table, written in each change's transaction; a trigger refuses UPDATE and
        DELETE for every role except a deleted user's SET NULL and a marked purge (S4-3).
      - People's changes only; the scanner's stay in each object's history. The existing check and
        finding history from people is backfilled.
      - Creating a workspace widens the request's scope and flushes the workspace before its entry.
- [x] **019 Security follow-ups** — `docs/specs/019-security-followups.md` (S4-5)
      - gitleaks binary with a pinned checksum rather than the action (which needs a licence key
        for organisation repositories); a self-test with a generated token proves the gate.
      - Caddy as uid 10001 with the bind capability; a one-shot `web-volume` service in compose
        re-owns old certificate volumes. CapRover's web app has no volume, so nothing changes there.
- [ ] S4-3 invitations by email: moved to S4b-1 as invitation links (no SMTP yet).

## Sprint 4b — ready for test users (inserted by the owner, 10 Oct)

Production is postponed. Test users install Sahifa in their own environment, with their own
databases and files, and get in by invitation link; staging serves demos.

- [x] **020 Invitations by link, deleting workspaces** — `docs/specs/020-invitation-links.md` (S4b-1)
      - The token never reaches a URL the server sees: link fragment, then sessionStorage, then
        request bodies; only its SHA-256 is stored. Accepting reads as the system, the token
        being the proof.
      - Token tries have their own rate-limit bucket per session, not the sign-in bucket per address.
      - `SAHIFA_ALLOWED_EMAILS` still works and logs a deprecation; the next release removes it.
- [x] **021 Install in your own environment, and what the login may do** —
      `docs/specs/021-install-and-access-check.md` (S4b-2)
      - A password gate in the web image (`SAHIFA_EDGE_AUTH=basic`) instead of Keycloak for small
        installs; off by default, so CapRover and staging do not change.
      - The access report is advice: scans still run read-only with a login that could write.
      - The CI job `quickstart` follows `deploy/quickstart.md` with a read-only and a writing login.
- [x] **022 First run: demo data, a guided first scan, empty states, error texts** —
      `docs/specs/022-first-run.md` (S4b-3)
      - `POST /api/scans/demo` writes the faulty shop (5,000 rows) as an upload of its own and
        reads it in full; no switch to turn it off, the upload clean-up removes the files.
      - The guide is the empty start page, the steps on a running scan and a note on the demo
        report, not an overlay tour: it also works for someone who comes back later.
      - Found by the matrix test: a workspace holding a scanned upload with findings could not
        be deleted (spec 020). A finding points at its scan as first and last seen, and the
        cascade from the connection failed on it. `delete_workspace` deletes findings first.
      - Found in the browser: with a failing `/api/auth/me` (a database without migrations)
        the app asked for the session thousands of times a minute. The session check now
        fails once, with a panel and a retry.
      - Advice texts live in the web (`errorAdvice` by status, `scanFailureAdvice` by reason),
        not in the API, whose messages stay as they are.
- [x] **S4b-4 stable for test users** — `docs/specs/023-stable-for-test-users.md` (17 Nov)
      - Error reporting is the API's own log, with a reference (`X-Request-ID`) the page
        shows for 500 and above; no error-tracking service, which would need an account and
        send data out of a self-hosted install (S12-3 has it).
      - The reference middleware sits inside the security headers and outside the limits, so
        413/429/507 carry it and its own 500 gets the headers. A caller's reference is kept
        only in a narrow form (8 to 64 of `A-Z a-z 0-9 . _ -`), so a proxy can set one.
      - Versioned images already existed (`release.yml`); what was missing is telling people
        which tag to take. The quick start now says: a release, or the `sha-` tag of the commit
        the footer shows, never `latest`.
      - The backup guide is tested: the CI job `quickstart` dumps, drops, restores and
        compares the scans. Restore on a new machine starts the bundle once first, because the
        role `sahifa_app` is made by the first migration and is not in a dump.
      - The feedback link is fixed to the GitHub issue chooser, not a setting.
      - Owner: tag a release for test users from `main` (for example `v0.2.0-beta.1`; `v*` tags
        are yours by CONTRIBUTING.md). It blocks nothing: until then the quick start has them
        pin `sha-<commit>`, which never moves.

## Sprint 5 — metric history, anomalies, drift

- [x] **S5-1 measure history per column** — `docs/specs/024-column-measure-history.md` (19 Nov)
      - One row per scan, table and column with the measures as one JSON object
        (`column_measures`, migration 0012), not a column or a row per measure: 30,000 rows
        for a scan of 1,000 tables, new measures without a migration, a history in one index
        range.
      - Keyed by column name, because each scan replaces the `columns` rows; a column that is
        gone keeps its history and its page.
      - Only what the profile already has is stored, with no extra query. Minimum and maximum
        of dates are text there and are left out until S5-2 decides how growing timestamps
        are baselined.
      - "Per check" of the story is not in it: failing checks already have their counts per
        scan (`finding_occurrences`); a series for passing checks comes with S5-2, which
        defines what the anomaly checks read.
      - The existing tenancy tests found that a moved connection left its measures in the old
        workspace; `move_connection` now moves them.
      - The history starts with the first scan after the update; earlier reports are not
        backfilled.

- [x] **S5-2 anomaly thresholds** — `docs/specs/025-anomaly-thresholds.md` (22 Nov)
      - Medians instead of STL (ADR-0017): histories are short and mostly irregular, and
        statsmodels would bring NumPy, SciPy, pandas and patsy into a core with four
        dependencies. The baseline is the median of the last 10 readings, or of the same
        position in the last 4 cycles.
      - The interval is conformal on the baseline's own one-step-ahead errors; a rate of 5 %
        needs 22 scans (33 with a weekly cycle). Too little history calls nothing unusual.
      - Gate G2 is `core/tests/test_anomaly.py`: 4,000 simulated histories per case. The rate
        holds for level noise (normal and skewed) and a weekly cycle read as one. A steady
        trend and an unmodelled cycle stay below 10 % at a chosen 5 %; the spec says so
        instead of promising the rate everywhere.
      - The first seasonal baseline (level plus the usual offset of the weekday) failed the
        gate: errors from before the cycle was known made the interval so wide that an
        8-sigma shift was never found. Forecasting from the same position, and measuring
        errors only after two full cycles, fixed it.
      - Only the weekly cycle of daily scans is recognised, and only on an unbroken daily
        series (each scan a day after the one before, give or take three hours): the review
        showed that a missed day shifts positions and flags an ordinary weekday. Thresholds
        are computed when asked, not stored.
      - Not in it: the check that makes a finding of an unusual reading and the chart with
        thresholds (S5-4); check 16, distribution shift, goes with drift (S5-3).

- [x] **S5-3 distribution shift (check 16)** — `docs/specs/026-distribution-shift.md` (23 Nov)
      - Against the locked baseline, not the previous scan as the catalogue said: scan by scan
        a slow drift never shows and a change is accepted without anyone deciding. The
        baseline lifecycle already holds the reference a person approved.
      - Computed on the profile, with no query: seven points of the distribution function for
        numbers (Kolmogorov–Smirnov decides, Wasserstein in interquartile ranges is the size),
        the counts per value for few values (Jensen–Shannon decides, PSI must pass its
        critical value). KS on seven points is a lower bound; a finer grid would mean more
        quantiles in the profile and the stored measures.
      - A report needs an effect of 0.1 and significance at one in a thousand. Significance
        alone would flag every large table, the effect alone every small one (ten values and
        200 rows reach a Jensen–Shannon distance of 0.1 by chance).
      - `failed` is the smallest number of rows that must have changed, so the finding weighs
        in the score like that share of failing rows.
      - The accuracy benchmark now measures every check of the catalogue (`accuracy.CHECKS`);
        the drift twin has two shifted columns in `events`.
      - No timestamps (they move with every load) and no personal data (the baseline keeps
        values).
      - CodeRabbit did not review the PR (its check ended neutral), so an independent review
        was run before the merge. It found that a value held by a quarter of the rows (zeros,
        say) was read at the highest quantile level it spans, which reported unchanged
        columns; such a share is now read within its bounds.
- [x] **S5-4 anomalies as findings, thresholds on the charts** —
      `docs/specs/027-anomaly-findings.md` (28 Nov)
      - Check 17 is a core check and the history is handed to the scan
        (`run_scan(history=...)`), instead of a step in the API after the scan: the finding
        has a check with a lifecycle and counts in the score the core computes.
      - One check per column and measure (key `…:<column>:<measure>`), so each is approved on
        its own and its 5 % is its own; one check for three measures would report about one
        scan in seven.
      - Only the share of empty values and the mean get a check. Distinct share and row
        count keep their thresholds on the chart.
      - The API loads history only for approved checks, at most 120 scans per column: for
        every column of a large store it would be hundreds of megabytes per scan start. A
        proposal therefore has no verdict.
      - An unusual reading becomes history: a level that stays is ordinary after a few
        scans, and the finding resolves itself. That is the method (ADR-0017).
      - The chart shows the interval the newest scan was judged by as a band; the page works
        without thresholds when they cannot be loaded.
      - An independent review before the merge found five things, all fixed: a scan without
        a verdict resolved an open finding (it is no pass now); after an extra scan broke a
        daily series the check judged nothing for weeks (it judges without the cycle until
        the new series is long enough); a scan's start was compared with finish times, so
        long daily scans never got the cycle; the check read one scan more than the chart;
        and a proposal's summary claimed "0 scans".
      - From CodeRabbit's review: a scoring check that evaluated nothing entered its dimension
        as a perfect result, so an unjudged anomaly check could raise a score. Such results
        are now left out of scores, for every check type.
- [x] **Check 24 `sah.schema_drift`** — `docs/specs/028-schema-drift.md` (30 Nov)
      - A baseline in the check's parameters (columns and types), locked like every baseline;
        it needs no history handed to the scan, other than this list expected.
      - By name: gone, of another type, new. A rename is one gone and one new; the order of
        the columns is not compared.
      - Types as the source reports them, so a widened `varchar` in Postgres is a change, and
        for files the inferred type.
      - The drift twin renames `products.currency`.
- [x] **Check 29 `sah.volume_trend`** — `docs/specs/029-volume-trend.md` (2 Dec). Sprint 5
      is complete with it.
      - The history is the table's own: rows per day of the feed timestamp, one query on the
        whole table per scan. Stored row counts per scan would say how many rows the table
        had, not how many each day brought; nothing is handed to the scan.
      - The day judged is the day before the newest day with rows, because the newest may
        still be filling. A feed that stopped is freshness' finding.
      - Only a drop is reported, and only below the interval and at most half of the expected
        rows: the interval alone would report about one day in twenty by chance.
      - A verdict takes 33 days and an expected 20 rows a day; less evaluates nothing.
      - The shop's events cover 42 days now (were 7); the drift twin spreads most rows of
        the last complete day over the weeks before. Moving them to the day before instead
        made that day an outlier that widened the interval to zero and hid the fault.
      - Benchmark, 20 seeds: 19 of 20 detected, nothing unexpected.
      - A table loaded once a night is judged a day later (yesterday counts as possibly still
        filling until today has rows); a per-table setting can close that with the check
        editor.
      - A listed object whose name holds `?`, `*` or `[` stops the scan with a message
        instead of being left out: DuckDB takes `?…` in a name as settings of the request,
        so an object's name could send a signed request to a host of its choosing (review).
        Refusing is loud; leaving it out would drop a table without a word.
      - An independent review before the merge found four faults, all fixed: a row dated
        ahead of the scan made an empty day the one judged; a day without rows was never
        reported on an uneven feed; the sample's size decided whether the check applied; a
        saved check without its settings stopped the scan.

## Sprint 6 — explanations, Tabayyun hand-off

- [x] **S6-1 where failures cluster** — `docs/specs/030-failure-clusters.md` (7 Dec)
      - One column at a time (MacroBase DIFF of order one): a grouped query per segment
        column for all findings of a table together, at most 8 per table with findings.
        Pairs of columns are left out until single columns explain too little.
      - A segment explains when it has half the failing rows, twice the table's failure
        rate, five failing rows, and more than chance (one in a thousand over the column's
        segments). The one with the largest share of the failing rows is named.
      - Explained are checks with a row predicate and checks on values that can name their
        failing values (invalid formats, up to 500 distinct). Not yet: foreign keys, uniqueness, duplicates,
        baselines.
      - The faulty shop's broken IBANs are French customers' and its orders shipped before
        ordered are cancelled ones, set after every random draw.
      - The report carries the explanation; the finding view, the stored findings and the
        API show it with S6-2.
      - An independent review before the merge found four faults, all fixed: with more than
        500 distinct failing values the first 500 by spelling gave a confident, wrong
        explanation (now none); a failing explanation query discarded the table's results
        (now it is logged and skipped); missing values were not explained; the probability
        took seconds on millions of failing rows.

- [x] **S6-2 explanations where findings are read** — `docs/specs/031-explanations-shown.md`
      (9 Dec)
      - Stored in the occurrence's evidence, like examples and SQL: no migration, and old
        occurrences simply have none.
      - A finding across scans shows its latest occurrence's explanation on the card and each
        occurrence's own in the history; a cluster can move between scans.
      - The page rebuilds sentence and facts from the numbers; the stored sentence serves the
        command line and readers of the JSON.
      - A stored explanation that is not whole (a field missing or of another type, a zero
        count) is treated as none on every route. An independent review before the merge
        asked for that, and for the segment's value to be kept to 200 characters and shown
        without control characters.

- [ ] **S6-3 time-series hand-off to `tabayyun_core`** (ADR-0011): not started.
      Owner: publish the `tabayyun_core` wheel from the Tabayyun repository (it is not on
      PyPI, checked 12 Dec); this blocks S6-3 only. Assumed until then: the story is skipped
      and assets stay marked "time series detected" without a link.

- [ ] **S7-1 Snowflake** and **S7-2 BigQuery**: not started.
      Owner: a Snowflake trial account and a BigQuery project with a read-only service
      account, as references in the CI and staging secrets; this blocks S7-1, S7-2 and gate
      G3. Assumed until then: both are skipped and sprint 7 continues with S7-3 to S7-5.

- [x] **S7-3 S3 and Iceberg through DuckDB** — `docs/specs/032-s3-and-iceberg.md` (12 Dec)
      - The source names the environment variables that hold the keys (`?credentials=LAKE`),
        not the keys: the same "by reference" as `SAHIFA_CONN_*`, and one install can read
        several buckets with different keys. Any other option is refused, so a key cannot be
        pasted into a source.
      - `iceberg:` as a prefix, not guessed from the folder: looking for a `metadata/` folder
        would cost a listing on every source and misread a folder of Parquet files that
        happens to have one.
      - An Iceberg table is named by where it lies; catalogs (REST, Glue) come with the
        warehouse connectors. The connector finds the newest metadata file itself, by
        version number: DuckDB's guess orders the names by spelling and reads `v9` where
        `v10` exists (review). Two files with the highest version are not guessed at.
      - The key's DuckDB secret is scoped to the source (the whole bucket for a table, whose
        metadata points at data files anywhere in it), so two sources with different keys do
        not read each other's buckets.
      - Access report `unknown`, not `read_only`: reading objects does not show what the
        key's policy allows. The advice names the two permissions Sahifa needs.
      - The extensions are installed when the image is built, so a scan needs no download;
        the build fails when one is missing, and CI builds the image.
      - Tests run against a local S3 server (`moto`) with tables written by `pyiceberg`,
        both development dependencies only: no account and no network.
      - Each object is a table and a location names at most 200; a partitioned data set
        belongs in a table format.
      - An independent review before the merge found four faults, all fixed: two sources in
        one place with different keys were both read with the first one's keys (now
        refused); a table whose metadata spells its files `s3a://` got no keys; an object
        named `csv` crashed the scan; names differing only in case collided in DuckDB. It
        also asked that a writable local file next to an S3 source is still reported and
        that a login in a refused URL is not repeated.

- [ ] **S7-4 SAP HANA through `sahifa-connector-hana`** (ADR-0014): not started.
      Owner: a HANA instance to test against (HANA Cloud trial or HANA express) with a
      read-only login, as references in the CI and staging secrets; this blocks S7-4 (its
      criterion is a HANA schema that scans read-only). Assumed until then: skipped.

- [x] **S7-5 ODCS v3 contracts** — `docs/specs/033-odcs-contracts.md` (14 Dec)
      - Every rule carries the Sahifa check it stands for (`customProperties.sahifaCheck` on
        a standard rule, `implementation` on a custom one): the round trip is exact, and other
        tools still read the standard part (`required`, `unique`, `nullValues`, ...).
      - ODCS v3.1.0, where `metric` replaced `rule`; an import reads both. The official JSON
        schema is kept with the tests and every exported contract is validated against it.
      - An import is checked field by field before a rule becomes a check: known type, the
        shape the type has (one column, several, the table), columns that exist, exactly the
        parameters the check uses. A test holds every check the shop generates against that
        table of parameters, so a new check or parameter cannot be forgotten.
      - A check's key is rebuilt from type, table and column, never read from the contract:
        an imported check replaces the generated one instead of standing next to it.
      - Imported checks are `manual` and active (a locked one stays locked); checks the
        contract does not name are left alone. Removing checks by contract would make an
        incomplete file destructive.
      - The YAML loader builds plain data and refuses aliases; the body limit is the API's
        1 MB.
      - PyYAML (MIT) is the one new runtime dependency.
      - `sql` rules, `missingValues` and patterns are skipped with a reason until Sahifa has
        checks with matching parameters (custom SQL: sprint 8).
      - An independent review before the merge showed that rules could pass the import and
        then stop a whole scan (a range of text on a number column, a baseline with no rows,
        a repeated column) or cost a table all its results. Fixed twice over: the import
        now checks column types, bounds and parents' columns, and the scan sets a manual
        check that cannot run aside as `cannot_run` instead of failing with it. Validation
        alone would always miss a case.
      - The standard fields of a rule win over the check it carries when a person edited
        them: an edit in the file that had no effect would be the worst outcome.
      - A check on the values of a personal column is not imported: an editor could otherwise
        ask "is this address in the table?" through the failure count.
      - Plain YAML scalars are read as YAML 1.2 does, not as PyYAML's 1.1: `010` is ten, `on`
        is text, a date is text. The standard's other tools read it so, and PyYAML's
        base-sixty numbers took 20 s for a 600 KB line.
      - A strict limit (`mustBeLessThan`) and two operators in one rule are skipped: a
        tolerance says "at most", and importing half a rule would be a different rule.
      - Check keys still join column names with commas, as the scanner always did; the import
        refuses a second rule that comes to the same key instead of changing the keys of
        every stored check.

## Sprint 8 — rule packs, custom SQL, alerts

- [x] **S8-2b Alerts in the console** — `docs/specs/038-alerts-console.md` (18 Dec; the page
      spec 035 named as S8-2b)
      - `/alerts`, linked in the header for everyone: the workspace's channels (target, kind,
        signing-secret variable, on/off, added) and the 200 most recent deliveries (created,
        event, channel target, status, attempts, sent, error).
      - An admin adds a channel (kind, target, `secret_ref` for a webhook only, enabled, the
        workspace only when they administer several), switches one off or on, or removes it;
        a viewer or an editor reads, with the buttons disabled and the reason as `title` (the
        viewer note of spec 016 for a viewer, "Only a workspace admin can change alert
        channels." for an editor).
      - The deliveries route of spec 035 has no workspace parameter: the page narrows the 200
        newest to the header's workspace itself. Web only; no API or schema change.
      - Review of #97 (CodeRabbit): a Channel filter whose channel is no longer listed (removed,
        or the header switched workspace) is dropped from the request too, so select and request
        agree; a failed toggle or removal is shown on its row, a create also refreshes the
        deliveries, and the empty state says when a workspace or filter matches none of the 200
        recent alerts. When the header workspace's narrowing drops rows of other workspaces the
        page now says so ("Only this workspace's alerts among the 200 most recent of all your
        workspaces are shown…") instead of looking complete for the workspace
        (`says when the header workspace narrows the 200 most recent alerts of all workspaces`).
        A row shows only its last action's error: starting a toggle or a removal resets the
        other mutation, so a removal error is not hidden by an earlier toggle error and a
        successful action clears the row's error
        (`shows the error of the last action on a row, and a successful action clears it`).
- [x] **S8-2 Alerts to email and webhooks** — `docs/specs/035-alerts.md` (18 Dec)
      - One outbox row (`alert_deliveries`) per enabled channel and change, written in the scan's
        transaction; the unique (channel, dedupe key) constraint is what makes it once per change:
        `finding:<id>:opened:1`, `finding:<id>:reopened:<version>`, `score:<scan id>`.
      - A `score_drop` is the previous succeeded scan's overall score above the new scan's 95 %
        interval high, store level only (asset scores have no history of intervals in a scan).
      - Delivery is its own job (`deliver_alerts`, every minute, or the inline loop in the API);
        failed attempts retry after `SAHIFA_ALERT_RETRY_MINUTES`, up to `SAHIFA_ALERT_ATTEMPTS`.
      - A webhook's signing secret stays in a `SAHIFA_ALERT_*` variable the channel names, like a
        connection's; literal private/loopback addresses and `localhost` are refused at save.
        At delivery the host is resolved again and every answer must be global, and the POST goes
        to that checked address (Host header, TLS SNI and host name verification), so a second
        DNS answer cannot move the destination (review).
      - Email goes through `SAHIFA_SMTP_*` (STARTTLS with a verifying context, optional login). An
        install without SMTP still delivers webhooks; an email delivery says why it failed.
      - A channel switched off after alerts were queued does not send them: the next delivery run
        marks those pending rows failed (review); a pending row already at `SAHIFA_ALERT_ATTEMPTS`
        when the setting is lowered is failed too. A malformed webhook URL is a 422, not a 500.
      - Channels and deliveries are API-only this sprint; a web page follows as S8-2b. No alert
        for a finding that merely recurs, resolves, or returns when a mute ends.
      - A moved connection keeps its earlier deliveries in the workspace they were queued in.

- [x] **S8-1 Custom checks** — `docs/specs/034-custom-sql-checks.md` (16 Dec)
      - A custom check is a condition (what follows `WHERE`), not a whole query, and Sahifa
        sends SQL it renders itself from the parsed condition (ADR-0018). Forwarding typed
        SQL would let an editor read files through DuckDB or call functions with effects on
        Postgres; a read-only session stops neither.
      - Allow-list by parsed construct and argument, not a deny-list of functions: a function
        SQLGlot has no class for is refused, and a SQLGlot release that parses something
        differently fails a condition instead of letting it through. `sqlglot>=30.40`; the
        API's lock was still on 30.21 and now has the version the list was tested with.
      - Cross-table rules are subqueries of the condition (`EXISTS`, `IN`, a scalar
        `SELECT`); every table must be an asset of the same source. The rule stays a
        statement about one row, so sampling, examples and segment explanations work as for
        generated checks.
      - Counted with the table's other checks in one query (not in a query of its own): only
        then are its failing rows explained by segment. A rule that cannot run is set aside
        by the boundary spec 033 built for manual checks.
      - DuckDB sources had no statement timeout (only Postgres enforces one). A condition
        with a few cross joins would have kept a worker busy without end, so a custom
        rule's statements are interrupted after `SAHIFA_STATEMENT_TIMEOUT_S`. Other
        statements are read as before: a limit on every DuckDB statement would fail scans
        of large files that work today. For the same reason each custom rule is counted in
        a statement of its own, not in the table's one query.
      - Two reviews before the merge (CodeRabbit and an independent one that ran attacks)
        found ways around the personal-data rule: a fixed value inside `nullif`, `replace`
        or `starts_with`, a selected personal column compared outside its `SELECT`, and a
        typed alias that DuckDB (capitals) or Postgres (63 bytes) binds to another table
        than the one checked. The rule is now a list of the uses that pass, and Sahifa
        writes its own aliases and qualifies every column.
      - `replace` is off the list: four nested calls took the worker to 10 GB past DuckDB's
        memory limit. 25 rules per table.
      - Left open, as defence in depth: closing the DuckDB session to files it was not
        opened for. The allow-list is the barrier today.
      - A personal column is not compared with a fixed value, at creation and again at scan
        time: the count would answer "is this person in the data?".
      - The rule's name is its key and does not change; condition, example column, dimension,
        severity and tolerance are edited with a version and an `edited` event.
      - No examples unless the author names a column to show failing rows by: masking goes by
        column, and a condition has none of its own.
      - Not built: running a rule on demand before the next scan, and showing the source's
        own error for one that cannot run (the error text can hold values from the data).
        Contracts show a custom rule and do not import one.

- [x] **S8-3 SAP rule pack** — `docs/specs/036-sap-rule-pack.md` (18 Dec)
      - Generated only on assets that look like SAP: a `MANDT` column or three SAP field names
        (`sap.looks_like_sap`). Five rule checks — `sap.dats_valid`, `sap.alpha_conversion`,
        `sap.currency_reference`, `sap.unit_reference`, `sap.client_consistency` — and the
        store health item `sap.deletion_flag_share` for `LOEKZ`/`LOEVM`/`LVORM`.
      - A DATS column is found by its values (`YYYYMMDD` among the top values) and counts
        `00000000` as empty, not invalid (and `0` when an export read the field as an integer);
        a DATS export read as an integer is found too, while a `00000000` keeps the column text.
      - `TCURC` and `T006` are read when the source lists them as assets; otherwise ISO 4217
        plus SAP's legacy currencies and the common SAP units apply. `WAERS` is the currency
        key where the asset has it, `MEINS` the unit key (`_ReferenceCheck.preferred_key`).
      - The ALPHA width is the most frequent value length over all rows (one
        `GROUP BY length(…)` query), not over the 20 shown top values; the expected clients of
        `sap.client_consistency` are a tenth of all rows.
      - References are guessed by SAP key names (the parent named in `sap.SAP_KEY_PARENT` or
        the only candidate with distinct values and `MANDT`; a named parent may repeat its keys
        across clients), kept only at a 90 % match, and required to match in the same client.
        Data-dictionary foreign keys (DD03L/DD08L) are not built: their field names need a real
        extract or a HANA instance (S7-4) to verify.
      - Not built: excluding deletion-flagged rows from completeness scoring on request; a
        measure for the share of `00000000`; the ADR-0014 clause that `00000000` counts as
        null for completeness (the generic `sah.not_blank` still counts it as present — open
        follow-up, recorded in spec 036 "Out of scope").
      - The pack has `pack = "sap"`: the accuracy benchmark and `test_checks.py` cover the
        generic pack; `test_sap_pack.py` covers the anonymous SAP sample (`sap_sample.py`) and
        `test_postgres.py` runs the same sample on Postgres.
      - `run_benchmark` takes `now`: the short-day drift fault depended on the real clock (the
        shop's weekdays move with it) and `test_benchmark_small_run` was red at some hours on
        `main`; the test now pins `now` to 2026-10-07 12:00 UTC.
      - Review of #95 (Fable 5.2, GLM-5.4): a DATS column needs at least one real `YYYYMMDD`
        top value and `0` is an empty date only in a whole-number column — `sap.dats_valid`
        fired at 100 % on 0/1 flag columns whose name contains `dat`, such as `updated`, and
        ran vacuously on an all-zero counter; a master table is not the child of its neighbour
        (`MARA.MATNR` was paired against `MAKT`); `sap.alpha_conversion` requires digits on
        every row (one count query; `numeric_like` also matched `-3.25`, `1e5`, `12,5`) and
        its domain is digit-only so a saved check skips them too; deletion flags count any
        non-blank value (`L` in `EKPO-LOEKZ`, not only `X`) and include `LVORM` (the material
        master's flag; the sample now uses `MARA.LVORM`).
      - Review of #95 (CodeRabbit): `sap.alpha_conversion` measured the padding for a space-padded
        ALPHA key (`" 0000000001"`, width 10): `fail()` now measures `trim()` as the domain
        does, and the width in `params()` is counted over trimmed lengths too
        (`test_space_padded_alpha_keys_are_measured_after_trim`).
      - Review of #95 (CodeRabbit, next round): `sap_sample.MIN_ROWS` is 20 (at 8..19 rows the
        planted `KUNNR` reference guess fell below 90 % and was dropped, and `BELNR` had fewer
        than ten values so the ALPHA check did not apply: the sample accepted sizes that omit
        documented findings); the planted orphan's key is derived from the generated customer
        keys (the fixed `0000009999` collided from 39 960 rows on); `truncated` is decided by
        the grouped read itself — its counts short of the column's non-null values — instead
        of `n < non_null`, so `sap.dats_valid` is marked truncated when `MAX_GROUPS` cuts the
        read (closes the open point above; `counts_every_value` is gone). Not changed: a
        truncated deletion-flag count assumes any non-blank value is a flag, as the spec says
        (`L` and `S` count, not only `X`).
      - Review of #95 (Fable 5.2, GLM-5.4, next round): `sap.dats_valid` stored which column it
        was generated on as its parameter `numeric` (`true` for a whole-number column), so a
        text column's `0` is evaluated and fails as the spec says
        (`test_zero_in_a_text_dats_column_is_invalid`); `is_empty_dats` no longer has a default
        for `numeric`. `sap.client_consistency` trims the reference domain
        (`ltrim(trim(t), '0')`) and both sides of the key join (`trim`), so a space-padded key
        matches (`test_a_space_padded_reference_key_still_matches`);
        `sap.alpha_conversion` is not generated on a DATS column.
- [x] **S8-4 European rule pack** — `docs/specs/037-european-rule-pack.md` (18 Dec)
      - Three rule checks on columns whose name says what they hold: `eu.postcode` (16
        countries, the country from the column name or the table's country column — never
        guessed from the digits), `eu.vat_id` (format and check digit for AT, BE, DE, DK, ES,
        FI, FR, IT, LU, PL, PT, SE; the Netherlands format only, since 2020 a one-person
        business's number need not pass the 11-test) and `eu.national_id` (German Steuer-ID,
        Dutch BSN, Belgian national number). ADR-0019.
      - The evidence rule: a check on VAT or national numbers is kept only when four in five
        values pass; a column of random digits with the right format is dropped (the demo
        shop's `vat_id` is one), so the clean shop keeps its empty report. A locked check
        stays. The check digits were verified against python-stdnum (LGPL, not a dependency).
      - VAT IDs and national numbers are personal whatever the inferred type says:
        `Check.personal` masks their examples. A national number read as a whole number is
        checked with the digits as stored (a lost leading zero fails).
      - The pack has `pack = "eu"`: the accuracy benchmark and `test_checks.py` cover the
        generic pack; `test_eu_pack.py` covers the anonymised sample (`europe_sample.py`) and
        `test_postcodes_are_checked_by_country` / `test_vat_numbers_are_checked_by_country`
        the tables.
      - Review follow-ups (PR #96): `eu.postcode` needs four in five of the seen values to
        look like a postcode of some known country (`postcode_column_holds_postcodes`), so a
        `cap` column of words and a `postal_address` column get no check while a `plz` column
        of Dutch postcodes stays checked; the Belgian number accepts BIS months 21–32 and
        41–52; the sample's `MIN_ROWS` is 10 (at 4 the evidence rule dropped its broken VAT
        and national-ID columns; at 10 the French postcode column can be read as an integer,
        so that one fault shows only with more rows). The CHANGELOG limits the evidence rule
        to VAT and national IDs, the catalogue names the inferred `postcode_de` route and the
        shape gate, spec 037 and ADR-0019 follow.
      - Privacy fix from the review of PR #96: `Check.personal` masked only a check's own
        examples; the column profile in the report still showed raw values of a national
        number read as an integer (`top`, `min`, `max`, `quantiles`; 20 of 300 Steuer-IDs and
        BSNs were in the report). A kept check with `personal = True` now masks the column's
        profile as well (`profile.mask_personal`, called after the asset's checks and before
        the report is built), and `test_no_value_of_a_personal_pack_column_is_in_the_report`
        greps the whole report for the sample's raw VAT and national-ID values.
      - Second review round of PR #96 (GLM second opinion and CodeRabbit): the column a pack
        check names personal is now masked from the check candidates before the evidence rule
        can drop one (`test_a_dropped_pack_candidate_still_masks_its_column`), and is never a
        segment column of an explanation, which printed a BSN value in its text
        (`test_a_personal_pack_column_is_never_a_segment_column`). `eu.postcode` applies to a
        whole-number column as the national-ID check does
        (`test_a_postcode_read_as_a_whole_number_is_checked`); French postcodes admit the
        overseas departments and Monaco (`test_french_overseas_postcodes_are_valid`, 01000–
        99999). The postcode country is the name's last word only (`zip_at_checkout` is no
        Austrian column, `test_a_country_word_in_the_middle_of_a_name_is_not_the_country`),
        then the table's country column, and only then the inferred `postcode_de`
        (`test_the_country_column_beats_the_inferred_postcode_type`). Spec 037, ADR-0019 and
        the catalogue follow.
      - Third review round of PR #96 (Fable 5.2 and GLM-5.4 second opinion, head ce35bbd):
        * **Blocker — other checks still printed a personal column's values.** Every check on
          a personal column now masks its examples (`result_of` takes `personal_columns`), and
          no generic candidate whose parameters carry the column's profile values
          (`sah.range`, `sah.outliers`, `sah.distribution_shift`, `sah.accepted_values`, the
          `mean` `sah.metric_anomaly`) is generated for it — before, `sah.outliers` carried
          the median, `sah.range` min/max, `sah.whitespace` the raw numbers.
        * **Blocker — a retired pack check un-masked the column.** The personal set is now
          taken from the column names before `reconcile` and `accept`
          (`scan._personal_columns`: every column a `Check.personal` check applies to).
        * **Blocker — `national_id_kind` matched substrings** (`kunden_id_nr`, `obs_num`,
          `jobs_name`, `insza`); hints now match the whole flattened name or a whole word.
        * VAT names: prefix matching is gone (`vat_status`, `vat_rate`, `tva_rate`,
          `iva_amount`, `vatican_city` are ordinary columns again); a name must be a known
          VAT identifier or all VAT/identifier words.
        * Postcode country order: name's last-word country code, then the asset's single
          country (alpha-2 or alpha-3; a country outside the pack such as `US` means no check,
          no `postcode_de` fallback), then the name's own word (`plz` in an `AT` table is
          Austrian), then the inferred type only for a table without a country column.
        * Belgian BIS months 20–32 and 40–52 (20 and 40 for month 00), vectors added;
          `test_benchmark_small_run` pins `run_benchmark(now=...)` at noon instead of
          tolerating the `sah.volume_trend` miss.
        Spec 037, ADR-0019, catalogue and CHANGELOG follow.
      - Fourth review round of PR #96 (CodeRabbit on `5f66e83`):
        * **Major — a saved value-carrying check on a personal column still printed its
          values.** After `reconcile`, a saved check whose `params` carry the column's values
          (`sah.range`, `sah.outliers`, `sah.distribution_shift`, `sah.accepted_values`, the
          `mean` `sah.metric_anomaly`) is not evaluated: it is listed as unevaluated
          (`reason = personal_column`) and its `params` are withheld from the report
          (`test_a_saved_value_carrying_check_on_a_personal_column_is_not_evaluated`).
        * **Major — `sah.column_order` pair examples were unmasked** when the pair names a
          personal column (`start_bsn`/`end_bsn`): `result_of` now checks every column the
          spec names (`test_a_column_order_pair_of_national_ids_masks_its_examples`).
        * **Major — `mask_personal` left `newest`** (the raw maximum date of a temporal
          column) (`test_mask_personal_drops_a_temporal_columns_newest_date`).
        * **Minor — the postcode evidence gate read only the shown top 20 values**; it now
          counts all grouped observations through `Context.grouped`
          (`test_a_postcode_gate_counts_all_values_not_only_the_top_twenty`).
        * **Minor — a country column that names two countries fell back to `postcode_de`**;
          the fallback now needs a table without a country column
          (`test_a_country_column_with_two_countries_gives_no_inferred_postcode_fallback`).
        Spec 037, ADR-0019 and CHANGELOG follow.
      - Fifth review round of PR #96 (Fable 5.2 and GLM-5.4 second opinion, head 520d217):
        * **Blocker (Fable) — the name-based personal set reached only the profile masking.**
          A hand-written value check (`sah.pattern`, `sah.accepted_values`,
          `sah.distribution_shift`) or a custom rule comparing a `bsn`/`steuer_id` column with a
          fixed value was still evaluated, so the count answered "is this number in the
          table?". `europe.personal_column_names` is now the single predicate: `missing_reason`
          takes the personal set, `custom_sql.Table` carries `personal`, the contract import
          checks the same set (`test_a_manual_value_check_on_a_national_id_column_is_not_evaluated`,
          `test_a_custom_rule_that_names_a_national_id_value_is_not_evaluated`,
          `test_a_contract_value_check_on_a_national_id_column_is_not_imported`).
        * **Blocker (GLM) — `eu.postcode` fired on whole-number columns named `cap`/`cp`**
          (`credit_cap`, `market_cap`, `cp`): `cap` and `cp` name a postcode on a text column
          only (`test_an_integer_column_named_cap_or_cp_is_no_postcode_column`).
        * `postal_no` read as Norway (`no` is "number"); `code_postal_us` fell back to the
          table's country; a country column naming several countries let the name's word
          decide (`plz` as German in a DE/AT/CH table): all three now give no check or follow
          the country column (`test_a_postcode_word_with_no_is_not_norway`,
          `test_a_postcode_named_for_a_country_outside_the_pack_gets_no_check`,
          `test_a_postcode_word_in_a_table_of_several_countries_gets_no_check`), and the name's
          own word is matched on the whole flattened name, not a substring.
        * `idnr` alone is a plain "ID number" (only the whole name or beside `steuer`, never on
          `ust_idnr`); `codice` / `partita` are qualifiers that need `iva`
          (`test_a_word_that_only_contains_a_national_id_hint_is_no_national_id_column`,
          `test_a_plain_word_is_no_vat_column`). Danish postcodes admit 0800–9999; French
          postcodes drop `2A`/`2B` (department codes, not postcodes).
        * Evidence rule: ADR-0019 states it is decided afresh at each scan (a check kept
          earlier is dropped below four in five; the generic format check still reports the
          column).
        Spec 037, ADR-0019 and CHANGELOG follow.
      - Not changed (nits, recorded): a written country prefix on a postcode (`L-1009`,
        `D-10115`) still counts as invalid; `europe._this_year` reads the wall clock instead of
        the scan's `now`, so a Belgian number of the current birth year depends on the clock;
        the Belgian national number has no scan-level vector in the sample (unit vectors only).
      - Open from the story's line: check 11 `sah.code_list` (built-in ISO 3166-2, NUTS and
        ICD-10 lists are licensed data; an owner-uploaded list is a story of its own), check
        21 `sah.mixed_types` and check 23 `sah.aggregate_balance`. Not built: other national
        IDs (FR NIR, AT SVNr: lawful basis is the owner's call), VIES lookups, per-country
        `postcode_*` semantic types (check 5 can still read a five-digit postcode column of
        another country as German).

## Sprint 9 — rules proposed by an LLM (R3)

- [x] **S9-1 LLM gateway** — `docs/specs/039-llm-gateway.md` (19 Dec)
      - The gateway is an OpenAI-compatible chat completions endpoint (`SAHIFA_LLM_BASE_URL`,
        `SAHIFA_LLM_MODEL`, optional `SAHIFA_LLM_API_KEY`); unset URL or model means off and the
        routes answer 503 `llm_not_configured`. The key is only ever the `Authorization` header.
      - Budgets per workspace in `llm_budgets` (monthly tokens, 0 without a row: nothing is sent
        until an admin sets one), usage in `llm_requests` (`ok` rows of the UTC calendar month
        count; error rows do not). The check is before the call and the usage counted after it,
        so a request that crosses the limit is counted in full and the next one is refused.
      - `services/llm.py` is the only place a prompt with data is built: whitelisted profile
        fields, non-value measures only (`null_share`, `distinct_share`, `blank_share`,
        `mean_length`; `min`, `max`, `mean` and quantiles are values of the data), at most 200
        columns and 50 examples, and every example value truncated to 200 characters and masked
        by `sahifa_core.semantics.mask` whatever its stored `masked` flag says. SQL, summaries
        and other evidence are not copied.
      - `POST …/llm/test` sends Sahifa's own words only (no data); `POST …/llm/describe` sends a
        table's profile and returns the model's description without storing it (purpose
        `asset_description`). Both are admin-only and need a budget; `PUT …/llm/budget` writes
        the audit entry `llm_budget.updated`.
      - Review of #100 (Fable 5.2): `…/describe` only describes an asset of the route's own
        workspace (an admin of A who is viewer in B got B's profile through A's route: 404 now);
        the token columns are `bigint` so a budget up to 10^12 can be stored (before: 500), and
        a reported token count is clamped to the column's range; `min`/`max`/`mean`/quantiles
        no longer leave the install; the connection test's `reply` is 200 characters.
      - No web page: the routes are the surface until a later sprint.

- [x] **S9-2 Rule proposals from profiles and column semantics** — `docs/specs/040-rule-proposals.md` (19 Dec)
      - `POST /api/assets/{id}/proposals` (editor) sends the table's sanitized profile (the
        prompt of spec 039, built only by `services/llm.py`) with `services/proposals.py`'s
        `PROPOSE_TASK`: a JSON answer `{"proposals": [...]}`, at most 20 entries. Each entry
        is validated against a fixed set of proposable catalogue types — the self-contained
        rule checks `sah.not_null`, `not_blank`, `unique`, `whitespace`, `non_printing`,
        `future_dates`, `implausible_dates` and, with typed params, `sah.range`,
        `sah.length`, `sah.accepted_values`, `sah.pattern`. No SQL, no other table, no
        measured values; `sah.custom_sql` is never proposable.
      - A valid proposal is stored as a `checks` row `status=proposed`, `origin=suggested`,
        key `type:asset:column`, with a `created` event and one audit entry `check.propose`;
        the reasoning (at most 1,000 chars, no NUL) is in `rule_proposals` (migration 0019,
        workspace-owned through the asset, forced RLS). Skips come back as
        `{index, reason}`: `invalid_proposal`, `unknown_column`, `not_proposable`,
        `invalid_params`, `already_exists`, `too_many`. An unreadable answer is 422
        `unreadable_proposals` and stores nothing (the ledger row stays `ok`).
      - The call goes through the gateway with purpose `rule_proposal`; budget, 503/429/502
        mapping and the ledger as spec 039. `GET /api/assets/{id}/proposals` (viewer) lists
        the stored proposals with reasoning and the check's current status.
      - Approval is spec 007's route (proposed → active; reject → retired). Core: `reconcile`
        and `persist_checks` treat origin `suggested` like `manual` — a scan keeps a
        suggested check's parameters against a generated spec of the same id (`keeps_saved`),
        evaluates it while proposed (no score) and scores it once active.
      - Review follow-ups (CodeRabbit, head 3ee2b20): `sah.pattern` proposals take the
        profile's value shapes (`A` letter, `9` digit, `{5+}`), not regular expressions, as the
        check evaluates them with `pattern_regex`; a `sah.range` bound must convert to a finite
        float; literal strings keep their spaces; a suggested check that cannot run on its
        column (a `sah.range` on text) is isolated like a manual one (`cannot_run`) instead of
        discarding the table's results; `move_connection` moves `rule_proposals` too; the editor
        role is checked again on the locked asset's workspace after the gateway call, so a
        table moved to another workspace meanwhile is refused and nothing is stored.

- [x] **S9-3 Evaluation set and precision target for proposals** — `docs/specs/043-proposal-evaluation.md` (20 Dec)
      - A proposal is judged by data, not by a hand-written label: the synthetic shop in a
        clean and a faulty twin. The model sees the faulty twin's profile (as in real use); a
        proposal Sahifa would store is correct when it runs on the clean twin and no row
        fails. Labels would have to be kept in step with every change to the shop.
      - Precision is of what is stored, after the route's validation and deduplication: that
        is what an editor gets to approve. Entries the validation drops are in neither count.
      - Target 0.8, as a constant next to the judge. CI has no model, so it measures recorded
        answers. The shipped ones were written for the set and say so in the file: they pin
        the pipeline (a looser validation or a scan that stops isolating a bad proposal
        lowers the number). `make eval-proposals ARGS="--live"` measures a real model.
      - A live run's requests are the operator's own: no workspace, no ledger row, no budget.
        It sends a synthetic table's sanitized profile, built by the same functions as the
        route's prompt.
      - "Correct" does not mean "useful": a wide range on a key passes. The count of correct
        proposals that fail on the faulty twin is reported next to the precision.
      - `proposals.personal_columns` now says in one place which columns are personal for a
        proposal; the route had the rule inline.

## Sprint 10 — dependencies, entity resolution (R3)

- [x] **S10-1 Functional dependencies** — `docs/specs/041-functional-dependencies.md` (19 Dec)
      - `sah.functional_dependency` (check 22) is mined per table, not generated per column:
        the scan reads up to 1,000 rows of the table's at most 8 coarsest eligible columns
        (not personal by name or inferred type, 2 to 500 distinct values, at least 30 non-null
        rows, not unique) and searches determinants of one and of two columns HyFD-style. A
        candidate holds when at most 2 % of the rows it applies to break it (G1: rows not
        carrying their determinant group's most frequent dependent value); a pair whose column
        already determines the dependent is skipped. The strongest five are proposed in order
        of confidence, determinant size, breaking rows and names. Wider determinants are out
        of scope.
      - A proposal records the determinant, the dependent and the sample's confidence in its
        `params` and does not score. Locked, the check counts in a query of its own (rows
        where all its columns are non-null; rows not carrying their group's most frequent
        value) and reports a finding for any breaking row; the examples are the differing
        `determinant → dependent` pairs, most frequent first. A tie keeps the lexicographically
        first dependent value in both the search and the evaluation.
      - The accuracy benchmark leaves it out (`generated = False`, like `sah.custom_sql`): the
        proposals are ranked against each other and the shop has no single fault of this type
        to plant. `core/tests/test_functional_dependency.py` holds the search tests and the
        planted dependency instead. The per-asset query budget of `test_performance.py` now
        counts the sample query and one counting query per proposed dependency.
      - The shop's customers now carry the planted dependency `city → country` (Wien → AT,
        Zürich → CH, the German cities → DE); the former random country draw is kept so every
        other value of the shop is unchanged. The broken-IBAN fault still sets those
        customers' country to FR, and those rows are what breaks the dependency on the faulty
        shop (about 1 % of the customers).
      - `contract.PARAMS` holds the parameter form of the new type, `SHAPE` puts it among the
        table rules naming their columns (2 or 3, so a locked dependency round-trips through
        export and import), and importing one naming a personal column is refused (the
        contract test of the API kept green).
      - Review follow-ups (CodeRabbit, head 6a5f4e3): the counting and example queries project
        every source column under an internal alias (`fd_d0`, `fd_d1`, `fd_v`, `fd_cnt`,
        `fd_total`, `fd_label`, `fd_vt`), so a dependency on a column named `total`, `cnt` or
        `v` can no longer meet a computed column; the tie-break orders the dependent's text
        form, so equal counts of 2 and 10 keep "10" (lexicographic) as the majority value in
        the examples as in the search; a contract imports a dependency only when its `columns`
        are exactly the determinant columns followed by the dependent (a different list could
        hide a personal column behind the personal-column check); the spec's `failed`
        definition now states the majority-value rule.

- [x] **S10-2 Entity resolution with Splink** — `docs/specs/042-entity-resolution.md` (19 Dec)
      - `sah.near_duplicates` (check 27) is an asset-level rule with a new evaluation,
        `records`: the scan reads up to 2,000 rows spread evenly over the sample in one query
        and Splink (5.0, DuckDB, MIT) fits a Fellegi–Sunter model on the 5 text columns with
        the most distinct values (Jaro-Winkler 0.9/0.7 on the lower-cased, space-collapsed
        value; blocking on the first 3 characters while no block exceeds 250 rows; u with a
        fixed seed, m by one EM pass on the blocking key with the most distinct prefixes —
        an EM pass on an almost constant prefix such as an IBAN's "DE…" collapsed with
        `m_probability … below 1e-300`). Pairs at match probability >= 0.9 are links; a
        cluster's rows but its first are duplicates. No link, or an error of the model, means
        no check and no failed asset.
      - Examples: the strongest link of up to five clusters, the two rows' compared values and
        "(match weight w)"; masked because the shop's compared columns include e-mail, IBAN and
        phone (ADR-0006). Not in the accuracy benchmark (`generated = False`); a contract
        carries the check as a custom rule with its `columns`.
      - The faulty shop writes max(2, customers // 100) customers twice (doubled spaces in the
        name, e-mail in capitals, same phone/IBAN/city/country); the clean and drift twins keep
        their rows. The customers' explanation row count becomes 1,010 (`test_explain.py`), the
        query budget gains the one row read (`test_performance.py`), and the not-generated set
        of `test_accuracy.py` lists `sah.near_duplicates`.
      - Note: the catalogue's R2 shape (a column-level check on name-like columns, evaluation
        `python`) was not built; the row now reads level `asset`, evaluation `records`, R3 ✅.
      - Review fix (PR #103): a records check reads every `step`-th row, and its population is
        the table's own row count (not the rows read, not `n * population / sample_rows`), so
        `test_a_table_above_the_read_limit_is_counted_against_the_table` (10,000-row shop,
        1,010 of 2,020 compared) and `test_a_sampled_table_scales_the_population_the_read_stands_for`
        (50,000 rows, sample 10,000) both show a 95 % interval with width; the summary says
        "k of the n rows compared in <table>".
      - Second review round (DeepSeek + GLM, both 1 blocking): the EM pass now tries each
        blocking rule in turn, finest blocks first, in a fresh linker with the u estimate; if
        every rule collapses (m below 1e-300 on a small customer table, no longer only on an
        almost constant prefix) the linkage keeps Splink's default m values with the estimated
        u instead of failing, so a 100-row table with obvious duplicates is linked
        (`test_resolve_links_a_small_customer_table_when_a_level_collapses`). The row-number
        alias of the read is taken from `entity._header_names`, so a source column named
        `sahifa_uid` keeps its own value instead of being shadowed by the row number
        (`test_a_source_column_named_sahifa_uid_is_not_shadowed_by_the_row_number`).
        Open follow-ups: the duplicate ratio of a thinned read underestimates the table's rate
        by about `step` (state the lower bound or scale `k`); `_resolution` keys its cache on
        the exact column tuple (a contract check with a subset refits the model); a `records`
        finding carries no SQL yet; no test yet for the `cannot_run` failure paths of spec §5.
      - Third review round (DeepSeek, 1 blocking): the read of a table above `MATCH_ROWS` is
        no longer a stride over row numbers — which skipped every adjacent copy (a doubled
        import) and biased the ratio by `step` — but a consistent sample by the content of
        the compared columns: the rows whose normalised record hashes (`md5`, 15 hex digits)
        to one bucket of `step = ceil(sample rows / (0.9 × MATCH_ROWS))`, so identical
        records are read together and the ratio estimates the table (population stays the
        table's row count). Row ids come from `row_number() OVER (ORDER BY <hash>, <columns>)`
        (deterministic: the engine's scan order no longer decides which rows are read); the
        hash and column names compare case-insensitively (`entity.header_names`), so a
        `SAHIFA_UID` column keeps its values; a `records` finding carries its read query in
        `sql` (`NearDuplicates._read_sql`, `Check.records_sql`); `_resolution` keys its cache
        by the sorted column names, so a contract listing the columns in another order shares
        the read; the EM fallback logs at `WARNING`. Tests:
        `test_adjacent_duplicate_rows_in_a_table_above_the_read_limit_are_found` (2,200
        customers, 44 adjacent copies), `test_a_table_above_the_read_limit_is_read_in_a_consistent_sample`,
        `test_a_sampled_table_reads_a_hash_bucket_of_the_records`, the `SAHIFA_UID` case and
        the `sql` assertion on the shop's finding. Open: a share of pairs that differ in a
        compared value is underestimated by about `step` (documented in spec 042 behaviour 2
        and the catalogue); the `cannot_run` tests of spec §5 and a test for the column-order
        cache key are still missing.
      - Fourth review round (DeepSeek, 1 blocking; CodeRabbit Major + minors): above
        `MATCH_ROWS` the model is not fitted and the check compares the rows identical after
        normalisation (`entity.exact_duplicates` — both rows of such a pair share the record
        hash and are read together or neither, so the count is unbiased); the summary says
        "identical duplicates of another row after normalisation … not probable duplicates"
        and the examples read `(identical after normalisation)`. A pair that differs in a
        compared value (a typo) is therefore not claimed above the limit — a table with only
        such pairs gets no check (DeepSeek had shown the 1/step² under-count with planted
        typo pairs). `records_sql` wraps the read in `ctx.rel.query` (the sample CTE on
        Postgres); `_scaled` multiplies the duplicate count by `population/sample_rows` when
        the scan sampled the table (both rows must survive that sample; never above the rows
        read); `"sah.near_duplicates": TEXTUAL` in `COLUMN_KINDS`; `Check.summary_for` lets
        the wording depend on the asset. Tests: `exact_duplicates` groups + ignores blank
        rows, a 2,200-row table with 20 exact and 500 typo copies counts at most the exact
        ones, a typo-only table claims no check, the reversed column order calls `resolve`
        once, a failing model proposes none and a saved check that raises is `cannot_run`,
        `_scaled`; the three new tests were red before the change. Still open: rows identical
        in the compared columns tie in the id order (counts unaffected; claim narrowed in
        spec 042 and the catalogue); the DuckDB 1.x `BIT(60)` cast (`duckdb>=2.0` in
        `pyproject.toml` is 2.0.1 in the lock) and the source-read failure of `generate` as
        `cannot_run` (CodeRabbit minors) are follow-ups.
      - Fifth review round (CodeRabbit on `3a4cae1`: 1 Major, 2 Minors on the read, plus three
        older minor threads): the record hash of the content sample now collapses the
        whitespace class of `entity.normalise` (`sql.WHITESPACE_CLASS`: Unicode whitespace,
        the no-break space included — RE2's `\s` is ASCII-only), so a pair that differs only
        in a no-break space shares its bucket
        (`test_a_no_break_space_meets_a_space_in_a_sampled_table`); the read takes
        `MATCH_ROWS + 1` rows and drops a record group the `LIMIT` cuts, so no count or rate
        comes from a prefix of a group
        (`test_the_read_never_holds_a_record_group_cut_by_the_limit`), and a record repeated
        more often than the limit is left out of the read; `duckdb>=2.0` in
        `core/pyproject.toml` (the `BIT(60)` cast) with both locks re-locked. Both new tests
        were red before the change. Not changed: an all-NULL compared column (CodeRabbit
        minor) did not raise on DuckDB 2.0.1 and Splink 5 in a probe; a failed sample read in
        `generate` proposing no check stays the spec's decision (§5); the Major on
        duplicate-aware estimates is answered by `exact_duplicates` and `_scaled` of round 4.
        Spec 042 (behaviour 2 and 5, a criterion, test cases) and the catalogue row updated.
      - CodeRabbit on `9bb9418` (1 minor): the finding's `sql` (`records_sql`) is now the query
        `_rows` runs, `LIMIT MATCH_ROWS + 1` included, so the evidence shows the read that
        excludes a cut group; the shop test asserts the limit.

## Sprint 11 — lineage root cause, store health (R3)

- [x] **S11-1 Column lineage and a finding's root cause upstream** — `docs/specs/044-lineage-root-cause.md` (20 Dec)
      - A scan reads the SQL of every view of the source (`view_definition`: `duckdb_views().sql` for a
        `.duckdb` database, `pg_get_viewdef` for Postgres) and parses it with SQLGlot into column edges
        `upstream ← downstream` (`sahifa_core.lineage.parse_view`): aliases and expressions
        (`lower(email)`), joins, CTEs, subqueries and `UNION` by position; `*` and `alias.*` expand to
        the columns the scan profiled (`known`), an unknown table gives `*` edges. The view's columns
        come from the catalog by position, since an unaliased expression has no name in its SQL. A view
        whose SQL cannot be read or parsed is in `ScanReport.lineage` with `error`; the scan still
        succeeds. Report version 3.
      - `parse_dbt` turns dbt Jinja into SQL (`ref` → the model's namespace and model name, `source` →
        schema and table, `this`, `config`, blocks and comments removed; any other `{{ … }}` is a
        `LineageError`, not a guess) and `openlineage_edges` reads `columnLineage` facets of output
        datasets (`db.schema.table` → namespace `schema`, asset `table`, as Sahifa's assets are).
      - Table `lineage_edges` (migration 0020) under the connection's workspace (trigger and forced
        RLS); a scan replaces the connection's `view` edges in its own transaction, imports replace
        only the `dbt` or `openlineage` edges of the downstream assets they name. `move_connection`
        moves them; the tenancy tests carry a row of the table.
      - Routes: `GET /api/connections/{id}/lineage` (viewer), `POST …/lineage/dbt` and
        `POST …/lineage/openlineage` (editor, 422 for bad events or models over the limits, a broken
        model reported per model and its earlier edges kept), `GET /api/findings/{id}/lineage`
        (viewer): every upstream column with its path, `root` where the chain ends, and the id and
        severity of an unresolved finding on that column (most severe; the finding asked for is not
        its own root cause — the walk starts above it). An asset-level check or a column without edges
        answers `upstream: []` with a `message`.
      - The upstream walk is cycle-safe and stops after 8 hops; a `*` edge on the downstream side
        stands for every column of that view.
      - No web view: the routes are the surface until a console story.
      - Tests: `core/tests/test_lineage.py`, `test_scan.py` (a `.duckdb` view, a view the parser
        rejects, a view without a definition), `test_postgres.py` (`pg_get_viewdef` against a
        live schema, relations are schema-qualified), `api/tests/test_lineage.py`, and the route
        in `api/tests/test_matrix.py`.
      - Review of #105 (CodeRabbit): `pg_get_viewdef` is deparsed under
        `SET LOCAL search_path = pg_catalog`, so relations come back schema-qualified (a view in
        `analytics` reading `public.orders` is not `analytics.orders`); a `ref`/`source` argument
        that is not a string literal (`ref(var('x'))`) is an error; a qualified projection
        matches the visible alias (`FROM backup orders`); CTE and subquery alias column lists
        rename outputs by position; a `UNION` keeps each branch's expression per edge and an
        unknown-width branch applies to every column; `WITH RECURSIVE r` gets an empty binding of
        itself while it is defined, so a CTE named like the table it reads keeps the edge; an
        explicit DuckDB `main.x` is the empty namespace and an unknown unqualified table falls
        back to `""`; `SELECT *` over an unknown table gives one `*` upstream per known view
        column; `{"outputs": null}` is 422; an OpenLineage facet with no fields clears the
        dataset's edges (`openlineage_datasets`); imports hold the connection's row locked
        `FOR UPDATE` from the role check to commit (against a concurrent move and concurrent
        imports); finding lineage reads every edge of the connection, not the listing's 20,000;
        a root is a column with no edge leaving it, independent of edge order; a scanned view
        without a definition is an error entry. Not changed: identifiers that differ only by
        case (quoted `"Code"` and `"code"`) fold together — out of scope in spec 044.
      - Review of #105 (Hermes, Fable + GLM): the dbt Jinja pass is one linear scan (`str.find`
        for each closer) instead of lazy regexes that ran quadratically on an unterminated
        opener (135 s for 200,000 characters of `{{`); the SQL is parsed in a worker thread
        (`anyio.to_thread.run_sync`) after the connection's row lock is released and re-taken
        only for the replace, so a slow parse neither blocks the event loop nor holds the
        connection row; a scalar subquery in a projection resolves its own `FROM` (and falls
        back to the outer sources for a correlated name) instead of taking the outer table's
        columns; a table function in `FROM` gives no empty-named asset; `{{ this }}` is in the
        model's namespace and the self-reference check folds case; `RecursionError` becomes a
        `LineageError`; `{% else %}`/`{% elif %}`/`{% for %}` blocks and `{{- … -}}` are
        handled (error / accepted).
- [x] **S11-1b Column lineage in the console** — `docs/specs/053-lineage-console.md` (21 Dec)
      - The finding page (`/findings/{id}`) has a **Root cause upstream** panel
        (`FindingLineagePanel`, `web/src/components/LineagePanel.tsx`): the finding's
        `GET /api/findings/{id}/lineage` upstream columns in API order with label, depth, the
        path joined by ` → `, a `root` tag, and a link `Open {severity} finding` to an open
        finding on an upstream column; the API's `message` when there is none (whole-table
        check, no lineage). Read-only.
      - A view's table report (`/scans/{scanId}/assets/{asset}`, `ref.kind === "view"` only)
        has **Where the columns come from**: the connection's `GET /api/connections/{id}/lineage`
        edges whose downstream asset is this view, with upstream label, the SQL expression (or
        `copied unchanged`) and the source (`view`, `dbt`, `openlineage`); "No column lineage
        recorded for this view." when empty. A table or file report reads no lineage.
      - Both panels load on their own (own query key), show an `ErrorPanel` with Retry on
        failure beside the rest of the page, and cap the table at 200 rows (`+ N more`). An
        upload connection's 404 is no lineage (`api.connectionLineage` returns null). No API
        change, no migration.
      - Tests: `web/src/__tests__/Lineage.test.tsx` (3), `Report.test.tsx` (+3),
        `api.test.ts` (+3); `FindingsAcross.test.tsx` serves the finding's lineage.
- [x] **S11-2 Store health report: evidence, a next step and the R3 items** — `docs/specs/045-store-health-report.md` (20 Dec)
      - Every `HealthItem` carries `evidence` (the measured fact) and `next_step` (the action);
        both optional in the model, so an older report loads with `None`. `sahifa scan
        --pretty` prints them and the console's "Store health" section shows them. Report
        version stays 2: S11-1 bumps it to 3 for its `lineage` field.
      - `sahifa_core/health.py` replaces `scan.health_items`: the profile-based items of specs
        003 and 036 first (now with evidence and next step), then `store.unused_table` and
        `store.missing_index` (Postgres), `store.duplicate_tables` (any source) and
        `store.small_files` (Iceberg). No item changes a score.
      - Unused tables rest on a snapshot taken **before the scan reads any table**
        (`collect_facts`: `pg_stat_user_tables` and `pg_stat_database.stats_reset`, else
        `pg_postmaster_start_time()`), so the scan's own reads do not make a table look used.
        The window must cover `ScanOptions.unused_days` days (default 90); a younger window
        reports nothing. Limitation: Postgres counts an index build as one sequential scan, so
        a table created with a primary key shows one read and is not reported until its
        counters are reset (`pg_stat_reset_single_table_counters`).
      - Missing index: a foreign key whose columns are not the leading columns of a valid,
        non-partial index on the same table (in any order; the index may have more columns
        after them). Expression positions stay in the list (`(expression)`), so an index on
        `lower(x)` does not cover `x`. The next step is the `CREATE INDEX` statement with
        quoted identifiers, e.g. `CREATE INDEX ON "public"."orders" ("customer_id");`.
      - Duplicate tables: pairs of tables with the same column names and logical types (in
        any order); MinHash (64 permutations, BLAKE2b per row) over up to 200 rows read from
        each; reported from an estimated Jaccard of 0.5. No value is kept or shown.
      - Small files: DuckDB's `iceberg_metadata` rows with `content = 'DATA'` for the
        metadata file the connector reads (the DuckDB connector remembers it per Iceberg
        view); a partition is the path between the last `/data/` and the file name
        (`(whole table)` for an unpartitioned table); more than four data files per
        partition. An `file://` path under `/opt/data/` is not the table's own data folder.
      - Postgres catalog queries: `pg_index.indkey::int2[]` is a 0-based array, so
        `[1:indnkeyatts]` was empty; the leading columns are read with `unnest` and
        `ord <= indnkeyatts`. System schemas are left out of both catalog queries.
      - A failing health query is logged (`health.failed`) and its group left out; the scan
        and the rest of the report stand.
      - Review of #106 (CodeRabbit): system schemas are filtered with `left(nspname, 3) <> 'pg_'`
        (in `LIKE`, `pg_%` also matched `pgshop`); an expression position in an index is `None`
        from `array_agg(a.attname)` and covers no column name, not even a column called
        `(expression)`; MinHash signatures are cached by table label before the pair loop
        (no query per pair) and carry the number of rows the query actually read; a manifest
        entry with `status = 'DELETED'` is not counted as a live file; `stats.queries` is
        refreshed after health ran.
      - Follow-up (done, spec 047 below): an order-independent sample for `store.duplicate_tables` —
        the rows read were an unordered `LIMIT`, so two tables with the same rows in a
        different physical order could give a lower estimate.
      - Tests: `core/tests/test_store_health.py` (15), `core/tests/test_postgres_health.py`
        (3, Postgres 16/pgserver), `web/src/__tests__/Report.test.tsx`.
- [x] **S11-2 follow-up: a content-hash sample for `store.duplicate_tables`** —
      `docs/specs/047-content-hash-duplicate-sample.md` (20 Dec), ADR-0020
      - `health._minhash` no longer reads the first 200 rows in physical order: a table up to
        `DUPLICATE_ORDERED_ROWS` (2,000,000) rows is ordered by its row hash and the first
        `DUPLICATE_ROWS` (200) rows are read. The sample depends only on the values, not on
        the row count or the physical order.
      - The hash is computed in the engine (`Dialect.row_hash`): DuckDB `hash(cols)`, Postgres
        `hashtextextended(ROW(cols)::text, 0)`. A table and its copy loaded `ORDER BY id DESC`
        score 100.0 %, a copy with one extra row (480 vs 481) >= 95 %; before, the two samples
        were disjoint and no item was reported.
      - The per-table bucket step of the first version was dropped after both reviews (a step
        from the population gives differing buckets: near copies and differing planner
        estimates were missed). Above the bound the plain `LIMIT 200` stands; a table whose
        sample query fails loses its own pairs only (ADR-0020 records the full pass).
      - Tests: `core/tests/test_store_health.py` (+7: another order, close row counts,
        lowest-hash sample of 200 rows, differing populations, timeout isolation, dialect SQL,
        plain limit above the bound), `core/tests/test_postgres_health.py` (+2, Postgres
        16/pgserver).
      - Spec 045 behaviour 4 and 9 and its out-of-scope list point to spec 047.
- [x] **Follow-up of S11-2: Delta tables as a source, and `store.small_files` for them** —
      `docs/specs/057-delta-tables.md` (24 Dec)
      - The "missing Delta reader" was a decision, not an owner item: DuckDB's `delta`
        extension (MIT, on `delta-kernel-rs`, Apache-2.0; ADR-0008) reads a table by its
        folder, locally and on S3 with the scoped secret of spec 032. `delta:` sits next to
        `iceberg:` and reuses its options, its keys by reference and its name rules.
      - A Delta table's keys are scoped to its folder, not to the bucket as for Iceberg: its
        log names files relative to the folder. A shallow clone with absolute paths is out of
        scope.
      - A location with `*` or `[` is refused: DuckDB would read it as a pattern. So is one
        with `%` or `\`: the reader decodes `%20` and the listing that checks the folder does
        not, so `a%20b` was checked and `a b` read (found by the independent review). A folder
        without `_delta_log` entries is refused by Sahifa before the reader is asked, so the
        message is plain and carries no option.
      - Small files come from `delta_list_files` (the log's live files with partition values
        and record counts): no data file is opened, and files a compaction removed are not
        counted. A file without statistics comes back with the largest UBIGINT as its count,
        not NULL: the evidence then leaves the count out (the first version summed it to 36
        quintillion records; found by the independent review, as was the next point).
      - A table whose listing fails is skipped and logged on its own; before, one failure
        dropped the items of every table, Iceberg included.
      - Partition values are shown as DuckDB hands them over: in the order of the column
        names, a missing value as `NULL` (so NULL and the text `NULL` are one partition), on
        one line and up to 40 characters. The folder path would give the table's order but is
        no rule of the format (random prefixes, column mapping).
      - The health check asks the connector through `getattr`, as before: the suite's
        stand-in sources are not `Connector` subclasses.
      - Tests: `core/tests/test_remote.py` (+22: parsing, refusals, scope, a table on the
        local S3 server scanning like the Parquet file, newest version after a delete and a
        compaction, no log, three formats together, the access report),
        `core/tests/test_store_health.py` (+6, on real tables: a
        log without statistics, two partition columns, a failing listing), `api/tests/test_settings.py` (the prod guard).
        `deltalake` writes the tables, a development dependency of `core/` only.
      - Not confirmed on staging: its api app has been down since 21 Dec (see *Maintenance*).
- [x] **The rest of S11-2: index advice beyond the foreign key** —
      `docs/specs/058-index-advice.md` (27 Dec)
      - Not Dexter, not HypoPG: both need an extension in the source and statements run
        there, which ADR-0006 rules out. The catalog and the statistics views give two items
        instead: `store.unused_index` and `store.duplicate_index`.
      - `store.sequential_scans` (a large table read mostly row by row) was written and taken
        out again in the same PR. The independent review measured that Sahifa's own scans add
        1 to 11 full sequential scans per table and run, so after some 20 to 100 nightly
        scans the item reported every large idle table because of Sahifa. It needs Sahifa's
        reads subtracted, from counters kept between scans: a spec of its own.
      - The same review showed the limit of the snapshot: it keeps a scan from changing its
        own items, not later ones. A scan can use an index, and the next scan then no longer
        calls it unused. The item can miss an index only Sahifa uses; it reports none because
        of Sahifa. `store.unused_table` (spec 045) has the same limit and is unchanged.
      - A duplicate group is one index as far as use goes. The first version listed the kept
        member as unused too, so the two items together said to drop both, the used one
        included (review). Now no member is called unused, the evidence shows each one's
        scans, and the kept one is the one a constraint needs, else unique, else clustered,
        else the most used.
      - What makes two indexes the same is everything that changes what they do or cost:
        operator-class and storage parameters, tablespace, NULL treatment, a deferrable
        constraint and an exclusion constraint's operators included (CodeRabbit found the
        NULL treatment, the review the rest). A prefix index is left alone.
      - The catalog query names the scan's schemas and takes no lock; sizes are asked only
        for the indexes in an item, and a failure costs the size. The first version measured
        every index of the database, so an open `TRUNCATE` in another schema cost both items.
      - A foreign key's own entry in `pg_constraint.conindid` points at the referenced
        table's index and is not counted as "backs a constraint".
      - The CI job `python core` gets a Postgres service: until now it had none, so the
        Postgres tests of `core/` (26 of them) were skipped there and ran only where
        `SAHIFA_TEST_SOURCE_URL` was set by hand.
      - Tests: `core/tests/test_postgres_health.py` (+9, live Postgres),
        `core/tests/test_store_health.py` (+9, catalog rows and statistics handed in).
      - The other half of the old line is closed without work: DuckDB keeps no read
        statistics, so there is nothing to tell an unused table by; warehouse query logs come
        with S7-1 and S7-2.
- [x] **`store.sequential_scans` and a `store.unused_table` that survives Sahifa's own
      scans: closed by a decision** — `docs/adr/0022-read-statistics-cannot-be-attributed.md`
      (29 Dec)
      - The plan of spec 058 (counters kept between scans, Sahifa's reads taken out) does not
        hold. Table statistics do not say who read, and both ways for Sahifa to count its own
        reads are wrong in the direction one of the items needs: a transaction's own counters
        see the leader only (measured: 1 of 3 sequential scans and a third of the rows with
        two parallel workers), and the difference of the server's counters across a scan
        counts every other reader in that time as Sahifa.
      - No code. `store.unused_table` stays as it is, and its spec and the catalogue now say
        what that means: it shows only for a table no earlier scan in the statistics window
        has read, so with the 90-day threshold not for a table that is scanned regularly
        (CodeRabbit's review of the ADR made the point). `store.sequential_scans` is not
        built on table statistics.
- [x] **Index advice from the query statistics** — ADR-0022, decision 5;
      `docs/specs/059-index-advice-from-query-statistics.md` (31 Dec)
      - `store.unindexed_filter`: a column of a large table that statements of other logins
        compare with a value often and that no index starts with. Sahifa's own statements are
        left out by `userid`, which is exact where table statistics could not be (ADR-0022).
      - The item says "look at the statement with EXPLAIN" before its `CREATE INDEX`: the
        statistics hold no plans, so Sahifa does not know that a statement reads the whole
        table. The thresholds (100 calls, 10,000 rows, 100 different values) keep small
        tables and flags out; they are constants.
      - The parser (`sahifa_core/query_stats.py`, SQLGlot) takes only what one index on the
        column would serve: a bare column compared with a value in a condition that has to
        hold. `OR`, `NOT`, functions, casts, `LIKE`, column-to-column comparisons and
        `IN (SELECT)` are left out, and so is a column whose table the statement does not
        settle (an unqualified name two sources could own, a table name two schemas of the
        scan share).
      - A text can hold values, so none is stored, logged or shown; a statement that does not
        parse is counted. SQLGlot itself logged the first hundred characters of a statement it
        did not know (`ALTER ROLE … PASSWORD '…'`) and put text into its errors (CodeRabbit):
        it is now called with `error_message_context=0`, and only statements that start with
        a keyword that reads rows reach it.
      - The index check has a query of its own (the first key column of every valid index
        that is not partial): the catalog of spec 058 leaves out a partitioned table's index,
        so an indexed partitioned table would have looked unindexed (CodeRabbit). Where
        every text reads `<insufficient privilege>` the item is absent and the log names
        `pg_read_all_stats`.
      - Found by the independent review before the merge. A table named without its schema
        was pinned on the scanned table although the statement ran in a tenant's schema or
        on a temporary table: such a name now counts only when no other relation of the
        database has it, and the evidence says the name came without a schema. With
        `pg_stat_statements.track = all`, a `SECURITY DEFINER` function behind a profiled
        view recorded Sahifa's own reads under the function's owner: nested statements are
        left out (`toplevel`). A syntax tree of an unexpected shape raised `AttributeError`
        and would have failed the scan: it now counts as not parsed.
      - Also from that review: a condition in the `ON` of an outer join, `= ALL` and values
        that change per row are not filters an index serves; the same text under two logins
        is one statement; a small sample needs half its rows different, not 100 values.
        What stays as it is and why is listed under the spec's *Out of scope*.
      - The extension's views are addressed in the extension's own schema: with the scan's
        `search_path` on the scanned schemas, `pg_stat_statements` alone was not found.
      - CI: the Postgres service of `python core` is restarted with the extension preloaded
        (a service container takes no server arguments), and `SAHIFA_TEST_PG_STAT_STATEMENTS=1`
        turns a skip of the live tests into a failure there.
      - Tests: `core/tests/test_query_stats.py` (new), `core/tests/test_store_health.py`
        (+3), `core/tests/test_postgres_health.py` (+6, with a second and a third login made
        for the run).

## Maintenance (nightly runs)

- [x] **`quickstart` red on `main`: the hosted runner's egress proxy holds port 443** (22 Dec)
      - Three of eight `main` runs on 21 Dec failed at `up -d` with "failed to bind host port
        0.0.0.0:443/tcp: address already in use" (runs 50860508589, 50898055534, 50901916471),
        on the same runner image as the green ones and with no change to the bundle in
        between: the runner, not a commit, held the port.
      - A first version of the check waited for the ports and then named the holder: on a red
        run its `ss` showed `outbound-proxy` on `127.0.0.2:443`. That is a GitHub-hosted
        runner component on `ubuntu-26.04` VMs in Azure `westus2` (actions/runner-images#15496);
        it starts at VM boot, so waiting does not free the port, and a listener on any single
        address makes Docker's `0.0.0.0:443` bind fail.
      - The CI-only override (`.github/scripts/quickstart/source.yaml`) now publishes the web
        ports on `127.0.0.1` (`ports: !override`), the workaround the upstream report names.
        `deploy/compose.yaml` still publishes 80 and 443 on all addresses, so the file the
        quick start gives a reader is what is exercised; the check and its `check_api.py` use
        `127.0.0.1` instead of `localhost`, which on the runner also resolves to `::1`. The
        wait is gone; a failed job still lists what listens on 80 and 443.
- [ ] **Staging down since 21 Dec, 21:23 UTC: the api app does not start** (22 Dec)
      - The deploys of `8dfe5e0`, `d9bb397` and `71f36bb` each failed after ten minutes: the
        web app serves the new commit, `/api/version` and `/healthz` answer 502 (an empty
        answer from CapRover's nginx), no worker connects. The deploy of `978dd20` at 21:04 UTC
        was live.
      - Not the image, as far as a run can tell. `8dfe5e0` differs from `978dd20` only by
        cryptography 51.0.1 (Dependabot PR #117), so PR #124 put 50.0.2 back as a test: the
        api stayed down with it. Each of these images starts and scans in the CI job
        `quickstart`, and the api suite passes on both versions.
      - PR #124's cap (`cryptography<51`) is taken out again, since the test cleared the bump;
        the lock stays at 50.0.2 until Dependabot proposes 51 again, so that the bump meets a
        staging that works and its effect can be seen.
      - What a run cannot see: the api app's log and state in CapRover, the database app, the
        host's disk. The entrypoint migrates before it serves, so a database that does not
        answer, a failed image pull or a full disk would all look like this from outside.
      - 23 Dec, 22:06 UTC: still down, and the deploy of `43842d4` (release run of that
        commit) failed one step earlier than before: CapRover's own deploy endpoint answered
        `HTTP 502`, so no app was updated and the web app stays on `1e50da2`. The trouble is
        the CapRover host or its captain service, not only the api app.
      - 26 Dec, 21:23 UTC: the host no longer answers at all. A request to
        `https://sahifa-stg.siralabs.org/` ends with "connection reset by peer", for the web
        app too, which still answered on 23 Dec.
      - Owner: staging's host needs a look (CapRover itself answers 502 to a deploy; then
        `sahifa-api`: deployment and app
        logs since 21 Dec, 21:23 UTC; the database app; free disk on the host). It blocks
        confirming any deploy on staging. Until it is back, runs merge on green CI and report
        staging as not confirmed.
- [x] **`python core` red on `main`: the benchmark depended on the hour** (19 Dec)
      - `test_benchmark_small_run` ran `run_benchmark` on the real clock. The events feed ends
        at `now`, so the partial newest day decided which rows the day before it held; that
        day kept a fifth of its rows (about 6 at the smallest shop) and the 5 % interval's
        lower end — the largest of 27 errors at 41 days of history — sat at 3.5 to 5 rows in
        some draws. The check was missed at 13:41 UTC on 18 Dec (`main` run 50307265263) and
        again at 06:00 on other days; at 12:00 it passed: the hour, not a change, decided.
      - `run_benchmark(now=...)` sets the day the shops end on and the scans' time, as
        `ScanOptions.now` does; `test_benchmark_small_run` pins it to the fixture's NOW.
      - The drift twin's events feed now has a day without rows (a load that did not run)
        instead of one keeping a fifth. Check 29 reports a day without rows whatever the
        interval (spec 029, behaviour 4), so the benchmark finds it in every shop:
        `bench-accuracy --seeds 20 --rows 5000`: 20 of 20 detected, 0 unexpected.
      - No spec: a test fix and the synthetic fault it measures; spec 029's decision line and
        the catalogue's benchmark line are updated.
- [x] **CI red on every PR: vulnerable API dependencies and a core test that expired**
      (14 Nov, PR #48, replaces Dependabot PR #46)
      - `pip-audit` failed on certifi, joserfc and opentelemetry-api; `main` itself last ran CI
        on 17 Oct, so it looked green. Fixed by updating, with no entry in
        `security/audit-ignore.toml`.
      - Dependabot's grouped PR only updates direct dependencies; certifi and opentelemetry-api
        are transitive (httpx, FastAPI) and were raised with `uv lock --upgrade-package`.
      - `test_rule_fires_on_faulty_shop[sah.future_dates]` failed from 12 Nov: the fixture shop
        is written for 2 Oct with a date 40 days ahead, and scans used the real clock. New
        `ScanOptions.now` (the clock when unset) is the scan's time and `started_at`; every test
        that scans the fixture shop passes the shop's time. No spec: a test fix with a small
        option, both needed in one PR because each alone leaves a required check red.
- [x] **Staging deploys raced when two PRs merged seconds apart** (14 Nov)
      - #47 and #44 merged 4 s apart; #44's run deployed first, #47's slower build deployed
        after it, so staging served the older commit and #44's run timed out in `wait-live`.
      - `deploy-staging` has a concurrency group and skips a `main` commit that is no longer
        the head (asked from the API with the job's read token); tags are not affected.
- [x] **`@eslint/js` 10** (14 Nov, replaces Dependabot PR #36): its recommended set adds
      `no-useless-assignment`, which found one unused initial value in `web/src/schedule.ts`.
- [x] **`@vitejs/plugin-react` 6** (15 Nov, replaces Dependabot PR #37): no code change; the
      Dependabot branch conflicted in the lockfile after the npm group merged, and a rebase
      cannot be requested from a run (the mention is stored altered), so the bump was redone.
- [x] **CI jobs have a time limit; a hung test names itself** (15 Nov)
      - `python api` hung in `pytest` for over 20 minutes on a web-only PR (#52) and would have
        held the PR for six hours. Every CI job now stops after 20 minutes, and pytest dumps all
        stacks after five minutes in one test (`faulthandler_timeout`), so the next hang shows
        which test it is.
      - The cause, found with a reporter that prints the stalled test and its tasks: at
        shutdown the inline runner cancelled its scans but did not wait for them
        (`ScanRunner.drain`). A cancelled scan kept its transaction open; the tests' next step,
        a synchronous delete of the test workspaces, waited for its locks while the loop that
        could end the scan stood still. It needs a scan still running when its test ends
        (`test_roles`), so it depended on timing and showed up when CI got slower or faster.
      - `drain` now waits up to 10 s for the cancelled scans; a scan inside its engine thread
        holds no session and is left behind after that. The reporter, a guard that waits for
        tasks a test left behind, and one line per test in the api job stay.
- [x] **Weekly dependency updates of 16 Nov in one PR** (replaces Dependabot PRs #55 to #60)
      - Six PRs touched three lockfiles in pairs, so each merge would have put the next into
        conflict; they were redone on one branch with `uv lock --upgrade-package` and pnpm.
      - DuckDB 2.0.0, croniter 7.0.0 and jsdom 31.0.1 are major versions that need no code
        change: every test is green on them. DuckDB is raised in `api/uv.lock` too (Dependabot
        only raised it for `core/`), so the API runs the version core is tested with.
      - Procrastinate stays at 3.10.0 here: 3.11.0 changes `procrastinate_fetch_job_v2`, which
        needs its own Alembic migration (next entry).
- [x] **Procrastinate 3.11.0** (17 Nov, the rest of Dependabot PR #59)
      - 3.11.0 changes one function, `procrastinate_fetch_job_v2`, and nothing else in its
        schema. Migration 0011 applies Procrastinate's own script, vendored as released next to
        it like 0004's schema; the downgrade reads the 3.10.0 function out of 0004's file.
      - The pin test can no longer compare 0004's file with the installed schema. It now checks
        the version, that 0011's file is the one script released after 3.10, and (with a
        database) that the migrated function is the one the installed Procrastinate ships.
      - The script is a "pre" migration: the new function serves 3.10.0 too, so the api
        migrating before the worker restarts is safe.
- [x] **Python 3.15 for the API image** (22 Nov, replaces Dependabot PR #42, open since 26 Oct)
      - It waited for wheels: the slim image has no compiler, and `httptools`, `markupsafe` and
        `pyyaml` (all from `uvicorn[standard]` and FastAPI) had none for 3.15. `httptools`
        0.9.0, `markupsafe` 3.0.4 and `pyyaml` 6.0.4 do; the lock takes them.
      - Checked before the push with a binary-only install of the locked runtime set on 3.15
        and an import of the app; the CI job `quickstart` builds the image and scans with it.
      - CI's test jobs stay on 3.12 and `requires-python` on 3.11: the image is what changes.
- [x] **Procrastinate 3.12.0, first half** (23 Nov, replaces Dependabot PR #69; #68 and #70
      merged as they were)
      - 3.12.0 ships five scripts: three "pre" (lock modes with a new defer function and type,
        a retry that fails a running job instead of raising on a queueing lock, a lock index)
        and two "post" that drop what 3.11.0 still calls. Migration 0013 applies the three
        "pre" scripts, vendored as released; the index is built `CONCURRENTLY` in an Alembic
        autocommit block, as its script demands.
      - The index is built first and the other two scripts follow in one transaction with
        the revision (the review's finding: built last, a failed build left the committed
        scripts behind and a second run failed on `CREATE TYPE`). A second run drops an
        invalid index and keeps a valid one, so migrating again always completes.
      - The "post" scripts are left for a migration one release later: the api migrates on
        start while the worker of the previous release may still defer with
        `procrastinate_defer_jobs_v1`, so dropping it in the same deploy would fail those
        scans. Until then the schema is 3.12.0's plus the old defer function, type and index.
      - The downgrade reads the 3.11.0 functions out of the files of 0004 and 0011.
- [x] **Procrastinate 3.12.0, second half** (28 Nov): migration 0014 with the two "post"
      scripts, one release after 0013.
      - The index on (id, lock) is dropped `CONCURRENTLY` first, then the old defer function,
        its type and `defer_periodic_job_v2` go in one transaction. Every statement is
        `IF EXISTS`, so a second run after an interruption completes.
      - A new test compares the names of all `procrastinate*` functions, indexes and types
        after the migrations with what a fresh install of the pinned version creates: the
        schema is now exactly the released one.
- [x] **Weekly dependency updates of 7 Dec**: Dependabot PRs #81 (sqlglot 30.38), #82
      (FastAPI 0.165.1, pydantic-settings 2.16.4) and #83 (web dev updates) merged as they
      were, all green.
- [x] **Weekly dependency updates of 30 Nov**: Dependabot PRs #75 (sqlglot 30.35), #76
      (httpx 0.29) and #77 (web minor updates) merged as they were, all green.
- [x] **Trim `column_measures`** (5 Dec, from spec 024): each scan keeps the measures of the
      connection's newest 120 successful scans and deletes the rest.
      - With the scan's own writes, not in the hourly clean-up job: that job only runs with
        the worker, and the default install scans in process.
      - By scan, not by column: after the first time there is one scan to delete, found
        through the index on `scan_id`, without a new index. A column that is in only some
        scans keeps fewer than 120 readings; a column that is gone keeps its page for 120
        scans.

## Sprint 12 — platform, production, release 1.0 (R3)

- [x] **S12-1 API tokens and score badges** — `docs/specs/046-api-tokens.md` (20 Dec)
      - `api_tokens` (migration 0021, forced row-level security): an admin of a workspace
        creates a read-only token (`POST /api/tokens`, shown once), lists them (name and the
        first 12 characters, never the token or its hash) and revokes one
        (`DELETE /api/tokens/{id}`; a second delete is 204 and writes no second audit entry).
        Only the SHA-256 is stored; `token.created` and `token.revoked` are in the audit log
        with the name and prefix.
      - A token is a viewer of its one workspace: `Authorization: Bearer <token>` works on
        every route a viewer may read (scans, `GET /api/scans/{id}/report`, findings, history)
        and answers 403 `forbidden_role` on anything that needs editor or admin; another
        workspace's rows are 404. Unknown, malformed or revoked tokens are 401
        `invalid_token` in every auth mode; `last_used_at` is written at most once a minute.
      - `GET /api/badges/{connection_id}.svg?token=…` is public (an `<img>` sends no header):
        the overall of the connection's newest succeeded scan with one decimal, green at 80,
        amber at 60, red below; `no scan` / `no score` in grey otherwise; 401 without a valid
        token and 404 for a connection outside the token's workspace. `Cache-Control:
        no-store`, the connection name and workspace are not in the badge, and the token is
        redacted from the API's access log (`<redacted>`).
      - Review follow-ups (CodeRabbit, head 4ca4e53): only an exact `Bearer` scheme claims
        the request (`Basic` at the proxy's gate and other words keep the sign-in path, which
        the quickstart's proxy-mode run needs); the badge token is redacted from
        `uvicorn.access` records; a revocation locks the token row (`FOR UPDATE`) so two
        concurrent deletes write one `token.revoked` entry.
      - Review follow-ups (CodeRabbit, head 6e5300e → e663e35): a percent-encoded parameter
        name (`?%74oken=…`, which FastAPI reads as `token`) is redacted too and a test asserts
        the filter is on `uvicorn.access`; the token name is trimmed before the length and
        pattern checks (`" CI job "` is accepted, `"   "` is not); deploy/README and spec 046
        say that a `/api/badges/*` exemption at a basic-auth edge lets badges through only —
        bearer requests to other paths still need `oidc` mode.
      - No web page: the routes are the surface, as with the LLM gateway (spec 039).
- [x] **S12-2 Helm chart draft** — `docs/specs/048-helm-chart.md` (20 Dec)
      - `deploy/helm/sahifa` (apiVersion v2): api Deployment (startup/readiness/liveness on
        `GET /healthz`, `SAHIFA_ENV=prod`, `SAHIFA_DATA_DIR=/data`,
        `SAHIFA_SCAN_EXECUTION=queue` — `inline` with `worker.enabled=false`), worker
        Deployment (api image with `SAHIFA_ROLE=worker`, liveness `sahifa-api healthcheck`),
        web Deployment (Caddy, `SAHIFA_API_UPSTREAM=<fullname>-api:8000`, `SAHIFA_DOMAIN`
        only when `web.domain` is set, the three password-gate keys as optional
        `secretKeyRef` entries, TCP readiness probe), the api (8000, cluster-internal) and
        web (80/443) Services, an optional PostgreSQL 17 StatefulSet + Service (the image of
        `deploy/compose.yaml`), a ConfigMap with `SAHIFA_ENV=prod` only, and an optional
        Ingress (`/` → web Service port `http`). `NOTES.txt` prints the next steps.
      - The chart creates no Secret and holds no password: `existingSecret` is required (fails
        naming the key), is read through `envFrom` with the ConfigMap (so `SAHIFA_CONN_<NAME>`
        sources reach every pod), and with `postgres.enabled` the api and worker get
        `SAHIFA_DATABASE_URL=postgresql+psycopg://sahifa@<fullname>-postgres:5432/sahifa` (no
        password, no `$(VAR)`) plus `SAHIFA_DATABASE_PASSWORD` from the Secret's
        `POSTGRES_PASSWORD`; without the bundled database both are left to the Secret.
        `api.tag`/`web.tag` (or a digest, which wins) are required: there is no `appVersion`
        default because the chart passes a setting published images up to v0.1.0 do not read.
      - Uploads: `/data/uploads` on the api and workers, from `uploads.existingClaim`
        (ReadWriteMany to reach pods on several nodes) or an `emptyDir` of `uploads.sizeLimit`;
        `NOTES.txt` warns when a worker runs without a claim. Pods use `fsGroup: 10001`.
      - New setting `SAHIFA_DATABASE_PASSWORD` (`Settings.database_password`, `SecretStr`,
        blank = unset): replaces the password of `SAHIFA_DATABASE_URL` at load through
        SQLAlchemy's URL builder, so `@`, `/`, `%` and `#` are percent-encoded; `migration_url`
        carries it and the prod placeholder check judges the replaced password.
      - Tests: `api/tests/test_helm_chart.py` (11 tests; the helm lint/render ones skip when
        `helm` is not on the runner, the three file tests always run) and three cases in
        `api/tests/test_settings.py`. `deploy/README.md` links the chart; the chart README
        documents the Secret and install. Not installed on a cluster; uploads on S3 (spec 049)
        and the two-node story (spec 050) follow in the next spec of S12-2.
- [x] **S12-2 Uploads in an S3 bucket** — `docs/specs/049-uploads-s3.md` (20 Dec)
      - `SAHIFA_UPLOADS_S3` (`s3://bucket/prefix?credentials=…`, the options and `<PREFIX>_*`
        variables of spec 032) moves uploads from `SAHIFA_DATA_DIR/uploads` to a bucket: blank
        keeps the local folder. Validated at load (an s3 location without glob characters whose
        keys are set; a public bucket is refused because it cannot be written to) and in prod a
        placeholder secret is a start problem. In Kubernetes the setting and the keys reach the
        pods through `existingSecret`; no ReadWriteMany claim is needed for uploads then.
      - `POST /api/scans/upload` and the demo scan stage each file in
        `uploads/.staging/<batch>/` (same size limit, content check and disk reserve), PUT it
        with `Content-Length` and the SHA-256 as `x-amz-content-sha256`, signed with SigV4 by a
        small client of the api's own (`services/s3.py`: PUT, ListObjectsV2 with continuation,
        DELETE; path or virtual-host style, region endpoint or `endpoint=`; no key or signature
        is logged). The connection's `paths` hold `s3://…?<options>`, `names` maps the location
        without the options to the original stem, `files` and `demo` stay. A failed PUT answers
        502 `uploads_failed`, stores no connection or scan and deletes what the batch already
        PUT; the staging folder is always removed. The core applies `names` to remote objects
        now, so the scan reports the upload under its own name.
      - The hourly clean-up lists the prefix and deletes a batch's objects under the local
        folder's rule (a batch with a queued or running scan is kept, finished ones after
        `SAHIFA_UPLOAD_TTL_DAYS`, orphans by their newest object; objects directly under the
        prefix are left alone). A workspace deletion removes the upload batches from the bucket
        after its commit, recognised by the stored path (`stored_batch`), so local folders and
        S3 prefixes stay deletable whichever store is configured now.
      - Tests: `api/tests/test_uploads_s3.py` (9 tests over an in-process S3 test double in
        `tests/fake_s3.py`; the SigV4 signing is compared with a reference signature made with
        botocore), `api/tests/test_settings.py` (2), `core/tests/test_remote.py` (1). Uploading
        existing local uploads is spec 056 below.
- [x] **S12-2 Two nodes: a worker on each node, and a scan names the node that ran it** —
      `docs/specs/050-two-node-install.md` (21 Dec)
      - `scans.worker` (migration 0022, nullable text): the process that claims a scan writes
        `<commit>@<node>` (the pod name in Kubernetes, `socket.gethostname()`), or
        `api@<node>` when the API runs it inline; `GET /api/scans` and `/api/scans/{id}`
        return it (`ScanOut.worker`) and the worker's log lines carry the same identity. A
        job that finds its scan already claimed changes neither status nor `worker`.
      - The chart spreads worker pods over nodes when `worker.replicas` > 1 (`worker.spread`:
        `soft` = ScheduleAnyway default, `hard` = DoNotSchedule, `""` none; an unknown value
        fails `helm template`) and renders `worker.terminationGracePeriodSeconds` (300 s
        default) so a stopping pod finishes its running scan instead of being killed at 30 s.
        NOTES.txt and the chart README describe the two-node install with
        `SAHIFA_UPLOADS_S3` (spec 049) instead of a ReadWriteMany claim.
      - Tests: `test_a_scan_records_the_worker_and_node_that_ran_it`,
        `test_worker_identity_names_the_commit_and_node` (api, needs the test database); the
        four chart tests `test_chart_spreads_workers_over_nodes_when_replicas_exceed_one`,
        `test_chart_worker_spread_hard_and_off`, `test_chart_refuses_an_unknown_worker_spread`,
        `test_chart_worker_grace_period`.
- [x] **S12-3 Error tracking and uptime alerts** — `docs/specs/052-error-tracking-uptime.md`
      (21 Dec)
      - `error_events` (migration 0023, instance-wide, no workspace, no row-level security):
        one row per cause — source (`api` or `job`), exception class, task, location
        (`services/x.py:123`), redacted first line of the message, up to 20 frames (file and
        line only), method, normalised path, request reference, commit — with `count`,
        `first_seen_at` and `last_seen_at`; `fingerprint` is unique. The API's last guard
        (spec 023) records the 500 it answers; `run_scan`, `reap`, `clean_uploads`,
        `run_due_schedules`, `deliver_alerts` and `check_uptime` record what they raise and
        raise again. `GET /api/errors` (workspace admin; `source`, `limit`) lists them.
        Nothing from a body, header, query string or scanned data is stored; secret-looking
        `name=value` pairs in a message are `<redacted>`. Rows beyond `SAHIFA_ERROR_KEEP`
        (200) are pruned by `last_seen_at` after each write.
      - `uptime_state` (migration 0023, one row) and `check_uptime` (worker task every minute,
        inline API loop): probes `<SAHIFA_PUBLIC_URL>/healthz` every
        `SAHIFA_UPTIME_INTERVAL_MINUTES` (5); after `SAHIFA_UPTIME_FAILURES` (3) in a row one
        `uptime_down` webhook goes to `SAHIFA_OPS_WEBHOOK` (signed with `SAHIFA_OPS_SECRET` in
        `X-Sahifa-Signature`), and one `uptime_recovered` when it answers healthy again. A
        failed send is retried at the next probe. Inline mode cannot alert on its own API
        being down; queue mode (the worker probes) can — an external monitor stays the
        backstop.
      - Tests: `api/tests/test_errors_unit.py` (redaction, path normalisation, frames,
        fingerprints), `api/tests/test_errors.py`, `api/tests/test_uptime.py`,
        `api/tests/test_settings.py`, and the route in the role matrix (`test_matrix.py`).
- [x] **S12-3 Encrypted off-site backups and the restore drill** — `docs/specs/051-encrypted-backups.md` (21 Dec)
      - `python -m sahifa.backup dump` runs `pg_dump --format=custom --no-owner` against
        `SAHIFA_DATABASE_URL`, encrypts the dump (AES-256-GCM under a key derived from
        `SAHIFA_BACKUP_KEY` with scrypt, a salt per backup, 1 MiB chunks whose header, number
        and last flag the tag authenticates) and stores it as `sahifa-<UTC stamp>.dump.enc`
        in `SAHIFA_BACKUP_DIR` or the `SAHIFA_BACKUP_S3` bucket (the `s3://` options and
        `<PREFIX>_*` keys of spec 032, PUT signed by spec 049's SigV4 client) — at most one
        target. `SAHIFA_BACKUP_KEEP` (14) deletes the oldest backups after a new one is
        stored; `list` prints the target newest first.
      - `python -m sahifa.backup restore --into <url> [--name N] [--force]` decrypts the newest
        (or named) backup, checks it with `pg_restore --list`, restores it into an empty
        database and prints the restore seconds, the schema revision next to the image's head
        and the row counts of workspaces, connections, scans and findings: the timed drill of
        gate G4. It refuses the application's own database and a database that already holds
        tables unless `--force`; a wrong key or a changed byte fails before the database is
        touched.
      - The database password reaches `pg_dump`/`pg_restore` in `PGPASSWORD` only, never on
        the command line: the URL goes over as a libpq URI in `--dbname` with its query
        options kept (`sslmode`, `sslrootcert`, `host`, …; review of 21 Dec); no key, password
        or signature is printed. The row counts are read with `sahifa.system = on` (FORCE RLS
        on `connections`, `scans` and `findings` gives any other role 0 rows) and a table an
        older backup lacks counts 0. `api/Dockerfile` installs `postgresql-client-17` from the
        PostgreSQL apt repository, so the api image carries `pg_dump`/`pg_restore` of the
        database's major version. CodeRabbit on #113: `--force` restores over the existing
        objects (`pg_restore --clean --if-exists` in the one transaction), which the guide's
        new *Restoring an encrypted backup* uses for a real recovery; a put that fails partway
        removes its `.part` file (`test_a_failed_put_leaves_no_part_file`); the both-targets
        settings test sets the S3 credentials so the model validator is the one that fails.
      - Tests: `api/tests/test_backup.py` (the crypto roundtrip, wrong key, changed byte, moved
        chunk, names, pruning, the S3 double, `_libpq`, `_same_database`, `_read_back` in
        system mode and the refusals with `--force`; the drill dumps the test database to a
        directory, restores into a scratch database and compares the revision and counts,
        skipped when `pg_dump`/`pg_restore` or a scratch database are missing),
        `api/tests/test_settings.py` (5). Docs: `docs/guides/backup-and-restore.md`,
        `deploy/.env.example`, `deploy/README.md`.
      - Owner: a bucket or disk outside the production machine, `SAHIFA_BACKUP_KEY` in the
        production Secret, then the first timed drill on production with its date and seconds
        recorded (gate G4). Error tracking and uptime alerts were spec 052, the backup CronJob
        of the Helm chart is spec 054 below; WAL archiving (ADR-0012) is open.
      - Owner (workflow change, not editable from here): the CI `python api` runner has
        `pg_dump` 16 against the `postgres:17` service, so the drill test is skipped there;
        install `postgresql-client-17` on the runner (or use a 17 image for the job) to run it.
- [x] **S12-3 A backup CronJob in the Helm chart** — `docs/specs/054-backup-cronjob.md` (21 Dec)
      - Values block `backup`: `enabled` (false; off, the chart renders no CronJob), `schedule`
        (`0 2 * * *`; an empty one fails the render naming `backup.schedule`), `timeZone`
        (`UTC`; an IANA name rendered as `timeZone` every time so the schedule is not the
        controller's local zone, `""` renders none), `successfulJobsHistoryLimit`
        and `failedJobsHistoryLimit` (3), `activeDeadlineSeconds` (3600; 0 = none),
        `backoffLimit` (2), `existingClaim` and `mountPath` (`/backup`), `resources`.
      - `templates/cronjob-backup.yaml` (`batch/v1`, `<fullname>-backup` with the fullname cut
        to 45 characters so the name stays within Kubernetes' 52 for a CronJob, component
        `backup`):
        `concurrencyPolicy: Forbid`, the api image with `command: ["python", "-m",
        "sahifa.backup", "dump"]` (replaces `CMD` `sahifa-api`: no migration, no uvicorn, the
        image's `pg_dump` 17 does the dump), `envFrom` the ConfigMap and the existing Secret
        (`SAHIFA_BACKUP_S3`, `SAHIFA_BACKUP_KEY`, `SAHIFA_BACKUP_KEEP` reach the job), `env`
        `SAHIFA_ENV=prod` and `sahifa.databaseEnv` when `postgres.enabled` (none without the
        bundled database; the Secret's `SAHIFA_DATABASE_URL` comes through `envFrom`), pod
        `restartPolicy: OnFailure` and `fsGroup: 10001`; `backup.existingClaim` adds a `backup`
        claim volume mounted at `backup.mountPath` for `SAHIFA_BACKUP_DIR`, without it neither
        is rendered (a local directory in the pod would be lost, NOTES.txt says so).
      - The chart does not inspect the Secret (a missing target or key makes the dump exit 2
        and leaves a failed job); NOTES.txt names the CronJob and the Secret's needs when
        enabled and says that no nightly backup runs when disabled. The README's *Nightly
        backups* and `docs/guides/backup-and-restore.md` describe the claim or bucket target.
      - Tests: `api/tests/test_helm_chart.py` (8 new: default renders no CronJob; enabled
        renders it with schedule, `timeZone: UTC`, `Forbid`, history limits, backoff, deadline,
        restart policy, fsGroup, command, envFrom, `SAHIFA_ENV`, database env, no volumes;
        schedule, `Europe/Berlin`, `""` and `0` deadline; empty schedule fails; the claim mount
        and a custom `mountPath`; `postgres.enabled=false`; the name within 52 characters with
        a 45-character release name; resources and `helm lint --set backup.enabled=true`), plus
        `cronjob-backup.yaml` in `test_chart_files_exist`. Red before the template (7 failed),
        green after; CodeRabbit's review of PR #122 found the name limit and the controller's
        local zone as `timeZone` default, fixed in the second commit (26 passed);
        `helm lint` and `helm template` clean.
- [x] **S12-2 Moving existing local uploads into the bucket** — `docs/specs/056-move-local-uploads.md`
      (21 Dec)
      - `python -m sahifa.uploads move [--dry-run]` (new module `api/src/sahifa/uploads.py`):
        for every `upload-` connection whose `paths` are still local, PUT each file to
        `<prefix>/<batch>/<file name>` (the key an upload of spec 049 uses), rewrite `paths` to
        `store.stored(key)` and `names` to the bucket locations with the original stems (`files`
        and other keys like `demo` stay), commit, and only then delete `uploads/<batch>/`
        through the clean-up's `delete_folder` guard. Reads and writes under the system scope,
        so every workspace's batches are found.
      - `--dry-run` validates and counts without a PUT, a change or a deletion. A connection
        with only `s3://` paths is skipped (a second run moves nothing); a batch with a queued
        or running scan waits; a local path outside `uploads/<batch>/`, a symlink (file or
        folder), a missing file and an empty batch name refuse only their own batch. A failed
        PUT deletes the objects it already stored for that batch and leaves the connection and
        the folder unchanged. Without `SAHIFA_UPLOADS_S3` the command exits 2; a refused batch
        or a failed PUT makes it exit 3 (batches are independent, the command goes on).
      - Tests: `api/tests/test_move_uploads.py` (12: dry run, the move with paths/names/files
        and the folder removed, the second run, a queued scan waiting then moving after it
        ends, five refusals beside one good batch, a failed second PUT leaving nothing behind,
        a PUT that stored its object before its answer was lost, a batch folder that cannot
        be searched, the demo connection, the usage exit without a database, the per-batch
        lines before the summary, the refusal exit). Locally on
        PostgreSQL 16: api suite 590 passed, 3 skipped; `ruff check`, `ruff format --check`,
        `mypy` clean. Docs: `deploy/README.md` uploads section, spec 049's out-of-scope line.
      - CodeRabbit on #126 (4 Minor): `_local_upload_file`'s `OSError` refuses only its own
        batch; the cleanup of a failed PUT deletes every key attempted, including the one
        whose PUT stored the object before raising; the command prints a `moved upload-<batch>:`
        line per batch before the summary (spec 056 requires it); the usage test no longer
        needs a database.
- [ ] **S12-1b Scheduled email or PDF reports** (the rest of S12-1): a report delivered on a
      schedule needs SMTP configured on the install (`SAHIFA_SMTP_*`) or a PDF renderer; not
      started. Owner: an SMTP account (or transactional mail service) for Sahifa's outgoing
      mail, which email alert channels (spec 035) wait for too.

## Owner

- [x] DNS `sahifa-stg.siralabs.org`; CapRover staging apps; GitHub `staging` environment
      (`deploy/caprover.md`, "Checklist for the owner").
- [ ] Push access to `Sira-Labs/siralabs.github.io` for the product page.
- [x] Keycloak realm `sahifa` on `miftachun.apps.data-and-ai-dude.ch`, Google and GitHub OAuth
      apps, then staging to `SAHIFA_AUTH_MODE=oidc` (`deploy/caprover.md`, section 4a).
- [ ] Buy ISO/IEC 25024 so the catalogue can cite measure identifiers.
- [ ] Apply `.github/rulesets/protect-main.json` to the live ruleset so `secrets` and
      `web image` become required (CONTRIBUTING.md); optionally turn on push protection.
      Owner: the same step (an active ruleset, plus "Allow auto-merge" in the settings) is what
      lets nightly runs enable auto-merge (ADR-0016); until then they merge by hand after CI.

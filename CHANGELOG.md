# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). Until 1.0, minor versions may break APIs.

## [Unreleased]

### Added
- **Index advice from the query statistics** (spec 059, ADR-0022). Where a Postgres source has
  the `pg_stat_statements` extension and Sahifa's login may read it (`pg_read_all_stats`), the
  store health report has `store.unindexed_filter`: a column of a table of 10,000 rows or more
  that statements of other logins compare with a value at least 100 times (`=`, `<`, `>`,
  `BETWEEN`, `IN`), that holds at least 100 different values and that no index starts with,
  with the statements, calls and time and a `CREATE INDEX` statement to check with `EXPLAIN`
  first. Sahifa's own statements are left out by login, and statements run inside functions
  are left out (Postgres 14 and later), so that its own scans do not produce the item. A table
  a statement names without its schema is taken only when no other table or view of the
  database has that name, and the evidence says so.
  Statement texts are parsed and not kept: only table and column names reach the report.
  Without the extension or the right to read it there is no item.
- **Index advice from Postgres statistics** (spec 058). Two more store health items for a
  Postgres source, read from the catalog and the statistics views without writing anything.
  `store.unused_index`: no index scan in a statistics window of at least `unused_days`, with
  the index's size and a `DROP INDEX` statement; unique and clustered indexes, indexes that
  back a constraint and indexes under a foreign key are left out. `store.duplicate_index`:
  indexes of one table with the same definition (method, columns, order, operator classes
  and their parameters, collations, predicate, storage parameters, NULL treatment), with
  each one's scans; the next step keeps the one a constraint needs or the planner uses and
  drops only what nothing else needs. A duplicate group counts as one index, so the two
  items never say together to drop both. The counts are a snapshot taken before the scan
  reads. Dexter and HypoPG are not used: both need an extension or statements in the source.
- **Delta tables as a source, and their small files** (spec 057). `delta:s3://bucket/path/table`
  and `delta:/folder/table` scan like the same rows in a Parquet file, at the table's newest
  version (files a later version removed are not read), next to files, S3 objects and
  Iceberg tables. The options and the keys by reference are those of S3 sources; a table's
  keys are used for its own folder only. A folder without `_delta_log`, a pattern, `%` or `\`
  in the location and options on a local table are refused. `store.small_files` now lists a Delta
  partition that lies in more than four data files, from the table's transaction log; a
  compacted table's removed files are not counted, and one table that cannot be listed no
  longer costs the other tables their items. The API image carries DuckDB's `delta`
  extension, so a scan downloads nothing; in prod a placeholder secret of a `delta:s3://`
  source refuses the start.
- **Moving existing local uploads into the bucket** (spec 056). `python -m sahifa.uploads move
  [--dry-run]` PUTs every `upload-` connection whose files still lie in
  `SAHIFA_DATA_DIR/uploads/<batch>/` to `SAHIFA_UPLOADS_S3` under the key an upload of spec
  049 uses (`<batch>/<file name>`), rewrites the connection's `paths` and `names` to the
  bucket's locations (`files` and other keys such as `demo` stay), commits, and only then
  deletes the local folder through the clean-up's guard. `--dry-run` validates and counts
  without a PUT, a change or a deletion. A batch with a queued or running scan waits; a
  local path outside `uploads/<batch>/`, a symlink, a missing file and an empty batch name
  refuse only their own batch; a failed PUT removes the objects it already stored for that
  batch and leaves the connection and the folder as they were. Running it again skips the
  moved batches; the exit code is 2 without `SAHIFA_UPLOADS_S3` and 3 when a batch was
  refused.
- **A backup CronJob in the Helm chart** (spec 054). `backup.enabled=true` renders a `batch/v1`
  CronJob (`<fullname>-backup`, `concurrencyPolicy: Forbid`) that runs `python -m sahifa.backup
  dump` in the api image on `backup.schedule` (default `0 2 * * *`, `backup.timeZone` default
  `UTC` or an IANA zone — Kubernetes 1.27+) — the encrypted backup of spec 051 without a host
  cron entry. It takes
  `SAHIFA_BACKUP_S3` and `SAHIFA_BACKUP_KEY` from the existing Secret; for `SAHIFA_BACKUP_DIR`
  name a claim in `backup.existingClaim`, mounted at `backup.mountPath` (`/backup` by default,
  `fsGroup: 10001`). `backup.activeDeadlineSeconds` (3600), `backup.backoffLimit` (2) and the
  job history limits (3 each) are values; the chart README and the backup guide document them.
- **Column lineage in the console** (spec 053). A finding's page (`/findings/{id}`) follows
  the stored lineage upstream: a **Root cause upstream** panel lists each upstream column with
  its depth, path and `root` tag and links an open finding on it (`Open {severity} finding`),
  or shows the API's message when there is none. A view's table report shows **Where the
  columns come from**: the connection's edges for that view with the upstream column, the SQL
  expression (`copied unchanged` when null) and its source (`view`, `dbt`, `openlineage`).
  Read-only, web only; no API change.
- **Error tracking and uptime alerts** (spec 052). `error_events` (migration 0023,
  instance-wide) keeps one row per cause of an unexpected API error or a failed job task —
  source, exception class, location, redacted message, frames (file and line only), method,
  normalised path, request reference, commit — with a count and the last time it was seen,
  pruned to `SAHIFA_ERROR_KEEP` (200); `GET /api/errors` lists them for a workspace admin
  (`source`, `limit`), newest first. Secret-looking `name=value` pairs and every quoted value
  in a message are `<redacted>`; no body, header, query string or scanned value is stored.
  `check_uptime` probes
  `<SAHIFA_PUBLIC_URL>/healthz` every `SAHIFA_UPTIME_INTERVAL_MINUTES` (5; a tick up to 30 s
  early counts) from the worker or
  the inline API loop and posts `uptime_down` after `SAHIFA_UPTIME_FAILURES` (3) failed probes
  and `uptime_recovered` when healthy again to `SAHIFA_OPS_WEBHOOK`, signed with
  `SAHIFA_OPS_SECRET` when set (`X-Sahifa-Signature`); a failed send is retried at the next
  probe. The new settings are documented in `deploy/.env.example`.
- **Encrypted backups to another location and the restore drill** (spec 051). `python -m
  sahifa.backup dump` writes a `pg_dump --format=custom` encrypted with AES-256-GCM (key from
  scrypt over the new `SAHIFA_BACKUP_KEY` passphrase, a salt per backup, 1 MiB chunks bound to
  their header, number and last flag) to `SAHIFA_BACKUP_DIR` or an `SAHIFA_BACKUP_S3` bucket
  (the options and `<PREFIX>_*` keys of spec 032, PUT signed by spec 049's SigV4 client), keeps
  the newest `SAHIFA_BACKUP_KEEP` (14) backups and prints the name, sizes, SHA-256 and seconds;
  `python -m sahifa.backup list` lists them. `python -m sahifa.backup restore --into <url>
  [--name N] [--force]` decrypts, checks the archive with `pg_restore --list`, restores into an
  empty database — never the application's own without `--force` — and prints the restore
  seconds, the schema revision next to the image's head and the row counts: the timed drill of
  gate G4. A wrong key or a changed byte fails before the database is touched; the database
  password goes to `pg_dump`/`pg_restore` in `PGPASSWORD` only. `--force` restores over the
  application's database or a non-empty target (`pg_restore --clean --if-exists`, one
  transaction: the objects the backup holds are replaced, others stay) — the guide's
  *Restoring an encrypted backup* is the real recovery from a `.dump.enc`. The api image now
  carries `pg_dump` and `pg_restore` 17 (PostgreSQL apt repository).
- **Two nodes: a worker on each node, and a scan names the node that ran it** (spec 050).
  `scans.worker` (migration 0022) records the process that claimed the scan: `<commit>@<pod>`
  of the worker, or `api@<pod>` when the api runs it inline (the hostname is the pod name in
  Kubernetes); `GET /api/scans` and `GET /api/scans/{id}` return it as `worker`. The Helm
  chart spreads worker pods over nodes when `worker.replicas` > 1 (`worker.spread`: soft
  `ScheduleAnyway` by default, hard `DoNotSchedule`, off) and renders
  `worker.terminationGracePeriodSeconds` (300 s default) so on SIGTERM the worker finishes
  its running scan instead of being killed at 30 s. The chart README and `NOTES.txt`
  describe the two-node install with `SAHIFA_UPLOADS_S3` (spec 049) or a shared claim,
  say that the default `soft` spread only prefers a different node, and the chart refuses a
  `worker.spread` other than `soft`/`hard`/empty (also `false`, `0`, and with the worker
  disabled).
- **Uploads in an S3 bucket** (spec 049). With `SAHIFA_UPLOADS_S3` set to an `s3://bucket/prefix`
  location (the options and `<PREFIX>_ACCESS_KEY_ID` / `<PREFIX>_SECRET_ACCESS_KEY` variables of
  spec 032), `POST /api/scans/upload` and the demo scan stage the files locally, PUT them to the
  bucket (SigV4-signed, with `Content-Length` and the SHA-256 as `x-amz-content-sha256`) and
  remove the staging folder; the connection's `paths` hold the object URLs with the options and
  `names` maps each location to the original file stem, so a scan reads the upload from the
  bucket and reports it under its own name. A failed PUT answers 502 `uploads_failed` and leaves
  no object of the batch. The hourly clean-up sweeps the bucket and the local folder (keeping
  `.staging`) and deletes a batch's objects by the same rule as a local folder (active scans kept,
  finished ones after `SAHIFA_UPLOAD_TTL_DAYS`, orphans by their newest object); a deleted
  workspace removes its batches from the bucket too, also after `SAHIFA_UPLOADS_S3` is cleared,
  through the options kept on the stored path. Blank keeps the local `SAHIFA_DATA_DIR/uploads`
  folder. The core
  now also applies `names` to objects on S3.
- **A Helm chart draft for Kubernetes** (spec 048). `deploy/helm/sahifa` renders the api, the
  worker (off with `worker.enabled=false`, the api then scans inline), the Caddy web edge,
  optionally PostgreSQL 17 (the image of `deploy/compose.yaml`) and an Ingress, from the same
  images as the compose bundle. The chart creates no Secret: `existingSecret` names one that
  holds the environment of `deploy/.env.example`, and with the bundled database the key
  `POSTGRES_PASSWORD`; the containers get `SAHIFA_DATABASE_PASSWORD` from it and the new
  setting percent-encodes the value into `SAHIFA_DATABASE_URL` (a password with `@` or `/`
  works). `api.tag`/`web.tag` (or a digest) are required — there is no `appVersion` default.
  Uploads mount `/data/uploads` from a claim (`uploads.existingClaim`, ReadWriteMany for
  workers on several nodes) or an `emptyDir` of `sizeLimit`. Linted and rendered by the tests;
  not installed on a cluster yet. Uploads on S3 and the multi-node story follow.
- **Duplicate tables are found whatever order their rows were loaded in** (spec 047). The row
  sample behind `store.duplicate_tables` is the 200 rows with the lowest row hash — taken by
  the engine itself (DuckDB `hash(…)`, Postgres `hashtextextended(ROW(…)::text, 0)`), ordered
  in the query. Two tables holding the same rows in another physical order read the same
  rows and score 100.0 %; a copy with a few extra rows is still reported (>= 95 %); the sample
  no longer depends on the row count, so differing planner estimates do not hide a duplicate.
  A table above 2,000,000 rows keeps the plain `LIMIT 200`, and one table that fails its
  sample query no longer drops every duplicate item (ADR-0020).
- **Column lineage and a finding's root cause upstream** (spec 044). A scan reads the SQL of
  every view of the source and records, per view column, the upstream columns its value comes
  from (SQLGlot: aliases, expressions, joins, CTEs, subqueries, `UNION`; `*` expands to the
  columns the scan profiled). dbt model SQL (`POST /api/connections/{id}/lineage/dbt`, with
  `ref`, `source` and `this`) and OpenLineage `columnLineage` events
  (`POST …/lineage/openlineage`) add edges for models a source cannot show;
  `GET /api/connections/{id}/lineage` lists them. `GET /api/findings/{id}/lineage` answers
  which base-table columns a finding on a view comes from, as a path to each root, and names
  any open finding on an upstream column — the probable root cause. Edges live per connection
  (`lineage_edges`, migration 0020), are replaced by each scan for views and per model or
  dataset for imports.
- **Store health with evidence, a next step and the R3 items** (spec 045). Every health item
  of a scan now says what it was measured from (`evidence`) and what to do (`next_step`) —
  in the report JSON, in `sahifa scan --pretty` and in the console's "Store health" section —
  and a scan reports four more items: `store.unused_table` (Postgres tables with no reads in
  a statistics window of at least 90 days, read before the scan touches anything so its own
  reads do not count), `store.missing_index` (a Postgres foreign key without an index, with
  the `CREATE INDEX` statement as the next step), `store.duplicate_tables` (tables with the
  same columns whose sampled rows overlap — an estimated Jaccard of 0.5 or more by MinHash,
  no value kept or shown) and `store.small_files` (an Iceberg partition holding more than
  four data files). Delta tables are not read yet (spec 032). A health query that fails is
  logged and left out; the rest of the report stands.
- **A precision target for rule proposals** (spec 043). `make eval-proposals` judges a
  model's proposals on a fixed evaluation set, the synthetic shop in a clean and a faulty
  twin: a proposal Sahifa would store is correct when no clean row fails it. The target is a
  precision of 0.8; CI measures it on recorded answers. `make eval-proposals ARGS="--live"`
  asks the gateway you configured (`SAHIFA_LLM_*`) and tells you how your model does before
  editors use it.
- **Approximate functional dependencies** (spec 041, check 22). A scan mines the dependencies
  the table's rows carry (`city → country`) from a sample of up to 1,000 rows — determinants of
  one or two columns, HyFD-style, ranked by the share of rows that break them — and proposes
  the strongest five per table as baselines (`sah.functional_dependency`). A proposal does not
  score; once locked, every scan reports the rows that do not carry their determinant group's
  most frequent dependent value, with the differing pairs as examples. Personal columns are
  never searched. A contract imports a dependency only when its `columns` are exactly the
  determinant columns followed by the dependent; ties keep the lexicographically first
  dependent value in text order. The shop's customers carry a planted `city → country` dependency.
- **Probable duplicate records** (spec 042, check 27). A scan links a table's records with
  Splink's Fellegi–Sunter model on its identifying text columns — the five with the most
  distinct values, up to 2,000 sampled rows, Jaro-Winkler comparisons on the lower-cased
  value, blocking on three-character prefixes, unsupervised EM on DuckDB — and reports
  `sah.near_duplicates` as soon as one pair matches at a probability of 0.9 or more: a
  finding of the rows one entity is written as, with the match weight of the link that joined
  them (the examples carry the weight and are masked when a compared column is personal).
  A table above 2,000 rows is read as a consistent sample by the content of the compared
  columns and the model is not fitted: the check then compares the rows identical after
  normalisation (both rows of such a pair are in the sample or neither, so the count is
  unbiased) and its summary says the comparison is exact; a pair that differs in a compared
  value is not claimed above the limit. When the scan sampled the table, the duplicate count
  is scaled by `population/sample_rows` (both rows of a pair must survive that sample).
  The reading is one query per table; the model runs on the sample as a new evaluation,
  `records`, and an error of the model costs that check only. The EM pass tries each blocking
  rule in turn (finest blocks first, a fresh linker per pass) and keeps the comparison levels'
  default m values with the estimated u when every rule collapses on a small table. The check
  is not part of the accuracy benchmark (`generated = False`) and a contract carries it as a
  custom rule with its columns (text columns only); the synthetic shop's faulty twin now
  writes some customers twice.
- **Rule proposals from a table's profile** (spec 040). An editor asks Sahifa for rules on a
  table with `POST /api/assets/{id}/proposals`; the model sees only the sanitized profile of
  the LLM gateway (never a raw value) and answers JSON of proposed checks. Sahifa validates
  each entry against a fixed set of catalogue types (`sah.not_null`, `sah.not_blank`,
  `sah.unique`, `sah.whitespace`, `sah.non_printing`, `sah.future_dates`,
  `sah.implausible_dates`, and with typed parameters `sah.range`, `sah.length`,
  `sah.accepted_values`, `sah.pattern` — never SQL; `sah.pattern` takes value shapes
  (`A` letter, `9` digit, `{5+}`), not regular expressions) and the table's columns, and stores a
  valid one as a `proposed` check of origin `suggested` with the model's reasoning in
  `rule_proposals`. `GET /api/assets/{id}/proposals` lists them; approving (spec 007) makes
  the rule run and score on the next scan, and a scan keeps a suggested check's parameters.
  Invalid, unknown-column, non-proposable, personal-column (a value check on a personal
  column is skipped as `personal_column`, and a scan withholds a suggested value check on a
  personal column like a manual one), or duplicate entries are reported as skipped with a
  reason; an unreadable answer is 422 and stores nothing. The request counts against the
  workspace's token budget (purpose `rule_proposal`).
- **The LLM gateway** (spec 039). An install can point Sahifa at its own OpenAI-compatible
  endpoint (`SAHIFA_LLM_BASE_URL`, `SAHIFA_LLM_MODEL`, optional `SAHIFA_LLM_API_KEY`); a
  workspace's admin sets a monthly token budget (`PUT /api/workspaces/{id}/llm/budget`, audit
  `llm_budget.updated`), reads the status and the ledger at `GET /api/workspaces/{id}/llm` and
  `GET /api/workspaces/{id}/llm/requests`, and can send a fixed connection test
  (`POST …/llm/test`) or ask for a table's description (`POST …/llm/describe`). Only profiles
  leave the install: column names, types, semantic types, numeric measures and example values
  masked (first and last two characters) whatever they were stored as; the SQL, summaries and
  the key never do. A workspace without a budget sends nothing, and a failed request is in the
  ledger without counting against the budget.
- **SAP rule pack** (spec 036, ADR-0014). On an extract whose columns look like SAP data (a
  `MANDT` column, or names such as `MATNR`, `KUNNR`, `ERSDA`), each scan checks SAP's own
  conventions: DATS dates (`sap.dats_valid`; `00000000` counts as empty, not invalid), keys
  that lost their leading zeros (`sap.alpha_conversion`), non-zero amounts without a valid
  currency key (`sap.currency_reference`, the keys of `TCURC` when the source has it),
  quantities without a unit of measure (`sap.unit_reference`, `T006` when there), and rows or
  references across clients (`sap.client_consistency`). Rows flagged for deletion (`LOEKZ`,
  `LOEVM`, `LVORM`) are reported as store health. The generic checks are unchanged.
- **European rule pack** (spec 037, ADR-0019). On columns that name a European postcode, a
  VAT identification number or a national identification number, each scan checks them by the
  rules of their country: `eu.postcode` (16 countries; the country comes from the column name,
  else the table's country column, else an inferred `postcode_de`; a postcode read as a whole
  number is checked too, and French postcodes include the overseas departments), `eu.vat_id`
  (format and, for AT, BE, DE, DK, ES, FI, FR, IT, LU, PL, PT, SE, the check digit),
  `eu.national_id` (German Steuer-ID, Dutch BSN, Belgian national number). VAT and national-ID
  checks are kept only when at least four in five values pass; a VAT ID or national-number
  column is personal by its name before any check is generated: top values masked, min, max,
  mean, quantiles and newest date dropped, every check on it masks its examples, no generic
  candidate repeating its values in its parameters is generated, a saved value-carrying check
  on it is not evaluated and its parameters are withheld, and neither a dropped nor a retired
  check un-masks it; such a column is never a segment column of an explanation; an asset
  whose checks could not run reports the error and no value-bearing profile. No VIES lookup,
  and the generic checks are otherwise unchanged.
- **Alerts in the console** (spec 038). `/alerts` lists a workspace's alert channels — email
  addresses and webhook URLs, with their signing-secret variable and on/off state — and the 200
  most recent alerts with event, delivery status, attempts, time sent and the last error. An
  admin adds a channel, switches one off or on, or removes it; a viewer or editor reads, with
  the buttons disabled and the reason shown.
- **Alerts to email and webhooks** (spec 035). A workspace can register email addresses and
  webhook URLs (`POST /api/alerts/channels`, admin) and reads what was sent in
  `GET /api/alerts/deliveries`. When a scan opens a finding, reopens a resolved one, or finds
  the store's score below the previous score and outside the new 95 % interval, every enabled
  channel gets one alert for that change — not one per scan, and nothing when a finding merely
  recurs. A webhook is a JSON `POST` signed with `X-Sahifa-Signature` (HMAC-SHA256, secret in a
  `SAHIFA_ALERT_*` variable); its host is resolved before every POST and only global addresses
  are sent to (the request goes to that address, the name stays in `Host` and TLS SNI). Emails go
  through `SAHIFA_SMTP_*`. A failed delivery is retried
  after `SAHIFA_ALERT_RETRY_MINUTES` and marked failed after `SAHIFA_ALERT_ATTEMPTS`. Payloads
  carry the finding's summary, severity and check and the scores, never a value from the data.
- **Custom rules** (spec 034, ADR-0018). Write a rule of your own for a table: the condition
  that is true for a failing row, for example `status = 'paid' AND shipped_at IS NULL` or
  `NOT EXISTS (SELECT 1 FROM customers c WHERE c.id = customer_id)`. On a table's page under
  "Custom rules", or with `POST /api/assets/{id}/checks` and `PATCH /api/checks/{id}`. A
  custom rule scores, becomes a finding with its failing rows' segment, keeps a history of
  its versions and is locked and retired like any check. Sahifa never sends what was typed:
  it accepts only the constructs on its list (docs/checks/catalogue.md, check 30), reads
  other tables only when they belong to the same source, and sends SQL it renders itself.
  A column of personal data cannot be compared with a fixed value.
- **Data contracts in ODCS v3** (spec 033). Every table has a contract in the Open Data
  Contract Standard v3.1.0: its columns and one quality rule per active or locked check,
  with `required`, `unique` and the standard metrics where they fit and a latency agreement
  from the freshness check. Download it on the table's page ("Download contract"), from
  `GET /api/assets/{id}/contract`, or write all of a source's with `sahifa contract SOURCE
  --out DIR`. Import a contract ("Import contract", `POST /api/assets/{id}/contract`,
  `sahifa scan --contract FILE`) and its rules become manual checks that scans keep; a
  contract Sahifa wrote imports to the same checks, and rules Sahifa cannot check (`sql`,
  `text`, other engines) are listed as skipped.
- **Files on S3 and Iceberg tables as sources** (spec 032). `s3://bucket/path/` (every CSV,
  Parquet and JSON object under it), a pattern such as `s3://bucket/path/*.parquet`, a single
  object, and `iceberg:s3://bucket/warehouse/shop/orders` or `iceberg:/local/folder` scan like
  local files, for `sahifa scan` and as a `SAHIFA_CONN_<NAME>` source. The keys stay in
  environment variables the source names (`?credentials=LAKE` reads `LAKE_ACCESS_KEY_ID` and
  `LAKE_SECRET_ACCESS_KEY`); a key written into a source is refused. S3-compatible stores work
  with `endpoint=`. The API image carries DuckDB's `httpfs` and `iceberg` extensions.
- **Where failing rows cluster** (spec 030). When most failing rows of a finding have one
  value in another column, and rows with that value fail at least twice as often as the
  table, the scan report says so: "100 % of the failing rows (10 of 10) have country = FR".
  A finding shows it under its summary with the share of the failing rows in the segment
  (support) and how much more often its rows fail (lift): on a scan's findings, on the
  finding across scans and each of its occurrences, in the API (`explanation`) and in the
  summary `sahifa scan` prints (spec 031).
- **A check for days with rows missing** (`sah.volume_trend`, spec 029). For a table with a
  feed timestamp, each scan counts the rows per day and compares the last complete day with
  the same weekday of the weeks before. Approve the check and a day with fewer rows than the
  usual range and at most half the expected rows is a finding, with the day, its rows and
  that range; a day without any row always is. It reads the
  history from the table itself, so it works from the first scan.
- **A check for changed schemas** (`sah.schema_drift`, spec 028). Each scan proposes a schema
  baseline per table. Lock it, and a later scan reports every column that is gone, new or of
  another type, each named with its type.
- **Anomalies as findings** (`sah.metric_anomaly`, spec 027). Each scan proposes an *Unusual
  measure* check per column for its share of empty values, and for the mean of number
  columns. Approve one and, once 22 earlier scans are on record, a scan whose value is
  outside what those scans make ordinary is a finding, with the value and the range; it
  resolves itself when the measure is ordinary again and links to the measure's chart.
- **Thresholds on the measure charts** (spec 027). A column's *Measures over time* page shows
  for each measure the range the newest scan was expected in as a band, says whether the scan
  is in it, and gives the range for the next scan.
- **A check for changed distributions** (`sah.distribution_shift`, spec 026). Each scan
  proposes a distribution baseline for number columns and for columns with few values. Once
  you lock one, later scans report when the distribution moved: for numbers with the
  Kolmogorov–Smirnov distance and how far the values moved in interquartile ranges, for a
  mix of values with the Jensen–Shannon distance and PSI against its critical value. A report
  needs a tenth of the rows to have moved and more than a sample's noise, so neither a large
  table nor a small one is flagged for nothing. On the benchmark: 40 of 40 shifts found, no
  finding on 200 baselines with new clean data.
- **Anomaly thresholds for every measure** (spec 025, ADR-0017).
  `GET /api/assets/{id}/measures/thresholds?column=` says per measure whether the newest
  scan's value is unusual given the scans before it, and where the next one is expected, at a
  false-alarm rate you choose (5 % by default: about one ordinary reading in twenty). At 5 %
  the interval for the next scan exists after 22 scans, and the newest scan is judged from
  the 23rd on (33 and 34 for an unbroken series of daily scans, which is read with its weekly
  cycle). Not yet shown in
  the web app or raised as findings.
- **Measures over time for every column** (spec 024). Each successful scan stores what it
  measured per column: the shares of empty, distinct and blank values, mean, spread, minimum,
  maximum and quantiles, and the table's row count. A column's profile on the table page links
  to *Measures over time*: a small chart per measure over the last 30 scans and the numbers
  per scan (`GET /api/assets/{id}/measures?column=`). History starts with the first scan after
  the update (schema migration 0012).
- **A reference for every error** (spec 023). Every answer of the API carries `X-Request-ID`.
  An error Sahifa did not expect shows the reference on the page, and the API's log has one
  line `api.error` under it with the request and the stack trace. A proxy in front of Sahifa
  may set the reference itself.
- **For self-hosters** (spec 023): `docs/guides/backup-and-restore.md` (tested by CI on every
  change), `docs/guides/your-data.md` on what Sahifa reads, keeps and deletes, and in the quick
  start which image tag to install, how to update and how to go back. The footer shows the
  version with its commit, a *Feedback* link and the data note.
- **First run** (spec 022). The empty start page says what Sahifa does in three steps and
  offers *Try the demo data*: one click scans a made-up web shop with faults put in on purpose
  (`POST /api/scans/demo`), and the report says what it shows. A running scan lists its steps.
  Failed requests and failed scans say what to do next where the cause is known: the API is
  down, the role is missing, a file is too large, the database cannot be reached, the login
  was refused.
- **Explainer video on the product page**: 93 seconds on the problem Sahifa solves, how a scan
  works and what to expect, narrated, with English captions (`site/assets/video/`). Its source and
  how to re-render it are in `docs/assets/video/`.
- **Run it on your own machine** (spec 021): `deploy/quickstart.md`, a compose override for
  read-only folders and databases on the host, and an optional password gate in the web
  container (`SAHIFA_EDGE_AUTH=basic`), so a small install needs no Keycloak.
- **What the login may do** (spec 021). The connection's *Test*, every scan report and the new
  `sahifa access` command say whether the database login (or, for files, Sahifa's process) can
  only read or could write, with the tables and what to revoke. `docs/guides/read-only-login.md`
  is the one page on read-only logins.
- **Invitations by link** (spec 020). A workspace admin creates a link for an address and a role
  on `/workspaces`, copies it and sends it any way they like; the invited person opens it, signs
  in and lands in the workspace. Links work once, for that address, for 7 days
  (`SAHIFA_INVITATION_TTL_DAYS`), and can be revoked. No email is sent yet.
- **Deleting a workspace** (org admin), after typing its name: its uploads, scans, findings,
  members, invitations and audit entries go with it; the deletion stays in the default
  workspace's audit log.
- **Audit log** (spec 018). Every change a person makes is recorded with who, when, the
  workspace, and the state before and after, in the change's own transaction:
  - checks, findings and schedules;
  - scans and uploads;
  - connections, workspaces and members.

  Entries cannot be changed or deleted. Workspace admins read their workspaces' log on the new
  page `/audit` and through `GET /api/audit`; the org admin reads all of it. Earlier check and
  finding history is included.
- **API tokens and score badges** (spec 046). An admin of a workspace creates read-only
  tokens (`POST /api/tokens`, shown once; `GET /api/tokens` lists name and prefix;
  `DELETE /api/tokens/{id}` revokes). Only the SHA-256 is stored, and creating or revoking
  writes an audit entry. `Authorization: Bearer <token>` acts as a viewer of the token's
  workspace — it reads the scans, a scan's report and findings and gets 403 on anything that
  changes something — and `GET /api/badges/{connection_id}.svg?token=…` returns an
  embeddable SVG badge with the newest succeeded scan's overall score. The badge's token is
  redacted from the API's access log. A badge URL carries the same workspace read token as a
  `Bearer` request: whoever can read the README or dashboard can read every scan and report
  of that workspace with it, so use a dedicated token for a badge and revoke it when the
  badge goes away.
- **Workspaces and roles** (spec 016). Connections belong to a workspace; people are viewers,
  editors or admins of workspaces. Viewers see a workspace's scans, checks, findings and
  history; editors also scan, upload and change checks, findings and schedules; admins rename
  the workspace and manage its members. The org admin (`SAHIFA_ADMIN_EMAIL`) creates
  workspaces and moves connections between them. A new page `/workspaces`, a workspace filter
  in the header, and `SAHIFA_ORG_NAME` for the name shown there.

### Fixed
- **The accuracy benchmark no longer depends on the hour it starts.** `run_benchmark` takes
  `now` like `ScanOptions` and the small-run test pins it. The drift twin's events feed now
  has a day without rows (a load that did not run) instead of a day keeping a fifth of its
  rows: in the smallest shop that left about 6 rows, below the interval's lower end only in
  some shops, so `python core` failed on `main` depending on the time of day.
- **A workspace with scanned uploads can be deleted.** Deleting it failed with a server error
  as soon as one of its scans had findings.
- **A failing API is no longer flooded by the web app.** When the session check failed, every
  part of the page asked again, thousands of times a minute. The page now says that the API
  is down, with a retry.
- **Shutting down the API no longer leaves a scan holding database locks.** In inline mode a
  running scan was cancelled but not waited for, so its transaction could outlive the
  shutdown. The API now waits up to ten seconds for cancelled scans to stop.
- **Staging always ends on the newest commit.** Two merges a few seconds apart raced: the older
  commit was deployed last and the newer release run waited ten minutes for a version that
  never went live. Deploys to staging now run one at a time, and a run whose commit is no
  longer the head of `main` leaves the deploy to the newer run.
- **The core's tests no longer depend on the day they run.** The test shop is written for a
  fixed day with one date 40 days ahead; scans ran on the real clock, so from 12 November the
  "dates in the future" test found nothing. `ScanOptions.now` sets the time a scan measures
  against, and the tests pin it.
- **The accuracy benchmark's test no longer depends on the hour it runs.** The bench shop's
  days and weekdays move with the clock, and the short-day fault of its drift twin was found
  on some calendars and missed on others, so the small benchmark test failed at some hours on
  `main`. `run_benchmark(now=...)` pins the clock as `ScanOptions.now` does, and the test uses
  the day the benchmark was measured on.
- The compose bundle's web container started only with `SAHIFA_DOMAIN` set; without a domain
  Caddy got an empty site address and exited. Found by the new quick-start CI job.
- Two admins inviting the same address at once no longer make one of them fail, and cleanup
  after deleting a workspace no longer fails when a file vanishes while it is measured.

### Deprecated
- `SAHIFA_ALLOWED_EMAILS`: invitation links replace it. It still works in this release and logs a
  warning at start; the next release removes it.

### Changed
- Measures per column are kept for the newest 120 successful scans of a connection; each scan
  deletes what is older. Before, they were kept for ever.
- A check that evaluated no row in a scan (a column without values, an anomaly check without
  enough history) no longer counts in a score; before, it counted as a perfect result.
- The API image runs on Python 3.15 (was 3.14).
- Dependencies: DuckDB 2.0, croniter 7 and jsdom 31, with the weekly minor updates of core,
  API and web.
- Schema migration 0014 completes the move to Procrastinate 3.12.0: it drops the functions,
  the type and the index only 3.11.0 used. Update through the release with migration 0013
  first if api and worker are not restarted together.
- Procrastinate 3.12.0, with schema migration 0013 (its three "pre" scripts): a retry that
  meets a queueing lock now fails the job instead of leaving it running for ever, and the
  worker finds the jobs sharing a lock through an index. The migration builds that index
  without blocking writes; should it be interrupted, start the API again and it completes. Also the weekly minor updates (FastAPI 0.165, DuckDB 2.0.1,
  sqlglot 30.33, TanStack Query 5.108, ESLint 10.15).
- Procrastinate 3.11.0, with schema migration 0011: the worker picks its next job without
  scanning every queued job. The API migrates on start, as for every release.
- **Access comes from memberships.** A signed-in person needs a workspace (or to be the org
  admin). Until invitations arrive, an address in `SAHIFA_ALLOWED_EMAILS` becomes an editor of
  the `Default` workspace; everything that existed before moves to `Default`.
- Creating a connection needs the admin role in its workspace; uploads and new connections name
  their workspace when the person works in several.
- Every role check goes through one access object (spec 017).

### Security
- **Row-level security in Postgres** on every workspace-owned table, failing closed, so a query
  that forgets its filter still sees nothing of another workspace. The API switches to the
  role `sahifa_app` in each transaction, and refuses to start in prod when its database login
  would bypass row-level security.
- **A role matrix test** (spec 017) asks all 32 workspace routes as 7 kinds of caller and compares
  each answer with the role table. It fails when a route loses its role check or its workspace
  scope, and when a new route has no line in the matrix.
- **Secret scanning in CI** (spec 019). gitleaks scans the whole history on every pull request.
  A self-test shows that a committed token fails the build.
- **The web container no longer runs as root.** Caddy runs as uid 10001 and still serves on
  ports 80 and 443. In the compose bundle, a one-shot `web-volume` service hands an existing
  certificate volume to that user, so upgrading needs no manual step.
- **Vulnerable API dependencies updated.** certifi 2026.10.23 drops a root whose intermediates
  were compromised (GHSA-6q48-6c7w-9gw2); joserfc 1.8.0 checks token size before splitting
  (GHSA-9pg5-8c7x-5hfx); opentelemetry-api 1.45.2 fixes two slow regular expressions on trace
  headers (GHSA-xcq7-p3pf-p88h, GHSA-mf5v-w3w3-f6cg). The API's other minor updates of
  9 November (FastAPI 0.162, pydantic 2.14 and others) come with it.

## [0.1.0] - 2026-10-09

The first preview (R1). It scans uploaded CSV, Parquet and JSON files and Postgres databases.
It runs 20 checks, scores six quality dimensions with 95 % intervals, and explains each
finding. Staging: <https://sahifa-stg.siralabs.org>.

### Known limitations
- **No production release yet.** The promote dry run to production (S3-3) is deferred to the
  first production deploy, by the owner's decision of 7 Oct 2026. 0.1 runs on staging only.
- **Locked `range` baselines raise false alarms.** A `range` baseline locked on one scan raises
  a finding on legitimate new data most of the time (122 of 200 cases in the accuracy
  benchmark); timestamps that keep growing always do. Lock `range` only on columns with fixed
  limits. Baselines learnt from several scans come in 0.2.
- **Sampled scans miss rare faults.** A sampled scan can miss faults in only a few rows, and
  rarely sees duplicates. The 95 % intervals cover the true share in 85–100 % of benchmark
  cases. Use `--all-rows` (CLI) or a full read when every row matters.
- **Sources:** Postgres and files only. Snowflake, BigQuery, SAP HANA, S3 and Iceberg come in
  0.2.
- **Scores:** history is per scan; anomaly thresholds, drift and explanations of where
  failures cluster come in 0.2.

### Added
- R0 research and design: research 01–04 (DataKitchen TestGen as reference, the data-quality
  landscape, methods, synthesis and positioning), product vision, domain model, system
  architecture, ADRs 0001–0013, check specification and the catalogue of the first 30 checks,
  roadmap, first specs, the CapRover deployment plan and the product page.
- First scan pipeline: the `sahifa_core` library profiles every table or file of a source,
  generates checks from the profile, evaluates them in the source (SQL pushdown on Postgres,
  DuckDB on CSV, Parquet and JSON files), scores each quality dimension with a 95 % interval
  and reports findings with evidence; the `sahifa` CLI (`sahifa synth`, `sahifa scan`) runs
  it from a terminal.
- CI for core, api and web; release pipeline publishing `sahifa-api` and `sahifa-web` images
  to GHCR with SBOM, provenance and a Trivy scan, deploying staging and promoting the same
  digests to production (ADR-0012); compose bundles and the CapRover guide in `deploy/`.
- Apache-2.0 licence (ADR-0008), contribution guide, security policy, code of conduct, issue
  and pull request templates, Dependabot, CODEOWNERS and the `main` and release-tag rulesets.
- Sign-in through a Keycloak realm with Google, GitHub and passkeys (spec 006): the API is the
  backend-for-frontend with an HttpOnly session cookie, CSRF header, devices, logout and
  back-channel logout; only the admin and allowed emails get access. Installs behind HTTP
  basic auth keep working in `proxy` mode.
- Checks persist per asset (spec 007): each scan stores the connection's assets, columns and
  checks; the next scan keeps locked checks' parameters, never re-creates retired ones and
  refreshes open baselines from the new profile. The asset report lists checks by status with
  approve, reject, lock, unlock, retire and restore, and every change is recorded with who made
  it (`/api/assets`, `/api/checks`, migration 0003).
- Scans can run in a separate worker (spec 008): with `SAHIFA_SCAN_EXECUTION=queue` the API
  enqueues each scan in a Procrastinate queue on its own Postgres and `sahifa-worker` (the API
  image with `SAHIFA_ROLE=worker`) runs it. A reaper fails scans whose worker stopped and
  re-queues scans left without a job; old upload folders are deleted hourly after
  `SAHIFA_UPLOAD_TTL_DAYS` (also in the default inline mode). `/healthz` lists connected
  workers by commit. Migration 0004; the compose bundle gains a `worker` service, CapRover a
  worker app and a one-click template for it.
- Findings across scans (spec 009): each failing check has one finding that is not resolved,
  and every scan that finds the problem again adds an occurrence. A check that passes again
  resolves its finding; failing later reopens the same one. Signed-in users acknowledge,
  resolve, mute (optionally until a date) and reopen findings with a note, and every change is
  recorded. New `/findings` page and `/api/findings`; the scan findings page shows each
  finding's status. Migration 0005 renames the per-scan `findings` table to
  `finding_occurrences`.
- Scheduled scans (spec 010): a connection gets a schedule, a preset ("Nightly at 02:00",
  "Every 6 hours", "Weekly on Monday at 06:00") or a 5-field cron in an IANA time zone,
  daylight saving included. The worker (or, inline, the API) starts due scans every minute,
  never while the connection's previous scan is queued or running, and runs a missed slot
  once after an outage. Scheduled scans are marked "scheduled" in the scans list.
  `/api/connections/{id}/schedule`, `scans.trigger`, `SAHIFA_SCHEDULE_MIN_INTERVAL_MINUTES`
  (default 60), migration 0006.
- Score history (spec 011): every successful scan stores its store score and each table's, with
  the interval and dimensions. The store and table reports show the last 30 scans as a line
  with its 95 % band, the change since the previous scan (marked when within the interval),
  each point linked to its scan, and a table view. `/api/connections/{id}/history`,
  `/api/assets/{id}/history`, migration 0007, which fills the history from stored reports.
- Security baseline (spec 012): HSTS, CORP, framing and cache headers at the edge and
  no-store, nosniff and a none-CSP on the API; request bodies limited while they stream (1 MB,
  uploads `SAHIFA_MAX_UPLOAD_TOTAL_MB`), uploads checked for matching content and cleaned
  names, refused when the disk runs low; rate limits per session or address with 429 and
  `Retry-After`; `/api/docs` off in prod; CI fails on known vulnerabilities and on licences
  outside ADR-0008 (psycopg allowed by ADR-0015). The checklist is `docs/security/baseline.md`.
- Performance (spec 013): a 1,000-table Postgres schema (64 million rows, 100k-row samples)
  scans in 8 min 13 s on 2 vCPU. Scans use two read-only Postgres sessions at once
  (`SAHIFA_SCAN_WORKERS`, CLI `--workers`); each asset reports its seconds and queries; examples
  are fetched for at most 10 failing checks per table (findings first). `sahifa bench-schema`
  creates the benchmark schema; the numbers are in `docs/architecture/performance.md`.
- Accuracy benchmark (spec 014): `sahifa bench-accuracy` measures each R1 check against the
  faults known to be in the synthetic shop, over 20 seeds. It reports detection, exact counts,
  unexpected flags, false alarms on the clean twin and of locked baselines on new data, and
  detection and interval coverage in sampled scans. The table is in `docs/checks/catalogue.md`:
  every check finds every fault on a full read, and the clean twin stays silent.
  `sahifa synth --drift` writes the clean twin with one fault per baseline check.

### Changed
- The API image runs on Python 3.14 (was 3.12); the API and core tests pass on 3.14.8.
- Web tooling: Vite 8, Vitest 5 and ESLint 10; the GitHub Pages actions are on their current
  major versions.

### Fixed
- The foreign-key check no longer runs once per sampled row against a text cast of the parent:
  it counts orphans with an anti-join of its own. A table with a foreign key to a large
  parent could keep a scan from finishing.
- Reports no longer call a sampled score a "full read": scores are rounded to one decimal, so
  a narrow sampled interval can show equal bounds. "Full read" and "every row read" now appear
  only for a table read in full, or a store with no sampled table; otherwise the interval is
  shown (`99.0–99.0`).
- Product page: the favicon loads (the inline data URL was cut off by unescaped quotes; it now
  uses `assets/favicon.svg`), Tabayyun is linked at tabayyun-stg.siralabs.org, and the page links
  the running preview at sahifa-stg.siralabs.org.

[Unreleased]: https://github.com/Sira-Labs/Sahifa/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Sira-Labs/Sahifa/commits/v0.1.0

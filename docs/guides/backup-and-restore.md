# Backup and restore

For an install from the compose bundle (`deploy/quickstart.md`). The commands run in the folder
that holds `compose.yaml` and `.env`. The CI job `quickstart` runs the backup and the restore
below after its scans and checks that the scans are still there.

## What to back up

| What | Where it lives | Back it up? |
|---|---|---|
| Everything Sahifa knows: connections, scans, reports, checks, findings and their history, workspaces, members, schedules, the audit log | the database, volume `pgdata` | **yes** |
| The settings and the logins to your sources | `.env`, `compose.override.yaml` | **yes**, they hold passwords: store them like passwords |
| Uploaded files | volume `data` | no: Sahifa deletes them `SAHIFA_UPLOAD_TTL_DAYS` after their scan; the reports are in the database |
| TLS certificates | volume `caddy_data` | no: Caddy gets new ones on start |

Your sources are not part of this: Sahifa only reads them.

## Back up

```bash
stamp=$(date +%F-%H%M%S)
docker compose exec -T db pg_dump -U sahifa -d sahifa --format=custom > "sahifa-$stamp.dump.part" &&
  mv "sahifa-$stamp.dump.part" "sahifa-$stamp.dump" &&
  cp .env "env-$stamp.backup" &&
  cp compose.override.yaml "compose.override-$stamp.yaml" &&
  echo "backup $stamp complete"
```

- The dump is written as `.dump.part` and gets its name only when `pg_dump` succeeded. A file
  ending in `.dump` is a complete dump; without the last line, `backup ... complete`, there is
  no backup, whatever files lie around.

- It runs while Sahifa is in use; the dump is one consistent state.
- The names carry the time to the second, so a second backup on the same day (one before an
  update, one after) does not overwrite the first.
- Write down the version next to it (the footer of every page shows it, or
  `docker compose exec api python -c "import sahifa; print(sahifa.__version__)"` and the
  `SAHIFA_TAG` in `.env`): a dump restores into the same version or a newer one.
- Keep the files somewhere else than the machine Sahifa runs on. Once a day is a reasonable
  start, for example from cron:

  ```cron
  15 2 * * *  cd /home/me/sahifa && f=/backup/sahifa-$(date +\%F-\%H\%M\%S).dump && docker compose exec -T db pg_dump -U sahifa -d sahifa --format=custom > "$f.part" && mv "$f.part" "$f"
  ```

- Take one before every update.

## Encrypted backups to another location

`python -m sahifa.backup dump` (spec 051) does the same dump inside the api container, encrypts
it with a passphrase and keeps it in another place: a directory on another disk or an S3
bucket. Set one target and the passphrase in `.env` (they reach the api container like every
other setting):

| Setting | Example | What it is |
|---|---|---|
| `SAHIFA_BACKUP_DIR` | `/backup` | a directory on another disk or a mounted volume |
| `SAHIFA_BACKUP_S3` | `s3://sahifa-backups/db?credentials=SAHIFA_BACKUPS&region=eu-central-1` | an S3 bucket: the options and `<PREFIX>_ACCESS_KEY_ID` / `<PREFIX>_SECRET_ACCESS_KEY` keys of spec 032; the bucket needs `PutObject`, `GetObject`, `ListBucket` and `DeleteObject` on the prefix |
| `SAHIFA_BACKUP_KEY` | a passphrase of 16 characters or more | encrypts the dumps; **store a copy away from the machine — without it no backup can be restored** |
| `SAHIFA_BACKUP_KEEP` | `14` | how many backups the target keeps |

```bash
docker compose exec -T api python -m sahifa.backup dump
docker compose exec -T api python -m sahifa.backup list
```

- Every dump is one file named after the UTC time, `sahifa-2026-12-21T020000Z.dump.enc`; the
  command prints its name, the target, the plain and stored size, the SHA-256 and the seconds,
  and deletes the oldest backups beyond `SAHIFA_BACKUP_KEEP` once the new one is stored. A
  dump or upload that fails exits non-zero and leaves nothing behind.
- The file is AES-256-GCM encrypted, the key derived from `SAHIFA_BACKUP_KEY` with scrypt; the
  bucket or the other disk alone is not enough to read it. The passphrase is not in the backup:
  keep it in a password manager with the `.env`.
- Nightly from cron on the host:

  ```cron
  0 2 * * *  cd /home/me/sahifa && docker compose exec -T api python -m sahifa.backup dump >> /var/log/sahifa-backup.log 2>&1
  ```

- `SAHIFA_BACKUP_S3` and `SAHIFA_BACKUP_DIR` are alternatives: with both set the api refuses
  to start. Left blank, nothing changes and the plain commands above are the way.
- **Kubernetes (Helm chart):** `backup.enabled=true` renders a CronJob that runs this command
  nightly in the api image (`deploy/helm/sahifa/README.md`, spec 054). `SAHIFA_BACKUP_KEY` and
  `SAHIFA_BACKUP_S3` go in the chart's `existingSecret`; for `SAHIFA_BACKUP_DIR` name a claim in
  `backup.existingClaim`, mounted at `backup.mountPath` (`/backup` by default) — the Secret's
  `SAHIFA_BACKUP_DIR` must name that path. `backup.schedule` (default `0 2 * * *`) and
  `backup.timeZone` (default `UTC`; example `Europe/Berlin`, Kubernetes 1.27+) set when it
  runs; the cluster keeps the job's logs
  (`kubectl -n sahifa logs job/<name>`).
- `SAHIFA_BACKUP_DIR` is a path **inside the api container**: mount a host directory there,
  for example in `deploy/compose.override.yaml` (the production stack's `api` service only
  mounts `data:/data`):

  ```yaml
  services:
    api:
      volumes:
        - /mnt/sahifa-backups:/backup
  ```

  and set `SAHIFA_BACKUP_DIR=/backup` in `.env`. The api image runs as uid 10001 (`sahifa`),
  so the host directory must be writable by that uid (`chown 10001 /mnt/sahifa-backups`).
  Without a mount the backups live in the container layer and are lost when the container is
  replaced.
- The row counts of the restore drill are read with the system setting `sahifa.system = on`
  on the read-back connection (the row-level security of `connections`, `scans` and
  `findings` gives any other role 0 rows); a table an older backup lacks counts 0.
- The dump and restore commands pass the database URL to `pg_dump`/`pg_restore` with its
  query options (`sslmode`, `sslrootcert`, …) as a libpq URI; the password goes in
  `PGPASSWORD` only.

## The timed restore drill

A backup that was never restored is a hope. `restore` (spec 051) loads the newest backup — or
`--name sahifa-2026-12-21T020000Z.dump.enc` — into a scratch database and times the restore.
It is the drill of gate G4: write down the date, the backup name and the seconds.

`PGPASSWORD` must be exported in the host shell first (`export PGPASSWORD=…`); `.env` does not export variables to the shell. `-e PGPASSWORD` passes the shell's value into the container, so the password does not appear in the URL or in shell history.

```bash
docker compose exec -T db createdb -U sahifa sahifa_drill
docker compose exec -T -e PGPASSWORD api python -m sahifa.backup restore \
  --into 'postgresql://sahifa@db:5432/sahifa_drill'
docker compose exec -T db dropdb -U sahifa sahifa_drill
```

- It decrypts the backup, checks the archive with `pg_restore --list`, restores into the empty
  database and prints the restore seconds, the schema revision next to the image's head and
  the row counts of workspaces, connections, scans and findings. A schema other than the head
  is a warning: restore with an image at least as new as the dump (see *Restore*).
- It refuses `--into` the application's own database (by host, port, database and user) and a
  database that already holds tables, unless `--force` is given. With `--force` the restore
  runs `pg_restore --clean --if-exists` in the same single transaction: the objects the backup
  holds are replaced and objects it does not hold stay; a table kept outside the backup that
  has a foreign key to a table in the backup makes the drop fail without `CASCADE`, and the
  transaction rolls back so the database keeps its current state (see *Restoring an encrypted
  backup* for the route that replaces the whole database). A wrong passphrase, a short file or
  a changed byte stops it before the database is touched.
- Restoring for real is the *Restore* section below (for an encrypted backup, *Restoring an
  encrypted backup*); the drill only adds the timing and the checks.

## Restore

On the machine that should run Sahifa. On a new machine, follow the quick start first, but
put the `.env` and the `compose.override.yaml` you saved in place of the downloaded ones (the
override holds your folders and other changes), and let it start once: the first start
creates the database roles the dump refers to.

```bash
dump=sahifa-2026-11-17-021500.dump
docker compose exec -T db pg_restore --list < "$dump" > /dev/null &&
  docker compose stop api worker &&
  docker compose exec -T db dropdb -U sahifa --force --if-exists sahifa &&
  docker compose exec -T db createdb -U sahifa sahifa &&
  docker compose exec -T db pg_restore -U sahifa -d sahifa --no-owner --exit-on-error < "$dump" &&
  docker compose up -d
```

- The first step reads the dump's table of contents before anything is touched: a file that
  is missing, empty, cut off at the start or not a dump stops the block while the current
  database is still there. It does not prove that every byte of the dump is good; only a
  restore does (see *Test it once*).
- The steps are chained with `&&` on purpose: when one fails, the rest does not run, and
  Sahifa is not started on a database that was only partly restored. Fix what the failed
  command reports and run the block again; it starts from an empty database each time.
- `docker compose ps` shows `api` healthy after a few seconds; the scans, checks and findings
  are back, and people sign in as before.
- **The image must be as new as the dump, or newer.** A newer image brings the database up to
  its version when it starts. An older image stops with `db.schema_mismatch` in its log: set
  `SAHIFA_TAG` to the version the dump was taken with.
- Uploaded files are not in the dump. Reports of uploads stay complete; scanning the same files
  again needs a new upload.
- Scans that were running when the dump was taken come back as queued or running and are
  marked failed within minutes; start them again.

### Restoring an encrypted backup

A backup from `python -m sahifa.backup dump` is a `sahifa-*.dump.enc` file; `pg_restore`
cannot read it. The `restore` command decrypts it and loads it straight into the application's
database. `--force` passes the two safety refusals and replaces the objects the backup holds.
`PGPASSWORD` must be exported in the host shell first (`export PGPASSWORD=…`); `.env` does not
export variables to the shell:

```bash
docker compose stop api worker
docker compose run --rm --no-deps -e PGPASSWORD api python -m sahifa.backup restore \
  --into 'postgresql://sahifa@db:5432/sahifa' --force
docker compose up -d
```

- Stop `api` and `worker` first: nothing may hold a connection to the database while its
  tables are replaced. The command prints the same restore report as the drill.
- With `--force`, `pg_restore` runs with `--clean --if-exists` inside the one transaction: the
  tables and other objects the backup contains are dropped and recreated, and tables created
  after the backup stay. A failure rolls the whole restore back; the database is as it was.
- The drop does not use `CASCADE`. When a table kept outside the backup has a foreign key to a
  table in the backup (for example a migration after the dump added one that references
  `workspaces`), PostgreSQL refuses the drop, the transaction rolls back and the database keeps
  its current state, but the restore does not complete. That case needs a clean database: stop
  `api` and `worker`, replace the whole application database and restore into the empty one:

  ```bash
  docker compose stop api worker
  docker compose exec -T db dropdb -U sahifa --force --if-exists sahifa
  docker compose exec -T db createdb -U sahifa sahifa
  docker compose run --rm --no-deps -e PGPASSWORD api python -m sahifa.backup restore \
    --into 'postgresql://sahifa@db:5432/sahifa' --force
  docker compose up -d
  ```

  The database is dropped before anything is restored, so a wrong passphrase or a damaged
  backup now leaves it empty: check the passphrase and the backup name first, and keep the
  database dump of the current state if you may need it back.
- `SAHIFA_BACKUP_KEY` must hold the passphrase the backup was written with, and the image
  must be as new as the backup (the rules above).

## Going back after an update

An update may change the database, and an older image does not start on a newer database. To
go back to the version before, restore the dump taken before the update with `SAHIFA_TAG` set
to that version. A plain dump goes through the *Restore* block (it drops and recreates the
database first). An encrypted backup goes through *Restoring an encrypted backup*: `--force`
alone is not a complete rollback, because a table added after the backup that references an
archived table makes `--clean` fail (and roll back); in that case use the replace-the-database
route there.

## Test it once

A backup that was never restored is a hope. On another machine, or in another folder with
another project name (`docker compose -p sahifa-restore-test ...`, other ports in
`compose.override.yaml`), follow *Restore* with last night's dump and open the scans list.

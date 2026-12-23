# Quick start: Sahifa on your own machine

About 15 minutes from nothing to a first report on your own database and files. You need
Docker with the compose plugin; Sahifa runs as four containers (web, api, worker, its own
Postgres). It only ever reads your sources.

The CI job `quickstart` (spec 021) follows these steps on a fresh machine for every change.

## 1. Download

```bash
mkdir -p ~/sahifa && cd ~/sahifa
base=https://raw.githubusercontent.com/Sira-Labs/Sahifa/main/deploy
curl -fsSL "$base/compose.yaml" -o compose.yaml
curl -fsSL "$base/.env.example" -o .env
curl -fsSL "$base/compose.override.example.yaml" -o compose.override.yaml
```

### Which version

`SAHIFA_TAG` in `.env` names the images to run. The example file says `latest`, which is
whatever was built last and changes under you with the next `pull`. For an install that should
stay as it is, set one of:

| `SAHIFA_TAG` | What it is |
|---|---|
| a version, for example `0.1.0` | a release; the list is on the project's *Releases* page on GitHub |
| `sha-<7 characters>`, for example `sha-edcf171` | the build of one commit on `main`; it never moves |

The footer of every page shows what runs: `Sahifa 0.1.0 (edcf171) · schema 0014`. The seven
characters in brackets are the commit, so `sha-edcf171` is that exact build. Say them when you
report a problem.

## 2. A password at the edge

Without Keycloak, the web container asks for a password on every page and API call. Make a
hash of the password you want:

```bash
docker compose run --rm --no-deps web caddy hash-password
```

In `.env`, set:

```bash
POSTGRES_PASSWORD=<output of: openssl rand -hex 24>
SAHIFA_AUTH_MODE=proxy
SAHIFA_ACCESS_GATE=basic-auth-at-proxy
SAHIFA_EDGE_AUTH=basic
SAHIFA_BASIC_AUTH_USER=me
SAHIFA_BASIC_AUTH_HASH='<the hash, in single quotes>'
```

Everyone who knows the password sees everything; for several people with their own
accounts and roles, use sign-in through Keycloak instead (`caprover.md`, section 4a).

## 3. Your sources

**A database.** Give Sahifa a read-only login (`docs/guides/read-only-login.md`) and add one
line per database to `.env`:

```bash
SAHIFA_CONN_SHOP=postgresql://sahifa_reader:<password>@<host>:5432/<db>?schemas=public
```

A database on the same machine is reached as `host.docker.internal`. The override file you
downloaded declares that name for the api and the worker.

**A folder of files** (CSV, TSV, Parquet, JSON). Put it, or a link to it, next to
`compose.yaml` as `exports/`, or change the path in `compose.override.yaml`. Keep the `:ro`:
Sahifa gets read-only access. Then add to `.env`:

```bash
SAHIFA_CONN_EXPORTS=/sources/exports
```

**Files on S3, an Iceberg table or a Delta table.** Name where the data is; the keys go into variables of
their own, never into the source:

```bash
SAHIFA_CONN_LAKE=s3://my-bucket/exports/?credentials=LAKE&region=eu-central-1
SAHIFA_CONN_ORDERS=iceberg:s3://my-bucket/warehouse/shop/orders?credentials=LAKE&region=eu-central-1
SAHIFA_CONN_EVENTS=delta:s3://my-bucket/warehouse/shop/events?credentials=LAKE&region=eu-central-1
LAKE_ACCESS_KEY_ID=<key id>
LAKE_SECRET_ACCESS_KEY=<secret key>
```

A location that ends in `/` reads every CSV, Parquet and JSON object directly under it, a
pattern such as `s3://my-bucket/exports/*.parquet` the objects it matches, `iceberg:` and
`delta:` one table each. For MinIO or another S3-compatible store add `&endpoint=http://minio:9000`. Give the
key a policy that allows `s3:GetObject` and `s3:ListBucket` on that location and nothing
else; for an Iceberg table that is wherever its metadata and data files lie. Its data
files can be outside the table's folder but must be in the same bucket; where the metadata is
not in the folder's `metadata/`, name the metadata file
(`iceberg:s3://my-bucket/path/<file>.metadata.json?credentials=LAKE&region=eu-central-1`). A
named metadata file is read as it is: later versions of the table are not picked up until the
source names the new file. Name the folder wherever you can, and Sahifa reads the newest. A
Delta table is always named by its folder and read at its newest version; its key needs that
folder only. The `LAKE_*` lines go into `.env` like the others. Details:
`docs/specs/032-s3-and-iceberg.md` and `docs/specs/057-delta-tables.md`.

Each `SAHIFA_CONN_<NAME>` becomes a connection named `<name>` in lower case.

## 4. Start

```bash
docker compose up -d
docker compose ps        # web, api, worker and db up; web-volume exited 0
```

Open `http://localhost` (or the server's address) and enter the password.

The start page offers **Try the demo data**: one click scans a made-up web shop with faults
put in on purpose, so you see a report before you connect anything of your own.

## 5. Check the logins, then scan

- *Connections* → **Test** on each connection. It shows the number of tables or files it
  sees and what the login may do:
  - "Read-only login" is what you want;
  - "This login could write" names the tables or the folder and says what to revoke. Scans
    still run read-only, but fix the login.
- *New scan* → pick the connection → **Start scan**. The report opens when it is done.

## Next

- Scheduled scans: on the connection, *Schedule*.
- TLS and a domain: set `SAHIFA_DOMAIN`, with ports 80 and 443 reachable (`README.md`).
- Something wrong: `docker compose logs api worker`, and the troubleshooting table in
  `caprover.md`, which applies to compose as well.

## Updating, and going back

1. Take a backup (`docs/guides/backup-and-restore.md`); it is a few lines.
2. Set `SAHIFA_TAG` in `.env` to the new version or `sha-` tag.
3. `docker compose pull && docker compose up -d`. The API brings the database to its version
   when it starts; the worker waits for it.

An older image does not start on a database a newer one has changed (`db.schema_mismatch` in
the API's log). To go back, restore the backup from step 1 with the old `SAHIFA_TAG`.

## When someone sees an error

An error Sahifa did not expect shows a **Reference** on the page, for example
`Reference: 3f2a9c0d4b7e4c1f9a6d5e8b7c2a1f04`. Every answer of the API carries it as the header
`X-Request-ID`. The API's log has the error under it, with the request and the stack trace:

```bash
docker compose logs api | grep 3f2a9c0d4b7e4c1f9a6d5e8b7c2a1f04
```

The line with `"event": "api.error"` is the one to read. A scan that failed says why on its
own page; its lines in the worker's log carry the scan's id.

## Backups, your data, feedback

- Back up the database daily and before every update: `docs/guides/backup-and-restore.md`.
- What Sahifa reads, keeps and deletes: `docs/guides/your-data.md`.
- What does not work, or what you miss: the *Feedback* link in the footer opens the project's
  issues on GitHub. Add the version line from the footer and, for an error, its reference;
  leave out data, host names and passwords.

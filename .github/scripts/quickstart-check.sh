#!/usr/bin/env bash
# Follow deploy/quickstart.md on a fresh machine (CI job `quickstart`, spec 021).
#
#   quickstart-check.sh <api image> <web image>
#
# Downloads nothing: it copies the files the quick start downloads from this checkout, fills
# .env the way the quick start says, mounts the faulty shop's files read-only, adds a Postgres
# source with a read-only and a writing login, starts the bundle behind the password gate,
# runs check_api.py against it, and then backs the database up and restores it the way
# docs/guides/backup-and-restore.md says (spec 023).
set -euo pipefail

api_image=${1:?usage: quickstart-check.sh <api image> <web image>}
web_image=${2:?usage: quickstart-check.sh <api image> <web image>}
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
work=$(mktemp -d)
cd "$work"

# Step 1: the three files of the quick start.
cp "$repo/deploy/compose.yaml" compose.yaml
cp "$repo/deploy/.env.example" .env
cp "$repo/deploy/compose.override.example.yaml" compose.override.yaml
compose=(docker compose -p sahifa-quickstart -f compose.yaml -f compose.override.yaml -f "$here/quickstart/source.yaml")

# What listens on the TCP ports the bundle publishes (80, 443), one line per socket; empty
# when both are free. With sudo the lines name the process, which a plain user may not see.
listeners() {
  local ss=(ss)
  sudo -n true 2>/dev/null && ss=(sudo -n ss)
  # The local address (0.0.0.0:443, [::]:80) is column 4 of `ss`, or column 5 when it prints
  # the protocol first.
  "${ss[@]}" -H -lntp 2>/dev/null | awk '$4 ~ /:(80|443)$/ || $5 ~ /:(80|443)$/' || true
}

# A hosted runner sometimes still holds port 443 when the job starts, and Docker then refuses
# to start `web` ("address already in use"). Wait for the ports and name the holder, so a
# start that still fails says why.
wait_for_ports() {
  local held
  for _ in $(seq 60); do
    held=$(listeners)
    [[ -z $held ]] && return 0
    sleep 2
  done
  # Once more after the last sleep, so a port freed during it still counts.
  held=$(listeners)
  [[ -z $held ]] && return 0
  echo "quickstart: FAIL, ports 80 and 443 are not free after two minutes:" >&2
  echo "$held" >&2
  return 1
}

cleanup() {
  local status=$?
  if ((status != 0)); then
    "${compose[@]}" logs --no-color --tail 80 api worker web source >&2 || true
    echo "quickstart: listeners on ports 80 and 443 at the failure:" >&2
    listeners >&2
  fi
  "${compose[@]}" down -v >/dev/null 2>&1 || true
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

# Set KEY=value in .env: replace the line when it is there, else append it.
setenv() {
  python3 - "$1" "$2" <<'PY'
import re, sys
key, value = sys.argv[1], sys.argv[2]
text = open(".env").read()
line = f"{key}={value}"
# The variable's own line first, else a commented example of it, else a new line.
for pattern in (rf"^{re.escape(key)}=.*$", rf"^# ?{re.escape(key)}=\S*$"):
    text, n = re.subn(pattern, lambda m: line, text, count=1, flags=re.M)
    if n:
        break
open(".env", "w").write(text if n else text.rstrip("\n") + f"\n{line}\n")
PY
}

password=$(openssl rand -hex 12)
owner_password=$(openssl rand -hex 16)
reader_password=$(openssl rand -hex 16)
writer_password=$(openssl rand -hex 16)
hash=$(docker run --rm --entrypoint caddy "$web_image" hash-password --plaintext "$password")

# Step 2: the password at the edge. Step 3: the sources.
setenv SAHIFA_API_IMAGE "$api_image"
setenv SAHIFA_WEB_IMAGE "$web_image"
setenv POSTGRES_PASSWORD "$(openssl rand -hex 24)"
setenv SAHIFA_AUTH_MODE proxy
setenv SAHIFA_ACCESS_GATE basic-auth-at-proxy
setenv SAHIFA_EDGE_AUTH basic
setenv SAHIFA_BASIC_AUTH_USER me
setenv SAHIFA_BASIC_AUTH_HASH "'$hash'"
setenv SAHIFA_CONN_READER "postgresql://sahifa_reader:$reader_password@source:5432/shop?schemas=public"
setenv SAHIFA_CONN_WRITER "postgresql://writer:$writer_password@source:5432/shop?schemas=public"
setenv SAHIFA_CONN_EXPORTS /sources/exports
setenv SOURCE_OWNER_PASSWORD "$owner_password"

# The folder the quick start mounts read-only, with the faulty shop in it, written by the
# image's own user (10001) into a folder it may write; the files come out world-readable.
mkdir exports
chmod 777 exports
"${compose[@]}" run --rm --no-deps -v "$work/exports:/out" api python -m sahifa_core.cli synth /out --rows 2000 >/dev/null

# The source database: the shop, a read-only login and a writing one.
"${compose[@]}" up -d --wait source
"${compose[@]}" run --rm --no-deps -v "$here/quickstart/load_shop.py:/tmp/load_shop.py:ro" api \
  python /tmp/load_shop.py /sources/exports "postgresql://owner:$owner_password@source:5432/shop"
"${compose[@]}" exec -T source psql -q -U owner -d shop -v ON_ERROR_STOP=1 \
  -v reader_password="$reader_password" -v writer_password="$writer_password" < "$here/quickstart/grants.sql"

# Step 4: start.
held=$(listeners)
if [[ -n $held ]]; then
  echo "quickstart: ports 80 or 443 are in use before the start, waiting:" >&2
  echo "$held" >&2
fi
wait_for_ports
"${compose[@]}" up -d
for _ in $(seq 90); do
  code=$(curl -s -o /dev/null -w '%{http_code}' -u "me:$password" http://localhost/api/version || true)
  [[ $code == 200 ]] && break
  sleep 2
done
[[ $code == 200 ]] || { echo "quickstart: FAIL, the bundle did not answer through the gate ($code)" >&2; exit 1; }
echo "quickstart: the bundle answers through the gate"

# Step 5: test the logins and scan.
python3 "$here/quickstart/check_api.py" http://localhost me "$password"

# docs/guides/backup-and-restore.md (spec 023): back up, restore, and the scans are still there.
scans() {
  curl -fsS -u "me:$password" "http://localhost/api/scans?limit=100" |
    python3 -c 'import json, sys; print(" ".join(sorted(s["id"] + ":" + s["status"] for s in json.load(sys.stdin)["items"])))'
}
before=$(scans)
[[ -n $before ]] || { echo "quickstart: FAIL, no scans to back up" >&2; exit 1; }
"${compose[@]}" exec -T db pg_dump -U sahifa -d sahifa --format=custom > sahifa.dump.part
mv sahifa.dump.part sahifa.dump
"${compose[@]}" exec -T db pg_restore --list < sahifa.dump > /dev/null
"${compose[@]}" stop api worker
"${compose[@]}" exec -T db dropdb -U sahifa --force --if-exists sahifa
"${compose[@]}" exec -T db createdb -U sahifa sahifa
"${compose[@]}" exec -T db pg_restore -U sahifa -d sahifa --no-owner --exit-on-error < sahifa.dump
"${compose[@]}" up -d --wait api worker
for _ in $(seq 30); do
  after=$(scans 2>/dev/null || true)
  [[ $after == "$before" ]] && break
  sleep 2
done
[[ $after == "$before" ]] || { echo "quickstart: FAIL, the scans after the restore differ from before" >&2; exit 1; }
echo "quickstart: backup and restore keep the scans"

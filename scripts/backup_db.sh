#!/usr/bin/env bash
# Local copy of production Postgres. The Hobby plan has no Railway backups
# (schedules and manual backups are Pro only), so this is the backup.
#
# Needs: the railway CLI logged in and linked to this project, an SSH key
# registered with Railway (`railway ssh keys add`; Postgres has no public
# proxy, so the tunnel goes over SSH), and pg_dump of the server's major
# version (`brew install postgresql@17`).
#
#   scripts/backup_db.sh [dir]      # default ~/Backups/launchpad
#
# The dump holds resumes and match data: it is written owner-only (0600 in a
# 0700 folder), and the database URL is never printed.
set -euo pipefail

DIR="${1:-$HOME/Backups/launchpad}"
PORT="${BACKUP_TUNNEL_PORT:-55433}"
PG_BIN="${PG_BIN:-/opt/homebrew/opt/postgresql@17/bin}"
OUT="$DIR/launchpad-$(date +%Y-%m-%d-%H%M).dump"

mkdir -p "$DIR"
chmod 700 "$DIR"
umask 077

railway connect Postgres --tunnel-only -P "$PORT" >/dev/null 2>&1 &
TUNNEL=$!
trap 'kill "$TUNNEL" 2>/dev/null || true' EXIT
for _ in $(seq 1 45); do
    nc -z localhost "$PORT" 2>/dev/null && break
    if ! kill -0 "$TUNNEL" 2>/dev/null; then
        echo "Tunnel failed. Run 'railway connect Postgres --tunnel-only' to see why." >&2
        exit 1
    fi
    sleep 2
done
nc -z localhost "$PORT" 2>/dev/null || { echo "Tunnel timed out." >&2; exit 1; }

URL="$(railway variable list --kv --service Postgres 2>/dev/null \
    | grep '^DATABASE_URL=' | cut -d= -f2- | sed -E "s#@[^/]+/#@localhost:$PORT/#")"
[ -n "$URL" ] || { echo "No DATABASE_URL on the Postgres service." >&2; exit 1; }

"$PG_BIN/pg_dump" --format=custom --no-owner --file "$OUT" "$URL"

# Check the dump: every live table is in it with the same row count. COPY text
# escapes newlines inside values, so each data line is one row.
live="$("$PG_BIN/psql" "$URL" -Atc "
    select table_name from information_schema.tables
    where table_schema = 'public' and table_type = 'BASE TABLE' order by 1" \
    | while read -r t; do
        echo "$t $("$PG_BIN/psql" "$URL" -Atc "select count(*) from public.\"$t\"")"
    done)"
dumped="$("$PG_BIN/pg_restore" --data-only --file - "$OUT" | awk '
    /^COPY public\./ { t = $2; sub(/^public\./, "", t); gsub(/"/, "", t); n = 0; on = 1; next }
    /^\\\.$/        { if (on) print t, n; on = 0; next }
    on              { n++ }' | sort)"

if ! diff <(echo "$live" | sort) <(echo "$dumped") >/dev/null; then
    echo "Row counts differ between production and the dump (a run may have written meanwhile):" >&2
    diff <(echo "$live" | sort) <(echo "$dumped") >&2 || true
    exit 1
fi

echo "Saved $OUT ($(du -h "$OUT" | cut -f1), $(echo "$live" | wc -l | tr -d ' ') tables, row counts match)"
echo "$live" | sort -k2 -nr | head -8 | sed 's/^/  /'

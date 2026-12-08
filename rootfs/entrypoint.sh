#!/bin/bash
# First-run / every-run setup for the all-in-one image, then hand over to
# supervisord. Postgres only listens on 127.0.0.1 inside the container.
set -euo pipefail

: "${ENCRYPTION_KEY:?ENCRYPTION_KEY must be set (it encrypts your Tesla API tokens; keep a copy of it)}"
: "${DATABASE_USER:=teslamate}"
: "${DATABASE_NAME:=teslamate}"
: "${DATABASE_PASS:=teslamate}"
: "${PGDATA:?PGDATA is not set}"
export DATABASE_USER DATABASE_NAME DATABASE_PASS

# These names are interpolated into SQL, so keep them boring.
for v in DATABASE_USER DATABASE_NAME; do
    if ! [[ "${!v}" =~ ^[A-Za-z0-9_]+$ ]]; then
        echo "ERROR: $v may only contain letters, digits and underscores." >&2
        exit 1
    fi
done

PG_MAJOR_IMAGE="$(postgres --version | sed -E 's/^postgres \(PostgreSQL\) ([0-9]+).*/\1/')"

mkdir -p "$PGDATA" /var/run/postgresql
chown postgres:postgres /var/run/postgresql
chown -R grafana:grafana /var/lib/grafana /var/log/grafana
chown postgres:postgres "$(dirname "$PGDATA")" "$PGDATA"
chmod 700 "$PGDATA"

run_pg() { gosu postgres "$@"; }

if [ ! -s "$PGDATA/PG_VERSION" ]; then
    echo "[aio] Initialising a new PostgreSQL $PG_MAJOR_IMAGE cluster in $PGDATA"
    run_pg initdb -D "$PGDATA" --username=postgres --auth-local=trust --auth-host=scram-sha-256 >/dev/null
else
    DATA_MAJOR="$(cat "$PGDATA/PG_VERSION")"
    if [ "$DATA_MAJOR" != "$PG_MAJOR_IMAGE" ]; then
        echo "ERROR: the database folder holds PostgreSQL $DATA_MAJOR data but this image runs $PG_MAJOR_IMAGE." >&2
        echo "Rebuild with --build-arg POSTGRES_TAG=$DATA_MAJOR-trixie, or dump and restore the data first." >&2
        exit 1
    fi
fi

# Start a private, socket-only server to make sure the role, password and
# database exist. Doing this on every start means changing DATABASE_PASS in
# the template simply works.
echo "[aio] Preparing database role and database"
run_pg pg_ctl -D "$PGDATA" -o "-c listen_addresses='' -c unix_socket_directories=/var/run/postgresql" -w -t 120 start >/dev/null
PSQL=(gosu postgres psql -h /var/run/postgresql -U postgres -d postgres -v ON_ERROR_STOP=1 -qtA)

if [ "$("${PSQL[@]}" -c "SELECT 1 FROM pg_roles WHERE rolname = '$DATABASE_USER'")" != "1" ]; then
    "${PSQL[@]}" -c "CREATE ROLE \"$DATABASE_USER\" LOGIN SUPERUSER"
fi
# TeslaMate's migrations create extensions (cube, earthdistance), so the role is a superuser.
"${PSQL[@]}" -v pw="$DATABASE_PASS" <<SQL
ALTER ROLE "$DATABASE_USER" WITH LOGIN SUPERUSER PASSWORD :'pw';
SQL
if [ "$("${PSQL[@]}" -c "SELECT 1 FROM pg_database WHERE datname = '$DATABASE_NAME'")" != "1" ]; then
    "${PSQL[@]}" -c "CREATE DATABASE \"$DATABASE_NAME\" OWNER \"$DATABASE_USER\""
fi

run_pg pg_ctl -D "$PGDATA" -m fast -w -t 120 stop >/dev/null

echo "[aio] Starting PostgreSQL, TeslaMate (:4000) and Grafana (:3000)"
exec /usr/bin/supervisord -n -c /etc/supervisord.conf

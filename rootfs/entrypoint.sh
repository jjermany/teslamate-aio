#!/bin/bash
# First-run / every-run setup for the all-in-one image, then hand over to
# supervisord. Postgres only listens on 127.0.0.1 inside the container.
#
# Database folder layout (as in the official postgres:18+ images): the host
# folder is mounted at /var/lib/postgresql and each major version keeps its
# data in <major>/docker. When the image moves to a new major version, the
# data of the previous one is upgraded with pg_upgrade into a new folder; the
# old folder is deleted only after the upgraded database has started and been
# checked, and is left untouched if anything fails.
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
PG_ROOT="$(dirname "$(dirname "$PGDATA")")"   # /var/lib/postgresql
NEW_BIN="/usr/lib/postgresql/$PG_MAJOR_IMAGE/bin"
SOCK=/var/run/postgresql
UPGRADE_MARKER=.aio_upgraded_from

log() { echo "[aio] $*"; }
die() { echo "ERROR: $*" >&2; exit 1; }
run_pg() { gosu postgres "$@"; }
# Socket-only server options, so nothing can connect during maintenance.
PRIVATE_OPTS="-c listen_addresses='' -c unix_socket_directories=$SOCK"

mkdir -p "$SOCK" "$PG_ROOT"
chown postgres:postgres "$SOCK" "$PG_ROOT"
chown -R grafana:grafana /var/lib/grafana /var/log/grafana

# --------------------------------------------------------------------------
# Major version upgrade
# --------------------------------------------------------------------------

# Prints the data folders of other major versions found under PG_ROOT.
other_clusters() {
    local d
    for d in "$PG_ROOT"/*/docker; do
        [ -s "$d/PG_VERSION" ] && [ "$d" != "$PGDATA" ] && echo "$d"
    done
    # Layouts of postgres images before 18 (data directly in the mount, or
    # in a data/ subfolder): recognised so they are never mistaken for an
    # empty folder, but not upgraded automatically.
    for d in "$PG_ROOT" "$PG_ROOT/data"; do
        [ -s "$d/PG_VERSION" ] && echo "$d"
    done
    return 0
}

# Runs in a subshell with set -e: any failing command aborts the upgrade, and
# the caller cleans up. Arguments: old data folder, old major version.
upgrade_steps() {
    local old_dir="$1" old_major="$2"
    local old_bin="/usr/lib/postgresql/$old_major/bin"
    local work="$PG_ROOT/$PG_MAJOR_IMAGE" new_tmp="$PGDATA.upgrading"
    local q=(-h "$SOCK" -U postgres -d postgres -v ON_ERROR_STOP=1 -qtA)

    mkdir -p "$work"
    chown postgres:postgres "$work"
    rm -rf "$new_tmp"
    rmdir "$PGDATA" 2>/dev/null || true
    if [ -e "$PGDATA" ]; then
        echo "ERROR: $PGDATA exists but holds no database. Move it out of the way, then restart." >&2
        return 1
    fi

    # Enough room for a full copy, plus 10% headroom?
    local need avail
    need=$(du -sk "$old_dir" | awk '{print $1}')
    avail=$(df -Pk "$PG_ROOT" | awk 'NR==2 {print $4}')
    if [ "$avail" -lt $((need + need / 10)) ]; then
        echo "ERROR: the upgrade needs about $((need / 1024)) MB free next to the database, only $((avail / 1024)) MB available." >&2
        return 1
    fi

    # Start the old server once: this replays the log after an unclean stop
    # (pg_upgrade requires a clean shutdown) and reads its settings.
    log "Checking the PostgreSQL $old_major database"
    run_pg "$old_bin/pg_ctl" -D "$old_dir" -o "$PRIVATE_OPTS" -w -t 600 start >/dev/null
    local enc collate ctype provider locale old_dbs
    IFS='|' read -r enc collate ctype provider locale < <(run_pg "$old_bin/psql" "${q[@]}" -c \
        "SELECT pg_encoding_to_char(encoding), datcollate, datctype, datlocprovider, coalesce(datlocale, '') FROM pg_database WHERE datname = 'template1'")
    old_dbs=$(run_pg "$old_bin/psql" "${q[@]}" -c "SELECT datname FROM pg_database ORDER BY 1")
    run_pg "$old_bin/pg_ctl" -D "$old_dir" -m fast -w -t 600 stop >/dev/null

    # The new cluster must match the old one's encoding, locale and checksums.
    local init_opts=(--username=postgres --auth-local=trust --auth-host=scram-sha-256
        "--encoding=$enc" "--lc-collate=$collate" "--lc-ctype=$ctype")
    case "$provider" in
        c) init_opts+=(--locale-provider=libc) ;;
        i) init_opts+=(--locale-provider=icu "--icu-locale=$locale") ;;
        b) init_opts+=(--locale-provider=builtin "--builtin-locale=$locale") ;;
        *) echo "ERROR: unknown locale provider '$provider'" >&2; return 1 ;;
    esac
    if [ "$("$old_bin/pg_controldata" "$old_dir" | awk -F: '/Data page checksum version/ {gsub(/ /, "", $2); print $2}')" = 0 ]; then
        init_opts+=(--no-data-checksums)
    else
        init_opts+=(--data-checksums)
    fi
    mkdir -p "$new_tmp"
    chown postgres:postgres "$new_tmp"
    chmod 700 "$new_tmp"
    run_pg "$NEW_BIN/initdb" -D "$new_tmp" "${init_opts[@]}" >/dev/null

    # --copy leaves the old folder fully usable until we delete it.
    log "Upgrading PostgreSQL $old_major -> $PG_MAJOR_IMAGE (copying $((need / 1024)) MB, this can take a few minutes)"
    (cd "$work" && run_pg "$NEW_BIN/pg_upgrade" \
        --old-bindir="$old_bin" --new-bindir="$NEW_BIN" \
        --old-datadir="$old_dir" --new-datadir="$new_tmp" \
        --username=postgres --socketdir="$SOCK" --copy)

    # Start the upgraded server, finish the upgrade and check it, all before
    # it is moved into place: the final rename is the point of no return.
    log "Checking the upgraded database"
    run_pg "$NEW_BIN/pg_ctl" -D "$new_tmp" -o "$PRIVATE_OPTS" -w -t 600 start >/dev/null
    if [ -f "$work/update_extensions.sql" ]; then
        run_pg "$NEW_BIN/psql" "${q[@]}" -f "$work/update_extensions.sql"
    fi
    run_pg "$NEW_BIN/vacuumdb" -h "$SOCK" -U postgres --all --analyze-in-stages --missing-stats-only -q
    local new_dbs
    new_dbs=$(run_pg "$NEW_BIN/psql" "${q[@]}" -c "SELECT datname FROM pg_database ORDER BY 1")
    if [ "$new_dbs" != "$old_dbs" ]; then
        echo "ERROR: databases differ after the upgrade (before: $old_dbs; after: $new_dbs)" >&2
        return 1
    fi
    if grep -qx "$DATABASE_NAME" <<<"$new_dbs"; then
        run_pg "$NEW_BIN/psql" -h "$SOCK" -U postgres -d "$DATABASE_NAME" -v ON_ERROR_STOP=1 -qtA \
            -c "SELECT count(*) FROM pg_class" >/dev/null
    fi
    run_pg "$NEW_BIN/pg_ctl" -D "$new_tmp" -m fast -w -t 600 stop >/dev/null
    rm -f "$work/update_extensions.sql" "$work/delete_old_cluster.sh"
    # Remember which folder to delete, so a start interrupted after the
    # rename below still finishes the cleanup next time.
    echo "$old_dir" > "$new_tmp/$UPGRADE_MARKER"
    mv -T "$new_tmp" "$PGDATA"
}

# Deletes the old version's folder recorded by a completed upgrade.
finish_upgrade_cleanup() {
    local old_dir
    [ -f "$PGDATA/$UPGRADE_MARKER" ] || return 0
    old_dir="$(cat "$PGDATA/$UPGRADE_MARKER")"
    # Only ever an older version's folder in the standard layout.
    if [[ "$old_dir" =~ ^"$PG_ROOT"/([0-9]+)/docker$ ]] && [ "${BASH_REMATCH[1]}" -lt "$PG_MAJOR_IMAGE" ] \
        && [ "$(cat "$PGDATA/PG_VERSION")" = "$PG_MAJOR_IMAGE" ]; then
        rm -rf "$old_dir"
        rmdir "$(dirname "$old_dir")" 2>/dev/null || true
        log "Removed the old database folder $old_dir"
    fi
    rm -f "$PGDATA/$UPGRADE_MARKER"
}

# Called when upgrade_steps failed: stop any server it left running and put
# everything back as it was, keeping pg_upgrade's logs for diagnosis.
undo_upgrade() {
    local old_dir="$1" old_major="$2"
    local d bin new_tmp="$PGDATA.upgrading" logs
    for d in "$old_dir" "$new_tmp"; do
        [ -f "$d/postmaster.pid" ] || continue
        bin="$NEW_BIN"; [ "$d" = "$old_dir" ] && bin="/usr/lib/postgresql/$old_major/bin"
        run_pg "$bin/pg_ctl" -D "$d" -m fast -w -t 120 stop >/dev/null 2>&1 || true
    done
    if [ -d "$new_tmp/pg_upgrade_output.d" ]; then
        logs="$PG_ROOT/pg_upgrade_logs_$(date +%Y%m%d_%H%M%S)"
        mv "$new_tmp/pg_upgrade_output.d" "$logs" && echo "pg_upgrade logs kept in $logs" >&2
    fi
    # The upgrade never reached its final rename, so PGDATA was not created
    # and the old folder is exactly as it was.
    rm -rf "$new_tmp"
    return 0
}

upgrade_cluster() {
    local old_dir="$1" old_major="$2"
    local rc=0
    set +e
    ( set -e; upgrade_steps "$old_dir" "$old_major" )
    rc=$?
    set -e
    if [ "$rc" -ne 0 ]; then
        undo_upgrade "$old_dir" "$old_major"
        die "the upgrade from PostgreSQL $old_major failed; nothing was changed in $old_dir. Fix the cause shown above and restart the container."
    fi
    if [ "$(cat "$PGDATA/PG_VERSION" 2>/dev/null)" != "$PG_MAJOR_IMAGE" ]; then
        die "the upgraded database is not where expected ($PGDATA); $old_dir was left untouched."
    fi
    log "Upgrade to PostgreSQL $PG_MAJOR_IMAGE complete"
    # The upgraded database works: remove the old version's folder.
    finish_upgrade_cleanup
}

if [ ! -s "$PGDATA/PG_VERSION" ]; then
    # An interrupted upgrade leaves only this behind (the old data is intact).
    rm -rf "$PGDATA.upgrading"
    mapfile -t others < <(other_clusters)
    if [ "${#others[@]}" -gt 1 ]; then
        die "found several database folders (${others[*]}). Keep only the one to use, then restart."
    elif [ "${#others[@]}" -eq 1 ]; then
        old_dir="${others[0]}"
        old_major="$(cat "$old_dir/PG_VERSION")"
        if [ "$old_major" -gt "$PG_MAJOR_IMAGE" ] 2>/dev/null; then
            die "$old_dir holds PostgreSQL $old_major data, newer than this image's PostgreSQL $PG_MAJOR_IMAGE. Use a newer image."
        elif [ "$old_dir" != "$PG_ROOT/$old_major/docker" ] || [ ! -x "/usr/lib/postgresql/$old_major/bin/pg_upgrade" ]; then
            die "$old_dir holds PostgreSQL $old_major data, which this image cannot upgrade automatically (it upgrades from PostgreSQL $((PG_MAJOR_IMAGE - 1)) in $PG_ROOT/$((PG_MAJOR_IMAGE - 1))/docker). Back up with pg_dump and restore into an empty folder instead."
        fi
        upgrade_cluster "$old_dir" "$old_major"
    else
        log "Initialising a new PostgreSQL $PG_MAJOR_IMAGE cluster in $PGDATA"
        mkdir -p "$PGDATA"
        chown postgres:postgres "$(dirname "$PGDATA")" "$PGDATA"
        chmod 700 "$PGDATA"
        run_pg initdb -D "$PGDATA" --username=postgres --auth-local=trust --auth-host=scram-sha-256 >/dev/null
    fi
else
    finish_upgrade_cleanup
    stale=$(other_clusters | tr '\n' ' ')
    [ -n "$stale" ] && log "Note: other database folders found ($stale); they are not used and can be deleted."
fi

chown postgres:postgres "$(dirname "$PGDATA")" "$PGDATA"
chmod 700 "$PGDATA"

# --------------------------------------------------------------------------
# Role and database
# --------------------------------------------------------------------------

# Start a private, socket-only server to make sure the role, password and
# database exist. Doing this on every start means changing DATABASE_PASS in
# the template simply works.
log "Preparing database role and database"
run_pg pg_ctl -D "$PGDATA" -o "$PRIVATE_OPTS" -w -t 600 start >/dev/null
PSQL=(gosu postgres psql -h "$SOCK" -U postgres -d postgres -v ON_ERROR_STOP=1 -qtA)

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

run_pg pg_ctl -D "$PGDATA" -m fast -w -t 600 stop >/dev/null

# --------------------------------------------------------------------------
# MQTT broker
# --------------------------------------------------------------------------

# Without a login the broker only listens inside the container (TeslaMate ->
# TeslaMateApi). With MQTT_USERNAME and MQTT_PASSWORD set it also accepts
# clients from the network on port 1883, for example HedgieMate's notifier,
# and every client must log in. TeslaMate and TeslaMateApi read the same two
# variables, so they log in with them too.
MQTT_CONF_DIR=/run/aio
mkdir -p "$MQTT_CONF_DIR"
if [ -n "${MQTT_USERNAME:-}" ] || [ -n "${MQTT_PASSWORD:-}" ]; then
    [ -n "${MQTT_USERNAME:-}" ] && [ -n "${MQTT_PASSWORD:-}" ] \
        || die "set both MQTT_USERNAME and MQTT_PASSWORD to open MQTT to the network, or neither."
    [[ "$MQTT_USERNAME" != *:* ]] || die "MQTT_USERNAME may not contain ':'."
    rm -f "$MQTT_CONF_DIR/mosquitto.passwd"
    mosquitto_passwd -b -c "$MQTT_CONF_DIR/mosquitto.passwd" "$MQTT_USERNAME" "$MQTT_PASSWORD" 2>/dev/null
    chown mosquitto:mosquitto "$MQTT_CONF_DIR/mosquitto.passwd"
    chmod 600 "$MQTT_CONF_DIR/mosquitto.passwd"
    MQTT_LISTENER="listener 1883
allow_anonymous false
password_file $MQTT_CONF_DIR/mosquitto.passwd"
    MQTT_NOTE="MQTT on :1883 (login required)"
else
    MQTT_LISTENER="listener 1883 127.0.0.1
allow_anonymous true"
    MQTT_NOTE="MQTT internal only"
fi
cat > "$MQTT_CONF_DIR/mosquitto.conf" <<EOF
# Written by the entrypoint on every start.
$MQTT_LISTENER
persistence false
log_dest stdout
log_type error
log_type warning
EOF
chmod 644 "$MQTT_CONF_DIR/mosquitto.conf"

log "Starting PostgreSQL, TeslaMate (:4000), Grafana (:3000), TeslaMateApi (:8080), $MQTT_NOTE"
exec /usr/bin/supervisord -n -c /etc/supervisord.conf

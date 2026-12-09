#!/bin/sh
# Dedicated local PostgreSQL cluster. No service installation or TCP listener.
set -eu
: "${GIZMO_PG_HOME:?Set GIZMO_PG_HOME to a new private runtime directory}"
PG_BIN=${PG_BIN:-}
INITDB=${PG_BIN:+$PG_BIN/}initdb
PG_CTL=${PG_BIN:+$PG_BIN/}pg_ctl
PSQL=${PG_BIN:+$PG_BIN/}psql
CREATEDB=${PG_BIN:+$PG_BIN/}createdb
PG_ISREADY=${PG_BIN:+$PG_BIN/}pg_isready
PGDATA="$GIZMO_PG_HOME/pgdata"
PGSOCKET="$GIZMO_PG_HOME/socket"
PORT=${GIZMO_PG_PORT:-55439}
case "${1:-}" in
  init)
    if [ -e "$PGDATA" ]; then echo "Cluster already exists; refusing to overwrite." >&2; exit 1; fi
    umask 077
    mkdir -p "$GIZMO_PG_HOME" "$PGSOCKET"
    chmod 700 "$GIZMO_PG_HOME" "$PGSOCKET"
    "$INITDB" -D "$PGDATA" --auth-local=trust --auth-host=reject --encoding=UTF8 >/dev/null
    # Socket directory is private; only the local operator can connect.
    "$PG_CTL" -D "$PGDATA" -l "$GIZMO_PG_HOME/postgres.log" -o "-h '' -k '$PGSOCKET' -p $PORT -c unix_socket_permissions=0700" -w start
    "$PSQL" -X -v ON_ERROR_STOP=1 -h "$PGSOCKET" -p "$PORT" -d postgres -c 'CREATE ROLE gizmo_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE'
    "$CREATEDB" -h "$PGSOCKET" -p "$PORT" -O gizmo_runtime gizmo_local
    ;;
  start) "$PG_CTL" -D "$PGDATA" -l "$GIZMO_PG_HOME/postgres.log" -o "-h '' -k '$PGSOCKET' -p $PORT -c unix_socket_permissions=0700" -w start ;;
  stop) "$PG_CTL" -D "$PGDATA" -m fast -w stop ;;
  status) "$PG_CTL" -D "$PGDATA" status ;;
  health) "$PG_ISREADY" -h "$PGSOCKET" -p "$PORT" -d gizmo_local ;;
  *) echo "Usage: local-postgres.sh init|start|stop|status|health" >&2; exit 2 ;;
esac

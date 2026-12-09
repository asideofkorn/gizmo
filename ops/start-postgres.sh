#!/bin/sh
# Run the personal-local PostgreSQL cluster in the foreground under launchd.
# Lives under ~/.gizmo: macOS blocks background jobs from ~/Documents.
# launchd restarts it after a crash; a clean shutdown (pg_ctl stop) exits 0 and stays stopped.
set -eu
PG_BIN=/opt/homebrew/opt/postgresql@17/bin
CLUSTER="$HOME/.gizmo/local-postgres/runtime/pgdata"
SOCKET=/private/tmp/gizmo-pg-socket
# Homebrew PostgreSQL refuses to start without a valid locale in a launchd environment.
export LC_ALL=en_US.UTF-8 LANG=en_US.UTF-8
umask 077
# A reboot clears /private/tmp, including the socket folder.
mkdir -p "$SOCKET"
chmod 700 "$SOCKET"
exec "$PG_BIN/postgres" -D "$CLUSTER" \
  -c listen_addresses= \
  -c unix_socket_directories="$SOCKET" \
  -c unix_socket_permissions=0700 \
  -p 55439

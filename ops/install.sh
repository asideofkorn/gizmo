#!/bin/sh
# Install the personal-local launch agents for this laptop.
#   sh install.sh postgres   start PostgreSQL at login, under launchd (stops a manually started cluster first)
#   sh install.sh backup     nightly backup at 03:15
#   sh install.sh coordinator  Claude Code coordinator hourly, skipping when idle (needs workers/coordinator.json)
#   sh install.sh mcp        shared local Gizmo server plus the app relay in runtime/bin (DR-026)
#   sh install.sh deploy     deploy-on-merge: the deployer in runtime/bin and its 15-minute backstop check
#   sh install.sh review     adversarial review and auto-merge of agent-ready PRs, every 15 minutes
#   sh install.sh fixer      the fixer scheduler: open problems become agent-ready PRs, hourly
#   sh install.sh judge      the decision judge in shadow mode: predictions only, hourly
#   sh install.sh feature    the feature builder: owner-approved feature requests become held PRs, hourly
# Re-running replaces the installed scripts and reloads the agent.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
RUNTIME="$HOME/.gizmo/local-postgres/runtime"
BACKUPS="$HOME/.gizmo/local-postgres/backups"
WORKERS="$HOME/.gizmo/local-postgres/workers"
AGENTS="$HOME/Library/LaunchAgents"
PG_BIN=/opt/homebrew/opt/postgresql@17/bin
DOMAIN="gui/$(id -u)"
umask 077
mkdir -p "$RUNTIME/ops" "$BACKUPS" "$AGENTS"
chmod 700 "$RUNTIME/ops" "$BACKUPS"
cp "$HERE/start-postgres.sh" "$HERE/nightly-backup.sh" "$RUNTIME/ops/"
chmod 700 "$RUNTIME/ops/"*.sh

install_agent() {
  label=$1
  sed -e "s#__RUNTIME__#$RUNTIME#g" -e "s#__BACKUPS__#$BACKUPS#g" -e "s#__WORKERS__#$WORKERS#g" -e "s#__HOME__#$HOME#g" \
    "$HERE/$label.plist" > "$AGENTS/$label.plist"
  chmod 644 "$AGENTS/$label.plist"
  plutil -lint "$AGENTS/$label.plist" >/dev/null
  launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
  # bootout returns before launchd finishes unloading; an immediate bootstrap can fail with an
  # I/O error and leave the agent unloaded. Retry briefly rather than leave the service down.
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    launchctl bootstrap "$DOMAIN" "$AGENTS/$label.plist" 2>/dev/null && return 0
    sleep 1
  done
  echo "Could not load $label; run: launchctl bootstrap $DOMAIN $AGENTS/$label.plist" >&2
  return 1
}

case "${1:-}" in
  postgres)
    if "$PG_BIN/pg_ctl" -D "$RUNTIME/pgdata" status >/dev/null 2>&1 && ! launchctl print "$DOMAIN/local.gizmo.postgres" >/dev/null 2>&1; then
      "$PG_BIN/pg_ctl" -D "$RUNTIME/pgdata" -m fast -w stop
    fi
    install_agent local.gizmo.postgres
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      "$PG_BIN/pg_isready" -q -h /private/tmp/gizmo-pg-socket -p 55439 -d gizmo_candidate && { echo "PostgreSQL ready under launchd"; exit 0; }
      sleep 1
    done
    echo "PostgreSQL did not become ready; see $RUNTIME/postgres.log" >&2
    exit 1
    ;;
  backup)
    install_agent local.gizmo.backup
    echo "Nightly backup scheduled (03:15). Run now with: launchctl kickstart $DOMAIN/local.gizmo.backup"
    ;;
  coordinator)
    [ -f "$WORKERS/coordinator.json" ] || { echo "Missing $WORKERS/coordinator.json" >&2; exit 1; }
    "$RUNTIME/releases/current/venv/bin/python" "$RUNTIME/releases/current/tools/claude_coordinator.py" plan \
      --config "$WORKERS/coordinator.json" >/dev/null
    install_agent local.gizmo.coordinator
    echo "Coordinator scheduled hourly at :05 (skips when nothing changed). Run now with: launchctl kickstart $DOMAIN/local.gizmo.coordinator"
    ;;
  mcp)
    # The relay lives outside the release folders so the path the apps launch never changes. Deploys keep it
    # up to date (refresh_relay in tools/gizmo_deploy.py).
    RELAY_SRC="$RUNTIME/releases/current/venv/lib/python3.12/site-packages/gizmo_core/runtime/gizmo_relay.py"
    [ -f "$RELAY_SRC" ] || { echo "The current release has no gizmo_relay.py; deploy a release that includes the relay first" >&2; exit 1; }
    mkdir -p "$RUNTIME/bin"
    chmod 700 "$RUNTIME/bin"
    # Running relays restart themselves into a replaced file, so install it atomically (write beside, then
    # rename) and keep the previous copy for rollback.
    [ -f "$RUNTIME/bin/gizmo-relay.py" ] && cp -p "$RUNTIME/bin/gizmo-relay.py" "$RUNTIME/bin/gizmo-relay.py.prev"
    cp "$RELAY_SRC" "$RUNTIME/bin/gizmo-relay.py.new"
    chmod 700 "$RUNTIME/bin/gizmo-relay.py.new"
    mv -f "$RUNTIME/bin/gizmo-relay.py.new" "$RUNTIME/bin/gizmo-relay.py"
    install_agent local.gizmo.mcp
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
      [ -S "$HOME/.gizmo/local-postgres/run/core-write.sock" ] && { echo "Shared Gizmo server listening; relay at $RUNTIME/bin/gizmo-relay.py"; exit 0; }
      sleep 1
    done
    echo "The shared server did not start; see $RUNTIME/mcp.log" >&2
    exit 1
    ;;
  deploy)
    # Like the relay, the deployer lives outside the release folders, so a bad release can't break rollback.
    mkdir -p "$RUNTIME/bin" "$HOME/.gizmo/local-postgres/deploy"
    chmod 700 "$RUNTIME/bin" "$HOME/.gizmo/local-postgres/deploy"
    cp "$HERE/../tools/gizmo_deploy.py" "$RUNTIME/bin/gizmo-deploy.py.new"
    chmod 700 "$RUNTIME/bin/gizmo-deploy.py.new"
    mv -f "$RUNTIME/bin/gizmo-deploy.py.new" "$RUNTIME/bin/gizmo-deploy.py"
    install_agent local.gizmo.deploy
    echo "Deploy backstop checks every 15 minutes. Deploy now with: $RUNTIME/bin/gizmo-deploy.py deploy"
    ;;
  review)
    [ -f "$RUNTIME/releases/current/tools/gizmo_review.py" ] || { echo "Deploy a release that includes tools/gizmo_review.py first" >&2; exit 1; }
    mkdir -p "$HOME/.gizmo/local-postgres/review"
    chmod 700 "$HOME/.gizmo/local-postgres/review"
    install_agent local.gizmo.review
    echo "Review gate runs every 15 minutes. Stop it with: touch $HOME/.gizmo/local-postgres/automerge.disabled"
    ;;
  fixer)
    [ -f "$RUNTIME/releases/current/tools/gizmo_fix.py" ] || { echo "Deploy a release that includes tools/gizmo_fix.py first" >&2; exit 1; }
    mkdir -p "$HOME/.gizmo/local-postgres/fix"
    chmod 700 "$HOME/.gizmo/local-postgres/fix"
    install_agent local.gizmo.fixer
    echo "Fixer runs hourly. Stop it with: touch $HOME/.gizmo/local-postgres/automerge.disabled"
    ;;
  judge)
    [ -f "$RUNTIME/releases/current/tools/gizmo_judge.py" ] || { echo "Deploy a release that includes tools/gizmo_judge.py first" >&2; exit 1; }
    [ -f "$RUNTIME/profiles/reader/postgres.json" ] || { echo "Missing the reader profile $RUNTIME/profiles/reader" >&2; exit 1; }
    mkdir -p "$HOME/.gizmo/local-postgres/judge"
    chmod 700 "$HOME/.gizmo/local-postgres/judge"
    install_agent local.gizmo.judge
    echo "Judge runs hourly in shadow mode. Agreement so far: $RUNTIME/releases/current/tools/gizmo_judge.py report"
    ;;
  feature)
    [ -f "$RUNTIME/releases/current/tools/gizmo_feature.py" ] || { echo "Deploy a release that includes tools/gizmo_feature.py first" >&2; exit 1; }
    mkdir -p "$HOME/.gizmo/local-postgres/feature"
    chmod 700 "$HOME/.gizmo/local-postgres/feature"
    # The review gate reads this label; publishing fails if it doesn't exist.
    gh label create hold-for-owner --repo asideofkorn/gizmo --force --color B60205 \
      --description "Reviewed by the gate, merged only by the owner" >/dev/null \
      || { echo "Could not create the hold-for-owner label; run gh auth status" >&2; exit 1; }
    install_agent local.gizmo.feature
    echo "Feature builder runs hourly. Queue a request with: $RUNTIME/releases/current/tools/gizmo_feature.py approve <input ID>"
    ;;
  *) echo "Usage: install.sh postgres|backup|coordinator|mcp|deploy|review|fixer|judge|feature" >&2; exit 2 ;;
esac

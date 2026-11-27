#!/bin/bash
# One-time disabled M722 code reload on live Iris 4193, NOT a mail cutover.
# Refuse if any inbound lease, active orchestrator, or any Iris queue job exists.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DB="$ROOT/server/data/lanjing_crm.db"
QUEUE="$ROOT/runtime/iris_email_outbox.db"
HOLD="$ROOT/runtime/crm_inbound_release_hold_m716"
LABEL="com.lanjing.crm.iris.emailmcp"
TARGET="gui/$(id -u)/$LABEL"

if [ -e "$HOLD" ] || [ -L "$HOLD" ]; then
    echo "REFUSE: another inbound maintenance period" >&2
    exit 2
fi
test -f "$DB" && test -f "$QUEUE"
if [ "${LANJING_M722_SHADOW_IMAP_ENABLED:-0}" = "1" ]; then
    echo "REFUSE: shadow scans must remain disabled on this release" >&2
    exit 2
fi
if [ "${LANJING_M726_AUDIT_SUPERVISOR_ENABLED:-0}" = "1" ]; then
    echo "REFUSE: M726 independent worker supervisor must remain disabled on this release" >&2
    exit 2
fi
queued="$(sqlite3 -readonly "$QUEUE" 'SELECT COUNT(*) FROM outbox')"
if [ "$queued" != "0" ]; then
    echo "REFUSE: Iris has durable queue jobs; do not interrupt delivery" >&2
    exit 3
fi

umask 077
printf 'M722-MAINTENANCE-ONLY\n' > "$HOLD"
trap 'rm -f "$HOLD"' EXIT

stable=0
for i in $(seq 1 25); do
    leases="$(sqlite3 -readonly "$DB" "SELECT COUNT(*)
       FROM email_account_sync_leases
       WHERE lease_token IS NOT NULL AND lease_expires_at>strftime('%s','now')")"
    ongoing="$(sqlite3 -readonly "$DB" "SELECT COUNT(*)
       FROM worker_orchestrator_runs
       WHERE status IN ('running','processing','queued')")"
    queued="$(sqlite3 -readonly "$QUEUE" 'SELECT COUNT(*) FROM outbox')"
    echo "M722_DRAIN_$i leases=$leases orchestrations=$ongoing queue_jobs=$queued"
    if [ "$leases" = 0 ] && [ "$ongoing" = 0 ] && [ "$queued" = 0 ]; then
        stable=$((stable+1))
    else
        stable=0
    fi
    [ "$stable" -ge 3 ] && break
    sleep 2
done
if [ "$stable" -lt 3 ]; then
    echo "REFUSE: background or physical queue not drained" >&2
    exit 4
fi
leases="$(sqlite3 -readonly "$DB" "SELECT COUNT(*) FROM email_account_sync_leases WHERE lease_token IS NOT NULL AND lease_expires_at>strftime('%s','now')")"
ongoing="$(sqlite3 -readonly "$DB" "SELECT COUNT(*) FROM worker_orchestrator_runs WHERE status IN ('running','processing','queued')")"
queued="$(sqlite3 -readonly "$QUEUE" 'SELECT COUNT(*) FROM outbox')"
if [ "$leases" != 0 ] || [ "$ongoing" != 0 ] || [ "$queued" != 0 ]; then
    echo "REFUSE: lease/queue raced before bridge restart" >&2
    exit 5
fi
before="$(launchctl list | awk '$3=="com.lanjing.crm.iris.emailmcp"{print $1}')"
if [ -z "$before" ] || [ "$before" = "-" ]; then
    echo "REFUSE: Iris bridge launchd job not running" >&2
    exit 6
fi
launchctl kickstart -k "$TARGET"
echo "M722_IRIS_RESTART_TRIGGERED old_pid=$before"
status=000
for i in $(seq 1 15); do
    status="$(curl --noproxy '*' -s --max-time 3 -o /dev/null -w '%{http_code}' \
      http://127.0.0.1:4193/health || true)"
    [ "$status" = 200 ] && break
    sleep 2
done
after="$(launchctl list | awk '$3=="com.lanjing.crm.iris.emailmcp"{print $1}')"
if [ "$status" != 200 ] || [ -z "$after" ] || [ "$after" = "$before" ] || [ "$after" = "-" ]; then
    echo "ERROR: Iris bridge restart failed health / PID verification" >&2
    exit 7
fi
echo "M722_IRIS_RESTART_COMPLETE new_pid=$after http=$status"
# EXIT trap releases 4180 inbound admission; no customer rows modified.

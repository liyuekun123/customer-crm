#!/bin/bash
# M716 maintenance release: pause *new* signed inbox leases, drain the old
# ones, then restart only the CRM 4180 process. No database/customer writes.
#
# First install requires a normal controlled deployment, since an older CRM
# process does not yet know this pause marker. Subsequent releases use this.
set -euo pipefail

PROJ_DIR="$(cd "$(dirname "$0")/.." && pwd)"
HOLD="$PROJ_DIR/runtime/crm_inbound_release_hold_m716"
DB="$PROJ_DIR/server/data/lanjing_crm.db"
LABEL="com.luoke.customercrm"
DOMAIN="gui/$(id -u)"

if [ -e "$HOLD" ] || [ -L "$HOLD" ]; then
  echo "REFUSE: existing inbound maintenance hold (another release or recovery)" >&2
  exit 3
fi
test -f "$DB" || { echo "REFUSE: CRM database missing" >&2; exit 3; }
test -x "$PROJ_DIR/.venv/bin/python" || exit 3
test -f "$PROJ_DIR/scripts/crm_inbound_release_probe_m716.py" || exit 3

umask 077
printf 'M716-INBOUND-MAINTENANCE\n' > "$HOLD"
cleanup() {
  rm -f "$HOLD"
}
trap cleanup EXIT

idle=0
for i in $(seq 1 30); do
  state="$("$PROJ_DIR/.venv/bin/python" "$PROJ_DIR/scripts/crm_inbound_release_probe_m716.py" "$DB")"
  read -r leases orchestrations <<< "$state"
  if [ "$leases" = "0" ] && [ "$orchestrations" = "0" ]; then
    idle=$((idle+1))
  else
    idle=0
  fi
  echo "M716_DRAIN_$i leases=$leases orchestrations=$orchestrations stable=$idle"
  [ "$idle" -ge 3 ] && break
  sleep 2
done
if [ "$idle" -lt 3 ]; then
  echo "REFUSE: CRM still has active work; no restart attempted" >&2
  exit 4
fi

# Explicit aborts, not an unchecked 'test && test' expression. The run_one
# and _acquire guards prevent new account leases while HOLD is present.
state="$("$PROJ_DIR/.venv/bin/python" "$PROJ_DIR/scripts/crm_inbound_release_probe_m716.py" "$DB")"
read -r leases orchestrations <<< "$state"
if [ "$leases" != "0" ] || [ "$orchestrations" != "0" ]; then
  echo "REFUSE: busy between drain and restart; no restart attempted" >&2
  exit 5
fi

before="$(launchctl list | awk '$3=="com.luoke.customercrm" {print $1}')"
if [ -z "$before" ] || [ "$before" = "-" ]; then
  echo "REFUSE: CRM launchd job is not running" >&2
  exit 6
fi
launchctl kickstart -k "$DOMAIN/$LABEL"
echo "M716_RESTART_TRIGGERED old_pid=$before"
status=000
for i in $(seq 1 15); do
  status="$(curl --noproxy '*' -s --max-time 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:4180/api/health || true)"
  [ "$status" = "200" ] && break
  sleep 2
done
after="$(launchctl list | awk '$3=="com.luoke.customercrm" {print $1}')"
if [ "$status" != "200" ] || [ -z "$after" ] || [ "$after" = "$before" ] || [ "$after" = "-" ]; then
  echo "ERROR: CRM restart not healthy; monitor and repair service" >&2
  exit 7
fi
echo "M716_RESTART_COMPLETE new_pid=$after http=$status"
# cleanup removes HOLD so the new Worker resumes on the next normal tick.

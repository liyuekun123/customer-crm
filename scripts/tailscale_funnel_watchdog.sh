#!/bin/bash

set -u

TS="/Applications/Tailscale.app/Contents/MacOS/Tailscale"
HOST="macbook-pro.tail38c0e2.ts.net"
TARGET="http://127.0.0.1:4181"
STATE_DIR="/Users/liyuekun/chem_research/customer-crm/server/data/funnel-watchdog"
LOG="$STATE_DIR/watchdog.log"
FAIL_FILE="$STATE_DIR/fail_count"
RESET_FILE="$STATE_DIR/last_reset_epoch"
LOCK_DIR="$STATE_DIR/lock"

mkdir -p "$STATE_DIR"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  exit 0
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

log() {
  printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$*" >> "$LOG"
}

read_int() {
  local file="$1" default="$2" value
  value="$(cat "$file" 2>/dev/null || true)"
  case "$value" in
    ''|*[!0-9]*) printf '%s' "$default" ;;
    *) printf '%s' "$value" ;;
  esac
}

write_fail_count() {
  printf '%s\n' "$1" > "$FAIL_FILE"
}

local_code="$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 2 --max-time 4 "$TARGET/" 2>/dev/null || true)"
case "$local_code" in
  2*|3*|401|403) ;;
  *)
    log "local gateway unhealthy code=${local_code:-none}; skip funnel recovery"
    exit 0
    ;;
esac

if [ ! -x "$TS" ]; then
  log "tailscale cli missing: $TS"
  exit 0
fi

ts_status="$("$TS" status 2>&1 || true)"
if ! printf '%s' "$ts_status" | grep -q '^100\.'; then
  log "tailscale backend not ready; skip recovery"
  exit 0
fi

funnel_status="$("$TS" funnel status 2>&1 || true)"
if ! printf '%s' "$funnel_status" | grep -qF "$TARGET"; then
  log "funnel mapping missing; restoring $TARGET"
  "$TS" funnel --bg --yes "$TARGET" >> "$LOG" 2>&1 || {
    log "failed to restore funnel mapping"
    exit 0
  }
  sleep 8
fi

ips="$(dig +short @1.1.1.1 "$HOST" A 2>/dev/null | grep -E '^[0-9]+(\.[0-9]+){3}$' | sort -u)"
if [ -z "$ips" ]; then
  log "public DNS lookup unavailable; skip recovery"
  exit 0
fi

total=0
healthy=0
failed_ips=""
for ip in $ips; do
  total=$((total + 1))
  if curl -sS -o /dev/null --connect-timeout 3 --max-time 6 \
      --resolve "$HOST:443:$ip" "https://$HOST/" >/dev/null 2>&1; then
    healthy=$((healthy + 1))
  else
    failed_ips="${failed_ips}${failed_ips:+,}$ip"
  fi
done

if [ "$total" -gt 0 ] && [ "$healthy" -eq "$total" ]; then
  previous="$(read_int "$FAIL_FILE" 0)"
  write_fail_count 0
  if [ "$previous" -gt 0 ]; then
    log "public funnel recovered healthy=$healthy/$total"
  fi
  exit 0
fi

fail_count="$(( $(read_int "$FAIL_FILE" 0) + 1 ))"
write_fail_count "$fail_count"
log "public funnel degraded healthy=$healthy/$total failed=$failed_ips consecutive=$fail_count"

# Do not churn Tailscale for a one-off edge hiccup. Recover only after two
# consecutive five-minute checks and no more than once per 15 minutes.
if [ "$fail_count" -lt 2 ]; then
  exit 0
fi

now_epoch="$(date +%s)"
last_reset="$(read_int "$RESET_FILE" 0)"
if [ $((now_epoch - last_reset)) -lt 900 ]; then
  log "recovery suppressed by 15-minute cooldown"
  exit 0
fi

log "resetting funnel after persistent public TLS failure"
"$TS" funnel reset >> "$LOG" 2>&1 || true
if "$TS" funnel --bg --yes "$TARGET" >> "$LOG" 2>&1; then
  printf '%s\n' "$now_epoch" > "$RESET_FILE"
  write_fail_count 0
  log "funnel mapping re-registered successfully"
else
  log "funnel re-registration failed"
fi


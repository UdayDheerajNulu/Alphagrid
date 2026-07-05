#!/usr/bin/env bash
# AlphaGrid tunnel watchdog — independent END-TO-END health probe for the SOCKS5 tunnel.
#
# The launchd job 'com.alphagrid.socks5tunnel' keeps an `ssh -N -D 1080` tunnel up via a
# restart loop plus SSH keepalive. But SSH keepalive only proves the *control channel* is
# alive — it does NOT prove the SOCKS forward actually carries traffic. On 2026-06-26 the
# tunnel went "zombie" (port 1080 still listening locally, no data flowing end-to-end) for
# up to ~90s at a stretch, freezing the market feed and booking ₹0-gross / pure-cost trades.
#
# This watchdog probes the proxy END-TO-END every INTERVAL seconds (a real request *through*
# 127.0.0.1:1080). After FAIL_THRESHOLD consecutive failures it kills the ssh child holding
# the tunnel; the socks5tunnel launchd loop then respawns a fresh one within seconds. It is
# read-only with respect to trading — it only ever signals the ssh tunnel process.
#
# Tunables via env: TUNNEL_WATCHDOG_INTERVAL, TUNNEL_WATCHDOG_FAILS,
# TUNNEL_WATCHDOG_TIMEOUT, PROBE_URL.

set -uo pipefail

PROXY="127.0.0.1:1080"
PROBE_URL="${PROBE_URL:-https://api.ipify.org}"
INTERVAL="${TUNNEL_WATCHDOG_INTERVAL:-10}"
FAIL_THRESHOLD="${TUNNEL_WATCHDOG_FAILS:-2}"   # consecutive fails before forcing a restart
TIMEOUT="${TUNNEL_WATCHDOG_TIMEOUT:-6}"
LOG="$(cd "$(dirname "$0")/.." && pwd)/logs/tunnel.log"

log() { echo "$(date '+%a %b %e %T %Z %Y'): [watchdog] $*" >> "$LOG"; }

probe() {
  curl -s --max-time "$TIMEOUT" --socks5-hostname "$PROXY" "$PROBE_URL" >/dev/null 2>&1
}

fails=0
log "started (interval=${INTERVAL}s threshold=${FAIL_THRESHOLD} timeout=${TIMEOUT}s probe=${PROBE_URL})"
while true; do
  if probe; then
    [ "$fails" -ne 0 ] && log "tunnel healthy again after ${fails} failed probe(s)"
    fails=0
  else
    fails=$((fails + 1))
    log "END-TO-END probe FAILED (${fails}/${FAIL_THRESHOLD})"
    if [ "$fails" -ge "$FAIL_THRESHOLD" ]; then
      # Kill the ssh tunnel child holding :1080; the socks5tunnel launchd loop respawns it.
      # Collect ONLY the real ssh child(ren). pgrep -f also matches the bash launchd
      # wrapper whose command line embeds the same string; killing that is unnecessary
      # (launchd would bounce the whole job). Filter by process name so we surgically kill
      # the ssh process and let the wrapper's loop respawn a fresh one.
      pids=""
      for pid in $(pgrep -f "ssh -N -D 1080 alphagrid-tunnel" 2>/dev/null || true); do
        case "$(ps -o comm= -p "$pid" 2>/dev/null)" in
          */ssh|ssh) pids="$pids $pid" ;;
        esac
      done
      pids="${pids# }"
      if [ -n "$pids" ]; then
        log "forcing tunnel restart — killing ssh child pid(s): $pids"
        # shellcheck disable=SC2086
        kill $pids 2>/dev/null || true
        sleep 2
        # Escalate to SIGKILL for any pid still alive (a wedged/stopped ssh can ignore
        # SIGTERM yet keep holding :1080, which would block the launchd loop's re-bind).
        for pid in $pids; do
          if kill -0 "$pid" 2>/dev/null; then
            log "pid $pid survived SIGTERM — sending SIGKILL"
            kill -9 "$pid" 2>/dev/null || true
          fi
        done
      else
        log "no ssh child for ':1080 alphagrid-tunnel' found (launchd loop should respawn)"
      fi
      fails=0
      sleep 5   # let launchd respawn before probing again
    fi
  fi
  sleep "$INTERVAL"
done

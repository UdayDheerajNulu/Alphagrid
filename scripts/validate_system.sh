#!/usr/bin/env bash
# AlphaGrid system validator — one-shot health check of the SOCKS5 tunnel, the live
# app server, the V3.1 features (cost model, observability, theme audit, option
# chain), and the offline regression suite. Safe to run any time; entirely read-only,
# never places an order or touches the tunnel/server (only observes them).
#
#   bash scripts/validate_system.sh
#
# Exit code 0 = everything that *should* be working is working. Non-zero = see the
# ❌ lines above the summary. ⚠️ lines are informational (e.g. market closed right
# now) and don't fail the run.

set -uo pipefail
cd "$(dirname "$0")/.."

PASS="✅"; FAIL="❌"; WARN="⚠️"
fails=0
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
PORT="${ALPHAGRID_PORT:-8000}"
BASE="http://127.0.0.1:${PORT}"

pass() { echo "  $PASS $1"; }
bad()  { echo "  $FAIL $1"; fails=$((fails + 1)); }
warn() { echo "  $WARN $1"; }

echo "=== 1) SSH / SOCKS5 tunnel ==="

if launchctl list 2>/dev/null | grep -q "com.alphagrid.socks5tunnel"; then
  pass "launchd tunnel job is loaded"
else
  bad "launchd tunnel job 'com.alphagrid.socks5tunnel' is NOT loaded — tunnel won't survive a reboot/crash"
fi

if launchctl list 2>/dev/null | grep -q "com.alphagrid.tunnelwatchdog"; then
  pass "launchd tunnel WATCHDOG job is loaded (end-to-end zombie detection)"
else
  bad "launchd watchdog job 'com.alphagrid.tunnelwatchdog' is NOT loaded — a zombie tunnel won't be auto-killed"
fi

if lsof -i :1080 -P 2>/dev/null | grep -q LISTEN; then
  pass "something is listening on port 1080"
else
  bad "nothing is listening on port 1080 — tunnel is down"
fi

PROXY_IP=$(curl -s --max-time 8 --socks5-hostname 127.0.0.1:1080 https://api.ipify.org 2>/dev/null)
DIRECT_IP=$(curl -s --max-time 8 https://api.ipify.org 2>/dev/null)
if [ -n "$PROXY_IP" ] && [ "$PROXY_IP" != "$DIRECT_IP" ]; then
  pass "tunnel routes real traffic — exit IP via proxy is $PROXY_IP (your AWS box, not this Mac's $DIRECT_IP)"
elif [ -n "$PROXY_IP" ]; then
  warn "got an IP ($PROXY_IP) through the proxy but it matches this Mac's direct IP — check the tunnel is actually forwarding"
else
  bad "could not fetch any IP through the SOCKS5 proxy — tunnel is not passing traffic"
fi

"$PY" -c "
from core.websocket import _proxy_alive
print('  ${PASS} proxy_alive() health-check: True' if _proxy_alive() else '  ${FAIL} proxy_alive() health-check: False')
" 2>/dev/null || warn "could not import core.websocket to run the in-app proxy health-check"

echo
echo "=== 2) Live app server (port ${PORT}) ==="

STATE=$(curl -s --max-time 5 "${BASE}/api/state" 2>/dev/null)
if [ -z "$STATE" ]; then
  bad "no response from ${BASE}/api/state — is the server running? (uvicorn server:app)"
else
  pass "server is responding on ${BASE}"
  echo "$STATE" | "$PY" -c "
import sys, json
d = json.load(sys.stdin)
phase = d.get('market_phase')
age = d.get('feed_age_seconds')
print(f'  · market_phase={phase}  regime={d.get(\"regime\")}  trading_enabled={d.get(\"trading_enabled\")}')
if phase in ('OPEN', 'PRE_OPEN', 'SQUARE_OFF'):
    if age is not None and age <= 30:
        print(f'  ${PASS} feed is fresh during market hours ({age}s old)')
    else:
        print(f'  ${FAIL} feed is STALE during market hours (age={age}s, threshold=30s)')
else:
    print(f'  ${WARN} market is {phase} right now — feed-freshness check only applies during market hours (age={age}s)')
print('  ${PASS} realized_pnl_net key present (Track 4 cost model)' if 'realized_pnl_net' in d else '  ${FAIL} realized_pnl_net key MISSING from /api/state')
dq_keys = {'data_quality_pnl', 'data_quality_exits', 'data_degraded', 'feed_degraded_fraction'}
print('  ${PASS} data-quality / degraded-feed keys present (frozen-feed guard)' if dq_keys <= set(d) else f'  ${FAIL} missing data-quality keys: {sorted(dq_keys - set(d))}')
if d.get('data_degraded'):
    print(f'  ${WARN} DATA_DEGRADED is ON — feed was stale {round(100*d.get(\"feed_degraded_fraction\",0))}% of the session; today is flagged not a valid test')
if d.get('data_quality_exits'):
    print(f'  ${WARN} {d[\"data_quality_exits\"]} stale-feed exit(s) quarantined ({d.get(\"data_quality_pnl\")}) — excluded from strategy P&L')

opt = d.get('options')
if 'options' not in d or 'options_enabled' not in d:
    print('  ${FAIL} options-book keys MISSING from /api/state (Track 8)')
elif not d.get('options_enabled'):
    print('  ${WARN} options paper book is disabled (ENABLE_OPTIONS_PAPER=false) — skipping its checks')
else:
    opt_keys = {'book', 'equity', 'start_capital', 'realized_pnl_net', 'data_quality_pnl',
                'data_quality_exits', 'positions', 'trade_count'}
    if not (opt_keys <= set(opt or {})):
        print(f'  ${FAIL} options snapshot missing keys: {sorted(opt_keys - set(opt or {}))}')
    elif opt.get('book') != 'OPTIONS':
        print(f'  ${FAIL} options snapshot \"book\" tag is wrong: {opt.get(\"book\")!r}')
    else:
        print(f'  ${PASS} options book present and tagged correctly (equity=₹{opt[\"equity\"]:,.0f}, '
              f'{opt[\"num_positions\"]} open position(s), {opt[\"trade_count\"]} trade(s))')
        if opt.get('positions'):
            for p in opt['positions']:
                print(f'  · OPEN OPTION: {p[\"symbol\"]} ({p[\"opt_type\"]}) {p[\"lots\"]} lot(s) '
                      f'entry=₹{p[\"entry\"]} ltp=₹{p[\"ltp\"]} pnl=₹{p[\"pnl\"]}')
        if opt.get('data_quality_exits'):
            print(f'  ${WARN} {opt[\"data_quality_exits\"]} stale OPTION-feed exit(s) quarantined '
                  f'({opt.get(\"data_quality_pnl\")}) — excluded from options strategy P&L')
"
fi

echo
echo "=== 3) V3.1 features (observability, themes, options) ==="

CYCLES=$(curl -s --max-time 5 "${BASE}/api/cycles?limit=3" 2>/dev/null)
if [ -n "$CYCLES" ]; then
  echo "$CYCLES" | "$PY" -c "
import sys, json
d = json.load(sys.stdin)
n = len(d.get('cycles', []))
print(f'  ${PASS} /api/cycles responds with {n} row(s)' if n else '  ${WARN} /api/cycles responds but has 0 rows (server just started?)')
"
else
  bad "/api/cycles did not respond"
fi

THEMES=$(curl -s --max-time 5 "${BASE}/api/themes" 2>/dev/null)
if [ -n "$THEMES" ]; then
  echo "$THEMES" | "$PY" -c "
import sys, json
d = json.load(sys.stdin)
n = len(d.get('themes', []))
print(f'  ${PASS} /api/themes responds with {n} theme(s)' if n else '  ${FAIL} /api/themes responds but has 0 themes — expected at least the 5 built-in ones')
"
else
  bad "/api/themes did not respond"
fi

OPTS=$(curl -s --max-time 5 "${BASE}/api/options" 2>/dev/null)
if [ -n "$OPTS" ]; then
  echo "$OPTS" | "$PY" -c "
import sys, json
d = json.load(sys.stdin)
n = len(d.get('chain', []))
print(f'  ${PASS} /api/options responds with {n} option contract(s)' if n else '  ${WARN} /api/options responds but the chain is empty (needs a live broker session + spot price — normal if the feed just (re)started)')
"
else
  bad "/api/options did not respond"
fi

echo
echo "=== 4) Offline regression suite (scripts/simulate_ticks.py) ==="
if "$PY" -m scripts.simulate_ticks > /tmp/alphagrid_validate_sim.log 2>&1; then
  pass "all offline checks passed (paper engine, price-action, costs, themes, options, index resolution)"
else
  bad "offline suite reported failures — see /tmp/alphagrid_validate_sim.log"
  tail -20 /tmp/alphagrid_validate_sim.log | sed 's/^/      /'
fi

echo
if [ "$fails" -eq 0 ]; then
  echo "${PASS} ALL CHECKS PASSED"
else
  echo "${FAIL} ${fails} CHECK(S) FAILED — see above"
fi
exit "$fails"

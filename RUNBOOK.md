# AlphaGrid V2 — Paper Trading Runbook

Paper-trading only. No real orders are ever placed (there is no live order code).
See [ARCHITECTURE.md](ARCHITECTURE.md) for the full system diagram.

## Components at a glance — what runs, when, and how

| # | Component | When to run it | How |
|---|-----------|----------------|-----|
| 1 | **Proxy** (AWS SOCKS5, static IP) | Must be up *before* starting anything that talks to Angel One | External — confirm with `curl -x socks5h://127.0.0.1:1080 https://api.ipify.org` or your existing proxy check |
| 2 | **Ollama** (`mistral`) | Must be running before the server starts | `ollama list` to confirm; `ollama serve` if not running |
| 3 | **Connectivity check** | Once, any time before open, to sanity-check creds/proxy/VIX token | `.venv/bin/python test_connection.py` |
| 4 | **Offline engine self-test** | Any time, no market/creds needed — run after any code change | `.venv/bin/python -m scripts.simulate_ticks` |
| 5 | **server.py** (the whole system) | See "When to start it" below | `.venv/bin/python -m uvicorn server:app --host 127.0.0.1 --port 8000` |
| 6 | **Dashboard** | Whenever `server.py` is running | open http://127.0.0.1:8000 |
| 7 | **Trade log review** | After close, any time | `sqlite3 database/trades.db ...` (below) |

`server.py` is the single process that owns everything else — the WebSocket feed,
the 15s/60s decision loop, the 1s risk monitor, and the FastAPI dashboard all run
as threads inside it (see [ARCHITECTURE.md](ARCHITECTURE.md)). There's nothing else
to separately start or stop.

## When to start `server.py`: overnight vs. morning-only

**Either works — the difference is only how much news/flow context EOD theme
discovery has to work with.** As of this build:

- **Morning-only (start ~08:30–09:00 IST, stop after close):** simplest, lowest
  resource use. The agents scrape RSS continuously from startup through close
  (sentiment self-throttles to ~120s regardless of market phase), so the EOD
  theme-discovery run at close still sees the **full trading day's** headlines —
  you do **not** need to be running before market open for that to work.
- **Leave it running overnight:** the only thing this adds is that the
  `NewsSentimentAgent` keeps scraping RSS through the evening/overnight and that
  gets folded into *tomorrow's* EOD headline set too (richer context for theme
  discovery, not for today's trading — no new positions are ever opened outside
  09:15–15:15 regardless of how long the process has been up). It also means you
  skip the daily startup sequence (scrip-master load, Nifty 200 resolution, proxy
  re-auth) each morning.
- **FII/DII flow bias does *not* require leaving it running.** `core/flows.py`
  fetches NSE's *live* provisional FII/DII figures whenever it's called (cached
  ~6h) — a fresh morning start picks up the same data a process that ran all
  night would have. Provisional FII/DII figures are published by NSE in the
  evening for that day, so either way the bias reflects the **most recent
  session's flow**, not same-day real-time flow.

**Recommendation:** morning-only is fine and is what's been tested. Only leave it
running overnight if you specifically want richer accumulated headlines feeding
EOD theme discovery, or want to skip the ~10–20s daily startup cost.

One operational note if you do leave it running: the WebSocket thread
(`core/websocket.py`) does not currently auto-reconnect if Angel One drops the
connection overnight (e.g. their own session/maintenance window) — check the
"RUNNING" pill and `logs/alphagrid.log` in the morning before relying on it for
that session, and restart if the feed looks stale.

## One-time setup
1. Ensure the SOCKS5 proxy (AWS static IP) is up on `127.0.0.1:1080`.
2. Ensure Ollama is running with the `mistral` model: `ollama list`.
3. Fill the four `ANGEL_*` values in `.env` (never commit this file):
   ```
   ANGEL_API_KEY=...
   ANGEL_CLIENT_CODE=...
   ANGEL_PASSWORD=...
   ANGEL_TOTP_SECRET=...
   ```
   Optional: delete the `VIX_TOKEN` and `WATCHLIST_SYMBOLS` lines from `.env` to
   inherit the corrected defaults from `config/settings.py`.
4. Install deps (once): `uv pip install -r requirements.txt` (or pip).

## Pre-open connectivity check (any time)
```
.venv/bin/python test_connection.py
```
Confirm: login succeeds, equity ticks print for SBI/Reliance, and note which
token prints a **~10–20 value** (that's India VIX). If it isn't `99926017`,
set `VIX_TOKEN` in `.env` to whichever token delivered it.

## Offline engine self-test (any time, no market needed)
```
.venv/bin/python -m scripts.simulate_ticks
```
Validates P&L math, fees, stop-loss, take-profit, square-off, HALT_ALL, the
universe-overlap fix (symbol→token resolution against the streamed set), and
regime × flow-bias fusion.

## Run for the session
```
.venv/bin/python -m uvicorn server:app --host 127.0.0.1 --port 8000
```
Open http://127.0.0.1:8000 . First start downloads/caches the scrip master and
Nifty 200 list (a few seconds). The dashboard shows equity, realized/unrealized
P&L, ~200 live names with sparklines, regime/VIX/flow-bias, a per-cycle decision
log, and a kill switch.

## What happens during the day (IST)
- **Any time the process is running:** MacroRiskAgent (VIX circuit breaker) and
  NewsSentimentAgent (RSS + Mistral, ~120s throttle) run continuously — scraping
  and reasoning are *not* gated to market hours, only **new entries** are.
- **09:15–15:15 (OPEN):** the only window where new paper positions can open.
- **15:15–15:30 (SQUARE_OFF):** all positions auto-squared off; no new entries.
- **After close (once/day, first tick past 15:30 or during SQUARE_OFF):** FII/DII
  flow bias refresh + EOD theme discovery run automatically.
- **Stop-loss / take-profit:** `STOP_LOSS_PCT` / `TAKE_PROFIT_PCT` per position, checked every ~1s.
- **Daily-loss cap:** if equity drops `MAX_DAILY_LOSS_PCT` below start capital, everything is squared off and trading is latched off for the day.
- **Kill switch:** squares off and latches off for the day (restart to re-enable).

## After close — review
The audit trail is in `database/trades.db` (SQLite):
```
sqlite3 database/trades.db "SELECT ts,symbol,action,side,qty,price,realized_pnl FROM fills;"
sqlite3 database/trades.db "SELECT ts,equity FROM equity_curve ORDER BY id;"
```
Discovered supply-chain themes accumulate in `database/themes.json` — inspect
with `cat database/themes.json`.

## Honest caveats (read this)
- The **stat-arb** signal still uses a placeholder ratio threshold — NOT a
  validated strategy. Treat results as a validation of plumbing, risk, and P&L,
  not of edge.
- Nothing has been backtested yet. Real signals + backtesting are the next step.

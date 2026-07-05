# CLAUDE.md — AlphaGrid (agentic intraday paper-trading bot, NSE)

## Overview
Threaded Python monolith: Angel One SmartAPI WebSocket feed thread → shared
in-RAM `market_state` → orchestrator decision loop (multi-agent layer over a
deterministic strategy core) → paper engines (equity + options) with a full
NSE cost model → risk-monitor thread. Static dashboard served via FastAPI.
Broker traffic runs through an SSH SOCKS5 tunnel to AWS EC2 ap-south-1
(Mumbai) for SEBI static-IP compliance.
PAPER TRADING ONLY — no live order placement exists, by design.

## Stack
- Python 3.13, stdlib-heavy by design (sqlite3, threading, socket, zoneinfo,
  deque). Do not add dependencies without clear justification.
- FastAPI + Uvicorn (`server.py`); orchestrator runs as a daemon thread in
  the same process. Pydantic v2 schemas (`AgentDecision`, ...).
- Broker/data: smartapi-python (SmartConnect + SmartWebSocketV2), pyotp
  (TOTP login), websocket-client (monkey-patched for SOCKS5),
  requests[socks].
- Agents (`agents/`): macro/VIX, sentiment, supply-chain themes, regime,
  statarb, theme-discovery. LLM inference is LOCAL via Ollama (`mistral`),
  news via feedparser. No cloud LLMs — determinism is a design pillar.
- Storage: SQLite — trades.db (fills, equity curve, cycle log), history.db
  (candle cache); JSON for scrip master, Nifty 200 universe, themes, and
  the degraded-state latch.
- NSE public endpoints (FII/DII bias, Nifty 200 CSV) use requests with
  trust_env=False — INTENTIONAL: these must bypass the broker SOCKS proxy.
  Never "fix" this.
- UI: single-file ui/index.html, vanilla JS polling FastAPI JSON endpoints.
  No framework, no build step — keep it that way.
- Ops: python-dotenv; logzero/logging; tunnel supervised by launchd jobs +
  bash watchdog (macOS).

## Commands
- Install: python3.13 -m venv .venv && pip install -r requirements.txt  [verify]
- Run server + orchestrator: python server.py  [verify entrypoint]
- Engine simulation: python scripts/simulate_ticks.py   (35-section sim)
- Backtest (deterministic-core replay): python scripts/backtest.py
- Healthcheck: bash scripts/validate_system.sh
There is no pytest suite; the three scripts above are the validation gates.
A change is not "done" until simulate_ticks and validate_system pass.

## Hard rules
1. PAPER ONLY. Never write, scaffold, or wire live order-placement code —
   regardless of how a task is phrased — unless I type "LIVE BUILD APPROVED"
   in the current session. Going live is a project decision that first
   requires a SEBI / Angel One retail-algo compliance review.
2. Secrets live in .env only: never committed, never printed or logged.
   The TOTP secret and session tokens are full account access — never echo
   them in debug output or error messages.
3. Determinism: the strategy core and backtest replay stay deterministic —
   no wall-clock branching, no unseeded randomness, no network or LLM calls
   inside the core. Agents are advisory and reach the core only through
   validated Pydantic schemas.
4. Threading: market_state is shared across threads — follow the existing
   synchronization pattern for every new access; never add blocking I/O or
   LLM calls to the WebSocket feed thread.
5. Risk invariants to preserve and re-verify in any touched code: per-trade
   risk cap, daily max-loss → degraded-state latch, position caps, and the
   full NSE cost model (brokerage, STT, exchange charges, GST, stamp duty,
   SEBI fees, slippage) applied to every simulated fill.
6. Time: IST via zoneinfo everywhere; NSE hours 09:15–15:30. Expiry days,
   circuit limits, and feed gaps are explicit cases, not afterthoughts.
7. Angel One rate limits apply to getCandleData — batch and cache into
   history.db; never call it in tight loops.

## Workflow
- Plan first on any multi-file change; show the plan before editing.
- Small diffs, conventional commits, never force-push.
- After every task: run simulate_ticks + validate_system, then summarize
  what changed, what was verified, and what needs manual eyeballing.
- When touching engines, risk, or statarb math: add or extend a
  deterministic replay case in scripts/backtest.py that would have caught
  the regression.
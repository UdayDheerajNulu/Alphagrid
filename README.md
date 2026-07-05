# AlphaGrid — Agentic AI Trading Bot

A multi-agent NSE intraday **paper-trading** system that researches the market with a layer of specialized agents, decides through a deterministic strategy core, and executes against realistic equity + options paper engines — all observable from a real-time dashboard.

> Paper-trading / research project. Not financial advice; no live capital.

## Highlights
- **Live market data:** streaming NSE tick feed over WebSocket (Angel One SmartAPI).
- **Six-agent research layer:** regime detection, macro/VIX, local-LLM sentiment, statistical arbitrage, and theme discovery — feeding signals into a **deterministic strategy core** (reproducible, testable decisions).
- **Execution:** separate **equity and options paper engines** with a **full NSE cost model** (brokerage, STT, exchange + SEBI charges, stamp duty, slippage).
- **Backtesting:** **deterministic replay** over recorded ticks — same inputs always produce the same result.
- **Dashboard:** real-time positions, P&L, and agent signals.

## Architecture
```
Angel One SmartAPI (WebSocket ticks)
        │
        ▼
  Research agents ──► regime · macro/VIX · local-LLM sentiment · stat-arb · theme discovery
        │
        ▼
  Deterministic strategy core  (signal fusion → decisions)
        │
        ├──► Equity paper engine ─┐
        └──► Options paper engine ─┤──► full NSE cost model ──► positions / P&L
        │
        ▼
  Real-time dashboard  ◄── deterministic replay backtester
```
_Add a screenshot or short demo GIF of the dashboard here — it's the single biggest first-impression win._

## Tech stack
Python · FastAPI · Angel One SmartAPI · WebSockets · a local LLM (sentiment) · pandas/numpy · a dashboard (Streamlit/React)

## Design notes worth calling out (interview gold)
- **Deterministic core + replay** = every decision is reproducible and backtestable; agents propose, the core disposes.
- **Full NSE cost model** = backtests reflect real fills, not idealized ones.
- **Agent separation** keeps research (noisy, probabilistic) cleanly decoupled from execution (strict, deterministic).

## Setup
```bash
git clone https://github.com/UdayDheerajNulu/AlphaGrid.git
cd AlphaGrid
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # Angel One SmartAPI keys, etc. (never commit real keys)
```

## Run
```bash
# start the app / dashboard (adjust to your entrypoint)
python -m alphagrid            # or: uvicorn app.main:app --reload
```

## Roadmap
- Broaden the strategy library and add walk-forward evaluation
- Live-vs-replay parity tests
- Richer risk controls (per-trade + portfolio limits)

## Safety
Paper-trading only. Keep API keys in `.env` (git-ignored). Do not commit secrets.

# AlphaGrid V2 — Architecture

Living document. Update this alongside code changes so the diagram never drifts
from what's actually running. See [RUNBOOK.md](RUNBOOK.md) for how to operate it.

## Overview

Four stages, one process (`server.py`), several threads:

```
Market & news ingestion  →  Multi-agent decision loop  →  Paper execution engine  →  Dashboard & audit log
   (WebSocket + RSS +         (15s loop, regime-gated         (mark-to-market P&L,        (FastAPI + SQLite,
    NSE flows + Nifty200)      fusion of 5 agents)             1s risk monitor)            polled by ui/index.html)
```

## Full data flow

```mermaid
flowchart TB
    subgraph EXT["External sources (proxy bypass: requests, trust_env=False)"]
        RSS["RSS feeds<br/>MoneyControl, ET Markets"]
        FIIDII["NSE FII/DII API<br/>core/flows.py"]
        N200["niftyindices.com<br/>Nifty 200 CSV"]
        SCRIP["Angel One<br/>scrip master"]
    end

    subgraph BROKER["Angel One — via SOCKS5 proxy :1080 (SEBI static IP)"]
        AUTH["SmartConnect<br/>TOTP login"]
        WS["SmartWebSocketV2<br/>LTP mode, batched ~50/req"]
    end

    subgraph UNIV["Universe resolution — main.py:_resolve_universe()"]
        U1["Nifty 200"]
        U2["WATCHLIST_SYMBOLS"]
        U3["Supply-chain<br/>beneficiaries"]
        UU["Unified tradeable<br/>= streamed universe"]
    end

    subgraph STATE["core/state.py — thread-safe RAM"]
        MS["SharedMarketState<br/>prices + VIX"]
        SC["SystemControl<br/>enabled / halt"]
        AA["AgentActivity<br/>snapshot + history(60)"]
    end

    subgraph LOOP["Decision loop — main.py, every 15s (60s off-hours)"]
        MACRO["MacroRiskAgent<br/>VIX circuit breaker"]
        REGIME["RegimeClassifierAgent<br/>BULL/BEAR/SIDEWAYS/HIGH_VOL"]
        SENT["NewsSentimentAgent<br/>RSS + Mistral, ~120s throttle"]
        SUPPLY["SupplyChainImpactAgent<br/>theme DB + Mistral"]
        STAT["StatArbAgent<br/>pair z-score (mock)"]
        FUSION["Regime × flow-bias fusion<br/>LONG / SHORT / PAIRS / MONITOR"]
    end

    subgraph EXEC["Execution"]
        ENGINE["PaperTradingEngine<br/>execution/paper_engine.py"]
        RISK["Risk monitor thread<br/>1s: SL/TP, square-off, daily-loss cap"]
        DB[("SQLite<br/>database/trades.db")]
    end

    subgraph EOD["EOD enrichment — once/day, after close"]
        DISC["agents/theme_discovery.py<br/>mines day's headlines"]
        THEMES[("database/themes.json")]
    end

    subgraph SERVE["server.py — FastAPI"]
        API["/api/state /trades /equity<br/>/agent_log /universe /kill"]
    end

    UI["ui/index.html<br/>dashboard"]

    SCRIP --> UNIV
    N200 --> U1
    U1 & U2 & U3 --> UU
    UU --> WS
    AUTH --> WS
    WS --> MS

    UU -. universe context .-> SENT
    RSS --> SENT
    FIIDII --> FUSION
    MS --> REGIME
    MS --> MACRO

    MACRO --> FUSION
    REGIME --> FUSION
    SENT --> SUPPLY
    SENT --> FUSION
    SUPPLY --> FUSION
    STAT --> FUSION

    FUSION -->|resolve symbols→tokens,<br/>intersect with streamed set| ENGINE
    ENGINE --> DB
    RISK --> ENGINE
    MS --> RISK

    FUSION --> AA
    SENT -. accumulated headlines .-> DISC
    DISC --> THEMES
    THEMES -. merged on next start .-> SUPPLY

    AA --> API
    ENGINE --> API
    DB --> API
    SC --> API
    API --> UI
```

## Component reference

| Component | File | Role |
|---|---|---|
| Market feed | `core/websocket.py` | Angel One `SmartWebSocketV2` over the SOCKS5 proxy; LTP mode, batched subscribe of the unified universe |
| Shared state | `core/state.py` | `SharedMarketState` (prices/VIX), `SystemControl` (enable/halt), `AgentActivity` (per-cycle snapshot + rolling history) |
| Universe resolver | `core/instruments.py` | Scrip-master + Nifty 200 CSV (with bundled fallback) → symbol↔token resolution, sector tags |
| Flow bias | `core/flows.py` | Live NSE FII/DII fetch → `BULLISH`/`BEARISH`/`NEUTRAL`, 6h cache, NEUTRAL fallback |
| MacroRiskAgent | `agents/macro.py` | Pure VIX circuit breaker — `HOLD` or `HALT_ALL`, never trades directionally |
| RegimeClassifierAgent | `agents/regime.py` | VIX → `BULL`/`BEAR`/`SIDEWAYS`/`HIGH_VOL` |
| NewsSentimentAgent | `agents/sentiment.py` | RSS (proxy-bypassed) + Mistral; picks `target_symbols` only from the streamed universe |
| SupplyChainImpactAgent | `agents/supply_chain.py` + `database/supply_chain.py` | Deterministic theme→beneficiary map; LLM only decides BUY/HOLD, never the tickers |
| StatArbAgent | `agents/statarb.py` | Mock pair z-score (placeholder — not a validated strategy) |
| Theme discovery | `agents/theme_discovery.py` | EOD-only; mines the day's headlines for new themes, persists to `database/themes.json` |
| Orchestrator | `main.py` | Universe resolution, regime × flow-bias fusion, deterministic symbol→token execution, EOD scheduling |
| Paper engine | `execution/paper_engine.py` | Mark-to-market P&L, fees, stop-loss/take-profit, position sizing |
| Risk monitor | `execution/risk_monitor.py` | 1s thread: SL/TP enforcement, intraday square-off, daily-loss cap |
| Audit log | `database/trade_log.py` | SQLite fills + equity curve |
| API | `server.py` | FastAPI; serves state/trades/equity/agent log/universe to the UI, owns the kill switch |
| Dashboard | `ui/index.html` | Polls the API; sortable universe table with sparklines, decision-log timeline, positions/fills |

## Cadence reference

| Loop / thread | Frequency | Gated by |
|---|---|---|
| Decision loop (`main.py`) | 15s during `OPEN`, 60s otherwise | Always running once `server.py` is up |
| Sentiment scrape + LLM | ~120s internal throttle (`SENTIMENT_REFRESH_SECONDS`) | Runs continuously regardless of market phase — only **trade execution** is gated to the entry window |
| Risk monitor | ~1s | Independent thread, always running |
| EOD enrichment (flow refresh + theme discovery) | Once per calendar day | First decision-loop tick at/after `SQUARE_OFF`, never on the pre-open `CLOSED` window |
| Nifty 200 / scrip master cache | Once per day (24h TTL) | Re-fetched lazily on first use after expiry |
| New position entries | Only `09:15–15:15 IST` | `core.state.is_entry_window()` + `SystemControl.is_enabled()` |

## Key invariant

**The tradeable universe must equal the streamed universe.** Agents emit NSE
*symbols* (`AgentDecision.target_symbols`), never tokens — `main.py` resolves
symbols to feed tokens deterministically and intersects with whatever the
WebSocket actually subscribed. Anything outside that set is surfaced in
`AgentActivity` as `skipped_not_streamed` / `awaiting_price` rather than
silently dropped. See `agents/base.py`'s `AgentDecision` schema and
`main.py:_execute_decision()`.

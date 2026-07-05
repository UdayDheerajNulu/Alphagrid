import os
import logging
import threading

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from config import settings
from core.state import market_state, system_control, market_phase, agent_activity
from core import flows, instruments
from core.options import option_chain_state
from database import trade_log, cycle_log, theme_activity
from agents.regime import RegimeClassifierAgent
from agents.supply_chain import SupplyChainImpactAgent
from main import initialize_trading_system, executor, options_executor

logger = logging.getLogger("Server")

app = FastAPI(title="AlphaGrid V2 Local Server")
_regime = RegimeClassifierAgent()
# Separate instance purely for read-only theme introspection (Data tab) — cheap (just
# resolves already-cached scrip-master lookups), and keeps this endpoint decoupled from
# the live trading orchestrator's internal supply_chain_unit.
_supply_chain_view = SupplyChainImpactAgent()
_UI_PATH = os.path.join(os.path.dirname(__file__), "ui", "index.html")


@app.on_event("startup")
def startup_event():
    """Launch the trading bot in a background daemon thread when the server starts."""
    bot_thread = threading.Thread(target=initialize_trading_system, daemon=True)
    bot_thread.start()


@app.get("/api/state")
def get_system_state():
    snap = executor.get_portfolio_snapshot()
    _age = market_state.feed_age_seconds()
    snap.update({
        "trading_enabled": system_control.is_enabled(),
        "halt_reason": system_control.halt_reason,
        "halted_for_day": system_control.halted_for_day,
        "data_degraded": system_control.data_degraded,
        "feed_degraded_fraction": round(system_control.feed_degraded_fraction, 3),
        # Separate OPTIONS paper book (Track 8) — its own P&L, never mixed into the equity
        # numbers above. The UI renders it in a distinct panel so the two tests read apart.
        "options": options_executor.get_portfolio_snapshot(),
        "options_enabled": settings.ENABLE_OPTIONS_PAPER,
        "market_phase": market_phase(),
        "vix": round(market_state.india_vix, 2),
        "feed_age_seconds": (round(_age, 1) if _age != float("inf") else None),
        "regime": _regime.detect_regime(),
        "flow_bias": flows.snapshot(),
        "prices": market_state.get_all_prices(),
        "symbol_map": executor.symbol_map,
        "agent_activity": agent_activity.snapshot(),
    })
    return snap


@app.get("/api/agent_log")
def get_agent_log(limit: int = 60):
    """Rolling per-cycle decision history (newest first) for the UI timeline."""
    return {"cycles": agent_activity.history(limit)}


@app.get("/api/universe")
def get_universe():
    """Static-ish reference data (sector tags) fetched once by the UI."""
    try:
        sectors = instruments.nifty200_sectors()
    except Exception:  # noqa: BLE001
        sectors = {}
    return {"sectors": sectors}


@app.get("/api/trades")
def get_trades(limit: int = 50):
    return {"fills": trade_log.recent_fills(limit)}


@app.get("/api/equity")
def get_equity(limit: int = 300):
    return {"series": trade_log.equity_series(limit)}


@app.get("/api/options")
def get_options():
    """Read-only ATM±n option chain (Track 5, phase 1) — LTP + open interest only, no
    trading. Empty list until the live feed has resolved + ticked the chain."""
    return {"chain": option_chain_state.snapshot()}


@app.get("/api/cycles")
def get_cycles(limit: int = 100):
    """Durable per-cycle decision history (Data tab) — survives a restart, unlike
    /api/agent_log's in-RAM history. What each agent saw/decided and what got
    finalized, per cycle."""
    return {"cycles": cycle_log.recent_cycles(limit)}


@app.get("/api/themes")
def get_themes():
    """Every tracked theme (built-in + EOD-discovered): keywords, winners (LONG),
    losers (SHORT), and freshness — when first/last seen matching real news, so a
    decade-old discovered theme is visibly distinguishable from one that fired today."""
    activity = theme_activity.load()
    themes = []
    for slug, node in _supply_chain_view.db_client.sector_graph.items():
        act = activity.get(slug, {})
        themes.append({
            "slug": slug,
            "keywords": node.get("keywords", []),
            "beneficiary_symbols": node.get("beneficiary_tickers", []),
            "vulnerable_symbols": node.get("vulnerable_tickers", []),
            "vulnerable_segments": node.get("vulnerable_segments", []),
            "source": node.get("source", "built-in"),
            "discovered_at": node.get("discovered_at"),
            "first_seen_at": act.get("first_seen_at"),
            "last_seen_at": act.get("last_seen_at"),
        })
    return {"themes": themes}


@app.post("/api/kill")
def trigger_kill_switch():
    """Emergency stop: square off everything (both books) and latch trading off for the day."""
    executor.square_off_all("manual kill switch")
    options_executor.square_off_all("manual kill switch")
    options_executor.halted_for_day = True
    system_control.halt("Manual kill switch", for_day=True)
    return {"message": "System HALTED. All positions squared off.", "trading_enabled": False}


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    with open(_UI_PATH, "r") as f:
        return f.read()


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)

"""FII/DII cash-flow bias (roadmap Phase 2 #2).

Best-effort fetch of the latest provisional FII/DII net cash-market activity, turned
into a coarse daily bias (BULLISH / BEARISH / NEUTRAL) that *nudges* the VIX-derived
regime at the margins. This is deliberately defensive: the public sources can be
flaky or rate-limited, so every failure path falls back to NEUTRAL and the live
trading loop never blocks on it.

All fetches use trust_env=False to bypass the SOCKS5 broker proxy (that tunnel is for
Angel One SEBI compliance only) — same pattern as core.instruments / agents.sentiment.
"""
import time
import logging
import threading

import requests

from config import settings

logger = logging.getLogger("Flows")

# NSE's provisional FII/DII cash figures (₹ crore). Needs a homepage cookie first.
_NSE_HOME = "https://www.nseindia.com"
_NSE_FIIDII = "https://www.nseindia.com/api/fiidiiTradeReact"
_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

# Net |buy| above this (₹ crore) tilts the bias; smaller is treated as NEUTRAL.
_BIAS_THRESHOLD_CR = settings.FLOW_BIAS_THRESHOLD_CR
_REFRESH_TTL_SECONDS = 6 * 60 * 60  # provisional flows update at most a couple times/day

_lock = threading.Lock()
_state = {"bias": "NEUTRAL", "fii_net": None, "dii_net": None, "source": "init", "ts": 0.0}


def _parse_net(entry: dict) -> float:
    """Pull a net cash value (₹ crore) out of an NSE fiidii row, tolerating strings."""
    for key in ("netValue", "net", "netvalue"):
        if key in entry:
            try:
                return float(str(entry[key]).replace(",", ""))
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _fetch_nse():
    """Return (fii_net, dii_net) in ₹ crore from NSE, or raise."""
    session = requests.Session()
    session.trust_env = False
    session.headers.update(_BROWSER_HEADERS)
    # Prime cookies from the homepage, then hit the JSON endpoint.
    session.get(_NSE_HOME, timeout=15)
    resp = session.get(_NSE_FIIDII, timeout=15)
    resp.raise_for_status()
    rows = resp.json()
    fii_net = dii_net = None
    for row in rows:
        cat = (row.get("category") or "").upper()
        if "FII" in cat or "FPI" in cat:
            fii_net = _parse_net(row)
        elif "DII" in cat:
            dii_net = _parse_net(row)
    if fii_net is None and dii_net is None:
        raise RuntimeError("NSE fiidii response had no FII/DII rows")
    return (fii_net or 0.0), (dii_net or 0.0)


def _classify(fii_net: float, dii_net: float) -> str:
    net = (fii_net or 0.0) + (dii_net or 0.0)
    if net >= _BIAS_THRESHOLD_CR:
        return "BULLISH"
    if net <= -_BIAS_THRESHOLD_CR:
        return "BEARISH"
    return "NEUTRAL"


def refresh(force: bool = False) -> dict:
    """Refresh the cached flow bias (throttled). Always returns a snapshot; never raises."""
    with _lock:
        fresh = (time.time() - _state["ts"]) < _REFRESH_TTL_SECONDS
        if fresh and not force and _state["source"] != "init":
            return dict(_state)
    try:
        fii_net, dii_net = _fetch_nse()
        bias = _classify(fii_net, dii_net)
        snap = {"bias": bias, "fii_net": fii_net, "dii_net": dii_net,
                "source": "NSE", "ts": time.time()}
        logger.info(f"FII/DII flow bias: {bias} (FII {fii_net:+.0f} cr, DII {dii_net:+.0f} cr).")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"FII/DII flow fetch failed ({e}); bias NEUTRAL.")
        snap = {"bias": "NEUTRAL", "fii_net": None, "dii_net": None,
                "source": "fallback", "ts": time.time()}
    with _lock:
        _state.update(snap)
        return dict(_state)


def daily_bias() -> str:
    """Coarse BULLISH / BEARISH / NEUTRAL bias, refreshing lazily when stale."""
    with _lock:
        stale = (time.time() - _state["ts"]) >= _REFRESH_TTL_SECONDS or _state["source"] == "init"
    if stale:
        return refresh()["bias"]
    with _lock:
        return _state["bias"]


def snapshot() -> dict:
    """Full cached flow state for the UI (bias + net values + source)."""
    with _lock:
        return dict(_state)

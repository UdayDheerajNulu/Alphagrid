"""Intraday price-action layer — deterministic technical confirmation & ranking.

Turns the agents' narrative picks into trades that price action actually supports.
For each candidate it reads the live tick stream and computes:
  - VWAP side          (long wants price above VWAP, short below)
  - opening-range break (first 15 min high/low)
  - short-term momentum (rate of change)
  - relative strength   (vs the NIFTY 50 index)
  - ATR                 (intraday volatility → volatility-scaled stops)
then VETOES candidates whose price action disagrees with the intended direction and
SCORES / ranks the survivors so "news named 5 stocks" becomes "take the best 1–2".

All inputs come from core.state.market_state; there is no LLM and no network I/O here.
This is the edge that was missing on 2026-06-24, when 5 longs were opened on narrative
alone with no check that the names were actually moving up.
"""
import logging
from typing import List, Dict, Any, Tuple

from core.state import market_state

logger = logging.getLogger("Indicators")

# Signal thresholds (fractions: 0.001 = 0.1%).
_MOM_THR = 0.001
_RS_THR = 0.0005
_VETO_SCORE = -2          # net agreement this far against the trade ⇒ veto
_MIN_TICKS_FOR_LIQUIDITY = 8
_MIN_ATR_FRAC = 0.0005    # ATR floor as a fraction of price (else treat as unavailable)


def _prices(token: str) -> List[float]:
    return [p for (_ts, p, _v) in market_state.get_history(token)]


def vwap(token: str) -> float:
    return market_state.get_vwap(token)


def opening_range(token: str) -> Tuple[float, float]:
    return market_state.get_opening_range(token)


def ema(token: str, n: int) -> float:
    prices = _prices(token)
    if not prices:
        return 0.0
    k = 2.0 / (n + 1)
    e = prices[0]
    for p in prices[1:]:
        e = p * k + e * (1 - k)
    return e


def momentum(token: str, lookback: int = 20) -> float:
    """Rate of change over the last `lookback` ticks (fraction)."""
    prices = _prices(token)
    if len(prices) < 2:
        return 0.0
    past = prices[-lookback - 1] if len(prices) > lookback else prices[0]
    last = prices[-1]
    return (last - past) / past if past else 0.0


def atr(token: str, window: int = 30) -> float:
    """Intraday volatility proxy = realized price range over the last `window` ticks.
    (We stream ticks, not OHLC bars, so the recent high-low range is the natural unit.)
    Returns 0.0 when history is too thin or the range is negligibly small, so the engine
    falls back to percentage stops."""
    prices = _prices(token)
    if len(prices) < 5:
        return 0.0
    recent = prices[-window:]
    rng = max(recent) - min(recent)
    last = prices[-1]
    if last > 0 and rng < _MIN_ATR_FRAC * last:
        return 0.0
    return rng


def relative_strength(token: str, nifty_token: str, lookback: int = 20) -> float:
    if not nifty_token:
        return momentum(token, lookback)
    return momentum(token, lookback) - momentum(nifty_token, lookback)


def liquidity_ok(token: str) -> bool:
    return len(market_state.get_history(token)) >= _MIN_TICKS_FOR_LIQUIDITY


def _directional_signals(token: str, nifty_token: str) -> Tuple[Dict[str, int], float, int]:
    """Return (per-signal dict, ltp, raw bullish score in [-4, +4]). Positive = bullish."""
    ltp = market_state.get_ltp(token)
    vw = vwap(token)
    orh, orl = opening_range(token)
    mom = momentum(token)
    rs = relative_strength(token, nifty_token)

    vwap_sig = 0
    if vw > 0:
        vwap_sig = 1 if ltp > vw else -1
    or_sig = 0
    if orh > 0 and ltp > orh:
        or_sig = 1
    elif orl > 0 and ltp < orl:
        or_sig = -1
    mom_sig = 1 if mom > _MOM_THR else (-1 if mom < -_MOM_THR else 0)
    rs_sig = 1 if rs > _RS_THR else (-1 if rs < -_RS_THR else 0)

    signals = {"vwap": vwap_sig, "opening_range": or_sig, "momentum": mom_sig, "rel_strength": rs_sig}
    return signals, ltp, vwap_sig + or_sig + mom_sig + rs_sig


def confirm_and_rank(candidates: List[Dict[str, Any]], nifty_token: str = "") -> Dict[str, List[Dict[str, Any]]]:
    """candidates: [{symbol, token, direction 'LONG'|'SHORT', conviction, source,
    veto_floor (optional)}].

    veto_floor lets a candidate require a *stronger* veto threshold than the module
    default (used for theme names with no fresh news catalyst backing them — thesis
    alone shouldn't get the same pass as a name with a real trigger today).

    Returns {'survivors': [...ranked best-first...], 'vetoed': [...]}, each entry being the
    candidate enriched with `score`, `agree`, `atr` and human-readable `reasons` so the
    decision log can show exactly why each name was taken or rejected.
    """
    survivors, vetoed = [], []
    for c in candidates:
        token = str(c.get("token", ""))
        direction = (c.get("direction") or "LONG").upper()
        ltp = market_state.get_ltp(token)

        if ltp <= 0:
            vetoed.append({**c, "reasons": ["no live price"]})
            continue

        signals, ltp, bullish = _directional_signals(token, nifty_token)
        # Agreement with the *intended* direction (long likes bullish; short likes bearish).
        agree = bullish if direction == "LONG" else -bullish

        a = atr(token)
        # Thin tick history → no reliable trend read AND no ATR to size a stop, so the stop
        # collapses to the tiny % fallback and gets whipsawed out within minutes (observed live
        # 2026-06-29, where a mid-session restart wiped the tick history and the book then traded
        # names on <8 ticks). Veto rather than trade blind until enough history accumulates.
        if not liquidity_ok(token):
            vetoed.append({**c, "score": agree, "atr": a,
                           "reasons": [f"thin history (<{_MIN_TICKS_FOR_LIQUIDITY} ticks) — too little to size a stop"]})
            continue

        side = "above" if signals["vwap"] > 0 else ("below" if signals["vwap"] < 0 else "≈")
        detail = (f"{direction.lower()} agree {agree:+d} (vwap {side}, OR {signals['opening_range']:+d}, "
                  f"mom {signals['momentum']:+d}, RS {signals['rel_strength']:+d})")

        floor = c.get("veto_floor", _VETO_SCORE)
        if agree <= floor:
            vetoed.append({**c, "score": agree, "atr": a, "reasons": [f"price action disagrees: {detail}"]})
            continue

        # Conviction breaks ties between equally-confirmed names.
        score = agree + float(c.get("conviction", 0.0) or 0.0)
        survivors.append({**c, "score": round(score, 3), "agree": agree, "atr": a,
                          "reasons": [detail]})

    survivors.sort(key=lambda x: x["score"], reverse=True)
    return {"survivors": survivors, "vetoed": vetoed}

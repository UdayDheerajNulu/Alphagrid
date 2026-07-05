"""Deterministic equity decision core — shared by live trading and the backtest.

This is the part of the strategy that does NOT depend on the live LLM news agent:
regime×bias → entry mode, candidate construction (theme "always-watch" names plus any
injected news picks), and the diversification caps that turn ranked survivors into orders.

News is an *injected input* (`news_targets` / `news_conviction`), not a hard-wired call:
  - In production, main.py passes the news agent's aligned target_symbols + confidence.
  - In the backtest (scripts/backtest.py), there is no news to replay, so it passes none —
    leaving the pure theme + price-action path, which is exactly the deterministic machinery
    the 2026-06-29 post-mortem wants to tune (stops/ATR/cooldown/cost), reproducible offline.

Extracted verbatim from main.py's decision loop so both paths run identical logic — the only
difference between live and backtest is whether news names are supplied. The price-action
confirmation (core.indicators.confirm_and_rank) and the engine/cost/risk model
(execution.paper_engine) are reused unchanged by both callers.
"""
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from config import settings
from core import indicators
from core.state import market_state


def daily_trend_direction(prior_closes: List[float], lookback: Optional[int] = None) -> str:
    """Higher-timeframe direction: NIFTY's most recent daily close vs its N-day SMA, using
    only days STRICTLY BEFORE today (no lookahead). One stable LONG/SHORT/NEUTRAL bias for
    the whole session — the standard 'trade with the trend' filter. NEUTRAL until enough
    history. Shared by live and backtest; only the source of `prior_closes` differs."""
    lb = lookback or settings.TREND_SMA_DAYS
    if len(prior_closes) < lb:
        return "NEUTRAL"
    sma = sum(prior_closes[-lb:]) / lb
    last = prior_closes[-1]
    if last > sma:
        return "LONG"
    if last < sma:
        return "SHORT"
    return "NEUTRAL"


def market_direction(nifty_token: str) -> str:
    """Intraday direction read from the NIFTY index itself: LONG / SHORT / NEUTRAL.

    Direction = the index's own momentum + opening-range break (the same price-action
    signals the equity layer uses), NOT the VIX level. Needs at least one confirming
    signal with nothing opposing; otherwise NEUTRAL (stand aside). Available identically
    live and in the backtest, since both feed NIFTY ticks into market_state."""
    tok = str(nifty_token)
    ltp = market_state.get_ltp(tok)
    if ltp <= 0:
        return "NEUTRAL"
    mom = indicators.momentum(tok)
    orh, orl = indicators.opening_range(tok)
    score = 0
    if mom > settings.TREND_MOM_THR:
        score += 1
    elif mom < -settings.TREND_MOM_THR:
        score -= 1
    if orh > 0 and ltp > orh:
        score += 1
    elif orl > 0 and ltp < orl:
        score -= 1
    if score >= 1:
        return "LONG"
    if score <= -1:
        return "SHORT"
    return "NEUTRAL"


def base_mode(regime: str, bias: str, market_dir: Optional[str] = None) -> str:
    """Fuse market regime + FII/DII flow bias into an entry mode: LONG / SHORT / PAIRS /
    MONITOR. Two direction sources, selected by settings.USE_TREND_DIRECTION:

    • Trend mode (fix #1): direction comes from the NIFTY index's own intraday trend
      (`market_dir`); VIX only forces MONITOR on HIGH_VOL. Bias still vetoes counter-trend.
    • Legacy mode (default): the VIX-derived `regime` is the direction proxy (BULL→LONG,
      BEAR→SHORT, SIDEWAYS→PAIRS), nudged/vetoed by bias. Unchanged behavior."""
    if settings.USE_TREND_DIRECTION:
        if regime == "HIGH_VOL":
            return "MONITOR"
        base = market_dir if market_dir in ("LONG", "SHORT") else "MONITOR"
        if base == "LONG" and bias == "BEARISH":
            base = "MONITOR"
        elif base == "SHORT" and bias == "BULLISH":
            base = "MONITOR"
        return base

    base = {"BULL": "LONG", "BEAR": "SHORT", "SIDEWAYS": "PAIRS"}.get(regime, "MONITOR")
    if base == "PAIRS" and bias == "BULLISH":
        base = "LONG"
    elif base == "PAIRS" and bias == "BEARISH":
        base = "SHORT"
    elif base == "LONG" and bias == "BEARISH":
        base = "MONITOR"   # heavy institutional selling — stand aside from new longs
    elif base == "SHORT" and bias == "BULLISH":
        base = "MONITOR"
    return base


def build_candidates(
    mode: str,
    symbol_to_token: Dict[str, str],
    theme_beneficiaries: List[str],
    theme_vulnerable: List[str],
    news_targets: Optional[List[str]] = None,
    news_conviction: float = 0.5,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Build the directional candidate set for a LONG/SHORT cycle.

    Sources, fused exactly as the live loop does:
      - news_targets (injected; EMPTY in the backtest) — names the news agent picked that
        already align with the regime direction. conviction = news_conviction.
      - theme always-watch — beneficiaries on LONG / vulnerable names on SHORT, scanned
        every cycle independent of news. A theme-only name carries THEME_ONLY_VETO_FLOOR
        (a stricter price-action bar — thesis alone gets no free pass).
    When a name appears in BOTH, conviction is *stacked* (not deduped), so genuine
    news+theme overlap ranks higher.

    Returns (candidates, not_streamed) where not_streamed = names with no live token
    (surfaced, never silently dropped). For non-directional modes returns ([], []).
    """
    if mode not in ("LONG", "SHORT"):
        return [], []
    direction = "LONG" if mode == "LONG" else "SHORT"
    candidates_by_symbol: Dict[str, Dict[str, Any]] = {}
    not_streamed: List[str] = []

    # primary: injected news picks aligned with the regime direction
    for sym in (news_targets or []):
        s = sym.upper()
        tok = symbol_to_token.get(s)
        if tok:
            candidates_by_symbol[s] = {
                "symbol": s, "token": tok, "direction": direction,
                "conviction": news_conviction, "source": "news",
            }
        else:
            not_streamed.append(s)

    # always-watch: theme winners (LONG) / losers (SHORT), every cycle
    theme_universe = theme_beneficiaries if mode == "LONG" else theme_vulnerable
    for sym in theme_universe:
        s = sym.upper()
        tok = symbol_to_token.get(s)
        if not tok:
            not_streamed.append(s)
            continue
        if s in candidates_by_symbol:
            # conviction stacking: news + theme both support this name.
            candidates_by_symbol[s]["conviction"] += settings.THEME_BASE_CONVICTION
            candidates_by_symbol[s]["source"] += "+theme"
        else:
            candidates_by_symbol[s] = {
                "symbol": s, "token": tok, "direction": direction,
                "conviction": settings.THEME_BASE_CONVICTION, "source": "theme",
                "veto_floor": settings.THEME_ONLY_VETO_FLOOR,
            }

    return list(candidates_by_symbol.values()), not_streamed


def select_and_execute(executor, survivors, action, sectors, token_to_symbol, reasoning):
    """Apply per-catalyst / per-sector / max-open caps to the ranked survivors, then send
    each as an order through `executor`. This is the diversification the 2026-06-24 book
    lacked (5 correlated longs from a single headline). Returns the list of symbol names
    that actually opened. `executor` is passed in so the live book and the backtest book
    share one implementation."""
    open_count = len(executor.positions)
    sector_count: Dict[str, int] = {}
    for tok in list(executor.positions.keys()):
        sec = sectors.get(token_to_symbol.get(tok, tok), "OTHER")
        sector_count[sec] = sector_count.get(sec, 0) + 1

    chosen = []
    for cand in survivors:
        if len(chosen) >= settings.MAX_PER_CATALYST:
            break
        if open_count + len(chosen) >= settings.MAX_OPEN_POSITIONS:
            break
        tok = str(cand["token"])
        if tok in executor.positions:        # no pyramiding (engine guards this too)
            continue
        sec = sectors.get(cand["symbol"], "OTHER")
        if sector_count.get(sec, 0) >= settings.MAX_PER_SECTOR:
            continue
        chosen.append(cand)
        sector_count[sec] = sector_count.get(sec, 0) + 1

    executed = []
    for cand in chosen:
        tok = str(cand["token"])
        note = f"{reasoning} | {cand['source']} score={cand.get('score', '')} {'; '.join(cand.get('reasons', []))}"
        executor.process_order_signal(SimpleNamespace(action=action, target_tokens=[tok], reasoning=note))
        if tok in executor.positions:        # confirm it actually filled
            executed.append(cand["symbol"])
    return executed

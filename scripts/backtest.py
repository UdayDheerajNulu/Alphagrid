"""Deterministic-core backtest — replay historical candles through the live engine.

Replays cached Angel One 1-min candles (core/historical.py) through the SAME strategy
core (core/strategy.py), price-action layer (core/indicators.py), and paper engine +
cost/risk model (execution/paper_engine.py) that trade live — with the news leg OFF
(news_targets=[]). This isolates and lets us tune the deterministic machinery the
2026-06-29 post-mortem flagged (stop distance, ATR multiplier, reward:risk, re-entry
cooldown, thin-history veto, cost drag) without waiting for a clean live day.

Fidelity / honesty (also printed in the report):
  • Intrabar stop/target ordering is unknowable from OHLC → we feed the ADVERSE extreme
    first (stop-first), a conservative/pessimistic bias.
  • No lookahead: the entry decision is made on bar t's CLOSE and filled at bar t+1's OPEN.
  • Indicators run on a per-MINUTE series (one history entry per bar), vs live's
    ~per-second ticks — an inherent consequence of 1-min data, not a bug.
  • Flow bias is NEUTRAL in v1, so mid-VIX SIDEWAYS days under-trade; clear BULL(<13)/
    BEAR(>16) VIX days still fire directionally. Measures mechanics, not news alpha.

Run from the project root (after scripts/fetch_history.py has populated the cache):
    python -m scripts.backtest [--start 2026-04-01] [--end 2026-06-30] [--interval ONE_MINUTE]
"""
import os
import sys
import argparse

# Route the fills/equity audit to a throwaway DB so we never touch the real trades.db.
os.environ.setdefault("TRADE_DB_PATH", "/tmp/alphagrid_backtest.db")
if os.path.exists(os.environ["TRADE_DB_PATH"]):
    os.remove(os.environ["TRADE_DB_PATH"])

import logging  # noqa: E402
from datetime import datetime  # noqa: E402

from config import settings  # noqa: E402
from core import clock, historical, indicators, instruments, strategy  # noqa: E402
from core.state import market_state, market_phase  # noqa: E402
from execution.paper_engine import PaperTradingEngine  # noqa: E402
from agents.regime import RegimeClassifierAgent  # noqa: E402
from database.supply_chain import StructuredSupplyChainDB  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(message)s")
logger = logging.getLogger("Backtest")

IST = clock.IST
_BIAS = "NEUTRAL"   # v1: no historical FII/DII backfill (documented caveat)


def _parse_ts(ts: str) -> datetime:
    """Angel One candle ts like '2026-03-10T09:15:00+05:30' -> aware datetime."""
    return datetime.fromisoformat(ts)


def _build_universe():
    """Resolve the theme always-watch names + indices to tokens, plus the lookup maps the
    strategy core needs. Mirrors main.py's wiring but with no live feed."""
    db = StructuredSupplyChainDB()
    beneficiaries = db.beneficiary_symbols()
    vulnerable = db.vulnerable_symbols()
    token_by_symbol = instruments.resolve_watchlist(beneficiaries + vulnerable)
    nifty = str(instruments.find_index_token("Nifty 50") or settings.NIFTY_TOKEN)
    vix = str(instruments.find_index_token("India VIX") or settings.VIX_TOKEN)
    try:
        sectors = instruments.nifty200_sectors()
    except Exception:  # noqa: BLE001
        sectors = {}
    symbol_to_token = {s.upper(): t for s, t in token_by_symbol.items()}
    token_to_symbol = {t: s for s, t in token_by_symbol.items()}
    return {
        "beneficiaries": beneficiaries, "vulnerable": vulnerable,
        "equity_tokens": list(token_by_symbol.values()),
        "nifty": nifty, "vix": vix, "sectors": sectors,
        "symbol_to_token": symbol_to_token, "token_to_symbol": token_to_symbol,
    }


def _decide(executor, regime, uni, market_dir):
    """Make the entry decision at a bar close — same path as live, news OFF. Returns
    (mode, survivors) to be filled at the next bar's open, or None if no directional setup.
    `market_dir` is the day's trend direction (fix #1), ignored by base_mode in legacy mode."""
    mode = strategy.base_mode(regime, _BIAS, market_dir=market_dir)
    if mode not in ("LONG", "SHORT"):
        return None
    candidates, _ = strategy.build_candidates(
        mode, uni["symbol_to_token"],
        theme_beneficiaries=uni["beneficiaries"], theme_vulnerable=uni["vulnerable"],
        news_targets=[], news_conviction=0.5,
    )
    if not candidates:
        return None
    ranked = indicators.confirm_and_rank(candidates, uni["nifty"])
    return (mode, ranked["survivors"]) if ranked["survivors"] else None


def _fill_pending(executor, pending, uni):
    if not pending:
        return
    mode, survivors = pending
    action = "BUY" if mode == "LONG" else "SELL"
    strategy.select_and_execute(executor, survivors, action,
                                uni["sectors"], uni["token_to_symbol"], "backtest")


def run_day(day: str, uni: dict, interval: str, market_dir: str) -> dict:
    """Replay one IST trading day. Fresh engine (flat start, intraday). Returns day stats.
    `market_dir` is the day's trend direction (fix #1); None/ignored in legacy mode."""
    executor = PaperTradingEngine(initial_capital=settings.INITIAL_CAPITAL)
    executor.set_symbol_map({**uni["token_to_symbol"], uni["nifty"]: "NIFTY 50"})
    regime_unit = RegimeClassifierAgent()

    # Per-token candle series for the day, indexed by bar timestamp.
    series = {}
    for tok in uni["equity_tokens"] + [uni["nifty"], uni["vix"]]:
        rows = historical.candles_for_day(tok, day, interval)
        if rows:
            series[tok] = {r[0]: r[1:] for r in rows}   # ts -> (o,h,l,c,v)
    if not series:
        return {"day": day, "traded": 0, "net": 0.0, "fees": 0.0, "regimes": set(), "skipped": True}

    timeline = sorted({ts for s in series.values() for ts in s})
    cum_vol = {tok: 0 for tok in series}
    pending = None
    squared_off = False
    regimes_seen = set()

    for ts in timeline:
        clock.set_sim_time(_parse_ts(ts))
        present = [(tok, series[tok][ts]) for tok in series if ts in series[tok]]

        # A. OPEN of bar t — mark to the open print, fill orders decided at t-1's close.
        for tok, (o, h, l, c, v) in present:
            if tok == uni["vix"]:
                continue
            market_state.set_mark(tok, o)
        executor.enforce_risk()
        _fill_pending(executor, pending, uni)
        pending = None

        # B. Intrabar extremes for stop/target detection (adverse extreme first).
        for tok, (o, h, l, c, v) in present:
            if tok in (uni["vix"], uni["nifty"]):
                continue
            pos = executor.positions.get(tok)
            order = [l, h] if (pos is None or pos.qty > 0) else [h, l]
            for px in order:
                market_state.set_mark(tok, px)
                executor.enforce_risk()

        # C. CLOSE of bar t — commit ONE history entry per bar (indicators + VWAP).
        for tok, (o, h, l, c, v) in present:
            if tok == uni["vix"]:
                market_state.set_vix(c)            # regime input; no history needed
                continue
            cum_vol[tok] += int(v)
            market_state.update_ticker(tok, c, volume=cum_vol[tok], high=h, low=l)
        executor.enforce_risk()

        # D. Square-off at 15:15, else decide at the close for a t+1 open fill.
        phase = market_phase()
        if phase in ("SQUARE_OFF", "CLOSED"):
            if not squared_off and executor.positions:
                executor.square_off_all("intraday square-off (backtest)")
                squared_off = True
        elif phase == "OPEN":
            regime = regime_unit.detect_regime()
            regimes_seen.add(regime)
            pending = _decide(executor, regime, uni, market_dir)

    # Safety: close anything left open at the last bar's close price.
    if executor.positions:
        executor.square_off_all("end-of-day flat (backtest)")

    snap = executor.get_portfolio_snapshot()
    return {
        "day": day,
        "traded": executor.trade_count,
        "net": executor.realized_pnl_net,
        "gross": executor.realized_pnl,
        "fees": executor.total_fees,
        "wins": executor.wins,
        "losses": executor.losses,
        "dq_exits": executor.data_quality_exits,
        "regimes": regimes_seen,
        "skipped": False,
    }


def _closed_trade_pnls(db_path: str):
    """Read every closing fill's net P&L from the throwaway audit DB for win/loss stats."""
    import sqlite3
    con = sqlite3.connect(db_path)
    try:
        cur = con.execute(
            "SELECT realized_pnl FROM fills WHERE side IN ('CLOSE_LONG','COVER_SHORT')")
        return [r[0] for r in cur.fetchall()]
    finally:
        con.close()


def _report(days: list, interval: str):
    traded_days = [d for d in days if not d["skipped"]]
    total_net = sum(d["net"] for d in traded_days)
    total_fees = sum(d["fees"] for d in traded_days)
    total_gross = sum(d.get("gross", 0.0) for d in traded_days)
    total_trades = sum(d["traded"] for d in traded_days)
    wins = sum(d["wins"] for d in traded_days)
    losses = sum(d["losses"] for d in traded_days)
    days_with_trades = sum(1 for d in traded_days if d["traded"] > 0)

    # Equity curve / max drawdown over the cumulative day-net series.
    cum, peak, max_dd = settings.INITIAL_CAPITAL, settings.INITIAL_CAPITAL, 0.0
    for d in traded_days:
        cum += d["net"]
        peak = max(peak, cum)
        max_dd = max(max_dd, (peak - cum) / peak * 100.0 if peak else 0.0)

    pnls = _closed_trade_pnls(os.environ["TRADE_DB_PATH"])
    win_sum = sum(p for p in pnls if p >= 0)
    loss_sum = -sum(p for p in pnls if p < 0)
    profit_factor = (win_sum / loss_sum) if loss_sum > 0 else float("inf")
    avg_win = (win_sum / sum(1 for p in pnls if p >= 0)) if any(p >= 0 for p in pnls) else 0.0
    avg_loss = (loss_sum / sum(1 for p in pnls if p < 0)) if any(p < 0 for p in pnls) else 0.0
    win_rate = (wins / (wins + losses) * 100.0) if (wins + losses) else 0.0

    # Regime breakdown (count of days that saw each regime).
    regime_days = {}
    for d in traded_days:
        for r in d["regimes"]:
            regime_days[r] = regime_days.get(r, 0) + 1

    print("\n" + "=" * 64)
    print(f"  BACKTEST REPORT  ({interval}, news OFF, bias={_BIAS})")
    print("=" * 64)
    print(f"  Trading days replayed : {len(traded_days)}  "
          f"({days_with_trades} with ≥1 trade, {len(traded_days) - days_with_trades} flat)")
    print(f"  Net P&L (strategy)    : ₹{total_net:>14,.2f}")
    print(f"  Gross P&L (pre-cost)  : ₹{total_gross:>14,.2f}")
    print(f"  Fee drag              : ₹{total_fees:>14,.2f}   "
          f"({(total_fees / abs(total_gross) * 100.0) if total_gross else 0:.1f}% of |gross|)")
    print(f"  Round-trips           : {len(pnls)}   ({total_trades} fills, {total_trades and len(pnls)})")
    print(f"  Win rate              : {win_rate:.1f}%   ({wins}W / {losses}L)")
    print(f"  Profit factor         : {profit_factor:.2f}   "
          f"(Σwin ₹{win_sum:,.0f} / Σloss ₹{loss_sum:,.0f})")
    print(f"  Avg win / avg loss    : ₹{avg_win:,.0f} / ₹{avg_loss:,.0f}")
    print(f"  Max drawdown          : {max_dd:.2f}%")
    print(f"  Trades / day          : {(total_trades / len(traded_days)) if traded_days else 0:.1f}")
    print(f"  Regime day-coverage   : {regime_days}")
    print("-" * 64)
    print("  Caveats: stop-first intrabar; decide@close→fill@next-open (no lookahead);")
    print("  per-minute indicators; NEUTRAL bias under-trades SIDEWAYS. Tunes mechanics,")
    print("  not news alpha. See scripts/backtest.py header.")
    print("=" * 64)
    return total_net


def main():
    ap = argparse.ArgumentParser(description="Deterministic-core backtest")
    ap.add_argument("--start", default=None, help="YYYY-MM-DD (inclusive); default = earliest cached")
    ap.add_argument("--end", default=None, help="YYYY-MM-DD (inclusive); default = latest cached")
    ap.add_argument("--interval", default="ONE_MINUTE")
    args = ap.parse_args()

    all_days = historical.trading_days(args.interval)
    if not all_days:
        print(f"No cached candles for interval {args.interval}. Run scripts.fetch_history first.")
        return 1
    days = [d for d in all_days
            if (args.start is None or d >= args.start) and (args.end is None or d <= args.end)]
    if not days:
        print(f"No cached days in range {args.start}..{args.end} (cache spans {all_days[0]}..{all_days[-1]}).")
        return 1

    uni = _build_universe()
    print(f"Replaying {len(days)} day(s) {days[0]}..{days[-1]} | "
          f"{len(uni['equity_tokens'])} equity names + NIFTY + VIX"
          f"{' | trend-direction ON (' + settings.TREND_SOURCE + ')' if settings.USE_TREND_DIRECTION else ''}")

    # Fix #1: precompute NIFTY's daily close series across ALL cached days, so each replay day's
    # trend direction uses only strictly-earlier closes (no lookahead, includes pre-range warmup).
    nifty_close_by_day = {}
    if settings.USE_TREND_DIRECTION and settings.TREND_SOURCE == "daily":
        for d in all_days:
            rows = historical.candles_for_day(uni["nifty"], d, args.interval)
            if rows:
                nifty_close_by_day[d] = rows[-1][4]   # last bar's close

    def _market_dir(day):
        if not settings.USE_TREND_DIRECTION:
            return None
        if settings.TREND_SOURCE == "daily":
            prior = [nifty_close_by_day[d] for d in all_days if d < day and d in nifty_close_by_day]
            return strategy.daily_trend_direction(prior)
        return None   # intraday source is resolved live; daily is the backtest path

    results = []
    try:
        for day in days:
            results.append(run_day(day, uni, args.interval, _market_dir(day)))
            r = results[-1]
            if not r["skipped"]:
                print(f"  {day}: net ₹{r['net']:>12,.2f}  "
                      f"trades {r['traded']:>2}  W/L {r['wins']}/{r['losses']}  {sorted(r['regimes'])}")
    finally:
        clock.clear_sim_time()   # never leave the global clock pinned

    _report(results, args.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())

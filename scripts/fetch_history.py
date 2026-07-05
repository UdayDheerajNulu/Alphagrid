"""Fetch + cache Angel One historical candles for the backtest universe.

Universe = theme always-watch names (supply-chain DB beneficiaries + vulnerable) ∪
{NIFTY 50, India VIX} — exactly the deterministic candidate source the backtest replays,
kept small so the fetch is tractable. Cached idempotently in database/history.db, so
re-runs only fetch dates not already present.

Run from the project root:
    python -m scripts.fetch_history --days 90 --interval ONE_MINUTE
"""
import argparse
import logging
from datetime import timedelta

from config import settings          # noqa: F401  (import sets the SOCKS5 proxy env vars)
from core.clock import now_ist
from core import historical, instruments
from database.supply_chain import StructuredSupplyChainDB

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("FetchHistory")


def resolve_universe() -> dict:
    """Theme beneficiaries + vulnerable names resolved to feed tokens, plus the two
    indices the strategy needs (NIFTY 50 for relative-strength, India VIX for regime)."""
    db = StructuredSupplyChainDB()
    names = db.beneficiary_symbols() + db.vulnerable_symbols()
    token_by_symbol = instruments.resolve_watchlist(names)
    nifty = instruments.find_index_token("Nifty 50") or settings.NIFTY_TOKEN
    vix = instruments.find_index_token("India VIX") or settings.VIX_TOKEN
    token_by_symbol["NIFTY 50"] = str(nifty)
    token_by_symbol["INDIA VIX"] = str(vix)
    return token_by_symbol


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=90, help="calendar days back from today")
    ap.add_argument("--interval", default="ONE_MINUTE",
                    help="Angel One interval (ONE_MINUTE, FIVE_MINUTE, …)")
    ap.add_argument("--throttle", type=float, default=0.4,
                    help="seconds to sleep between requests (rate-limit courtesy)")
    args = ap.parse_args()

    if not settings.credentials_present():
        logger.error("Angel One credentials missing in .env — cannot fetch history.")
        return

    universe = resolve_universe()
    logger.info(f"Universe: {len(universe)} tokens — {list(universe)}")

    end = now_ist().date()
    start = end - timedelta(days=args.days)
    obj = historical.login()
    logger.info(f"Logged in. Fetching {args.interval} {start}..{end} for {len(universe)} tokens.")

    grand = 0
    for sym, token in universe.items():
        try:
            n = historical.fetch_token(obj, token, args.interval, start, end, throttle=args.throttle)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"  {sym} ({token}): fetch failed — {e}")
            continue
        grand += n
        logger.info(f"  {sym} ({token}): {n} candles cached")

    cov = historical.coverage(args.interval)
    logger.info(f"Done. {grand} candles fetched this run. "
                f"Cache coverage [{args.interval}]: dates {cov[0]}..{cov[1]}, "
                f"{cov[2]} tokens, {cov[3]} rows total.")


if __name__ == "__main__":
    main()

"""Fast risk-monitor loop (~1s), independent of the 15s decision loop.

Drives one OR MORE paper books (the equity engine and, since Track 8, the separate options
engine). Each tick, for every book:
  - mark to market (refresh peak equity for drawdown)
  - enforce per-position stop-loss / take-profit
  - intraday auto square-off at AUTO_SQUARE_OFF_TIME (then block new entries)
  - daily-loss cap: square off and latch trading off for the day
The PRIMARY (first / equity) book's daily-loss breach halts the whole system for the day (the
global system_control latch); a secondary (options) book's breach squares off only that book and
latches it via its own `halted_for_day` flag, so a bad options day can't stop the equity test.
Stop-loss enforcement at the 15s cadence would be far too coarse, hence this thread.
"""
import time
import logging

from config import settings
from core.state import system_control, market_phase
from database import trade_log

logger = logging.getLogger("RiskMonitor")

EQUITY_LOG_INTERVAL = 15  # seconds between equity-curve samples


def run_risk_monitor(engines):
    # Accept a single engine (back-compat) or a list; the first is the PRIMARY (equity) book.
    if not isinstance(engines, (list, tuple)):
        engines = [engines]
    engines = list(engines)
    primary = engines[0]
    logger.info(f"Risk monitor started for {len(engines)} book(s) (SL/TP, square-off, daily-loss cap).")
    last_equity_log = 0.0
    squared_off_today = False

    while True:
        try:
            phase = market_phase()
            live = phase in ("OPEN", "SQUARE_OFF")

            # Enforce stops/targets on every book while the market is live.
            if live:
                for eng in engines:
                    eng.enforce_risk()

            # Daily-loss cap, evaluated per book.
            if live:
                for eng in engines:
                    if eng is primary:
                        if (not system_control.halted_for_day
                                and eng.daily_pnl_pct() <= -abs(settings.MAX_DAILY_LOSS_PCT)):
                            eng.square_off_all(f"daily loss cap {settings.MAX_DAILY_LOSS_PCT}% breached")
                            system_control.halt("Daily loss cap breached", for_day=True)
                            squared_off_today = True
                    elif (not getattr(eng, "halted_for_day", False)
                          and eng.daily_pnl_pct() <= -abs(settings.MAX_DAILY_LOSS_PCT)):
                        # Options book breached its own cap: square it off and latch it off for the
                        # day WITHOUT halting the equity book (keeps the equity test independent).
                        eng.square_off_all(f"options daily loss cap {settings.MAX_DAILY_LOSS_PCT}% breached")
                        try:
                            eng.halted_for_day = True
                        except Exception:  # noqa: BLE001
                            pass

            # Intraday auto square-off window: every book.
            if phase == "SQUARE_OFF" and not squared_off_today:
                for eng in engines:
                    eng.square_off_all("intraday auto square-off (15:15)")
                system_control.halt("Intraday square-off window", for_day=True)
                squared_off_today = True

            # Reset the latches for a new trading day.
            if phase in ("PRE_OPEN", "CLOSED"):
                squared_off_today = False
                for eng in engines:
                    if getattr(eng, "halted_for_day", False):
                        eng.halted_for_day = False

            # Sample equity curve periodically. mark_to_market refreshes each book's peak equity;
            # the persisted curve tracks the PRIMARY (equity) book (the options book is surfaced
            # live via /api/state).
            now = time.time()
            if now - last_equity_log >= EQUITY_LOG_INTERVAL:
                snaps = [eng.mark_to_market() for eng in engines]
                psnap = snaps[0]
                trade_log.log_equity(
                    psnap["equity"], psnap["cash"], psnap["realized_pnl"], psnap["unrealized_pnl"]
                )
                last_equity_log = now

        except Exception as e:  # noqa: BLE001
            logger.error(f"Risk monitor tick error: {e}")

        time.sleep(1)

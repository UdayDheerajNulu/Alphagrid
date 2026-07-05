"""Injectable IST clock — the single source of "now" for the whole system.

Live trading uses the real wall clock (the default). The offline backtest
(scripts/backtest.py) replays historical days, so it needs the rest of the code —
session phase (OPEN/SQUARE_OFF), the daily history roll, and the opening-range
window — to believe it is some past date/time. Rather than thread a clock object
through every call site, we centralize "now" here: core.state.now_ist(),
market_phase(), and SharedMarketState's session/opening-range logic all read from
this module, so setting a simulated time once makes the entire decision + risk
machinery run against a historical bar with no other changes.

Real time is the default and the live path never calls set_sim_time(), so there is
zero behavioral change in production. The override is a plain module global: the
backtest is single-threaded replay, and live never writes it (concurrent reads of a
single reference are safe in CPython).
"""
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# When None, now_ist() returns the real wall clock. The backtest sets this to the
# timestamp of the bar it is currently replaying.
_sim_now: Optional[datetime] = None


def now_ist() -> datetime:
    """Current IST time — the simulated bar time during a backtest, else real time."""
    if _sim_now is not None:
        return _sim_now
    return datetime.now(IST)


def set_sim_time(dt: datetime) -> None:
    """Pin "now" to a simulated time (backtest only). dt must be IST-aware; a naive
    datetime is assumed to already be IST and tagged accordingly."""
    global _sim_now
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    _sim_now = dt


def clear_sim_time() -> None:
    """Revert to the real wall clock."""
    global _sim_now
    _sim_now = None


def is_simulated() -> bool:
    return _sim_now is not None

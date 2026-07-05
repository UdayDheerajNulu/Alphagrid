import os
import json
import time as _time
import threading
import logging
from collections import deque
from datetime import datetime, timedelta, time as dtime, date
from typing import Dict, Any, List, Optional, Tuple

from config import settings
from core.clock import IST, now_ist  # noqa: F401  (now_ist re-exported for `from core.state import now_ist`)

logger = logging.getLogger("SystemState")

# IST and now_ist are sourced from core.clock so the backtest can pin a simulated
# "now". now_ist is re-exported here because much of the codebase does
# `from core.state import now_ist`; market_phase() and SharedMarketState below now
# read the (possibly simulated) clock instead of datetime.now(IST) directly.


# --- DATA_DEGRADED latch persistence (survives a process restart) ---------------------------
# On 2026-06-29 the degradation breaker correctly latched and halted entries, but a mid-session
# RESTART reset the in-RAM latch and re-opened trading into a still-bad feed. Persisting the
# verdict means a restart on the same trading day comes back up already degraded.
def _degraded_state_path() -> str:
    return os.getenv("DEGRADED_STATE_PATH") or os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "database", "degraded_state.json"))


def save_degraded_state(day_iso: str, degraded: bool, fraction: float) -> None:
    try:
        with open(_degraded_state_path(), "w") as f:
            json.dump({"date": day_iso, "degraded": bool(degraded), "fraction": float(fraction)}, f)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not persist degraded state: {e}")


def load_degraded_state() -> Optional[dict]:
    try:
        with open(_degraded_state_path(), "r") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None

# How many recent ticks to retain per token for intraday indicators.
_HISTORY_MAXLEN = 240
# Opening-range capture window: first N minutes after market open.
_OPENING_RANGE_MINUTES = 15


class SharedMarketState:
    """Thread-safe RAM state updated with real-time ticks from the WebSocket thread.

    Beyond the latest LTP it now retains, per token, a bounded tick history plus
    session VWAP and opening-range accumulators (so the intraday price-action layer in
    core/indicators.py has the data it needs), and a feed-freshness timestamp (so the
    engine can refuse to trade on a dead/frozen feed — the bug that made every position
    mark flat all day on 2026-06-24)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._prices: Dict[str, float] = {}
        self._volumes: Dict[str, int] = {}
        self._india_vix: float = 15.0
        self._last_tick_at: float = 0.0          # time.monotonic() of the most recent tick of any kind
        # --- intraday history & accumulators (reset at the first tick of each IST day) ---
        self._session_date: Optional[date] = None
        self._history: Dict[str, deque] = {}     # token -> deque[(ts_monotonic, ltp, cum_vol)]
        self._vwap_pv: Dict[str, float] = {}     # token -> Σ(price × Δvol)
        self._vwap_vol: Dict[str, float] = {}    # token -> Σ(Δvol)
        self._last_cum_vol: Dict[str, int] = {}  # token -> last cumulative day volume seen
        self._or_high: Dict[str, float] = {}     # token -> opening-range high
        self._or_low: Dict[str, float] = {}      # token -> opening-range low
        self._atp: Dict[str, float] = {}         # token -> exchange average traded price (day VWAP) if delivered

    # --- daily reset (caller must hold self._lock) ---
    def _maybe_roll_session(self):
        today = now_ist().date()
        if self._session_date != today:
            self._session_date = today
            self._history.clear()
            self._vwap_pv.clear()
            self._vwap_vol.clear()
            self._last_cum_vol.clear()
            self._or_high.clear()
            self._or_low.clear()
            self._atp.clear()

    def _in_opening_range(self) -> bool:
        now = now_ist()
        try:
            oh, om = settings.MARKET_OPEN_TIME.split(":")
            open_dt = now.replace(hour=int(oh), minute=int(om), second=0, microsecond=0)
        except Exception:  # noqa: BLE001
            open_dt = now.replace(hour=9, minute=15, second=0, microsecond=0)
        return open_dt <= now <= open_dt + timedelta(minutes=_OPENING_RANGE_MINUTES)

    def update_ticker(self, token: str, ltp: float, volume: int = 0,
                      high: float = 0.0, low: float = 0.0, atp: float = 0.0):
        token = str(token)
        with self._lock:
            self._maybe_roll_session()
            self._prices[token] = ltp
            if volume:
                self._volumes[token] = volume
            if atp and atp > 0:
                self._atp[token] = atp
            self._last_tick_at = _time.monotonic()

            hist = self._history.get(token)
            if hist is None:
                hist = deque(maxlen=_HISTORY_MAXLEN)
                self._history[token] = hist
            hist.append((self._last_tick_at, ltp, volume))

            # VWAP from incremental volume (Angel One sends *cumulative* day volume).
            if volume:
                last_cum = self._last_cum_vol.get(token)
                if last_cum is not None and volume >= last_cum:
                    dvol = volume - last_cum
                    if dvol > 0:
                        self._vwap_pv[token] = self._vwap_pv.get(token, 0.0) + ltp * dvol
                        self._vwap_vol[token] = self._vwap_vol.get(token, 0.0) + dvol
                self._last_cum_vol[token] = volume

            # Opening-range capture (first N minutes after the open).
            if self._in_opening_range():
                self._or_high[token] = max(self._or_high.get(token, ltp), ltp, high)
                lo = low if low > 0 else ltp
                self._or_low[token] = min(self._or_low.get(token, ltp), ltp, lo)

    def set_mark(self, token: str, price: float):
        """Update ONLY the last price + freshness for a token, without touching the tick
        history / VWAP accumulators. Backtest-only: scripts/backtest.py feeds a bar's
        intrabar extremes (high/low) this way so stop/target detection sees them, while
        the indicator history stays one-entry-per-bar (the bar close, via update_ticker).
        The live feed never calls this, so it has no effect on production behavior."""
        token = str(token)
        with self._lock:
            self._prices[token] = price
            self._last_tick_at = _time.monotonic()

    def set_vix(self, vix_value: float):
        with self._lock:
            self._india_vix = vix_value
            self._last_tick_at = _time.monotonic()

    @property
    def india_vix(self) -> float:
        with self._lock:
            return self._india_vix

    # --- feed freshness (the data-quality guard) ---
    def feed_age_seconds(self) -> float:
        """Seconds since the last tick of any kind; inf if no tick ever received."""
        with self._lock:
            if self._last_tick_at == 0.0:
                return float("inf")
            return _time.monotonic() - self._last_tick_at

    def is_fresh(self, max_age: float) -> bool:
        return self.feed_age_seconds() <= max_age

    def get_ltp(self, token: str) -> float:
        with self._lock:
            return self._prices.get(str(token), 0.0)

    def get_all_prices(self) -> Dict[str, float]:
        with self._lock:
            return dict(self._prices)

    # --- intraday indicator inputs (read-only snapshots for core/indicators.py) ---
    def get_history(self, token: str) -> List[Tuple[float, float, int]]:
        with self._lock:
            hist = self._history.get(str(token))
            return list(hist) if hist else []

    def get_vwap(self, token: str) -> float:
        """Volume-weighted average price. Prefers the exchange's average-traded-price
        (true day VWAP) when delivered, else the locally accumulated VWAP, else 0."""
        token = str(token)
        with self._lock:
            atp = self._atp.get(token, 0.0)
            if atp > 0:
                return atp
            vol = self._vwap_vol.get(token, 0.0)
            if vol > 0:
                return self._vwap_pv.get(token, 0.0) / vol
            return 0.0

    def get_opening_range(self, token: str) -> Tuple[float, float]:
        """(high, low) of the opening-range window; (0, 0) if not captured yet."""
        token = str(token)
        with self._lock:
            return self._or_high.get(token, 0.0), self._or_low.get(token, 0.0)

    def get_market_snapshot(self, token: str) -> Dict[str, Any]:
        token = str(token)
        with self._lock:
            return {
                "ltp": self._prices.get(token, 0.0),
                "volume": self._volumes.get(token, 0),
                "vwap": self._atp.get(token, 0.0),
                "india_vix": self._india_vix,
            }


class SystemControl:
    """Shared trading-enable flag + halt reason, read by the orchestrator and the
    risk monitor, and toggled by the UI kill switch and the daily-loss cap."""

    def __init__(self):
        self._lock = threading.Lock()
        self._trading_enabled = True
        self._halt_reason = ""
        self._halted_for_day = False  # daily-loss / square-off latch: do not re-enable today
        # Feed-degradation verdict for the day (set by the orchestrator): when the live feed
        # is stale for too much of the session, new entries stop and the day is flagged so
        # its result reads as "feed down, not a valid test" rather than a misleading loss.
        self._data_degraded = False
        self._feed_degraded_fraction = 0.0

    def is_enabled(self) -> bool:
        with self._lock:
            return self._trading_enabled

    def set_data_degraded(self, degraded: bool, fraction: float = 0.0):
        with self._lock:
            self._data_degraded = bool(degraded)
            self._feed_degraded_fraction = float(fraction)

    @property
    def data_degraded(self) -> bool:
        with self._lock:
            return self._data_degraded

    @property
    def feed_degraded_fraction(self) -> float:
        with self._lock:
            return self._feed_degraded_fraction

    @property
    def halt_reason(self) -> str:
        with self._lock:
            return self._halt_reason

    @property
    def halted_for_day(self) -> bool:
        with self._lock:
            return self._halted_for_day

    def halt(self, reason: str, for_day: bool = False):
        with self._lock:
            self._trading_enabled = False
            self._halt_reason = reason
            if for_day:
                self._halted_for_day = True
        logger.warning(f"🛑 Trading halted: {reason}")

    def enable(self):
        with self._lock:
            if self._halted_for_day:
                logger.info("Enable ignored: system latched off for the rest of the day.")
                return
            self._trading_enabled = True
            self._halt_reason = ""


class AgentActivity:
    """Snapshot of what each agent decided, so the dashboard can show agent activity
    even on cycles where nothing trades (the common case). Keeps both the latest
    snapshot and a bounded rolling history so the UI can show a decision-log timeline."""

    def __init__(self, history_len: int = 60):
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {"ts": None, "note": "Waiting for first decision cycle…"}
        self._history: deque = deque(maxlen=history_len)

    def update(self, **fields):
        with self._lock:
            self._data = {"ts": now_ist().isoformat(timespec="seconds"), **fields}
            self._history.append(self._data)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._data)

    def history(self, limit: int = 60) -> List[Dict[str, Any]]:
        """Most-recent-first list of past cycle snapshots."""
        with self._lock:
            items = list(self._history)
        return list(reversed(items))[:limit]


# --- Global singletons importable across modules ---
market_state = SharedMarketState()
system_control = SystemControl()
agent_activity = AgentActivity()


# --- Market session helpers (IST) ---
def _parse_hhmm(value: str) -> dtime:
    hh, mm = value.split(":")
    return dtime(int(hh), int(mm))


def market_phase(now: datetime = None) -> str:
    """Return one of: CLOSED, PRE_OPEN, OPEN, SQUARE_OFF.

    OPEN        -> 09:15 .. AUTO_SQUARE_OFF_TIME (new entries allowed)
    SQUARE_OFF  -> AUTO_SQUARE_OFF_TIME .. 15:30 (close only, no new entries)
    CLOSED      -> outside session or weekend
    """
    now = now or now_ist()
    # Saturday/Sunday
    if now.weekday() >= 5:
        return "CLOSED"

    t = now.time()
    open_t = _parse_hhmm(settings.MARKET_OPEN_TIME)
    sqoff_t = _parse_hhmm(settings.AUTO_SQUARE_OFF_TIME)
    close_t = _parse_hhmm(settings.MARKET_CLOSE_TIME)

    if t < dtime(9, 0):
        return "CLOSED"
    if t < open_t:
        return "PRE_OPEN"
    if t < sqoff_t:
        return "OPEN"
    if t < close_t:
        return "SQUARE_OFF"
    return "CLOSED"


def is_entry_window(now: datetime = None) -> bool:
    """True only when new positions may be opened (regular OPEN phase)."""
    return market_phase(now) == "OPEN"

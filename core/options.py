"""Read-only options chain foundation (Track 5, phase 1 — NO TRADING HERE).

Resolves the nearest-expiry ATM±n NIFTY/BANKNIFTY option strikes from the scrip
master and streams their LTP + open interest, so option *data quality* can be
validated before any paper options engine (greeks, theta-aware MTM, margin, strategy)
is built on top of it — that engine is a separate, larger effort (deferred). This
module never touches execution.paper_engine, never emits an AgentDecision, and is
never wired into process_order_signal.

Angel One's SmartWebSocketV2 only delivers open_interest in SNAP_QUOTE mode (3), not
Quote mode (2) — verified against the SDK source — so option tokens are subscribed
separately from the equity Quote-mode batch (see core/websocket.py).
"""
import time
import logging
import threading
from datetime import datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from core import instruments

logger = logging.getLogger("Options")
IST = ZoneInfo("Asia/Kolkata")

# NSE index-option strike spacing. Extend if more underlyings are added.
_STRIKE_STEP = {"NIFTY": 50, "BANKNIFTY": 100}
_EXPIRY_FMT = "%d%b%Y"   # scrip master format, e.g. "07JUL2026"


def _parse_expiry(raw: str) -> Optional[datetime]:
    try:
        return datetime.strptime(raw.strip().upper(), _EXPIRY_FMT)
    except (ValueError, AttributeError):
        return None


def nearest_expiry(underlying: str) -> Optional[str]:
    """Soonest NIFTY/BANKNIFTY index-option expiry that hasn't passed yet, in the
    scrip master's own string format (so it round-trips back into a lookup)."""
    today = datetime.now(IST).date()
    best_str, best_date = None, None
    for row in instruments.load_master():
        if (row.get("exch_seg") != "NFO" or row.get("name") != underlying
                or row.get("instrumenttype") != "OPTIDX"):
            continue
        d = _parse_expiry(row.get("expiry", ""))
        if not d or d.date() < today:
            continue
        if best_date is None or d < best_date:
            best_date, best_str = d, row.get("expiry")
    return best_str


def atm_chain(underlying: str, spot: float, expiry: str, width: int = 3) -> List[dict]:
    """CE+PE contract rows for strikes within `width` steps of ATM, for one expiry.
    Each row: {symbol, token, strike, opt_type, underlying, expiry, lotsize, tick_size}.

    lotsize is carried through from the scrip master because options trade in *lots*
    (NIFTY 65, BANKNIFTY 30 …) — the paper options engine sizes in whole lots, not shares,
    so it must travel with the contract. tick_size (rupees) lets fills snap to a valid price."""
    step = _STRIKE_STEP.get(underlying, 50)
    if spot <= 0 or not expiry:
        return []
    atm = round(spot / step) * step
    wanted = {atm + k * step for k in range(-width, width + 1)}
    out = []
    for row in instruments.load_master():
        if (row.get("exch_seg") != "NFO" or row.get("name") != underlying
                or row.get("instrumenttype") != "OPTIDX" or row.get("expiry") != expiry):
            continue
        try:
            strike = float(row.get("strike", 0)) / 100.0
        except (TypeError, ValueError):
            continue
        if strike not in wanted:
            continue
        sym = row.get("symbol", "")
        opt_type = "CE" if sym.endswith("CE") else ("PE" if sym.endswith("PE") else None)
        if not opt_type:
            continue
        try:
            lotsize = int(float(row.get("lotsize", 0) or 0))
        except (TypeError, ValueError):
            lotsize = 0
        try:
            tick_size = float(row.get("tick_size", 0) or 0) / 100.0   # paise → rupees
        except (TypeError, ValueError):
            tick_size = 0.0
        out.append({"symbol": sym, "token": str(row.get("token")), "strike": strike,
                    "opt_type": opt_type, "underlying": underlying, "expiry": expiry,
                    "lotsize": lotsize, "tick_size": tick_size})
    return out


class OptionChainState:
    """Thread-safe read-only store for option ticks (LTP + open interest). Deliberately
    separate from core.state.SharedMarketState — options need different fields (OI,
    eventually IV/greeks) and must never be confused with the equity tradeable universe
    or its VWAP/ATR/opening-range accumulators."""

    def __init__(self):
        self._lock = threading.Lock()
        self._chain: Dict[str, dict] = {}   # token -> {symbol, strike, opt_type, underlying, expiry, ltp, oi}
        # Per-token monotonic timestamp of the last *price* update. Option ticks flow through
        # a separate SNAP_QUOTE subscription and do NOT bump market_state's global feed clock,
        # so a frozen *option* feed (while equities keep ticking) would slip past the global
        # staleness guard. The options engine marks/guards on this per-contract freshness.
        self._ltp_at: Dict[str, float] = {}   # token -> time.monotonic() of last ltp>0 update

    def register(self, rows: List[dict]):
        with self._lock:
            for r in rows:
                self._chain[r["token"]] = {**r, **self._chain.get(r["token"], {"ltp": 0.0, "oi": 0})}

    def tokens(self) -> List[str]:
        with self._lock:
            return list(self._chain.keys())

    def update(self, token: str, ltp: float = 0.0, oi: int = 0):
        token = str(token)
        with self._lock:
            row = self._chain.get(token)
            if row is None:
                return
            if ltp > 0:
                row["ltp"] = ltp
                self._ltp_at[token] = time.monotonic()
            if oi:
                row["oi"] = oi

    def get_ltp(self, token: str) -> float:
        with self._lock:
            row = self._chain.get(str(token))
            return float(row.get("ltp", 0.0)) if row else 0.0

    def get_row(self, token: str) -> Optional[dict]:
        """Shallow copy of a contract's row (symbol/strike/opt_type/underlying/expiry/
        lotsize/tick_size/ltp/oi), or None — used by the options engine at order time."""
        with self._lock:
            row = self._chain.get(str(token))
            return dict(row) if row else None

    def ltp_age(self, token: str) -> float:
        """Seconds since this contract last received a price tick; inf if never ticked."""
        with self._lock:
            at = self._ltp_at.get(str(token))
            return (time.monotonic() - at) if at else float("inf")

    def is_fresh(self, token: str, max_age: float) -> bool:
        return self.ltp_age(token) <= max_age

    def snapshot(self) -> List[dict]:
        with self._lock:
            return sorted(self._chain.values(), key=lambda r: (r["underlying"], r["strike"], r["opt_type"]))


option_chain_state = OptionChainState()

# Per-underlying resolved-band cache so websocket *reconnects* reuse the chain instead of
# re-resolving it every time. On 2026-06-26 the feed flapped 48× and each reconnect fired a
# REST ltpData spot quote per underlying (~96 needless proxy round-trips/day, several of
# which timed out and slowed feed recovery) — all to rebuild an identical band. We resolve
# once per trading day (or when the expiry rolls / on force) and reuse thereafter.
_ATM_CACHE: Dict[str, dict] = {}   # underlying -> {date, expiry, atm, rows}


def resolve_atm_universe(spot_lookup, underlyings=("NIFTY", "BANKNIFTY"), width: int = 3,
                         force: bool = False) -> List[dict]:
    """Resolve the nearest-expiry ATM±width chain for each underlying and register it in
    option_chain_state. spot_lookup is a callable(underlying) -> float supplied by the
    caller (it prefers a live index tick and falls back to a REST quote).

    Cached per trading day: a same-day band is reused across reconnects WITHOUT calling
    spot_lookup, so the broker REST quote fires at most once per underlying per day (on the
    first resolve), not on every websocket re-establish. Pass force=True to re-resolve.
    Never raises — a failure here must not affect equity trading, the actual product."""
    today = datetime.now(IST).date()
    rows: List[dict] = []
    for name in underlyings:
        try:
            cached = _ATM_CACHE.get(name)
            # Fast path: a band already resolved today is reused as-is — no REST spot, no
            # master rescan. (Intraday ATM drift is acceptable for this read-only phase-1
            # data feed; the band re-resolves next trading day or on force.)
            if not force and cached and cached["date"] == today and cached["rows"]:
                option_chain_state.register(cached["rows"])
                rows.extend(cached["rows"])
                continue

            expiry = nearest_expiry(name)
            if not expiry:
                logger.warning(f"No upcoming expiry found for {name} — skipping its option chain.")
                continue
            spot = spot_lookup(name)
            if not spot or spot <= 0:
                # No spot yet (e.g. first connect before any tick). Reuse a prior band if we
                # have one rather than dropping the chain; otherwise wait for a spot.
                if cached and cached["rows"]:
                    option_chain_state.register(cached["rows"])
                    rows.extend(cached["rows"])
                else:
                    logger.warning(f"No spot price available for {name} — skipping its option chain.")
                continue
            step = _STRIKE_STEP.get(name, 50)
            atm = round(spot / step) * step
            chain = atm_chain(name, spot, expiry, width)
            option_chain_state.register(chain)
            _ATM_CACHE[name] = {"date": today, "expiry": expiry, "atm": atm, "rows": chain}
            rows.extend(chain)
            logger.info(f"Option chain resolved: {name} {expiry} spot={spot:.1f} "
                        f"ATM±{width} ({len(chain)} contracts).")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Option chain resolution failed for {name}: {e}")
    return rows


def atm_contract(underlying: str, opt_type: str, offset: int = 0) -> Optional[dict]:
    """Return the registered ATM (or `offset` strikes ITM) CE/PE contract row for an
    underlying, or None. offset=0 selects ATM; offset>0 selects deeper in-the-money
    (a lower strike for a CE, a higher strike for a PE — i.e. toward the money). Reads the
    day's resolved ATM strike from the band cache and matches it against the live
    option_chain_state, so the returned row carries the current ltp/oi/lotsize. Used by the
    options strategy to pick which contract to buy for a given index direction."""
    cached = _ATM_CACHE.get(underlying)
    if not cached or not cached.get("atm"):
        return None
    step = _STRIKE_STEP.get(underlying, 50)
    ot = opt_type.upper()
    if ot == "CE":
        target = cached["atm"] - offset * step       # ITM call = lower strike
    elif ot == "PE":
        target = cached["atm"] + offset * step        # ITM put = higher strike
    else:
        return None
    for row in option_chain_state.snapshot():
        if (row.get("underlying") == underlying and row.get("opt_type") == ot
                and abs(float(row.get("strike", 0)) - target) < 1e-6):
            return row
    return None

"""Angel One historical candle fetch + local SQLite cache — the backtest data layer.

Wraps the SmartAPI `getCandleData` REST endpoint (the SDK method at
SmartApi/smartConnect.py), chunks requests to respect the per-interval day caps,
throttles + retries against rate limits, and caches every candle in
`database/history.db` keyed on (token, interval, ts) so a re-fetch is idempotent and
re-runs of the backtest cost zero API calls.

Like the live feed, fetches route through the SOCKS5 broker tunnel automatically:
importing `config.settings` sets http_proxy/https_proxy and SmartConnect uses
`requests`, which honors them — so this satisfies the same SEBI static-IP path as the
websocket. The cache path is overridable via HISTORY_DB_PATH (the smoke test points it
at a throwaway file).
"""
import os
import time
import sqlite3
import logging
import threading
from datetime import date, timedelta
from typing import List, Optional, Tuple

import pyotp
from SmartApi import SmartConnect

from config import settings

logger = logging.getLogger("Historical")

_DB_PATH = os.path.abspath(os.getenv(
    "HISTORY_DB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "database", "history.db"),
))

# Angel One's documented max lookback PER REQUEST for each interval. We chunk by these
# so a long range is fetched as several requests rather than silently truncated.
_INTERVAL_MAX_DAYS = {
    "ONE_MINUTE": 30, "THREE_MINUTE": 60, "FIVE_MINUTE": 100, "TEN_MINUTE": 100,
    "FIFTEEN_MINUTE": 200, "THIRTY_MINUTE": 200, "ONE_HOUR": 400, "ONE_DAY": 2000,
}

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None


def _connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        os.makedirs(os.path.dirname(_DB_PATH), exist_ok=True)
        _conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS candles (
                token    TEXT NOT NULL,
                interval TEXT NOT NULL,
                ts       TEXT NOT NULL,   -- Angel One IST ISO ts, e.g. 2026-03-10T09:15:00+05:30
                o REAL, h REAL, l REAL, c REAL, v INTEGER,
                PRIMARY KEY (token, interval, ts)
            )
            """
        )
        _conn.commit()
        logger.info(f"History cache ready at {_DB_PATH}")
    return _conn


def login() -> SmartConnect:
    """Fresh SmartConnect session via TOTP — same auth pattern as core/websocket.py."""
    if not settings.credentials_present():
        raise RuntimeError("Angel One credentials missing in .env — cannot fetch history.")
    totp = pyotp.TOTP(settings.TOTP_SECRET).now()
    obj = SmartConnect(api_key=settings.API_KEY)
    data = obj.generateSession(settings.CLIENT_CODE, settings.PASSWORD, totp)
    if data.get("status") is False:
        raise RuntimeError(f"Login failed: {data.get('message')}")
    return obj


def _date_chunks(start: date, end: date, max_days: int):
    cur = start
    while cur <= end:
        chunk_end = min(cur + timedelta(days=max_days - 1), end)
        yield cur, chunk_end
        cur = chunk_end + timedelta(days=1)


def _request_with_retry(obj: SmartConnect, params: dict, retries: int = 3) -> List[list]:
    """One getCandleData call with backoff. Returns the raw candle rows (each
    [ts, o, h, l, c, v]) or [] on persistent failure / empty range (holiday)."""
    for attempt in range(retries):
        try:
            resp = obj.getCandleData(params)
            if resp and resp.get("status") and resp.get("data") is not None:
                return resp["data"]
            msg = resp.get("message") if resp else "no response"
            # A future-dated / empty range (e.g. today's chunk before the market has opened)
            # will never succeed on retry — bail immediately rather than burning the backoff.
            if resp and resp.get("errorcode") == "AB1012":
                logger.info(f"getCandleData: no data for {params['symboltoken']} "
                            f"{params['fromdate']}..{params['todate']} ({msg}) — skipping.")
                return []
            logger.warning(
                f"getCandleData soft-fail ({msg}) {params['symboltoken']} "
                f"{params['fromdate']}..{params['todate']} — retry {attempt + 1}/{retries}"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"getCandleData error: {e} — retry {attempt + 1}/{retries}")
        time.sleep(1.5 * (attempt + 1))   # linear backoff; main rate-limit relief is the throttle below
    return []


def _store(token: str, interval: str, rows: List[list]) -> int:
    conn = _connect()
    with _lock:
        conn.executemany(
            "INSERT OR REPLACE INTO candles (token, interval, ts, o, h, l, c, v) VALUES (?,?,?,?,?,?,?,?)",
            [(str(token), interval, r[0], float(r[1]), float(r[2]), float(r[3]),
              float(r[4]), int(r[5])) for r in rows],
        )
        conn.commit()
    return len(rows)


def fetch_token(obj: SmartConnect, token: str, interval: str, start: date, end: date,
                exchange: str = "NSE", throttle: float = 0.4) -> int:
    """Fetch + cache all candles for one token over [start, end], chunked by the
    interval's day cap. Returns the number of candles stored. Idempotent: re-running
    overwrites the same (token, interval, ts) rows, so it's safe to re-fetch."""
    max_days = _INTERVAL_MAX_DAYS.get(interval, 30)
    total = 0
    for cstart, cend in _date_chunks(start, end, max_days):
        params = {
            "exchange": exchange,
            "symboltoken": str(token),
            "interval": interval,
            "fromdate": cstart.strftime("%Y-%m-%d 09:15"),
            "todate": cend.strftime("%Y-%m-%d 15:30"),
        }
        rows = _request_with_retry(obj, params)
        if rows:
            total += _store(token, interval, rows)
        time.sleep(throttle)   # be gentle with Angel One's historical rate limit
    return total


# --- read helpers (backtest consumes these) -------------------------------------------------

def trading_days(interval: str = "ONE_MINUTE") -> List[str]:
    """Distinct IST dates (YYYY-MM-DD) that have any cached candle, ascending."""
    conn = _connect()
    with _lock:
        cur = conn.execute(
            "SELECT DISTINCT substr(ts,1,10) d FROM candles WHERE interval=? ORDER BY d", (interval,))
        return [r[0] for r in cur.fetchall()]


def candles_for_day(token: str, day: str, interval: str = "ONE_MINUTE") -> List[Tuple]:
    """Ordered [(ts, o, h, l, c, v), …] for one token on one IST date (YYYY-MM-DD)."""
    conn = _connect()
    with _lock:
        cur = conn.execute(
            "SELECT ts, o, h, l, c, v FROM candles WHERE token=? AND interval=? "
            "AND substr(ts,1,10)=? ORDER BY ts",
            (str(token), interval, day))
        return cur.fetchall()


def cached_tokens(interval: str = "ONE_MINUTE") -> List[str]:
    conn = _connect()
    with _lock:
        cur = conn.execute("SELECT DISTINCT token FROM candles WHERE interval=?", (interval,))
        return [r[0] for r in cur.fetchall()]


def coverage(interval: str = "ONE_MINUTE") -> Tuple:
    """(min_date, max_date, n_tokens, n_rows) for the cached interval — quick reporting."""
    conn = _connect()
    with _lock:
        cur = conn.execute(
            "SELECT MIN(substr(ts,1,10)), MAX(substr(ts,1,10)), COUNT(DISTINCT token), COUNT(*) "
            "FROM candles WHERE interval=?", (interval,))
        return cur.fetchone()

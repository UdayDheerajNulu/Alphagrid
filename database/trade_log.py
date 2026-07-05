"""Lightweight SQLite audit trail for paper fills and the equity curve.

In-memory state in the paper engine stays authoritative; this is a write-through
record for after-close review and to back the UI equity chart. Stdlib only.
"""
import os
import sqlite3
import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger("TradeLog")

IST = ZoneInfo("Asia/Kolkata")
# Path is overridable (e.g. the offline sim points it at a throwaway file).
_DB_PATH = os.getenv("TRADE_DB_PATH", os.path.join(os.path.dirname(__file__), "trades.db"))
_lock = threading.Lock()
_conn = None


def _now() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def init_db():
    global _conn
    with _lock:
        if _conn is not None:
            return
        _conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                token TEXT,
                symbol TEXT,
                action TEXT,          -- BUY / SELL
                side TEXT,            -- OPEN_LONG / CLOSE_LONG / OPEN_SHORT / COVER_SHORT
                qty INTEGER,
                price REAL,
                fees REAL,
                realized_pnl REAL,
                reasoning TEXT
            )
            """
        )
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS equity_curve (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                equity REAL,
                cash REAL,
                realized REAL,
                unrealized REAL
            )
            """
        )
        _conn.commit()
        logger.info(f"Trade log ready at {_DB_PATH}")


def log_fill(token, symbol, action, side, qty, price, fees, realized_pnl, reasoning=""):
    if _conn is None:
        init_db()
    with _lock:
        _conn.execute(
            "INSERT INTO fills (ts, token, symbol, action, side, qty, price, fees, realized_pnl, reasoning)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_now(), token, symbol, action, side, int(qty), float(price),
             float(fees), float(realized_pnl), reasoning[:500]),
        )
        _conn.commit()


def log_equity(equity, cash, realized, unrealized):
    if _conn is None:
        init_db()
    with _lock:
        _conn.execute(
            "INSERT INTO equity_curve (ts, equity, cash, realized, unrealized) VALUES (?,?,?,?,?)",
            (_now(), float(equity), float(cash), float(realized), float(unrealized)),
        )
        _conn.commit()


def recent_fills(limit: int = 50):
    if _conn is None:
        init_db()
    with _lock:
        cur = _conn.execute(
            "SELECT ts, symbol, action, side, qty, price, fees, realized_pnl, reasoning"
            " FROM fills ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = cur.fetchall()
    cols = ["ts", "symbol", "action", "side", "qty", "price", "fees", "realized_pnl", "reasoning"]
    return [dict(zip(cols, r)) for r in rows]


def equity_series(limit: int = 500):
    if _conn is None:
        init_db()
    with _lock:
        cur = _conn.execute(
            "SELECT ts, equity FROM equity_curve ORDER BY id DESC LIMIT ?", (limit,)
        )
        rows = cur.fetchall()
    return [{"ts": r[0], "equity": r[1]} for r in reversed(rows)]

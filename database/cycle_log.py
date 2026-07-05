"""Durable per-cycle decision audit trail.

AgentActivity (core/state.py) already assembles one dict per decision-loop cycle for
the live UI, but it only lives in RAM (a bounded deque) — restart the app and the
history of "what did each agent see/decide, what did we finalize" is gone. This module
writes the *same* dict to SQLite so it survives restarts and is queryable/browsable
(the observability the user asked for: see every agent's input/output and the final
call, per cycle, without log-scraping).

Stdlib only, same connect-once pattern as database/trade_log.py.
"""
import os
import json
import sqlite3
import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger("CycleLog")

IST = ZoneInfo("Asia/Kolkata")
_DB_PATH = os.getenv("TRADE_DB_PATH", os.path.join(os.path.dirname(__file__), "trades.db"))
_lock = threading.Lock()
_conn = None

# Fields stored as JSON text (lists/tuples in the AgentActivity snapshot).
_JSON_FIELDS = (
    "sentiment_targets", "supply_chain_targets", "supply_chain_themes", "theme_matched",
    "technical_confirmed", "technical_vetoed", "skipped_not_streamed", "awaiting_price",
)
# Long free-text fields truncated before storage (mirrors trade_log's fill truncation).
_TRUNCATE = {"sentiment_headlines": 2000, "sentiment_raw_llm": 2000, "sentiment_reasoning": 600,
             "supply_chain_reasoning": 400, "statarb_reasoning": 300, "macro_reasoning": 300, "note": 500}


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
            CREATE TABLE IF NOT EXISTS cycles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                phase TEXT, regime TEXT, flow_bias TEXT, entry_mode TEXT,
                vix REAL, feed_age_seconds REAL,
                macro_reasoning TEXT,
                sentiment_action TEXT, sentiment_catalyst TEXT, sentiment_reasoning TEXT,
                sentiment_theme TEXT, sentiment_targets TEXT,
                supply_chain_action TEXT, supply_chain_reasoning TEXT,
                supply_chain_targets TEXT, supply_chain_themes TEXT,
                statarb_action TEXT, statarb_reasoning TEXT,
                technical_confirmed TEXT, technical_vetoed TEXT,
                skipped_not_streamed TEXT, awaiting_price TEXT, theme_matched TEXT,
                note TEXT
            )
            """
        )
        _conn.commit()
        logger.info(f"Cycle log ready at {_DB_PATH}")


def log_cycle(**fields):
    """Persist one decision-cycle snapshot. Accepts the same kwargs as
    core.state.AgentActivity.update(); unknown keys are ignored, missing ones store NULL.
    Never raises — observability must not be able to break the trading loop."""
    if _conn is None:
        init_db()
    try:
        row = {}
        for key in (
            "phase", "regime", "flow_bias", "entry_mode", "vix", "feed_age_seconds",
            "macro_reasoning", "sentiment_action", "sentiment_catalyst", "sentiment_reasoning",
            "sentiment_theme", "sentiment_targets", "supply_chain_action", "supply_chain_reasoning",
            "supply_chain_targets", "supply_chain_themes", "statarb_action", "statarb_reasoning",
            "technical_confirmed", "technical_vetoed", "skipped_not_streamed", "awaiting_price",
            "theme_matched", "note",
        ):
            v = fields.get(key)
            if key in _JSON_FIELDS:
                row[key] = json.dumps(v if v is not None else [])
            elif key in _TRUNCATE and isinstance(v, str):
                row[key] = v[:_TRUNCATE[key]]
            else:
                row[key] = v
        cols = ", ".join(row.keys())
        qmarks = ", ".join("?" for _ in row)
        with _lock:
            _conn.execute(
                f"INSERT INTO cycles (ts, {cols}) VALUES (?, {qmarks})",
                (_now(), *row.values()),
            )
            _conn.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Cycle log write failed (non-fatal): {e}")


def recent_cycles(limit: int = 50):
    """Most-recent-first list of cycle dicts, JSON fields decoded back to lists."""
    if _conn is None:
        init_db()
    with _lock:
        cur = _conn.execute("SELECT * FROM cycles ORDER BY id DESC LIMIT ?", (limit,))
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    out = []
    for r in rows:
        d = dict(zip(cols, r))
        for jf in _JSON_FIELDS:
            try:
                d[jf] = json.loads(d.get(jf) or "[]")
            except Exception:  # noqa: BLE001
                d[jf] = []
        out.append(d)
    return out

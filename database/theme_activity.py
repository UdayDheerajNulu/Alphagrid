"""Theme freshness journal: when each theme (base or discovered) was first/last seen
matching real news. Answers "is this theme still live, or a stale leftover?" — the
gap identified when discussing theme lifecycle: themes are merged forever (never
overwritten) but nothing tracked whether they were still relevant.

Plain JSON, same pattern as database/supply_chain.py's themes.json. Not a trading
input (yet) — pure observability until a retirement policy is built on top of it.
"""
import os
import json
import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger("ThemeActivity")

IST = ZoneInfo("Asia/Kolkata")
_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "theme_activity.json"))
_lock = threading.Lock()


def _now() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def load() -> dict:
    if not os.path.exists(_PATH):
        return {}
    try:
        with open(_PATH, "r") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not read theme activity: {e}")
        return {}


def mark_seen(theme_slugs):
    """Stamp last_seen_at for each theme that matched this cycle's news; sets
    first_seen_at the first time a theme is ever matched. Never raises."""
    if not theme_slugs:
        return
    try:
        with _lock:
            data = load()
            now = _now()
            for slug in theme_slugs:
                rec = data.setdefault(slug, {"first_seen_at": now})
                rec["last_seen_at"] = now
            with open(_PATH, "w") as f:
                json.dump(data, f, indent=2)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not update theme activity: {e}")

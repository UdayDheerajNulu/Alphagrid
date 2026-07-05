"""Angel One scrip-master resolver.

Downloads (and caches for the day) the public Angel One instrument dump, then
resolves NSE trading symbols <-> feed tokens. No authentication required.
This is the on-ramp from the 2 hardcoded tokens to a configurable watchlist
(and, later, the full Nifty 200).
"""
import os
import io
import csv
import json
import time
import logging
from typing import Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("Instruments")

SCRIP_MASTER_URL = (
    "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
)
_CACHE_PATH = os.path.join(os.path.dirname(__file__), "..", "database", "scrip_master.json")
_CACHE_PATH = os.path.abspath(_CACHE_PATH)
_CACHE_TTL_SECONDS = 24 * 60 * 60  # refresh once a day

# Nifty 200 constituents: official CSV first, bundled snapshot as fallback.
NIFTY200_CSV_URL = "https://niftyindices.com/IndexConstituent/ind_nifty200list.csv"
_NIFTY200_CACHE_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "database", "nifty200.json")
)
_NIFTY200_FALLBACK_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "config", "nifty200_fallback.txt")
)
_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Accept": "text/csv,application/octet-stream,*/*",
}

_MASTER_CACHE: Optional[List[dict]] = None
_EQ_INDEX: Optional[Dict[str, dict]] = None   # "<SYMBOL>-EQ" -> {token, name, symbol}
_SECTOR_BY_SYMBOL: Dict[str, str] = {}         # SYMBOL -> sector bucket


def _download_master() -> List[dict]:
    """Fetch the scrip master, trying the configured proxy first, then a direct
    (trust_env=False) connection as a fallback."""
    last_err = None
    for trust_env in (True, False):
        try:
            session = requests.Session()
            session.trust_env = trust_env  # False => ignore the SOCKS5 env proxy
            resp = session.get(SCRIP_MASTER_URL, timeout=60)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:  # noqa: BLE001
            last_err = e
            logger.warning(f"Scrip master download failed (trust_env={trust_env}): {e}")
    raise RuntimeError(f"Could not download scrip master: {last_err}")


def load_master(force_refresh: bool = False) -> List[dict]:
    """Return the scrip master, using a same-day local cache when available."""
    global _MASTER_CACHE
    if _MASTER_CACHE is not None and not force_refresh:
        return _MASTER_CACHE

    fresh_cache = (
        os.path.exists(_CACHE_PATH)
        and (time.time() - os.path.getmtime(_CACHE_PATH)) < _CACHE_TTL_SECONDS
    )
    if fresh_cache and not force_refresh:
        try:
            with open(_CACHE_PATH, "r") as f:
                _MASTER_CACHE = json.load(f)
            logger.info(f"Loaded {len(_MASTER_CACHE)} instruments from cache.")
            return _MASTER_CACHE
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Cache read failed, re-downloading: {e}")

    master = _download_master()
    os.makedirs(os.path.dirname(_CACHE_PATH), exist_ok=True)
    try:
        with open(_CACHE_PATH, "w") as f:
            json.dump(master, f)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not write scrip master cache: {e}")
    _MASTER_CACHE = master
    logger.info(f"Downloaded {len(master)} instruments from Angel One.")
    return master


# Symbols our agents/themes emit that don't match the scrip master's *listed* symbol
# (company renames, demergers, short forms). Maps requested -> actual NSE base symbol.
# Extend as the agents surface more mismatches (they log as "unresolved" until aliased).
_SYMBOL_ALIASES = {
    "PRICOL": "PRICOLLTD",   # listed as PRICOLLTD-EQ
    "TATAMOTORS": "TMPV",    # post-demerger: Tata Motors Passenger Vehicles (TMPV-EQ)
}

# Series we resolve, in preference order: EQ = normal rolling settlement (intraday OK);
# BE = Trade-to-Trade (delivery only, NO intraday). We index both so a name is *known*,
# but BE names are kept out of the intraday-tradeable universe (see resolve_watchlist).
_SERIES_PRIORITY = ("EQ", "BE")


def _eq_index() -> Dict[str, dict]:
    """Build (once) an index of NSE cash-equity rows keyed by the *bare* symbol
    (e.g. 'SBIN'), preferring the EQ series over BE when a name lists in both.

    Resolving ~200 watchlist symbols by re-scanning the ~100k-row master each
    time is O(n·m); this single pass makes every later lookup O(1).
    """
    global _EQ_INDEX
    if _EQ_INDEX is not None:
        return _EQ_INDEX
    idx: Dict[str, dict] = {}
    for row in load_master():
        if row.get("exch_seg") != "NSE":
            continue
        sym = row.get("symbol", "").upper()
        base, _, series = sym.rpartition("-")
        if not base or series not in _SERIES_PRIORITY:
            continue
        prio = _SERIES_PRIORITY.index(series)
        existing = idx.get(base)
        if existing is not None and existing["_prio"] <= prio:
            continue  # already have this name in an equal/higher-priority series
        idx[base] = {
            "token": str(row.get("token")),
            "name": row.get("name", "") or base,
            "symbol": base,
            "series": series,
            "_prio": prio,
        }
    _EQ_INDEX = idx
    n_be = sum(1 for r in idx.values() if r["series"] == "BE")
    logger.info(f"Indexed {len(idx)} NSE cash-equity instruments ({n_be} trade-to-trade).")
    return idx


def _lookup(symbol: str) -> Optional[dict]:
    """Alias-aware lookup of a symbol's scrip-master record (or None)."""
    s = symbol.strip().upper()
    return _eq_index().get(_SYMBOL_ALIASES.get(s, s))


def resolve_equity(symbol: str, intraday: bool = True) -> Optional[str]:
    """Resolve an NSE cash-equity symbol (e.g. 'SBIN', or an alias like 'PRICOL'->
    'PRICOLLTD') to its feed token. With intraday=True (default), names that list only
    in the Trade-to-Trade (BE) series resolve to None — they can't be traded intraday —
    so they never enter the intraday universe.
    """
    rec = _lookup(symbol)
    if not rec:
        return None
    if intraday and rec.get("series") == "BE":
        return None
    return rec["token"]


def company_name(symbol: str) -> str:
    """Human-readable company name for an NSE symbol (falls back to the symbol)."""
    rec = _lookup(symbol)
    return rec["name"] if rec and rec.get("name") else symbol.strip().upper()


def resolve_watchlist(symbols: List[str], intraday: bool = True) -> Dict[str, str]:
    """Map each requested symbol to a feed token. Unresolvable names are *not* traded;
    they're bucketed and logged once (aliased / trade-to-trade / unknown) instead of a
    warning per name per cycle. Keys are the *requested* symbols so agent picks resolve.
    """
    resolved: Dict[str, str] = {}
    aliased, t2t, missing = [], [], []
    for sym in symbols:
        s = sym.strip().upper()
        if not s:
            continue
        rec = _lookup(s)
        if not rec:
            missing.append(s)
            continue
        if intraday and rec.get("series") == "BE":
            t2t.append(s)
            continue
        resolved[s] = rec["token"]
        if _SYMBOL_ALIASES.get(s) == rec["symbol"] and rec["symbol"] != s:
            aliased.append(f"{s}->{rec['symbol']}")
    if aliased:
        logger.info(f"Resolved {len(aliased)} symbol(s) via alias: {aliased}")
    if t2t:
        logger.info(f"Skipped {len(t2t)} trade-to-trade name(s) (delivery only, no intraday): "
                    f"{sorted(set(t2t))}")
    if missing:
        logger.info(f"Skipped {len(missing)} unresolved name(s) (not in NSE scrip master): "
                    f"{sorted(set(missing))}")
    return resolved


def find_index_token(name_contains: str) -> Optional[str]:
    """Lookup an index/VIX token by name (e.g. 'India VIX', 'Nifty 50').

    Checks both the master's `name` and `symbol` fields: for indices the human-readable
    text isn't always in `name` (the Nifty 50 row has name='NIFTY', symbol='Nifty 50') —
    a name-only lookup of 'Nifty 50' previously fell through to a substring scan and
    silently returned Nifty 500's token instead (verified live: token 99926004, not the
    correct 99926000). Tries an exact (case-insensitive) match on either field first;
    only falls back to a substring scan — which is unsafe alone, since 'NIFTY 50' is a
    literal substring of 'NIFTY 500' — if nothing matches exactly.
    """
    needle = name_contains.strip().upper()
    substring_hit = None
    for row in load_master():
        if row.get("exch_seg") != "NSE":
            continue
        name = row.get("name", "").strip().upper()
        symbol = row.get("symbol", "").strip().upper()
        if needle == name or needle == symbol:
            return str(row.get("token"))
        if substring_hit is None and (needle in name or needle in symbol):
            substring_hit = str(row.get("token"))
    return substring_hit


# --- Nifty 200 universe ---------------------------------------------------

def _load_nifty200_fallback() -> List[Tuple[str, str]]:
    """Parse the bundled SYMBOL,SECTOR snapshot. Lines with # / blank are skipped."""
    pairs: List[Tuple[str, str]] = []
    try:
        with open(_NIFTY200_FALLBACK_PATH, "r") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [p.strip() for p in line.split(",")]
                sym = parts[0].upper()
                sec = parts[1].upper() if len(parts) > 1 and parts[1] else "OTHER"
                if sym:
                    pairs.append((sym, sec))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not read Nifty 200 fallback file: {e}")
    return pairs


def _fetch_nifty200_csv() -> List[Tuple[str, str]]:
    """Fetch the live constituents CSV (trust_env=False to bypass the SOCKS5 broker
    proxy, same as the scrip master). Returns (symbol, industry) pairs; raises on failure."""
    session = requests.Session()
    session.trust_env = False
    resp = session.get(NIFTY200_CSV_URL, timeout=30, headers=_BROWSER_HEADERS)
    resp.raise_for_status()
    reader = csv.DictReader(io.StringIO(resp.text))
    pairs: List[Tuple[str, str]] = []
    for row in reader:
        sym = (row.get("Symbol") or "").strip().upper()
        ind = (row.get("Industry") or "").strip().upper()
        if sym:
            pairs.append((sym, ind))
    if not pairs:
        raise RuntimeError("Nifty 200 CSV parsed empty")
    return pairs


def load_nifty200(force_refresh: bool = False) -> List[str]:
    """Return the Nifty 200 trading symbols, preferring the live CSV (kept current)
    but always tagging sectors from the bundled snapshot's consistent buckets, and
    falling back wholesale to the snapshot if the fetch is blocked. Same-day cached."""
    global _SECTOR_BY_SYMBOL

    if not force_refresh and os.path.exists(_NIFTY200_CACHE_PATH):
        try:
            fresh = (time.time() - os.path.getmtime(_NIFTY200_CACHE_PATH)) < _CACHE_TTL_SECONDS
            if fresh:
                with open(_NIFTY200_CACHE_PATH, "r") as f:
                    items = json.load(f).get("items", [])
                if items:
                    _SECTOR_BY_SYMBOL = {it["symbol"]: it.get("sector", "OTHER") for it in items}
                    return [it["symbol"] for it in items]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Nifty 200 cache read failed, rebuilding: {e}")

    fallback_sectors = {sym: sec for sym, sec in _load_nifty200_fallback()}
    try:
        live = _fetch_nifty200_csv()
        pairs = [(sym, fallback_sectors.get(sym) or ind or "OTHER") for sym, ind in live]
        source = "live CSV"
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Nifty 200 live fetch failed ({e}); using bundled snapshot.")
        pairs = list(fallback_sectors.items())
        source = "bundled snapshot"

    seen, ordered = set(), []
    for sym, sec in pairs:
        if sym in seen:
            continue
        seen.add(sym)
        ordered.append((sym, sec))

    _SECTOR_BY_SYMBOL = {sym: sec for sym, sec in ordered}
    try:
        os.makedirs(os.path.dirname(_NIFTY200_CACHE_PATH), exist_ok=True)
        with open(_NIFTY200_CACHE_PATH, "w") as f:
            json.dump({"ts": time.time(), "items": [{"symbol": s, "sector": c} for s, c in ordered]}, f)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not write Nifty 200 cache: {e}")

    logger.info(f"Nifty 200 universe: {len(ordered)} symbols from {source}.")
    return [sym for sym, _ in ordered]


def nifty200_sectors() -> Dict[str, str]:
    """SYMBOL -> sector bucket for the loaded Nifty 200 (loads it if needed)."""
    if not _SECTOR_BY_SYMBOL:
        load_nifty200()
    return dict(_SECTOR_BY_SYMBOL)

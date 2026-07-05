"""EOD theme-discovery agent (roadmap Phase 2 #3).

After the close, runs the local LLM over the day's accumulated headlines to propose
NEW structural supply-chain themes (keyword set + beneficiary NSE symbols). Only
themes whose beneficiaries resolve to real NSE tokens are kept, and they're persisted
to database/themes.json, which StructuredSupplyChainDB merges on top of its base
definitions at startup — so the thematic map grows day over day.

Runs once per day at SQUARE_OFF/CLOSED phase, so it never touches the intraday loop.
"""
import os
import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import ollama  # NO_PROXY for localhost is set in config.settings / agents.base

from config import settings
from core import instruments
from database.supply_chain import _DISCOVERED_THEMES_PATH, load_discovered_themes

logger = logging.getLogger("ThemeDiscovery")
IST = ZoneInfo("Asia/Kolkata")


def _slugify(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in " -_" else " " for c in name.lower())
    return "_".join(keep.split())[:40] or "discovered_theme"


def discover_themes(headlines: str) -> dict:
    """Ask the LLM for candidate themes; return {slug: {keywords, beneficiary_symbols}}
    keeping only beneficiaries that resolve to NSE tokens. Never raises."""
    if not headlines or headlines.strip() in ("", "No recent macro data pulled."):
        logger.info("No headlines to mine for themes.")
        return {}

    prompt = (
        "You are an equity research analyst. From the day's Indian market news below, "
        "identify up to 3 NEW *structural* themes (durable policy/industry shifts, not "
        "one-off headlines) that create both WINNERS and LOSERS on the NSE — e.g. a "
        "policy that benefits one industry often hurts a substitute/legacy industry.\n\n"
        f"NEWS:\n{headlines[:4000]}\n\n"
        "Return ONLY a JSON array. Each element: "
        '{"name": "<short theme name>", "keywords": ["kw1","kw2"], '
        '"beneficiary_symbols": ["NSESYMBOL1"], "vulnerable_symbols": ["NSESYMBOL2"]}. '
        "Either list may be empty if you're not confident, but try to populate both. "
        "Use real NSE trading symbols (e.g. BEL, RVNL, DIXON). No prose, JSON only."
    )
    try:
        resp = ollama.chat(
            model=settings.LOCAL_LLM_MODEL,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = resp.message.content.strip()
        if raw.startswith("```json"):
            raw = raw[7:-3].strip()
        elif raw.startswith("```"):
            raw = raw[3:-3].strip()
        proposed = json.loads(raw)
        if isinstance(proposed, dict):
            proposed = [proposed]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Theme discovery LLM/parse failed: {e}")
        return {}

    accepted = {}
    for item in proposed:
        try:
            name = str(item.get("name", "")).strip()
            keywords = [str(k).lower().strip() for k in item.get("keywords", []) if str(k).strip()]
            ben_symbols = [str(s).upper().strip() for s in item.get("beneficiary_symbols", []) if str(s).strip()]
            vuln_symbols = [str(s).upper().strip() for s in item.get("vulnerable_symbols", []) if str(s).strip()]
        except Exception:  # noqa: BLE001
            continue
        if not name or not keywords:
            continue
        # Quality guard: an LLM enumerating "all beneficiaries/losers" can hallucinate
        # tickers — every name is validated against the live scrip master before it's
        # stored; unresolved names are dropped silently (not stored, not warned per-name).
        valid_ben = [s for s in ben_symbols if instruments.resolve_equity(s)]
        valid_vuln = [s for s in vuln_symbols if instruments.resolve_equity(s)]
        if not valid_ben and not valid_vuln:
            logger.info(f"Dropping theme '{name}' — no winners or losers resolved to NSE tokens.")
            continue
        accepted[_slugify(name)] = {
            "keywords": keywords,
            "vulnerable_segments": [],
            "beneficiary_symbols": valid_ben,
            "vulnerable_symbols": valid_vuln,
        }
    logger.info(f"Theme discovery accepted {len(accepted)} theme(s): {list(accepted)}")
    return accepted


def persist_themes(new_themes: dict) -> dict:
    """Merge accepted themes into themes.json and return the full discovered set.
    Existing themes are updated in place (fresh keywords/symbols on re-discovery) but
    keep their original discovered_at — only a genuinely new slug gets a fresh
    timestamp, so the audit trail shows when a theme first appeared, not last refreshed."""
    if not new_themes:
        return load_discovered_themes()
    existing = load_discovered_themes()
    now = datetime.now(IST).isoformat(timespec="seconds")
    for slug, definition in new_themes.items():
        prior = existing.get(slug, {})
        existing[slug] = {
            **definition,
            "source": "EOD theme discovery from headlines",
            "discovered_at": prior.get("discovered_at", now),
        }
    try:
        os.makedirs(os.path.dirname(_DISCOVERED_THEMES_PATH), exist_ok=True)
        with open(_DISCOVERED_THEMES_PATH, "w") as f:
            json.dump(existing, f, indent=2)
        logger.info(f"Persisted {len(existing)} discovered theme(s) to {_DISCOVERED_THEMES_PATH}.")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not persist discovered themes: {e}")
    return existing


def run_eod_discovery(headlines: str) -> dict:
    """Full EOD pass: discover themes from the day's headlines and persist them."""
    return persist_themes(discover_themes(headlines))

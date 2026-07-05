import os
import json
import logging
from typing import Dict, Any, List

from core import instruments

logger = logging.getLogger("SupplyChainDB")

# Themes discovered by the EOD theme-discovery agent are persisted here and merged
# on top of the base definitions at startup, so the map grows day over day.
_DISCOVERED_THEMES_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "themes.json")
)

# Theme -> keywords to match in news/reasoning text, descriptive vulnerable *segments*
# (not yet mapped to specific tickers — see vulnerable_symbols below), and beneficiary
# NSE symbols. These are durable structural themes (policy-driven, not single
# headlines), so they stay relevant across news cycles rather than expiring with one
# story. Extend this as new themes get discovered (see agents/theme_discovery.py).
#
# vulnerable_symbols is deliberately left empty for these hand-seeded base themes: we
# will not fabricate specific "stock to short" calls without real research backing
# them. The *mechanism* to carry losers (resolved + validated like beneficiaries) is
# in place so EOD theme discovery (Track 7) and manual curation can populate it.
_THEME_DEFINITIONS = {
    "ethanol": {
        "keywords": ["ethanol", "e20", "flex-fuel", "biofuel"],
        "vulnerable_segments": ["legacy_ice_fuel_systems", "nitrile_rubber_gaskets"],
        "beneficiary_symbols": ["PRICOL"],
        "vulnerable_symbols": [],
    },
    "defense_indigenization": {
        "keywords": ["defence", "defense", "indigenization", "atmanirbhar", "drdo"],
        "vulnerable_segments": ["imported_defense_components"],
        "beneficiary_symbols": ["BEL", "HAL"],
        "vulnerable_symbols": [],
    },
    "electronics_pli": {
        "keywords": ["semiconductor", "chip", "pli scheme", "electronics manufacturing"],
        "vulnerable_segments": ["imported_consumer_electronics"],
        "beneficiary_symbols": ["DIXON"],
        "vulnerable_symbols": [],
    },
    "railway_capex": {
        "keywords": ["railway capex", "rail infrastructure", "vande bharat", "dedicated freight corridor"],
        "vulnerable_segments": ["legacy_rolling_stock"],
        "beneficiary_symbols": ["RVNL", "IRFC"],
        "vulnerable_symbols": [],
    },
    "renewable_energy": {
        "keywords": ["renewable energy", "green hydrogen", "solar capacity", "clean energy policy"],
        "vulnerable_segments": ["thermal_power_generation"],
        "beneficiary_symbols": ["SUZLON", "TATAPOWER"],
        "vulnerable_symbols": [],
    },
}


def load_discovered_themes() -> Dict[str, Dict[str, Any]]:
    """Read EOD-discovered themes from themes.json (empty/missing => {})."""
    if not os.path.exists(_DISCOVERED_THEMES_PATH):
        return {}
    try:
        with open(_DISCOVERED_THEMES_PATH, "r") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not read discovered themes: {e}")
        return {}


class StructuredSupplyChainDB:
    """
    Deterministic interface mapping news catalysts to specific beneficiary stocks via a
    keyword -> sector -> ticker dependency graph. Tokens are resolved against the live
    scrip master (not hardcoded) so the mapping stays correct as the universe grows.
    Base themes are merged with any EOD-discovered themes from themes.json.
    """

    def __init__(self):
        self.sector_graph: Dict[str, Dict[str, Any]] = {}
        discovered = load_discovered_themes()
        merged = {**_THEME_DEFINITIONS, **discovered}
        for theme, definition in merged.items():
            ben_tokens, vuln_tokens = [], []
            for sym in definition.get("beneficiary_symbols", []):
                try:
                    token = instruments.resolve_equity(sym)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Could not resolve beneficiary {sym} for theme {theme}: {e}")
                    token = None
                if token:
                    ben_tokens.append(token)
            for sym in definition.get("vulnerable_symbols", []):
                try:
                    token = instruments.resolve_equity(sym)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Could not resolve vulnerable name {sym} for theme {theme}: {e}")
                    token = None
                if token:
                    vuln_tokens.append(token)
            self.sector_graph[theme] = {
                "keywords": definition.get("keywords", []),
                "vulnerable_segments": definition.get("vulnerable_segments", []),
                "beneficiary_tickers": definition.get("beneficiary_symbols", []),
                "token_mappings": ben_tokens,
                "vulnerable_tickers": definition.get("vulnerable_symbols", []),
                "vulnerable_token_mappings": vuln_tokens,
                # Audit metadata (Track 6): built-in themes have no discovery timestamp;
                # EOD-discovered ones carry discovered_at/source stamped by theme_discovery.py.
                "source": definition.get("source", "built-in"),
                "discovered_at": definition.get("discovered_at"),
            }
        logger.info(f"Supply-chain DB loaded {len(self.sector_graph)} themes: {list(self.sector_graph)}")

    def beneficiary_tokens(self) -> List[str]:
        """Every resolved beneficiary token across all themes — folded into the streamed
        universe so a thematic BUY always has a live price to execute against."""
        tokens = []
        for node in self.sector_graph.values():
            tokens.extend(node["token_mappings"])
        return list(dict.fromkeys(tokens))

    def beneficiary_symbols(self) -> List[str]:
        """Every beneficiary trading symbol across all themes (deduplicated)."""
        syms = []
        for node in self.sector_graph.values():
            syms.extend(node["beneficiary_tickers"])
        return list(dict.fromkeys(syms))

    def vulnerable_tokens(self) -> List[str]:
        """Every resolved 'loser' token across all themes — the SHORT-side mirror of
        beneficiary_tokens(), folded into the streamed universe the same way."""
        tokens = []
        for node in self.sector_graph.values():
            tokens.extend(node["vulnerable_token_mappings"])
        return list(dict.fromkeys(tokens))

    def vulnerable_symbols(self) -> List[str]:
        """Every 'loser' trading symbol across all themes (deduplicated). Empty until a
        theme has real, researched vulnerable_symbols — base themes start empty on
        purpose (see _THEME_DEFINITIONS); EOD discovery can populate this over time."""
        syms = []
        for node in self.sector_graph.values():
            syms.extend(node["vulnerable_tickers"])
        return list(dict.fromkeys(syms))

    def matches(self, text: str) -> bool:
        """True if any tracked theme's keywords appear in the given text."""
        return bool(self.matching_themes(text))

    def matching_themes(self, text: str) -> List[str]:
        """Slugs of every tracked theme whose keywords appear in the given text — lets
        the orchestrator stamp theme freshness (database/theme_activity.py) and decide
        which specific theme(s) a cycle's news supports, not just a yes/no."""
        clean = text.lower()
        return [theme for theme, node in self.sector_graph.items()
                if any(kw in clean for kw in node["keywords"])]

    def query_impacted_assets(self, keyword: str) -> str:
        clean_key = keyword.lower()
        for theme, node in self.sector_graph.items():
            if theme in clean_key or any(kw in clean_key for kw in node["keywords"]):
                return json.dumps(node)
        return json.dumps({"vulnerable_segments": [], "beneficiary_tickers": [], "token_mappings": [],
                           "vulnerable_tickers": [], "vulnerable_token_mappings": []})
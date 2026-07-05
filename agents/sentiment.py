import re
import time
import logging
import feedparser
import requests

from agents.base import BaseTradingAgent, AgentDecision
from config import settings

logger = logging.getLogger("Sentiment")

_HTML_TAG_RE = re.compile(r"<[^>]+>")


class NewsSentimentAgent(BaseTradingAgent):
    """Scrapes financial RSS and runs the local LLM to extract catalysts and map them
    to *tradeable* names from the streamed universe.

    The scrape + LLM call is throttled to settings.SENTIMENT_REFRESH_SECONDS (RSS
    doesn't change every 15s, and local inference is slow); the last decision is
    cached and reused between refreshes.
    """

    def __init__(self):
        super().__init__(
            name="NewsSentimentAgent",
            role="Extracts catalysts from public RSS and maps them to affected NSE stocks in the tradeable universe.",
        )
        self._last_run = 0.0
        self._cached = AgentDecision(
            agent_name=self.name, action="HOLD",
            reasoning="No sentiment evaluated yet.",
        )
        self.last_headlines = ""   # raw scraped text behind the last cached decision
        self.last_raw_llm = ""     # raw JSON string the LLM returned last refresh
        # Tradeable universe context, set by the orchestrator at startup.
        self.universe_text = ""    # compact "SECTOR: SYM, SYM, ..." block for the prompt
        self.valid_symbols = set()  # symbols the agent is allowed to name

    def set_universe(self, symbols, sector_by_symbol):
        """Provide the streamed universe so the LLM can only pick names we can trade.
        Grouped by sector so sector-level news ('banks rally') maps to many names."""
        self.valid_symbols = {s.upper() for s in symbols}
        by_sector = {}
        for sym in symbols:
            by_sector.setdefault(sector_by_symbol.get(sym, "OTHER"), []).append(sym)
        lines = []
        for sector in sorted(by_sector):
            lines.append(f"{sector}: {', '.join(sorted(by_sector[sector]))}")
        self.universe_text = "\n".join(lines)
        logger.info(f"Sentiment universe set: {len(self.valid_symbols)} symbols across {len(by_sector)} sectors.")

    def scrape_and_profile(self) -> str:
        """Fetch RSS directly (bypassing the SOCKS5 broker proxy — that tunnel is for
        Angel One SEBI compliance only, and plain urllib/feedparser can't speak SOCKS5
        anyway, which silently dropped every headline before this fix)."""
        target_feeds = [
            "https://www.moneycontrol.com/rss/MCtopnews.xml",
            "https://economictimes.indiatimes.com/markets/rssfeeds/2146842.cms",
        ]
        headlines = []
        for url in target_feeds:
            try:
                session = requests.Session()
                session.trust_env = False  # ignore http_proxy/https_proxy env vars
                resp = session.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
                resp.raise_for_status()
                feed = feedparser.parse(resp.content)
                for item in feed.entries[:8]:
                    # MoneyControl/ET embed raw <img>/HTML markup in the description —
                    # strip it and cap length so the LLM prompt stays small (this was
                    # blowing the 4096-token context window and causing empty/unparseable
                    # responses from Mistral).
                    desc = _HTML_TAG_RE.sub("", getattr(item, "description", "")).strip()
                    desc = re.sub(r"\s+", " ", desc)[:220]
                    headlines.append(f"Title: {item.title}. Info: {desc}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"RSS fetch failed for {url}: {e}")
                continue
        return "\n".join(headlines) if headlines else "No recent macro data pulled."

    def _build_prompt(self, raw_news: str) -> str:
        universe_block = self.universe_text or "(universe not provided)"
        return (
            "You are a catalyst-extraction analyst for an intraday Indian equities desk.\n"
            "Read the market news below and decide whether there is a directional catalyst "
            "for any stocks in our TRADEABLE UNIVERSE (you may ONLY name symbols from it).\n\n"
            f"TRADEABLE UNIVERSE (grouped by sector):\n{universe_block}\n\n"
            f"MARKET NEWS:\n{raw_news}\n\n"
            "RULES:\n"
            "1. If you detect Middle East escalation / US-Iran-Israel conflict / war, set "
            "catalyst_type='GEOPOLITICS' and action='SELL' (broad risk-off).\n"
            "2. If a sector or stock has a clear positive catalyst (policy, order win, strong "
            "results, upgrade), action='BUY' and put the affected universe symbols in target_symbols.\n"
            "3. If a sector or stock has a clear negative catalyst, action='SELL' with the affected "
            "symbols in target_symbols.\n"
            "4. Summarize any new structural policy theme (PLI, export ban, EV/ethanol push, defence "
            "indigenization, railway capex) in extracted_theme.\n"
            "5. Only return action='HOLD' if there is genuinely no actionable catalyst.\n\n"
            "EXAMPLES:\n"
            "- News 'Govt clears large defence order for indigenous systems' -> action=BUY, "
            "target_symbols=['BEL','HAL'], catalyst_type='THEMATIC', extracted_theme='defence indigenization'.\n"
            "- News 'Banks rally on strong credit growth and RBI liquidity' -> action=BUY, "
            "target_symbols=['HDFCBANK','ICICIBANK','SBIN'].\n"
            "- News 'Crude spikes as Middle East tensions escalate' -> action=SELL, "
            "catalyst_type='GEOPOLITICS'.\n"
            "Pick at most 5 symbols. target_symbols MUST be from the tradeable universe."
        )

    def cached_decision(self) -> AgentDecision:
        """Last decision without scraping/inference — used off-hours so the orchestrator
        isn't burning local LLM inference every cycle while the market is closed."""
        return self._cached

    def execute_sentiment_pipeline(self) -> AgentDecision:
        now = time.time()
        if (now - self._last_run) < settings.SENTIMENT_REFRESH_SECONDS:
            return self._cached  # serve cached decision between refreshes

        self._last_run = now
        raw_news = self.scrape_and_profile()
        self.last_headlines = raw_news
        try:
            decision = self.run_inference(self._build_prompt(raw_news))
            self.last_raw_llm = self.last_raw_response
            # Keep only symbols that are actually in our tradeable universe.
            if self.valid_symbols:
                decision.target_symbols = [
                    s.upper() for s in (decision.target_symbols or []) if s.upper() in self.valid_symbols
                ]
            self._cached = decision
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Sentiment inference failed, keeping previous decision: {e}")
        return self._cached

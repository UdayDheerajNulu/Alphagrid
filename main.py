import os
import time
import logging
import threading
from datetime import time as dtime

from config import settings
from core import instruments, flows, indicators, strategy
from core.state import (
    system_control, market_phase, is_entry_window,
    agent_activity, market_state, now_ist,
    save_degraded_state, load_degraded_state,
)
from core.websocket import start_market_stream
from execution.paper_engine import PaperTradingEngine
from execution.options_engine import OptionsPaperEngine
from execution.risk_monitor import run_risk_monitor
from agents.options_strategy import OptionsStrategy
from database import cycle_log, theme_activity

# Layer 1 & 2 agents
from agents.macro import MacroRiskAgent
from agents.sentiment import NewsSentimentAgent
from agents.supply_chain import SupplyChainImpactAgent
from agents.regime import RegimeClassifierAgent
from agents.statarb import StatArbAgent
from agents import theme_discovery

_LOG_DIR = os.path.join(os.path.dirname(__file__), "logs")
os.makedirs(_LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(os.path.join(_LOG_DIR, "alphagrid.log")),
    ],
)
logger = logging.getLogger("Orchestrator")

# --- GLOBAL EXECUTOR (imported by server.py to serve state to the UI) ---
executor = PaperTradingEngine()

# Separate OPTIONS paper book (Track 8) — independent capital pool whose P&L NEVER touches the
# equity executor above, so the equity test stays independently readable. Also imported by
# server.py to surface the options book alongside the equity book in the UI.
options_executor = OptionsPaperEngine()


def _resolve_universe(extra_symbols=None):
    """Resolve the tradeable universe = Nifty 200 (optional) ∪ WATCHLIST_SYMBOLS ∪
    extra_symbols (supply-chain beneficiaries) ∪ India VIX, into feed tokens. Sets the
    executor symbol map and returns (token_by_symbol, vix_token, sector_by_symbol).

    This is the fix for the core overlap bug: the *streamed* universe and the
    *tradeable* universe are now one and the same set, so a thematic/news BUY always
    has a live price to execute against. Falls back to SBIN/RELIANCE if resolution fails.
    """
    fallback = {"SBIN": "3045", "RELIANCE": "2885"}

    desired = []
    if settings.USE_NIFTY200:
        try:
            desired.extend(instruments.load_nifty200())
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Nifty 200 load failed ({e}); using watchlist only.")
    desired.extend(settings.WATCHLIST_SYMBOLS)
    if extra_symbols:
        desired.extend(extra_symbols)
    desired = list(dict.fromkeys(s.upper() for s in desired if s))

    try:
        token_by_symbol = instruments.resolve_watchlist(desired) or fallback
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Scrip master resolution failed ({e}); using fallback universe.")
        token_by_symbol = fallback

    try:
        vix_token = instruments.find_index_token("India VIX") or str(settings.VIX_TOKEN)
    except Exception:  # noqa: BLE001
        vix_token = str(settings.VIX_TOKEN)

    try:
        nifty_token = instruments.find_index_token("Nifty 50") or str(settings.NIFTY_TOKEN)
    except Exception:  # noqa: BLE001
        nifty_token = str(settings.NIFTY_TOKEN)

    try:
        sectors = instruments.nifty200_sectors()
    except Exception:  # noqa: BLE001
        sectors = {}

    symbol_map = {tok: sym for sym, tok in token_by_symbol.items()}
    symbol_map[str(vix_token)] = "INDIA VIX"
    symbol_map[str(nifty_token)] = "NIFTY 50"
    executor.set_symbol_map(symbol_map)
    logger.info(f"Universe resolved: {len(token_by_symbol)} symbols | VIX {vix_token} | NIFTY {nifty_token}")
    return token_by_symbol, str(vix_token), str(nifty_token), sectors


def _resolve_targets(symbols, symbol_to_token):
    """Map agent-chosen symbols -> streamed tokens. Returns (tokens, unknown_symbols)
    where unknown = names not in the streamed universe (surfaced, not silently dropped)."""
    resolved, unknown = [], []
    for s in symbols or []:
        tok = symbol_to_token.get(s.upper())
        if tok:
            resolved.append(tok)
        else:
            unknown.append(s.upper())
    return resolved, unknown


def _execute_decision(decision, symbol_to_token, token_to_symbol):
    """Resolve a decision's target_symbols to streamed tokens and execute. Returns
    (executed_names, unknown_names, awaiting_price_names) for visibility."""
    resolved, unknown = _resolve_targets(getattr(decision, "target_symbols", []), symbol_to_token)
    awaiting = [token_to_symbol.get(t, t) for t in resolved if market_state.get_ltp(t) <= 0]
    decision.target_tokens = resolved
    if resolved:
        executor.process_order_signal(decision)
    executed = [token_to_symbol.get(t, t) for t in resolved if market_state.get_ltp(t) > 0]
    return executed, unknown, awaiting


def _base_mode(regime: str, bias: str) -> str:
    """Backward-compatible wrapper — the logic now lives in core.strategy.base_mode so the
    backtest can share it. Kept so existing callers/tests (scripts.simulate_ticks) still work."""
    return strategy.base_mode(regime, bias)


def _select_and_execute(survivors, action, sectors, token_to_symbol, reasoning):
    """Backward-compatible wrapper around core.strategy.select_and_execute, binding the
    module-global equity `executor` (the live book). The caps/diversification logic now
    lives in core.strategy so the backtest shares one implementation. Kept so existing
    callers/tests (scripts.simulate_ticks) still work unchanged."""
    return strategy.select_and_execute(executor, survivors, action, sectors, token_to_symbol, reasoning)


def _record_cycle(**fields):
    """Single write path for 'what happened this cycle': updates the in-RAM
    AgentActivity (powers the live dashboard) AND persists the same snapshot to the
    durable cycles table (database/cycle_log.py) so the per-cycle history survives a
    restart and is queryable/browsable (the observability gap the user asked about —
    every agent's input/output and what got finalized, per cycle)."""
    agent_activity.update(**fields)
    cycle_log.log_cycle(**fields)


def initialize_trading_system():
    logger.info("Initializing multi-agent architecture pipeline...")
    risk_unit = MacroRiskAgent()
    sentiment_unit = NewsSentimentAgent()
    supply_chain_unit = SupplyChainImpactAgent()
    regime_unit = RegimeClassifierAgent()
    statarb_unit = StatArbAgent()

    # Universe = Nifty 200 ∪ watchlist ∪ supply-chain beneficiaries ∪ VIX ∪ NIFTY 50.
    beneficiaries = supply_chain_unit.db_client.beneficiary_symbols()
    token_by_symbol, vix_token, nifty_token, sectors = _resolve_universe(extra_symbols=beneficiaries)
    symbol_to_token = {s.upper(): t for s, t in token_by_symbol.items()}
    token_to_symbol = {t: s for s, t in token_by_symbol.items()}
    # Stream the NIFTY 50 index too (relative-strength benchmark for the price layer).
    tracked_tokens = list(dict.fromkeys([*token_by_symbol.values(), nifty_token]))

    # Options (Track 8): resolve + stream each option underlying's INDEX token so the strategy
    # can confirm against the underlying's own price action. NIFTY 50 is already streamed above;
    # add the others (e.g. Nifty Bank for BANKNIFTY). Build the underlying -> index-token map.
    _UNDERLYING_INDEX_NAME = {"NIFTY": "Nifty 50", "BANKNIFTY": "Nifty Bank"}
    index_token_by_underlying = {}
    for under in settings.OPTION_UNDERLYINGS:
        if under == "NIFTY":
            index_token_by_underlying[under] = nifty_token
            continue
        try:
            itok = instruments.find_index_token(_UNDERLYING_INDEX_NAME.get(under, under))
        except Exception:  # noqa: BLE001
            itok = None
        if itok:
            index_token_by_underlying[under] = str(itok)
            tracked_tokens.append(str(itok))
            executor.symbol_map.setdefault(str(itok), f"{under} IDX")
    tracked_tokens = list(dict.fromkeys(tracked_tokens))
    options_strategy = OptionsStrategy()
    logger.info(f"Options underlyings → index tokens: {index_token_by_underlying} "
                f"(paper book {'ENABLED' if settings.ENABLE_OPTIONS_PAPER else 'disabled'}).")

    # Give the news agent the streamed universe so it only picks tradeable names.
    sentiment_unit.set_universe(list(token_by_symbol.keys()), sectors)

    # Live market-data feed (daemon). Option chain (Track 5) is read-only and additive —
    # never gates or feeds the equity decision loop above.
    option_underlyings = settings.OPTION_UNDERLYINGS if settings.ENABLE_OPTIONS_CHAIN else None
    ws_thread = threading.Thread(
        target=start_market_stream,
        args=(tracked_tokens, vix_token, option_underlyings),
        daemon=True,
    )
    ws_thread.start()

    # Fast risk monitor: SL/TP, square-off, daily-loss cap (daemon) — drives BOTH the equity
    # and the options book so each gets its own stop enforcement, 15:15 square-off and loss cap.
    rm_thread = threading.Thread(target=run_risk_monitor, args=([executor, options_executor],), daemon=True)
    rm_thread.start()

    # Prime the FII/DII flow bias once so the first decision cycle doesn't stall on it.
    try:
        flows.refresh()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Initial flow-bias fetch failed: {e}")

    time.sleep(5)  # let the WebSocket authenticate and prime the cache
    logger.info("System operational. Entering decision loop...")

    daily_headlines, seen_lines = [], set()
    eod_done_date = None
    # Feed-degradation circuit-breaker state (reset each trading day).
    deg_day, open_cycles, stale_cycles, data_degraded = None, 0, 0, False
    # Resume a persisted DATA_DEGRADED latch if THIS trading day was already flagged before a
    # restart — so a mid-session restart can't silently re-open trading into a degraded feed
    # (the 2026-06-29 regression). A stale prior-day file is ignored by the date check.
    _persisted = load_degraded_state()
    _today0 = now_ist().date().isoformat()
    if _persisted and _persisted.get("date") == _today0 and _persisted.get("degraded"):
        deg_day, data_degraded = _today0, True
        system_control.set_data_degraded(True, _persisted.get("fraction", 0.0))
        logger.warning("🛑 Resuming DATA_DEGRADED from persisted state — today was already flagged "
                       "degraded before this restart; new entries stay halted.")

    while True:
        try:
            phase = market_phase()
            now = now_ist()
            today = now.date().isoformat()

            # --- Feed-degradation circuit breaker ---
            # Measure how much of the OPEN session the live feed is stale and, past a
            # threshold, stop opening NEW positions for the rest of the day. On 2026-06-26 a
            # flapping tunnel froze the feed; entries slipped through brief fresh windows and
            # were then squared off at frozen prices for pure cost. Halting entries once the
            # feed proves unreliable makes a broken-tunnel day read as "feed down, no valid
            # test" instead of a misleading loss. (Square-offs/monitoring continue.)
            if deg_day != today:
                deg_day, open_cycles, stale_cycles, data_degraded = today, 0, 0, False
                save_degraded_state(today, False, 0.0)   # fresh day: clear any prior-day latch file
            feed_age = market_state.feed_age_seconds()
            feed_stale_now = feed_age > settings.FEED_STALE_SECONDS
            if phase == "OPEN":
                open_cycles += 1
                if feed_stale_now:
                    stale_cycles += 1
            degraded_fraction = (stale_cycles / open_cycles) if open_cycles else 0.0
            if (not data_degraded and open_cycles >= settings.FEED_DEGRADED_MIN_CYCLES
                    and degraded_fraction > settings.FEED_DEGRADED_FRACTION):
                data_degraded = True
                save_degraded_state(today, True, degraded_fraction)  # durable: survive a restart
                logger.error(
                    f"🛑 DATA_DEGRADED: feed stale on {stale_cycles}/{open_cycles} OPEN cycles "
                    f"({degraded_fraction:.0%} > {settings.FEED_DEGRADED_FRACTION:.0%}) — halting NEW "
                    f"entries for the day; this session is not a valid strategy test."
                )
            system_control.set_data_degraded(data_degraded, degraded_fraction)

            entry_ok = system_control.is_enabled() and is_entry_window() and not data_degraded

            current_regime = regime_unit.detect_regime()
            bias = flows.daily_bias()

            # 1. Systemic circuit breaker (always evaluated, any time of day)
            macro_verdict = risk_unit.monitor_black_swan()
            if macro_verdict.action == "HALT_ALL":
                logger.warning("🚨 SYSTEMIC RISK (VIX). Squaring off and halting.")
                executor.square_off_all("VIX circuit breaker")
                if settings.ENABLE_OPTIONS_PAPER:
                    options_executor.square_off_all("VIX circuit breaker")
                system_control.halt("VIX circuit breaker")
                _record_cycle(
                    regime=current_regime, vix=round(market_state.india_vix, 2), phase=phase,
                    flow_bias=bias,
                    note="HALT_ALL — VIX circuit breaker tripped, all positions squared off.",
                )
                time.sleep(30)
                continue

            # 2. Sentiment scrape+LLM while the session is live or about to open (it has its
            # own ~120s throttle); during plain CLOSED monitoring reuse the cached verdict so
            # we don't burn local inference every cycle (on 2026-06-24 it kept calling Ollama
            # until 20:34 for nothing). Headlines still accumulated during the live day feed
            # the EOD theme discovery below.
            if phase in ("PRE_OPEN", "OPEN", "SQUARE_OFF"):
                sentiment_verdict = sentiment_unit.execute_sentiment_pipeline()
            else:
                sentiment_verdict = sentiment_unit.cached_decision()

            # Accumulate the day's distinct headlines for EOD theme discovery.
            hl = sentiment_unit.last_headlines
            if hl and hl not in ("", "No recent macro data pulled."):
                for line in hl.split("\n"):
                    if line and line not in seen_lines:
                        seen_lines.add(line)
                        daily_headlines.append(line)

            # EOD enrichment (after the actual close): refresh flows + mine new themes.
            # "CLOSED" also covers the early-morning pre-open window (before 09:00), so
            # require it's past 09:00 to avoid firing this on a fresh morning start
            # before any of today's headlines have been scraped.
            is_post_close = phase == "SQUARE_OFF" or (phase == "CLOSED" and now.time() >= dtime(9, 0))
            if is_post_close and eod_done_date != today:
                logger.info("🌙 Running EOD tasks (flow bias refresh + theme discovery)...")
                try:
                    flows.refresh(force=True)
                    theme_discovery.run_eod_discovery("\n".join(daily_headlines))
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"EOD task failed: {e}")
                eod_done_date = today

            # Geopolitical override: broad risk-off → square off longs defensively,
            # any time of day (not just the entry window).
            if getattr(sentiment_verdict, "catalyst_type", "STANDARD") == "GEOPOLITICS":
                logger.warning(f"🌍 GEOPOLITICAL RISK: {sentiment_verdict.reasoning[:120]}")
                executor.square_off_all("geopolitical risk-off")
                if settings.ENABLE_OPTIONS_PAPER:
                    options_executor.square_off_all("geopolitical risk-off")
                _record_cycle(
                    regime=current_regime, vix=round(market_state.india_vix, 2), phase=phase,
                    flow_bias=bias, sentiment_action="SELL", sentiment_catalyst="GEOPOLITICS",
                    sentiment_reasoning=sentiment_verdict.reasoning,
                    sentiment_headlines=sentiment_unit.last_headlines[:800],
                    sentiment_raw_llm=sentiment_unit.last_raw_llm[:800],
                    note="Geopolitical risk-off — squared off, no new entries this cycle.",
                )
                time.sleep(15 if entry_ok else 60)
                continue

            # 3. Only OPEN NEW positions during the regular entry window while enabled.
            # Agents above still ran (visibility + headline accumulation continue
            # off-hours); only entry/execution stops here.
            if not entry_ok:
                reason = (f"DATA_DEGRADED (feed stale {degraded_fraction:.0%} of session)"
                          if data_degraded else (system_control.halt_reason or phase))
                logger.info(f"Monitoring only (phase={phase}, enabled={system_control.is_enabled()}, {reason}).")
                _record_cycle(
                    regime=current_regime, vix=round(market_state.india_vix, 2), phase=phase,
                    flow_bias=bias, sentiment_action=sentiment_verdict.action,
                    sentiment_catalyst=sentiment_verdict.catalyst_type,
                    sentiment_reasoning=sentiment_verdict.reasoning,
                    sentiment_theme=getattr(sentiment_verdict, "extracted_theme", ""),
                    sentiment_targets=list(sentiment_verdict.target_symbols or []),
                    sentiment_headlines=sentiment_unit.last_headlines[:800],
                    sentiment_raw_llm=sentiment_unit.last_raw_llm[:800],
                    note=f"Monitoring only — {reason}. Agents keep scraping/reasoning; no new entries.",
                )
                time.sleep(15 if phase == "OPEN" else 60)
                continue

            theme = getattr(sentiment_verdict, "extracted_theme", "")
            if theme and len(theme) > 5:
                logger.info(f"🧠 Theme observed: {theme}")

            # 4. Supply-chain thematic — deterministic, no LLM call (Track 7): reports
            # which theme(s) this cycle's catalyst text matches, for the dashboard's
            # "what theme fired" narration. The *trading* decision for theme names is
            # made below by the always-watch price-action scan, not by this verdict.
            catalyst_text = f"{sentiment_verdict.reasoning} {theme}"
            supply_verdict = supply_chain_unit.process_catalyst_map(catalyst_text)
            matched_theme_slugs = supply_chain_unit.db_client.matching_themes(catalyst_text)
            if matched_theme_slugs:
                theme_activity.mark_seen(matched_theme_slugs)

            # 5. Statistical arbitrage (deterministic; placeholder z-score)
            statarb_verdict = statarb_unit.check_pairs()

            # --- REGIME × FLOW-BIAS FUSION → CANDIDATES → PRICE CONFIRMATION → EXECUTION ---
            # News is the primary idea source. Theme winners/losers are *always-watched*
            # every cycle via price action (cheap, deterministic) — not only when today's
            # news happens to match the theme's keywords — so a structurally relevant name
            # can still be promoted on price alone (the "talk of the town" stays on the
            # radar even on a quiet-news day). A price-only theme entry needs a *stronger*
            # signal than a news-backed one (veto_floor) — thesis alone never gets a free
            # pass. When news AND a theme agree on the same name, stack conviction instead
            # of deduping the overlap away (the old behavior). Every candidate must still
            # pass the price-action layer — narrative/thesis alone never trades.
            # Direction source depends on settings.USE_TREND_DIRECTION (fix #1): when on, the
            # NIFTY index's own intraday trend sets the side (VIX only gates HIGH_VOL); when off,
            # the legacy VIX-derived regime is the proxy. market_dir is computed either way (cheap)
            # and ignored by base_mode in legacy mode.
            market_dir = strategy.market_direction(nifty_token)
            mode = strategy.base_mode(current_regime, bias, market_dir=market_dir)
            # News is an INJECTED input to the shared deterministic core (core.strategy):
            # pass the news agent's picks only when they align with the regime direction
            # (identical to the old inline gate). The backtest calls the same builder with
            # news_targets=[] and exercises the pure theme + price-action path.
            want = "BUY" if mode == "LONG" else ("SELL" if mode == "SHORT" else None)
            news_targets = (list(sentiment_verdict.target_symbols or [])
                            if sentiment_verdict.action == want else [])
            candidates, not_streamed = strategy.build_candidates(
                mode, symbol_to_token,
                theme_beneficiaries=supply_chain_unit.db_client.beneficiary_symbols(),
                theme_vulnerable=supply_chain_unit.db_client.vulnerable_symbols(),
                news_targets=news_targets,
                news_conviction=getattr(sentiment_verdict, "confidence_score", 0.5),
            )
            ranked = indicators.confirm_and_rank(candidates, nifty_token) if candidates else {"survivors": [], "vetoed": []}
            vetoed_view = [(v["symbol"], "; ".join(v.get("reasons", []))) for v in ranked["vetoed"]]
            confirmed = []

            if mode in ("LONG", "SHORT"):
                action = "BUY" if mode == "LONG" else "SELL"
                if not candidates:
                    fired = f"{current_regime}/{bias} → {mode}: no {action} catalyst from news/theme — holding."
                elif not ranked["survivors"]:
                    fired = f"{mode}: all {len(candidates)} candidate(s) vetoed by price action — holding."
                else:
                    confirmed = _select_and_execute(ranked["survivors"], action, sectors, token_to_symbol,
                                                    f"{mode} regime-matched")
                    fired = (f"{mode} {action} executed (price-confirmed): {', '.join(confirmed)}." if confirmed
                             else f"{mode}: survivors found but caps/feed blocked execution this cycle.")
            elif mode == "PAIRS":
                if statarb_verdict.action in ("BUY", "SELL"):
                    statarb_verdict.target_symbols = [
                        token_to_symbol.get(t, t) for t in (statarb_verdict.target_tokens or [])
                    ]
                    executor.process_order_signal(statarb_verdict)
                    fired = f"StatArb {statarb_verdict.action} ({statarb_verdict.target_tokens})."
                else:
                    fired = f"{mode}: StatArb pairs within bounds — holding."
            else:  # MONITOR / HIGH_VOL
                fired = (f"{current_regime}/{bias} → MONITOR: execution paused this cycle."
                         if current_regime != "HIGH_VOL"
                         else "High-volatility regime: execution paused, monitoring only.")

            if feed_age > settings.FEED_STALE_SECONDS and mode in ("LONG", "SHORT", "PAIRS"):
                fired += f" (⚠ feed stale {feed_age:.0f}s — entries blocked by data-quality guard)"

            # --- Options paper book (Track 8): SEPARATE engine, runs alongside equities and can
            # NEVER affect the equity book. Only reached when entry_ok (guarded above). Wrapped so
            # any options fault is logged and swallowed, leaving equity trading untouched. ---
            if settings.ENABLE_OPTIONS_PAPER:
                try:
                    opt_decision = options_strategy.decide(mode, index_token_by_underlying, nifty_token)
                    opened = [p["symbol"] for p in opt_decision["picks"]
                              if options_executor.open_long(p["token"], p["reason"], trigger="OPT_SIGNAL")]
                    fired += f" | OPT[{opt_decision['note']}]"
                    if opened:
                        logger.info(f"🟣 Options opened: {', '.join(opened)}")
                except Exception as e:  # noqa: BLE001
                    logger.error(f"Options strategy/exec fault (equity unaffected): {e}")

            _record_cycle(
                regime=current_regime, vix=round(market_state.india_vix, 2), phase=phase,
                flow_bias=bias, entry_mode=mode,
                feed_age_seconds=(round(feed_age, 1) if feed_age != float("inf") else None),
                macro_reasoning=macro_verdict.reasoning,
                sentiment_action=sentiment_verdict.action,
                sentiment_catalyst=sentiment_verdict.catalyst_type,
                sentiment_reasoning=sentiment_verdict.reasoning,
                sentiment_theme=theme,
                sentiment_targets=list(sentiment_verdict.target_symbols or []),
                sentiment_headlines=sentiment_unit.last_headlines[:800],
                sentiment_raw_llm=sentiment_unit.last_raw_llm[:800],
                supply_chain_action=supply_verdict.action,
                supply_chain_reasoning=supply_verdict.reasoning,
                supply_chain_targets=list(supply_verdict.target_symbols or []),
                supply_chain_themes=list(supply_chain_unit.db_client.sector_graph.keys()),
                theme_matched=matched_theme_slugs,
                statarb_action=statarb_verdict.action,
                statarb_reasoning=statarb_verdict.reasoning,
                technical_confirmed=confirmed,
                technical_vetoed=vetoed_view,
                skipped_not_streamed=list(dict.fromkeys(not_streamed)),
                awaiting_price=[],
                note=fired,
            )

            time.sleep(15)

        except Exception as e:  # noqa: BLE001
            logger.error(f"Decision loop fault: {e}")
            time.sleep(5)


if __name__ == "__main__":
    initialize_trading_system()

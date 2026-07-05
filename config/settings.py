import os
from dotenv import load_dotenv

# Load secrets/config from .env (project root). The assistant never reads .env back;
# all values flow through os.getenv below.
load_dotenv()


def _get_float(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, str(default)))
    except (TypeError, ValueError):
        return default


def _get_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except (TypeError, ValueError):
        return default


def _get_bool(key: str, default: bool) -> bool:
    return os.getenv(key, str(default)).strip().lower() in ("1", "true", "yes", "on")


# --- PROXY CONFIGURATION (AWS/Oracle SOCKS5 Tunnel for SEBI static-IP compliance) ---
PROXY_HOST = os.getenv("PROXY_HOST", "127.0.0.1")
PROXY_PORT = _get_int("PROXY_PORT", 1080)
PROXY_URL = f"socks5h://{PROXY_HOST}:{PROXY_PORT}"
USE_PROXY = _get_bool("USE_PROXY", True)

if USE_PROXY:
    os.environ["http_proxy"] = PROXY_URL
    os.environ["https_proxy"] = PROXY_URL
    os.environ["all_proxy"] = PROXY_URL

# Always allow localhost (Ollama, our own FastAPI server) to bypass the proxy.
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"

# End-to-end tunnel health-check target. _proxy_alive() opens a real SOCKS5 CONNECT
# *through* the proxy to this host:port to prove the tunnel actually forwards traffic — a
# "zombie" tunnel still accepts a local TCP connect on :1080 but forwards nothing, which
# froze the feed for up to ~90s at a stretch on 2026-06-26. The broker API host is the
# most relevant target and is reachable 24/7.
PROXY_HEALTHCHECK_HOST = os.getenv("PROXY_HEALTHCHECK_HOST", "apiconnect.angelone.in")
PROXY_HEALTHCHECK_PORT = _get_int("PROXY_HEALTHCHECK_PORT", 443)

# --- BROKER CREDENTIALS (Angel One SmartAPI) — sourced only from .env ---
API_KEY = os.getenv("ANGEL_API_KEY", "")
CLIENT_CODE = os.getenv("ANGEL_CLIENT_CODE", "")
PASSWORD = os.getenv("ANGEL_PASSWORD", "")
TOTP_SECRET = os.getenv("ANGEL_TOTP_SECRET", "")

# --- LOCAL LLM ---
LOCAL_LLM_MODEL = os.getenv("LOCAL_LLM_MODEL", "mistral")
# How often (seconds) to refresh RSS + run the sentiment LLM, decoupled from the 15s loop.
SENTIMENT_REFRESH_SECONDS = _get_int("SENTIMENT_REFRESH_SECONDS", 120)

# --- CAPITAL & RISK PARAMETERS ---
INITIAL_CAPITAL = _get_float("INITIAL_CAPITAL", 1_000_000.0)
RISK_PER_TRADE = _get_float("RISK_PER_TRADE", 0.10)          # max *notional* per entry, fraction of equity (ceiling)
RISK_PER_TRADE_PCT = _get_float("RISK_PER_TRADE_PCT", 0.005) # rupee *risk* per entry (entry-stop)×qty, fraction of equity
MAX_OPEN_POSITIONS = _get_int("MAX_OPEN_POSITIONS", 5)
MAX_PER_CATALYST = _get_int("MAX_PER_CATALYST", 2)          # cap names opened from a single catalyst/cycle
MAX_PER_SECTOR = _get_int("MAX_PER_SECTOR", 2)             # cap concurrent names per sector
STOP_LOSS_PCT = _get_float("STOP_LOSS_PCT", 0.5)            # per-position hard stop, percent (fallback when ATR unavailable)
TAKE_PROFIT_PCT = _get_float("TAKE_PROFIT_PCT", 1.0)        # per-position target, percent (fallback when ATR unavailable)
ATR_STOP_MULT = _get_float("ATR_STOP_MULT", 1.5)           # stop distance = k × ATR
ATR_TARGET_R = _get_float("ATR_TARGET_R", 2.0)            # target distance = R × stop distance (reward:risk)
MAX_DAILY_LOSS_PCT = _get_float("MAX_DAILY_LOSS_PCT", 2.0)  # day kill-switch, percent of start capital
# After a name stops out, don't re-enter it for this many minutes. On 2026-06-29 the book
# re-bought the same names within minutes of a (often phantom) stop-out — LAURUSLABS/TATAPOWER/
# HAL 3× each — paying ~₹82 round-trip fees each time. A cooldown breaks that whipsaw churn.
REENTRY_COOLDOWN_MIN = _get_float("REENTRY_COOLDOWN_MIN", 5.0)
# --- COST MODEL (Indian intraday equity, "MIS") ---
# Old ORDER_FEE_FLAT + STATUTORY_TAX_PERCENT was a rough blend. Modeled out into its
# real components so net P&L reflects what a real discount-broker account would keep
# (the user's stated goal: validate the strategy on numbers a real account would see).
# Approximate 2026 discount-broker schedule; tune via .env if your broker differs.
BROKERAGE_FLAT = _get_float("BROKERAGE_FLAT", 20.0)          # ₹ per executed order (or % below, whichever lower)
BROKERAGE_PCT = _get_float("BROKERAGE_PCT", 0.0003)          # 0.03% of turnover, capped by BROKERAGE_FLAT
STT_SELL_PCT = _get_float("STT_SELL_PCT", 0.00025)           # Securities Transaction Tax — sell side only (intraday equity)
EXCHANGE_TXN_PCT = _get_float("EXCHANGE_TXN_PCT", 0.0000297) # NSE transaction charge, both sides
SEBI_FEE_PCT = _get_float("SEBI_FEE_PCT", 0.0000010)         # SEBI turnover fee, both sides
STAMP_DUTY_BUY_PCT = _get_float("STAMP_DUTY_BUY_PCT", 0.00003)  # stamp duty — buy side only
GST_PCT = _get_float("GST_PCT", 0.18)                        # GST on (brokerage + exchange txn + SEBI fee)

# Backward-compatible aliases (old blended model — no longer used by _fees, kept so any
# external reference / .env override doesn't silently vanish).
ORDER_FEE_FLAT = _get_float("ORDER_FEE_FLAT", 20.0)
STATUTORY_TAX_PERCENT = _get_float("STATUTORY_TAX_PERCENT", 0.0003)
INDIA_VIX_THRESHOLD = _get_float("INDIA_VIX_THRESHOLD", 25.0)        # systemic HALT_ALL trigger
FEED_STALE_SECONDS = _get_float("FEED_STALE_SECONDS", 30.0)         # no tick in this long ⇒ feed stale, block new entries

# --- FEED-DEGRADATION CIRCUIT BREAKER (2026-06-27) ---
# A frozen feed must never masquerade as a strategy result. The per-entry gate already
# refuses to OPEN on a stale feed; on top of that we measure how much of the OPEN session
# the feed was stale and, past a threshold, flag the whole day's results as data-degraded
# (and stop new entries) so a broken-tunnel day reads as "feed down, no valid test" rather
# than a misleading loss. A square-off forced onto a stale price is booked but tagged as a
# data-quality artifact and excluded from strategy net P&L / win-loss stats.
FEED_DEGRADED_FRACTION = _get_float("FEED_DEGRADED_FRACTION", 0.25)  # >this share of OPEN cycles stale ⇒ day degraded
FEED_DEGRADED_MIN_CYCLES = _get_int("FEED_DEGRADED_MIN_CYCLES", 20)  # need ≥ this many OPEN cycles before judging

# --- THEME ALWAYS-WATCH (Track 7) ---
# Theme winners/losers are scored by price action every cycle, not just on a news
# match. A name with no fresh news catalyst still needs a *stronger* independent price
# signal to trade (no free pass on thesis alone) — THEME_ONLY_VETO_FLOOR raises the bar
# vs the default veto score in core/indicators.py. THEME_BASE_CONVICTION is the
# starting score for a price-only theme entry; when the same name also has a news pick,
# their convictions are *stacked* (not deduped) so genuine overlap ranks higher.
THEME_BASE_CONVICTION = _get_float("THEME_BASE_CONVICTION", 0.35)
THEME_ONLY_VETO_FLOOR = _get_float("THEME_ONLY_VETO_FLOOR", 0)

# --- OPTIONS CHAIN (Track 5, phase 1 — read-only, no trading) ---
# Streams NIFTY/BANKNIFTY ATM±width option strikes (LTP + OI) so option data quality
# can be validated before any paper options engine is built. Never touches
# process_order_signal — this is observation only.
ENABLE_OPTIONS_CHAIN = _get_bool("ENABLE_OPTIONS_CHAIN", True)
OPTION_UNDERLYINGS = [s.strip().upper() for s in os.getenv("OPTION_UNDERLYINGS", "NIFTY,BANKNIFTY").split(",") if s.strip()]
OPTION_CHAIN_WIDTH = _get_int("OPTION_CHAIN_WIDTH", 3)

# --- OPTIONS PAPER TRADING (Track 8) ---
# A SEPARATE paper book that trades the streamed ATM option chain "just like the stock
# strategy": directional long-premium only (buy ATM CE when the system is bullish, ATM PE
# when bearish — a bearish view is a PE buy, never a naked CE sell, so every position is
# limited-risk = premium paid). It runs on its own capital pool and its P&L NEVER touches
# the equity book, so the equity test stays independently readable. Defaults overridable
# via .env (which the assistant never reads/writes).
ENABLE_OPTIONS_PAPER = _get_bool("ENABLE_OPTIONS_PAPER", True)
OPTION_INITIAL_CAPITAL = _get_float("OPTION_INITIAL_CAPITAL", 500_000.0)  # independent paper pool
OPTION_STRIKE_OFFSET = _get_int("OPTION_STRIKE_OFFSET", 0)        # 0 = ATM; >0 = strikes ITM (higher delta, less theta)
OPTION_MAX_POSITIONS = _get_int("OPTION_MAX_POSITIONS", 2)        # e.g. one NIFTY + one BANKNIFTY
OPTION_REENTRY_COOLDOWN_MIN = _get_float("OPTION_REENTRY_COOLDOWN_MIN", 5.0)  # don't re-buy a contract this soon after it stops out
OPTION_RISK_PER_TRADE_PCT = _get_float("OPTION_RISK_PER_TRADE_PCT", 0.01)  # rupee risk per trade, fraction of option equity
OPTION_MAX_PREMIUM_PCT = _get_float("OPTION_MAX_PREMIUM_PCT", 0.25)  # cap premium deployed in one position, fraction of equity
OPTION_STOP_PCT = _get_float("OPTION_STOP_PCT", 30.0)            # hard stop = this % of entry premium (defines 1R)
OPTION_TARGET_R = _get_float("OPTION_TARGET_R", 1.5)            # target = R × stop distance (reward:risk on premium)
# Buy the option only when the UNDERLYING index's own price action clearly agrees with the
# direction. confirm_and_rank scores agreement in [-4,+4]; require at least this net score
# (≥1 = at least one more confirming signal than opposing) — stricter than the equity veto,
# so we never buy a CE while the index is drifting/against us ("trade with the trend").
OPTION_CONFIRM_MIN_AGREE = _get_int("OPTION_CONFIRM_MIN_AGREE", 1)
# Time-of-day discipline (long premium bleeds to theta): skip the first WARMUP minutes
# (opening noise / opening-range still forming) and stop initiating after the cutoff.
OPTION_ENTRY_WARMUP_MINUTES = _get_int("OPTION_ENTRY_WARMUP_MINUTES", 15)
OPTION_ENTRY_CUTOFF_TIME = os.getenv("OPTION_ENTRY_CUTOFF_TIME", "14:45")
OPTION_LTP_STALE_SECONDS = _get_float("OPTION_LTP_STALE_SECONDS", 30.0)  # per-contract feed-staleness guard
# Options cost stack (NSE F&O, approximate 2026) — materially different from equity: STT is
# 0.1% on the SELL side of *premium* (vs 0.025% equity) and the exchange txn charge is ~0.035%
# (vs ~0.003%), so on small premiums the flat brokerage + these dominate. Tune via .env.
OPTION_BROKERAGE_FLAT = _get_float("OPTION_BROKERAGE_FLAT", 20.0)   # ₹ per executed order
OPTION_STT_SELL_PCT = _get_float("OPTION_STT_SELL_PCT", 0.001)      # STT — sell side of premium only
OPTION_EXCH_TXN_PCT = _get_float("OPTION_EXCH_TXN_PCT", 0.0003503)  # NSE F&O txn charge on premium, both sides
OPTION_SEBI_FEE_PCT = _get_float("OPTION_SEBI_FEE_PCT", 0.0000010)  # SEBI turnover fee, both sides
OPTION_STAMP_BUY_PCT = _get_float("OPTION_STAMP_BUY_PCT", 0.00003)  # stamp duty — buy side of premium only
OPTION_GST_PCT = _get_float("OPTION_GST_PCT", 0.18)                # GST on (brokerage + exch txn + SEBI fee)

# --- FLOW BIAS (FII/DII) ---
# Net FII+DII cash activity (₹ crore) beyond ±this tilts the daily regime bias.
FLOW_BIAS_THRESHOLD_CR = _get_float("FLOW_BIAS_THRESHOLD_CR", 500.0)

# --- TREND-BASED DIRECTION (backtest fix #1, 2026-07-01) ---
# The legacy regime classifier (agents/regime.py) uses the VIX *level* as a direction proxy
# (VIX 16-20 => "BEAR" => short), but elevated VIX ≠ a falling market — the 90-day backtest
# showed 41/59 days tagged BEAR shorting into non-falling tape. With this flag on, the entry
# DIRECTION comes from the NIFTY index's own intraday trend (momentum + opening-range break,
# core.strategy.market_direction), and VIX is reserved for the HIGH_VOL stand-aside / circuit
# breaker only. Default OFF so live behavior is unchanged until a variant is chosen.
USE_TREND_DIRECTION = _get_bool("USE_TREND_DIRECTION", False)
TREND_MOM_THR = _get_float("TREND_MOM_THR", 0.0005)   # NIFTY intraday ROC magnitude (fraction) to call a side
# Direction signal: "daily" = NIFTY close vs its N-day SMA (one stable bias/day, the standard
# higher-timeframe trend filter); "intraday" = NIFTY intraday momentum+OR (noisier, flips intrabar).
# The first trial used intraday and INCREASED churn (303→527 trades) — daily is the principled form.
TREND_SOURCE = os.getenv("TREND_SOURCE", "daily")
TREND_SMA_DAYS = _get_int("TREND_SMA_DAYS", 10)       # lookback for the daily-trend SMA

# --- MARKET SESSION (IST, "HH:MM") ---
MARKET_OPEN_TIME = os.getenv("MARKET_OPEN_TIME", "09:15")
MARKET_CLOSE_TIME = os.getenv("MARKET_CLOSE_TIME", "15:30")
AUTO_SQUARE_OFF_TIME = os.getenv("AUTO_SQUARE_OFF_TIME", "15:15")

# --- UNIVERSE ---
# India VIX feed token. The scrip master lists India VIX as 99926017; main.py
# re-resolves this from the master at startup, and the connectivity test probes
# candidates to confirm which token the live feed actually delivers VIX on.
VIX_TOKEN = os.getenv("VIX_TOKEN", "99926017")

# Nifty 50 index feed token — streamed alongside VIX as the relative-strength benchmark
# for the intraday price-action layer. Re-resolved from the scrip master at startup.
NIFTY_TOKEN = os.getenv("NIFTY_TOKEN", "99926000")

# No hardcoded default watchlist: when USE_NIFTY200 is on, the Nifty 200 already IS the
# universe, so a baked-in large-cap list just clutters it. Set WATCHLIST_SYMBOLS in .env
# only if you want to *force-include* names beyond Nifty 200; otherwise it stays empty.
_default_watchlist = ""
# De-duplicated, upper-cased list of NSE trading symbols; resolved to tokens at startup.
# When USE_NIFTY200 is on these are still always included (the streamed universe is
# Nifty 200 ∪ WATCHLIST_SYMBOLS ∪ supply-chain beneficiaries).
WATCHLIST_SYMBOLS = list(
    dict.fromkeys(
        s.strip().upper()
        for s in os.getenv("WATCHLIST_SYMBOLS", _default_watchlist).split(",")
        if s.strip()
    )
)

# Stream the full Nifty 200 (via core.instruments.load_nifty200) as the tradeable
# universe. Turn off to fall back to just WATCHLIST_SYMBOLS for a lighter session.
USE_NIFTY200 = _get_bool("USE_NIFTY200", True)


def credentials_present() -> bool:
    """True only when all four Angel One secrets are populated in .env."""
    return all([API_KEY, CLIENT_CODE, PASSWORD, TOTP_SECRET])

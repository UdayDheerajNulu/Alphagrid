"""Intraday directional index-options strategy (Track 8) — deterministic, no LLM/network.

Decides WHICH option to buy, mirroring the equity strategy's discipline but expressed in
options. The standard, well-founded retail/institutional intraday approach — and it avoids the
two classic retail mistakes (far-OTM "lottery" strikes that bleed to theta, and fighting the
underlying trend):

  1. Direction comes from the system's existing `mode` fusion (VIX regime × FII/DII flow ×
     news): LONG ⇒ buy a CE, SHORT ⇒ buy a PE. A bearish view is a PE *buy*, never a naked
     CE sell — so every position is limited-risk. MONITOR/PAIRS/HIGH_VOL ⇒ stand aside.
  2. Confirmation: the UNDERLYING index's own price action (reusing core.indicators on the
     index token) must clearly agree (net agreement ≥ OPTION_CONFIRM_MIN_AGREE) — don't buy a
     CE while NIFTY is below VWAP and falling.
  3. Strike: ATM (offset 0), configurable toward ITM for higher delta / less theta.
  4. Time-of-day: skip the opening warmup (noise / opening-range still forming) and stop
     initiating after a cutoff (long premium decays into the close); the risk monitor still
     hard-squares-off at 15:15.

decide() only SELECTS contracts; the OptionsPaperEngine does the freshness/affordability/risk
sizing and booking. Returns the chosen contracts + a human-readable note for the decision log.
"""
import logging
from datetime import datetime, time as dtime, timedelta

from config import settings
from core import indicators
from core.state import now_ist, market_phase
from core.options import atm_contract, option_chain_state

logger = logging.getLogger("OptionsStrategy")


def _parse_hhmm(value: str, fallback: dtime) -> dtime:
    try:
        hh, mm = value.split(":")
        return dtime(int(hh), int(mm))
    except Exception:  # noqa: BLE001
        return fallback


class OptionsStrategy:
    def __init__(self, underlyings=None, strike_offset: int = None):
        self.underlyings = list(underlyings or settings.OPTION_UNDERLYINGS)
        self.strike_offset = settings.OPTION_STRIKE_OFFSET if strike_offset is None else strike_offset
        self.last_note = ""

    def _in_entry_window(self, now: datetime = None) -> bool:
        """True only after the opening warmup and before the entry cutoff, during OPEN."""
        now = now or now_ist()
        if market_phase(now) != "OPEN":
            return False
        open_t = _parse_hhmm(settings.MARKET_OPEN_TIME, dtime(9, 15))
        cutoff = _parse_hhmm(settings.OPTION_ENTRY_CUTOFF_TIME, dtime(14, 45))
        warmup_end = (datetime.combine(now.date(), open_t)
                      + timedelta(minutes=settings.OPTION_ENTRY_WARMUP_MINUTES)).time()
        return warmup_end <= now.time() < cutoff

    def decide(self, mode: str, index_token_by_underlying: dict, nifty_token: str = "",
               now: datetime = None) -> dict:
        """Return {'picks': [{token, underlying, opt_type, symbol, strike, reason}], 'note': str}.

        mode: the orchestrator's fused entry mode (LONG/SHORT/PAIRS/MONITOR/HIGH_VOL).
        index_token_by_underlying: {'NIFTY': '<nifty idx token>', 'BANKNIFTY': '<bank idx token>'}
        nifty_token: benchmark token for relative-strength inside confirm_and_rank.
        """
        mode = (mode or "MONITOR").upper()
        if mode not in ("LONG", "SHORT"):
            self.last_note = f"options: {mode} — no directional bias, standing aside."
            return {"picks": [], "note": self.last_note}

        if not self._in_entry_window(now):
            self.last_note = (f"options: {mode} bias but outside the entry window "
                              f"(warmup {settings.OPTION_ENTRY_WARMUP_MINUTES}m / cutoff "
                              f"{settings.OPTION_ENTRY_CUTOFF_TIME}) — no new option entries.")
            return {"picks": [], "note": self.last_note}

        opt_type = "CE" if mode == "LONG" else "PE"
        direction = "LONG" if mode == "LONG" else "SHORT"   # index price-action direction to confirm
        picks, notes = [], []

        for under in self.underlyings:
            idx_tok = str(index_token_by_underlying.get(under, "") or "")
            if not idx_tok:
                notes.append(f"{under}: no index token streamed — skipped")
                continue

            # Confirm against the underlying index's OWN price action.
            ranked = indicators.confirm_and_rank(
                [{"symbol": under, "token": idx_tok, "direction": direction, "conviction": 0.0}],
                nifty_token,
            )
            if not ranked["survivors"]:
                why = "; ".join(ranked["vetoed"][0].get("reasons", [])) if ranked["vetoed"] else "no confirmation"
                notes.append(f"{under}: index price action does not confirm {direction} ({why})")
                continue
            survivor = ranked["survivors"][0]
            agree = survivor.get("agree", 0)
            if agree < settings.OPTION_CONFIRM_MIN_AGREE:
                notes.append(f"{under}: index agreement {agree:+d} < min {settings.OPTION_CONFIRM_MIN_AGREE} — too weak")
                continue

            contract = atm_contract(under, opt_type, self.strike_offset)
            if not contract:
                notes.append(f"{under}: no resolved {opt_type} contract in the chain yet")
                continue
            if not option_chain_state.is_fresh(contract["token"], settings.OPTION_LTP_STALE_SECONDS):
                notes.append(f"{under}: {contract['symbol']} premium stale — skipped")
                continue

            offset_txt = "ATM" if self.strike_offset == 0 else f"{self.strike_offset}-ITM"
            reason = (f"{under} {direction} confirmed (index agree {agree:+d}) → buy {offset_txt} "
                      f"{opt_type} {contract['symbol']} @ ₹{contract.get('ltp', 0):.2f}")
            picks.append({
                "token": contract["token"], "underlying": under, "opt_type": opt_type,
                "symbol": contract["symbol"], "strike": contract["strike"], "reason": reason,
            })
            notes.append(reason)

        self.last_note = (f"options {mode}: " + " | ".join(notes)) if notes else f"options {mode}: no candidates"
        return {"picks": picks, "note": self.last_note}

"""Mark-to-market paper-trading engine.

Unlike the previous version (which stored a rupee *allocation* per token and so
could never show a profit or loss), this tracks real quantities and average entry
prices, marks positions to the live LTP, applies brokerage + statutory charges on
every fill, and supports both long and short with per-position stop-loss /
take-profit. It is the source of truth for the dashboard and the daily-loss cap.
"""
import time
import math
import logging
import threading
from dataclasses import dataclass

from config import settings
from core.state import market_state, now_ist
from core import indicators
from database import trade_log

logger = logging.getLogger("PaperEngine")


@dataclass
class Position:
    token: str
    symbol: str
    qty: int               # signed: >0 long, <0 short
    avg_entry: float
    stop_loss: float
    take_profit: float
    risk: float = 0.0      # initial stop distance (1R) — anchors breakeven/trailing logic
    entry_fee: float = 0.0 # cost paid to open — netted against the exit fee at close


class PaperTradingEngine:
    def __init__(self, initial_capital: float = None):
        cap = settings.INITIAL_CAPITAL if initial_capital is None else initial_capital
        self.start_capital = float(cap)
        self.cash = float(cap)
        self.positions = {}            # token -> Position
        self.realized_pnl = 0.0        # gross price P&L of closed trades (pre-cost)
        self.realized_pnl_net = 0.0    # realized P&L net of entry+exit costs — what you'd actually keep
        # Exits forced onto a stale/frozen feed are unreliable marks (the 2026-06-26 bug:
        # every position squared off at its own entry price for ₹0 gross, leaving only the
        # cost as a "loss"). We book them to KEEP the books square but quarantine their P&L
        # here so it never pollutes the strategy's realized_pnl_net or win/loss record.
        self.data_quality_pnl = 0.0    # Σ realized_net of stale-feed exits (excluded from strategy P&L)
        self.data_quality_exits = 0    # count of positions closed on a stale feed
        self.total_fees = 0.0
        self.peak_equity = float(cap)
        self.trade_count = 0
        self.wins = 0
        self.losses = 0
        self.symbol_map = {}           # token -> display symbol
        # Per-token timestamp (injectable IST clock) of the last STOP_LOSS exit, to enforce a
        # re-entry cooldown (anti-churn — see REENTRY_COOLDOWN_MIN). Uses now_ist() (not
        # monotonic) so the BACKTEST measures the window in SIM minutes; live is unchanged
        # (wall-clock advances the same as monotonic over a few-minute window).
        self._last_stop_at = {}        # token -> datetime (now_ist())
        self._lock = threading.RLock()
        trade_log.init_db()

    # --- backward-compatible alias (old server.py referenced .portfolio) ---
    @property
    def portfolio(self):
        return self.positions

    def set_symbol_map(self, mapping: dict):
        self.symbol_map = dict(mapping or {})

    def _symbol(self, token: str) -> str:
        return self.symbol_map.get(token, token)

    def in_cooldown(self, token: str) -> bool:
        """True if this token stopped out within the last REENTRY_COOLDOWN_MIN minutes — used to
        block immediate re-entry into a name that just got stopped (anti-churn)."""
        last = self._last_stop_at.get(str(token))
        if last is None:
            return False
        return (now_ist() - last).total_seconds() < settings.REENTRY_COOLDOWN_MIN * 60.0

    # --- pricing helpers ---
    def _ltp(self, token: str) -> float:
        return market_state.get_ltp(token)

    def _mark_price(self, pos: Position) -> float:
        ltp = self._ltp(pos.token)
        return ltp if ltp > 0 else pos.avg_entry

    def _fees(self, turnover: float, is_buy: bool) -> float:
        """Real Indian intraday-equity cost stack (brokerage + STT + exchange txn + SEBI
        fee + stamp duty + GST), not a single blended rate. STT only on the sell leg,
        stamp duty only on the buy leg — mirrors an actual contract note, so the paper
        account's net P&L is what a real discount-broker account would actually keep."""
        brokerage = min(settings.BROKERAGE_FLAT, settings.BROKERAGE_PCT * turnover)
        stt = 0.0 if is_buy else settings.STT_SELL_PCT * turnover
        exch_txn = settings.EXCHANGE_TXN_PCT * turnover
        sebi_fee = settings.SEBI_FEE_PCT * turnover
        stamp = settings.STAMP_DUTY_BUY_PCT * turnover if is_buy else 0.0
        gst = settings.GST_PCT * (brokerage + exch_txn + sebi_fee)
        return brokerage + stt + exch_txn + sebi_fee + stamp + gst

    # --- valuation ---
    def unrealized_pnl(self) -> float:
        with self._lock:
            return sum((self._mark_price(p) - p.avg_entry) * p.qty for p in self.positions.values())

    def equity(self) -> float:
        with self._lock:
            market_value = sum(self._mark_price(p) * p.qty for p in self.positions.values())
            return self.cash + market_value

    def daily_pnl_pct(self) -> float:
        if self.start_capital <= 0:
            return 0.0
        return (self.equity() - self.start_capital) / self.start_capital * 100.0

    def mark_to_market(self) -> dict:
        """Refresh peak equity and return a fresh snapshot."""
        eq = self.equity()
        with self._lock:
            if eq > self.peak_equity:
                self.peak_equity = eq
        return self.get_portfolio_snapshot()

    # --- order entry ---
    def process_order_signal(self, signal):
        action = getattr(signal, "action", "HOLD")
        tokens = getattr(signal, "target_tokens", []) or []
        reasoning = getattr(signal, "reasoning", "")

        if action == "HALT_ALL":
            self.square_off_all("HALT_ALL signal")
            return
        if action not in ("BUY", "SELL") or not tokens:
            return

        # Data-quality guard: never open new positions on a stale/frozen feed. On
        # 2026-06-24 the feed died at ~10:00 and every position then marked flat all
        # day; opening fresh trades against frozen prices is exactly what to avoid.
        if not market_state.is_fresh(settings.FEED_STALE_SECONDS):
            logger.warning(
                f"⚠️ Feed stale ({market_state.feed_age_seconds():.0f}s) — skipping {action} "
                f"on {len(tokens)} name(s); not opening positions on frozen prices."
            )
            return

        for token in tokens:
            ltp = self._ltp(token)
            if ltp <= 0:
                logger.warning(f"⚠️ Skipped {action} {self._symbol(token)} ({token}) — no live price in cache.")
                continue
            with self._lock:
                if action == "BUY":
                    self._buy(token, ltp, reasoning)
                else:
                    self._sell(token, ltp, reasoning)

    def _stop_distance(self, token, ltp: float) -> float:
        """Volatility-scaled stop distance: k×ATR when available, else the flat % stop.
        Early in the session (thin tick history) ATR returns 0 and we fall back to %."""
        a = indicators.atr(token)
        if a > 0:
            return settings.ATR_STOP_MULT * a
        return ltp * settings.STOP_LOSS_PCT / 100.0

    def _stop_target(self, token, ltp: float, is_long: bool):
        risk = self._stop_distance(token, ltp)
        reward = settings.ATR_TARGET_R * risk
        if is_long:
            return ltp - risk, ltp + reward
        return ltp + risk, ltp - reward

    def _sizing_qty(self, ltp: float, stop: float) -> int:
        """Size by *rupee risk*: lose ~RISK_PER_TRADE_PCT of equity if stopped — not a flat
        notional (the old 10%-notional sizing ignored the stop distance entirely). Capped
        by a per-name notional ceiling so a tight stop can't blow up position value."""
        equity = self.equity()
        risk_per_share = abs(ltp - stop)
        qty_by_risk = (int(math.floor((equity * settings.RISK_PER_TRADE_PCT) / risk_per_share))
                       if risk_per_share > 0 else 0)
        qty_by_notional = int(math.floor((equity * settings.RISK_PER_TRADE) / ltp)) if ltp > 0 else 0
        return max(0, min(qty_by_risk, qty_by_notional))

    def _buy(self, token, ltp, reasoning):
        pos = self.positions.get(token)
        if pos and pos.qty < 0:
            self._close_position(token, ltp, reasoning, trigger="SIGNAL")
            return
        if pos and pos.qty > 0:
            return  # already long — no pyramiding
        if pos is None and self.in_cooldown(token):
            logger.info(f"⏳ {self._symbol(token)} in re-entry cooldown (stopped out <{settings.REENTRY_COOLDOWN_MIN:.0f}m ago) — skipping BUY.")
            return
        if pos is None and len(self.positions) >= settings.MAX_OPEN_POSITIONS:
            logger.warning(f"❌ Max open positions ({settings.MAX_OPEN_POSITIONS}) reached — skipping BUY {self._symbol(token)}.")
            return

        stop, target = self._stop_target(token, ltp, is_long=True)
        qty = self._sizing_qty(ltp, stop)
        affordable = int(math.floor((self.cash - settings.BROKERAGE_FLAT) / ltp))
        qty = min(qty, max(affordable, 0))
        if qty < 1:
            logger.warning(f"❌ Insufficient buying power for {self._symbol(token)} @ ₹{ltp:.2f}.")
            return

        turnover = qty * ltp
        fee = self._fees(turnover, is_buy=True)
        self.cash -= (turnover + fee)
        self.total_fees += fee

        pos = Position(token, self._symbol(token), qty, ltp, stop, target, abs(ltp - stop), entry_fee=fee)
        self.positions[token] = pos

        self.trade_count += 1
        logger.info(f"✅ PAPER BUY {qty} {self._symbol(token)} @ ₹{ltp:.2f} "
                    f"(SL ₹{stop:.2f} / TP ₹{target:.2f}, fee ₹{fee:.2f}). {reasoning[:80]}")
        trade_log.log_fill(token, self._symbol(token), "BUY", "OPEN_LONG", qty, ltp, fee, 0.0, reasoning)

    def _sell(self, token, ltp, reasoning):
        pos = self.positions.get(token)
        if pos and pos.qty > 0:
            self._close_position(token, ltp, reasoning, trigger="SIGNAL")
            return
        if pos and pos.qty < 0:
            return  # already short — no pyramiding
        if pos is None and self.in_cooldown(token):
            logger.info(f"⏳ {self._symbol(token)} in re-entry cooldown (stopped out <{settings.REENTRY_COOLDOWN_MIN:.0f}m ago) — skipping SHORT.")
            return
        if pos is None and len(self.positions) >= settings.MAX_OPEN_POSITIONS:
            logger.warning(f"❌ Max open positions ({settings.MAX_OPEN_POSITIONS}) reached — skipping SHORT {self._symbol(token)}.")
            return

        stop, target = self._stop_target(token, ltp, is_long=False)
        qty = self._sizing_qty(ltp, stop)
        if qty < 1:
            return

        turnover = qty * ltp
        fee = self._fees(turnover, is_buy=False)
        self.cash += (turnover - fee)   # short proceeds credited (margin simplification)
        self.total_fees += fee

        pos = Position(token, self._symbol(token), -qty, ltp, stop, target, abs(ltp - stop), entry_fee=fee)
        self.positions[token] = pos

        self.trade_count += 1
        logger.info(f"✅ PAPER SHORT {qty} {self._symbol(token)} @ ₹{ltp:.2f} "
                    f"(SL ₹{stop:.2f} / TP ₹{target:.2f}, fee ₹{fee:.2f}). {reasoning[:80]}")
        trade_log.log_fill(token, self._symbol(token), "SELL", "OPEN_SHORT", qty, ltp, fee, 0.0, reasoning)

    def _close_position(self, token, ltp, reasoning, trigger="SIGNAL", data_quality=False):
        pos = self.positions.get(token)
        if not pos:
            return
        qty = abs(pos.qty)
        turnover = qty * ltp
        is_buy = pos.qty < 0   # covering a short is a buy-back leg
        fee = self._fees(turnover, is_buy=is_buy)
        realized_gross = (ltp - pos.avg_entry) * pos.qty   # signed qty handles long/short
        # Net of this exit's own cost AND the entry fee already paid when this position
        # opened, so a closed round-trip's "net" reflects the full cost of the trade.
        realized_net = realized_gross - fee - getattr(pos, "entry_fee", 0.0)
        self.total_fees += fee

        if pos.qty > 0:  # closing a long -> sell
            self.cash += (turnover - fee)
            action, side = "SELL", "CLOSE_LONG"
        else:            # covering a short -> buy back
            self.cash -= (turnover + fee)
            action, side = "BUY", "COVER_SHORT"

        self.realized_pnl += realized_gross
        if data_quality:
            # Exit forced onto a stale/frozen feed: the price is unreliable, so this is a
            # data-quality artifact, NOT a strategy result. Keep it out of strategy net P&L
            # and the win/loss record so a broken-feed day can't masquerade as performance.
            self.data_quality_pnl += realized_net
            self.data_quality_exits += 1
        else:
            self.realized_pnl_net += realized_net
            if realized_net >= 0:
                self.wins += 1
            else:
                self.losses += 1
        del self.positions[token]
        if trigger == "STOP_LOSS":
            self._last_stop_at[token] = now_ist()   # start the re-entry cooldown (sim-aware clock)

        tag = " [DATA-QUALITY ARTIFACT — excluded from strategy P&L]" if data_quality else ""
        note = f"[{trigger}] {reasoning}"
        logger.info(f"✅ PAPER CLOSE {qty} {self._symbol(token)} @ ₹{ltp:.2f} | "
                    f"gross ₹{realized_gross:,.2f} / net ₹{realized_net:,.2f} ({trigger}){tag}.")
        trade_log.log_fill(token, self._symbol(token), action, side, qty, ltp, fee, realized_net, note)

    # --- risk actions ---
    def enforce_risk(self):
        """Trail stops to lock gains, then close any position breaching its stop/target.

        Skips entirely while the feed is stale. Found live on 2026-06-29: this loop runs every
        ~1s (the fast risk monitor) and had NO freshness check — only square_off_all did. During
        a brief tunnel drop the cached ltp stays frozen at whatever it last was, and if that
        frozen value happened to sit past a stop, this fired a real close on a dead price. A
        stale tick now defers the check to the next genuinely fresh one instead."""
        with self._lock:
            if not market_state.is_fresh(settings.FEED_STALE_SECONDS):
                return
            for token, pos in list(self.positions.items()):
                ltp = self._ltp(token)
                if ltp <= 0:
                    continue
                self._update_trailing_stop(pos, ltp)
                if pos.qty > 0:
                    if ltp <= pos.stop_loss:
                        self._close_position(token, ltp, "stop-loss hit", trigger="STOP_LOSS")
                    elif ltp >= pos.take_profit:
                        self._close_position(token, ltp, "take-profit hit", trigger="TAKE_PROFIT")
                elif pos.qty < 0:
                    if ltp >= pos.stop_loss:
                        self._close_position(token, ltp, "stop-loss hit", trigger="STOP_LOSS")
                    elif ltp <= pos.take_profit:
                        self._close_position(token, ltp, "take-profit hit", trigger="TAKE_PROFIT")

    def _update_trailing_stop(self, pos, ltp: float):
        """Once a position is up ≥1R, ratchet the stop to at least breakeven and trail it 1R
        behind price, so a winner can't round-trip back into a loss. Stops only move in the
        favourable direction (never loosened)."""
        if pos.risk <= 0:
            return
        if pos.qty > 0:
            if ltp - pos.avg_entry >= pos.risk:
                pos.stop_loss = max(pos.stop_loss, pos.avg_entry, ltp - pos.risk)
        else:
            if pos.avg_entry - ltp >= pos.risk:
                pos.stop_loss = min(pos.stop_loss, pos.avg_entry, ltp + pos.risk)

    def square_off_all(self, reason: str):
        with self._lock:
            if not self.positions:
                return
            # A frozen feed keeps a *non-zero* last price in cache (equal to entry, since no
            # tick has moved it) — so an `ltp <= 0` check alone MISSES it. That's the exact
            # 2026-06-26 bug: every name squared off at its own entry for ₹0 gross and the
            # cost was booked as a real "loss". Treat the exit as unreliable whenever the
            # feed itself is stale, not only when the price is literally missing.
            feed_stale = not market_state.is_fresh(settings.FEED_STALE_SECONDS)
            logger.warning(f"🚨 SQUARE-OFF ALL ({reason}): closing {len(self.positions)} position(s)"
                           f"{' — FEED STALE, exits flagged data-quality' if feed_stale else ''}.")
            for token in list(self.positions.keys()):
                ltp = self._ltp(token)
                unreliable = feed_stale or ltp <= 0
                if ltp <= 0:
                    ltp = self.positions[token].avg_entry
                if unreliable:
                    logger.error(
                        f"🛑 DATA-QUALITY: feed stale ({market_state.feed_age_seconds():.0f}s) / no live "
                        f"price for {self._symbol(token)} at square-off; booked exit at ₹{ltp:.2f} — "
                        f"excluded from strategy P&L (not a real result)."
                    )
                    self._close_position(token, ltp, f"[STALE_MARK] {reason}",
                                         trigger="SQUARE_OFF_STALE", data_quality=True)
                else:
                    self._close_position(token, ltp, reason, trigger="SQUARE_OFF")

    # --- reporting ---
    def get_portfolio_snapshot(self) -> dict:
        with self._lock:
            positions = []
            for pos in self.positions.values():
                ltp = self._mark_price(pos)
                pnl = (ltp - pos.avg_entry) * pos.qty
                cost_basis = abs(pos.qty) * pos.avg_entry
                pnl_pct = (pnl / cost_basis * 100.0) if cost_basis else 0.0
                positions.append({
                    "token": pos.token,
                    "symbol": pos.symbol,
                    "qty": pos.qty,
                    "side": "LONG" if pos.qty > 0 else "SHORT",
                    "entry": round(pos.avg_entry, 2),
                    "ltp": round(ltp, 2),
                    "pnl": round(pnl, 2),
                    "pnl_pct": round(pnl_pct, 2),
                    "stop_loss": round(pos.stop_loss, 2),
                    "take_profit": round(pos.take_profit, 2),
                })
            equity = self.equity()
            unrealized = self.unrealized_pnl()
            drawdown_pct = ((self.peak_equity - equity) / self.peak_equity * 100.0) if self.peak_equity else 0.0
            return {
                "cash": round(self.cash, 2),
                "equity": round(equity, 2),
                "start_capital": round(self.start_capital, 2),
                "total_pnl": round(equity - self.start_capital, 2),     # already net — equity reflects every fee paid
                "total_pnl_pct": round(self.daily_pnl_pct(), 2),
                "realized_pnl": round(self.realized_pnl, 2),           # gross — price move only, pre-cost
                "realized_pnl_net": round(self.realized_pnl_net, 2),    # net STRATEGY P&L — excludes stale-feed artifacts
                "data_quality_pnl": round(self.data_quality_pnl, 2),    # quarantined: cost of exits forced on a stale feed
                "data_quality_exits": self.data_quality_exits,          # how many closes were unreliable (feed down)
                "unrealized_pnl": round(unrealized, 2),
                "total_fees": round(self.total_fees, 2),
                "drawdown_pct": round(drawdown_pct, 2),
                "num_positions": len(self.positions),
                "trade_count": self.trade_count,
                "wins": self.wins,
                "losses": self.losses,
                "positions": positions,
            }

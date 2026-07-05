"""Mark-to-market paper-trading engine for index OPTIONS — a separate book from equities.

This is the options analogue of execution.paper_engine.PaperTradingEngine and trades "just
like the stock strategy", but options work differently and so does this engine:

  * **Long premium only.** A bullish view buys a CE, a bearish view buys a PE — never a naked
    sell. Every position is therefore *limited-risk* (max loss = premium paid), so there is no
    short side and no SPAN/exposure-margin model to fake.
  * **Lot-based sizing.** Quantity is whole lots × the contract's lotsize (NIFTY 65,
    BANKNIFTY 30 …), never an arbitrary share count.
  * **Its own cost stack.** Options STT is 0.1% on the *sell* side of premium (vs 0.025% for
    equity) and the exchange txn charge is ~0.035% (vs ~0.003%); on small premiums the flat
    brokerage + GST dominate. Modeled out in `_option_fees`, mirroring a real contract note.
  * **Marks to the option LTP** from core.options.option_chain_state (NOT market_state), and
    guards on that chain's *per-contract* freshness — option ticks don't bump the global feed
    clock, so a frozen option feed would otherwise slip past the equity staleness guard.

It holds an INDEPENDENT capital pool; its P&L is never added to the equity book, so the equity
paper test stays exactly what it is. Same method surface as the equity engine
(`enforce_risk` / `square_off_all` / `mark_to_market` / `get_portfolio_snapshot` /
`daily_pnl_pct`) so the risk monitor and server can drive both books uniformly.
"""
import time
import math
import logging
import threading
from dataclasses import dataclass

from config import settings
from core.options import option_chain_state
from core.state import now_ist
from database import trade_log

logger = logging.getLogger("OptionsEngine")


@dataclass
class OptionPosition:
    token: str
    symbol: str            # e.g. NIFTY26JUN2425000CE
    underlying: str        # NIFTY / BANKNIFTY
    opt_type: str          # CE / PE
    strike: float
    lotsize: int
    lots: int
    qty: int               # lots × lotsize (always > 0 — long premium only)
    avg_entry: float       # entry premium per share
    stop_loss: float       # premium stop
    take_profit: float     # premium target
    risk: float = 0.0      # 1R premium distance (entry − stop); anchors breakeven/trailing
    entry_fee: float = 0.0 # cost paid to open — netted against the exit fee at close


class OptionsPaperEngine:
    def __init__(self, initial_capital: float = None):
        cap = settings.OPTION_INITIAL_CAPITAL if initial_capital is None else initial_capital
        self.start_capital = float(cap)
        self.cash = float(cap)
        self.positions = {}            # token -> OptionPosition
        self.realized_pnl = 0.0        # gross premium P&L of closed trades (pre-cost)
        self.realized_pnl_net = 0.0    # realized P&L net of entry+exit costs — strategy result
        # Exits forced onto a stale/frozen OPTION feed are unreliable marks; book them to keep
        # the books square but quarantine their P&L here so a broken-feed day can't masquerade
        # as an options-strategy result (same discipline as the equity engine's June-26 fix).
        self.data_quality_pnl = 0.0
        self.data_quality_exits = 0
        self.total_fees = 0.0
        self.peak_equity = float(cap)
        self.trade_count = 0
        self.wins = 0
        self.losses = 0
        # Per-book daily-loss latch (the equity book uses the global system_control; this book is
        # independent, so it carries its own). Set by the risk monitor on a cap breach, reset at
        # the next pre-open; while set, open_long refuses new entries.
        self.halted_for_day = False
        # Per-token timestamp (injectable IST clock) of the last STOP_LOSS exit → re-entry cooldown.
        # now_ist() (not monotonic) so the backtest measures the window in sim minutes; live unchanged.
        self._last_stop_at = {}        # token -> datetime (now_ist())
        self._lock = threading.RLock()
        trade_log.init_db()

    def in_cooldown(self, token: str) -> bool:
        """True if this contract stopped out within the last OPTION_REENTRY_COOLDOWN_MIN minutes —
        blocks immediate re-buy of a contract that just got stopped (anti-churn)."""
        last = self._last_stop_at.get(str(token))
        if last is None:
            return False
        return (now_ist() - last).total_seconds() < settings.OPTION_REENTRY_COOLDOWN_MIN * 60.0

    # --- pricing helpers ---
    def _ltp(self, token: str) -> float:
        return option_chain_state.get_ltp(token)

    def _mark_price(self, pos: OptionPosition) -> float:
        ltp = self._ltp(pos.token)
        return ltp if ltp > 0 else pos.avg_entry

    def _option_fees(self, turnover: float, is_buy: bool) -> float:
        """Real NSE F&O cost stack on the premium turnover (brokerage + STT + exchange txn +
        SEBI fee + stamp + GST). STT is on the SELL leg only; stamp duty on the BUY leg only —
        mirrors an actual options contract note, so net P&L is what a real account would keep."""
        brokerage = settings.OPTION_BROKERAGE_FLAT
        stt = 0.0 if is_buy else settings.OPTION_STT_SELL_PCT * turnover
        exch_txn = settings.OPTION_EXCH_TXN_PCT * turnover
        sebi_fee = settings.OPTION_SEBI_FEE_PCT * turnover
        stamp = settings.OPTION_STAMP_BUY_PCT * turnover if is_buy else 0.0
        gst = settings.OPTION_GST_PCT * (brokerage + exch_txn + sebi_fee)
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
        eq = self.equity()
        with self._lock:
            if eq > self.peak_equity:
                self.peak_equity = eq
        return self.get_portfolio_snapshot()

    # --- order entry (long premium only) ---
    def open_long(self, token: str, reasoning: str = "", trigger: str = "SIGNAL") -> bool:
        """Buy 1+ lots of an option contract. Returns True if a position was opened. Pulls the
        contract metadata (lotsize/strike/symbol) and live premium from option_chain_state; sizes
        by rupee-risk (premium stop × lotsize) capped by a max-premium and cash ceiling, in whole
        lots. Refuses to open on a stale/missing option price (data-quality guard)."""
        token = str(token)
        with self._lock:
            if self.halted_for_day:
                return False  # options book latched off for the day (cap breached / squared off)
            if token in self.positions:
                return False  # one position per contract — no pyramiding (mirrors equity engine)
            if self.in_cooldown(token):
                _r = option_chain_state.get_row(token)
                _sym = _r.get("symbol", token) if _r else token
                logger.info(f"⏳ {_sym} in re-entry cooldown "
                            f"(<{settings.OPTION_REENTRY_COOLDOWN_MIN:.0f}m since stop) — skipping.")
                return False
            if len(self.positions) >= settings.OPTION_MAX_POSITIONS:
                logger.warning(f"❌ Max option positions ({settings.OPTION_MAX_POSITIONS}) reached — skipping {token}.")
                return False

            row = option_chain_state.get_row(token)
            if not row:
                logger.warning(f"❌ Option {token} not in the streamed chain — skipping.")
                return False
            if not option_chain_state.is_fresh(token, settings.OPTION_LTP_STALE_SECONDS):
                logger.warning(f"⚠️ Option feed stale for {row.get('symbol', token)} "
                               f"({option_chain_state.ltp_age(token):.0f}s) — not buying on a frozen premium.")
                return False
            ltp = float(row.get("ltp", 0.0))
            lotsize = int(row.get("lotsize", 0) or 0)
            if ltp <= 0 or lotsize <= 0:
                logger.warning(f"❌ {row.get('symbol', token)} has no live premium / lotsize — skipping.")
                return False

            stop = ltp * (1.0 - settings.OPTION_STOP_PCT / 100.0)
            risk = ltp - stop                                   # 1R, in premium points
            target = ltp + settings.OPTION_TARGET_R * risk
            if risk <= 0:
                return False

            equity = self.equity()
            risk_budget = equity * settings.OPTION_RISK_PER_TRADE_PCT
            lots_by_risk = int(math.floor(risk_budget / (risk * lotsize)))
            lots_by_prem = int(math.floor((equity * settings.OPTION_MAX_PREMIUM_PCT) / (ltp * lotsize)))
            lots_by_cash = int(math.floor((self.cash - settings.OPTION_BROKERAGE_FLAT) / (ltp * lotsize)))
            lots = max(0, min(lots_by_risk, lots_by_prem, lots_by_cash))
            if lots < 1:
                logger.warning(
                    f"❌ Can't size {row.get('symbol', token)} @ ₹{ltp:.2f} within risk/premium/cash caps "
                    f"(risk={lots_by_risk}, prem={lots_by_prem}, cash={lots_by_cash} lots) — skipping."
                )
                return False

            qty = lots * lotsize
            turnover = qty * ltp
            fee = self._option_fees(turnover, is_buy=True)
            self.cash -= (turnover + fee)
            self.total_fees += fee

            pos = OptionPosition(
                token=token, symbol=row.get("symbol", token), underlying=row.get("underlying", ""),
                opt_type=row.get("opt_type", ""), strike=float(row.get("strike", 0.0)),
                lotsize=lotsize, lots=lots, qty=qty, avg_entry=ltp,
                stop_loss=stop, take_profit=target, risk=risk, entry_fee=fee,
            )
            self.positions[token] = pos
            self.trade_count += 1
            logger.info(f"✅ PAPER OPT BUY {lots}x{lotsize} {pos.symbol} @ ₹{ltp:.2f} "
                        f"(SL ₹{stop:.2f} / TP ₹{target:.2f}, premium ₹{turnover:,.0f}, fee ₹{fee:.2f}). {reasoning[:80]}")
            trade_log.log_fill(token, pos.symbol, "BUY", "OPEN_OPT", qty, ltp, fee, 0.0, f"[{trigger}] {reasoning}")
            return True

    def _close_position(self, token, ltp, reasoning, trigger="SIGNAL", data_quality=False):
        pos = self.positions.get(token)
        if not pos:
            return
        qty = pos.qty
        turnover = qty * ltp
        fee = self._option_fees(turnover, is_buy=False)   # closing a long option = a sell
        realized_gross = (ltp - pos.avg_entry) * qty
        realized_net = realized_gross - fee - getattr(pos, "entry_fee", 0.0)
        self.cash += (turnover - fee)
        self.total_fees += fee
        self.realized_pnl += realized_gross
        if data_quality:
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
        logger.info(f"✅ PAPER OPT CLOSE {qty} {pos.symbol} @ ₹{ltp:.2f} | "
                    f"gross ₹{realized_gross:,.2f} / net ₹{realized_net:,.2f} ({trigger}){tag}.")
        trade_log.log_fill(token, pos.symbol, "SELL", "CLOSE_OPT", qty, ltp, fee, realized_net,
                           f"[{trigger}] {reasoning}")

    # --- risk actions ---
    def enforce_risk(self):
        """Trail stops to lock gains, then close any position breaching its stop/target.
        Long-only, so the logic is one-sided (vs the equity engine's two sides).

        Per-CONTRACT freshness gate (found live on 2026-06-29, same bug class as the equity
        engine): this loop runs every ~1s and had no staleness check, so a brief tunnel drop
        could leave a contract's ltp frozen past its stop and still fire a real close on a dead
        price — confirmed live, a BANKNIFTY CE stopped out inside a tunnel-outage window. Skips
        a position whose OWN contract feed is stale; other contracts are unaffected."""
        with self._lock:
            for token, pos in list(self.positions.items()):
                ltp = self._ltp(token)
                if ltp <= 0:
                    continue
                if not option_chain_state.is_fresh(token, settings.OPTION_LTP_STALE_SECONDS):
                    continue
                self._update_trailing_stop(pos, ltp)
                if ltp <= pos.stop_loss:
                    self._close_position(token, ltp, "stop-loss hit", trigger="STOP_LOSS")
                elif ltp >= pos.take_profit:
                    self._close_position(token, ltp, "take-profit hit", trigger="TAKE_PROFIT")

    def _update_trailing_stop(self, pos: OptionPosition, ltp: float):
        """Once the premium is up ≥1R, ratchet the stop to at least breakeven and trail it 1R
        behind, so a winning option can't round-trip back into a loss. Stop only moves up."""
        if pos.risk <= 0:
            return
        if ltp - pos.avg_entry >= pos.risk:
            pos.stop_loss = max(pos.stop_loss, pos.avg_entry, ltp - pos.risk)

    def square_off_all(self, reason: str):
        with self._lock:
            if not self.positions:
                return
            logger.warning(f"🚨 OPTIONS SQUARE-OFF ALL ({reason}): closing {len(self.positions)} position(s).")
            for token in list(self.positions.keys()):
                pos = self.positions[token]
                ltp = self._ltp(token)
                # Per-CONTRACT freshness: a frozen option feed keeps the last premium in cache,
                # so an `ltp <= 0` check alone misses it. Treat the exit as unreliable whenever
                # this contract's feed is stale, not only when the price is literally missing.
                fresh = option_chain_state.is_fresh(token, settings.OPTION_LTP_STALE_SECONDS)
                unreliable = (not fresh) or ltp <= 0
                if ltp <= 0:
                    ltp = pos.avg_entry
                if unreliable:
                    logger.error(
                        f"🛑 DATA-QUALITY: option feed stale ({option_chain_state.ltp_age(token):.0f}s) / no "
                        f"live premium for {pos.symbol} at square-off; booked at ₹{ltp:.2f} — excluded from "
                        f"strategy P&L (not a real result)."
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
                cost_basis = pos.qty * pos.avg_entry
                pnl_pct = (pnl / cost_basis * 100.0) if cost_basis else 0.0
                positions.append({
                    "token": pos.token,
                    "symbol": pos.symbol,
                    "underlying": pos.underlying,
                    "opt_type": pos.opt_type,
                    "strike": pos.strike,
                    "lots": pos.lots,
                    "lotsize": pos.lotsize,
                    "qty": pos.qty,
                    "side": "LONG",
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
                "book": "OPTIONS",
                "cash": round(self.cash, 2),
                "equity": round(equity, 2),
                "start_capital": round(self.start_capital, 2),
                "total_pnl": round(equity - self.start_capital, 2),     # already net of every fee
                "total_pnl_pct": round(self.daily_pnl_pct(), 2),
                "realized_pnl": round(self.realized_pnl, 2),           # gross — premium move only
                "realized_pnl_net": round(self.realized_pnl_net, 2),    # net STRATEGY P&L — excludes stale-feed artifacts
                "data_quality_pnl": round(self.data_quality_pnl, 2),    # quarantined cost of stale-feed exits
                "data_quality_exits": self.data_quality_exits,
                "unrealized_pnl": round(unrealized, 2),
                "total_fees": round(self.total_fees, 2),
                "drawdown_pct": round(drawdown_pct, 2),
                "num_positions": len(self.positions),
                "trade_count": self.trade_count,
                "wins": self.wins,
                "losses": self.losses,
                "positions": positions,
            }

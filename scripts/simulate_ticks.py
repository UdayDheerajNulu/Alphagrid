"""Offline verification of the paper engine — no market, no broker.

Injects synthetic ticks into market_state and drives the engine through every
path: open/close long, open/cover short, mark-to-market, fees, stop-loss,
take-profit, square-off, and HALT_ALL. Run from the project root:

    python -m scripts.simulate_ticks
"""
import os
import sys

# Route the audit log to a throwaway DB so we don't pollute the real trades.db.
os.environ["TRADE_DB_PATH"] = "/tmp/alphagrid_sim.db"
if os.path.exists(os.environ["TRADE_DB_PATH"]):
    os.remove(os.environ["TRADE_DB_PATH"])

from types import SimpleNamespace  # noqa: E402
from core.state import market_state  # noqa: E402
from execution.paper_engine import PaperTradingEngine  # noqa: E402
from config import settings as _cfg  # noqa: E402

# The post-stop re-entry cooldown (added 2026-06-29) would block legacy sections below that
# intentionally reuse a token right after a stop-out; neutralize it globally here and exercise
# it explicitly in §32. (Engines read these at call time, so this affects every engine created.)
_cfg.REENTRY_COOLDOWN_MIN = 0.0
_cfg.OPTION_REENTRY_COOLDOWN_MIN = 0.0

PASS, FAIL = "✅", "❌"
failures = 0


def check(name, cond, detail=""):
    global failures
    print(f"  {PASS if cond else FAIL} {name} {detail}")
    if not cond:
        failures += 1


def sig(action, tokens, reasoning="sim"):
    return SimpleNamespace(action=action, target_tokens=tokens, reasoning=reasoning)


def tick(token, price):
    market_state.update_ticker(token, price)


def equity_consistent(eng):
    """equity() must equal cash + Σ signed_qty * ltp."""
    mv = sum(eng._mark_price(p) * p.qty for p in eng.positions.values())
    return abs(eng.equity() - (eng.cash + mv)) < 1e-6


eng = PaperTradingEngine(initial_capital=1_000_000)
eng.set_symbol_map({"AAA": "ALPHA", "BBB": "BETA"})
print(f"Start capital: ₹{eng.start_capital:,.0f}\n")

# --- 1. Open a long, price rises, close for a profit ---
print("1) Long round-trip (profit)")
tick("AAA", 100.0)
eng.process_order_signal(sig("BUY", ["AAA"]))
pos = eng.positions.get("AAA")
check("position opened long", pos is not None and pos.qty > 0, f"qty={pos.qty if pos else None}")
check("equity consistent after open", equity_consistent(eng))
tick("AAA", 110.0)
unreal = eng.unrealized_pnl()
check("unrealized profit at +10%", unreal > 0, f"₹{unreal:,.2f}")
eng.process_order_signal(sig("SELL", ["AAA"]))
check("long closed", "AAA" not in eng.positions)
check("realized profit booked", eng.realized_pnl > 0, f"₹{eng.realized_pnl:,.2f}")
check("fees were charged", eng.total_fees > 0, f"₹{eng.total_fees:,.2f}")

# --- 2. Open a short, price falls, profit on cover via take-profit ---
print("\n2) Short + take-profit")
tick("BBB", 200.0)
eng.process_order_signal(sig("SELL", ["BBB"]))
pos = eng.positions.get("BBB")
check("short opened", pos is not None and pos.qty < 0, f"qty={pos.qty if pos else None}")
tp = pos.take_profit
check("short TP below entry", tp < 200.0, f"tp={tp:.2f}")
tick("BBB", tp - 1)          # breach take-profit
realized_before = eng.realized_pnl
eng.enforce_risk()
check("short covered at TP", "BBB" not in eng.positions)
check("TP booked a gain", eng.realized_pnl > realized_before, f"Δ₹{eng.realized_pnl - realized_before:,.2f}")

# --- 3. Stop-loss on a long ---
print("\n3) Long + stop-loss")
tick("AAA", 100.0)
eng.process_order_signal(sig("BUY", ["AAA"]))
pos = eng.positions["AAA"]
sl = pos.stop_loss
check("long SL below entry", sl < 100.0, f"sl={sl:.2f}")
realized_before = eng.realized_pnl
tick("AAA", sl - 1)          # breach stop-loss
eng.enforce_risk()
check("long stopped out", "AAA" not in eng.positions)
check("SL booked a loss", eng.realized_pnl < realized_before, f"Δ₹{eng.realized_pnl - realized_before:,.2f}")

# --- 4. No pyramiding: repeat BUY on an open long is a no-op ---
print("\n4) No pyramiding")
tick("AAA", 100.0)
eng.process_order_signal(sig("BUY", ["AAA"]))
qty1 = eng.positions["AAA"].qty
eng.process_order_signal(sig("BUY", ["AAA"]))
check("second BUY ignored", eng.positions["AAA"].qty == qty1, f"qty stayed {qty1}")

# --- 5. Square-off all ---
print("\n5) Square-off all")
tick("BBB", 150.0)
eng.process_order_signal(sig("SELL", ["BBB"]))
check("two positions open", len(eng.positions) == 2, f"n={len(eng.positions)}")
eng.square_off_all("sim square-off")
check("all flat after square-off", len(eng.positions) == 0)

# --- 6. HALT_ALL signal path ---
print("\n6) HALT_ALL")
tick("AAA", 100.0)
eng.process_order_signal(sig("BUY", ["AAA"]))
eng.process_order_signal(sig("HALT_ALL", []))
check("HALT_ALL flattens book", len(eng.positions) == 0)

# --- 7. Skip when no price available ---
print("\n7) Missing price guard")
n_before = eng.trade_count
eng.process_order_signal(sig("BUY", ["ZZZ"]))   # never ticked
check("no trade without a price", eng.trade_count == n_before)

# --- 8. Final snapshot sanity ---
print("\n8) Snapshot")
snap = eng.get_portfolio_snapshot()
check("snapshot keys present",
      all(k in snap for k in ("equity", "total_pnl", "realized_pnl", "unrealized_pnl", "total_fees")))
check("equity == cash when flat", abs(snap["equity"] - snap["cash"]) < 1e-6)
print(f"     equity=₹{snap['equity']:,.2f} | realized=₹{snap['realized_pnl']:,.2f} "
      f"| fees=₹{snap['total_fees']:,.2f} | trades={snap['trade_count']} (W{snap['wins']}/L{snap['losses']})")

# --- 9. Universe overlap: symbol->token resolution (the core Session-2 fix) ---
print("\n9) Universe overlap (symbol -> streamed token)")
import main as orch  # noqa: E402

orch.executor = PaperTradingEngine(initial_capital=1_000_000)
sym2tok = {"BEL": "BEL_TOK", "HAL": "HAL_TOK"}      # the streamed/tradeable universe
tok2sym = {v: k for k, v in sym2tok.items()}
orch.executor.set_symbol_map(tok2sym)
market_state.update_ticker("BEL_TOK", 300.0)        # BEL has a live price; HAL does not


def dec(action, symbols):
    return SimpleNamespace(action=action, target_symbols=symbols, target_tokens=[],
                           reasoning="sim", catalyst_type="STANDARD")


executed, unknown, awaiting = orch._execute_decision(dec("BUY", ["BEL"]), sym2tok, tok2sym)
check("subscribed BUY books a fill", "BEL" in executed and "BEL_TOK" in orch.executor.positions,
      f"executed={executed}")

ex2, unk2, aw2 = orch._execute_decision(dec("BUY", ["SUZLON"]), sym2tok, tok2sym)
check("unsubscribed name surfaced (not silently dropped)", unk2 == ["SUZLON"] and not ex2,
      f"unknown={unk2}")

ex3, unk3, aw3 = orch._execute_decision(dec("BUY", ["HAL"]), sym2tok, tok2sym)
check("in-universe but no tick -> awaiting price", aw3 == ["HAL"] and not ex3, f"awaiting={aw3}")

# --- 10. Regime x flow-bias fusion ---
print("\n10) Regime × flow-bias fusion")
check("BULL + NEUTRAL -> LONG", orch._base_mode("BULL", "NEUTRAL") == "LONG")
check("SIDEWAYS + BULLISH -> LONG", orch._base_mode("SIDEWAYS", "BULLISH") == "LONG")
check("SIDEWAYS + BEARISH -> SHORT", orch._base_mode("SIDEWAYS", "BEARISH") == "SHORT")
check("BULL + BEARISH -> MONITOR (stand aside)", orch._base_mode("BULL", "BEARISH") == "MONITOR")
check("HIGH_VOL -> MONITOR", orch._base_mode("HIGH_VOL", "BULLISH") == "MONITOR")

# --- 11. Price-action confirmation: confirm the riser, veto the faller (the V3 edge) ---
print("\n11) Price-action confirmation (confirm vs veto)")
from config import settings  # noqa: E402
from core import indicators as ind  # noqa: E402

for i in range(1, 31):
    market_state.update_ticker("NIFTY_IDX", 20000.0, volume=1000 * i)        # flat benchmark
    market_state.update_ticker("UP_TOK", 100.0 + (i - 1) * 10 / 29, volume=1000 * i)   # rising
    market_state.update_ticker("DN_TOK", 110.0 - (i - 1) * 10 / 29, volume=1000 * i)   # falling

res = ind.confirm_and_rank(
    [{"symbol": "UP", "token": "UP_TOK", "direction": "LONG", "conviction": 0.8, "source": "news"},
     {"symbol": "DN", "token": "DN_TOK", "direction": "LONG", "conviction": 0.9, "source": "news"}],
    nifty_token="NIFTY_IDX")
surv = [s["symbol"] for s in res["survivors"]]
veto = [v["symbol"] for v in res["vetoed"]]
check("rising name CONFIRMED for LONG", "UP" in surv, f"survivors={surv}")
check("falling name VETOED for LONG (narrative alone won't trade)", "DN" in veto, f"vetoed={veto}")
res_s = ind.confirm_and_rank(
    [{"symbol": "DN", "token": "DN_TOK", "direction": "SHORT", "conviction": 0.7, "source": "news"}],
    nifty_token="NIFTY_IDX")
check("falling name CONFIRMED for SHORT (symmetric)", [s["symbol"] for s in res_s["survivors"]] == ["DN"])

# --- 12. ATR-scaled stop + rupee-risk sizing on the confirmed riser ---
print("\n12) ATR-scaled stop + rupee-risk sizing")
engA = PaperTradingEngine(initial_capital=1_000_000)
engA.set_symbol_map({"UP_TOK": "UP"})
engA.process_order_signal(sig("BUY", ["UP_TOK"]))
posU = engA.positions.get("UP_TOK")
check("confirmed riser opened", posU is not None and posU.qty > 0)
atrU = ind.atr("UP_TOK")
stop_dist = posU.avg_entry - posU.stop_loss
if atrU > 0:
    check("stop distance = ATR_STOP_MULT × ATR",
          abs(stop_dist - settings.ATR_STOP_MULT * atrU) < 1e-6, f"atr={atrU:.3f} dist={stop_dist:.3f}")
else:
    check("stop distance = ATR_STOP_MULT × ATR", True, "(ATR unavailable → % fallback)")
rupee_risk = stop_dist * posU.qty
budget = 1_000_000 * settings.RISK_PER_TRADE_PCT
check("rupee risk ≈ within risk budget", rupee_risk <= budget + posU.avg_entry, f"risk=₹{rupee_risk:,.0f} budget=₹{budget:,.0f}")
check("notional within ceiling", posU.avg_entry * posU.qty <= 1_000_000 * settings.RISK_PER_TRADE + posU.avg_entry,
      f"notional=₹{posU.avg_entry * posU.qty:,.0f}")

# --- 13. Concentration caps: one catalyst naming many same-sector names ---
print("\n13) Concentration caps")
orch.executor = PaperTradingEngine(initial_capital=1_000_000)
sectors13, sym2tok13 = {}, {}
survivors13 = []
for k in range(5):
    sym, tok = f"N{k}", f"N{k}_TOK"
    sym2tok13[sym], sectors13[sym] = tok, "IT"
    for i in range(1, 31):
        market_state.update_ticker(tok, 50.0 + (i - 1) * 5 / 29, volume=1000 * i)
    survivors13.append({"symbol": sym, "token": tok, "direction": "LONG", "conviction": 0.5,
                        "source": "news", "score": 1 + k, "reasons": ["sim"]})
orch.executor.set_symbol_map({v: k for k, v in sym2tok13.items()})
survivors13.sort(key=lambda x: x["score"], reverse=True)
executed13 = orch._select_and_execute(survivors13, "BUY", sectors13,
                                       {v: k for k, v in sym2tok13.items()}, "sim catalyst")
check("per-catalyst cap respected", len(executed13) <= settings.MAX_PER_CATALYST, f"executed={executed13}")
check("per-sector cap respected", len(orch.executor.positions) <= settings.MAX_PER_SECTOR,
      f"open={len(orch.executor.positions)}")

# --- 14. Stale-feed data-quality guard + STALE_MARK square-off ---
print("\n14) Stale-feed data-quality guard")
engB = PaperTradingEngine(initial_capital=1_000_000)
engB.set_symbol_map({"S_TOK": "STK"})
market_state.update_ticker("S_TOK", 250.0, volume=1000)
engB.process_order_signal(sig("BUY", ["S_TOK"]))
check("opens while feed is fresh", "S_TOK" in engB.positions)
market_state._last_tick_at -= 10_000          # force the feed stale (white-box)
n_before = engB.trade_count
engB.process_order_signal(sig("BUY", ["S_TOK2"]))
check("no new entry while feed is stale", engB.trade_count == n_before)
market_state._prices.pop("S_TOK", None)        # no live price at square-off
engB.square_off_all("sim eod square-off")
check("stale square-off still flattens the book", len(engB.positions) == 0)

import sqlite3  # noqa: E402
_con = sqlite3.connect(os.environ["TRADE_DB_PATH"])
_stale = _con.execute("SELECT COUNT(*) FROM fills WHERE reasoning LIKE '%STALE_MARK%'").fetchone()[0]
_con.close()
check("stale square-off tagged STALE_MARK (not a clean ₹0 fill)", _stale >= 1, f"stale_rows={_stale}")

# --- 15. Brokerage-aware cost model: net = gross - (entry fee + exit fee) ---
print("\n15) Brokerage-aware net-of-cost P&L")
engC = PaperTradingEngine(initial_capital=1_000_000)
engC.set_symbol_map({"C_TOK": "COST"})
tick("C_TOK", 100.0)
engC.process_order_signal(sig("BUY", ["C_TOK"]))
posC = engC.positions["C_TOK"]
entry_fee = posC.entry_fee
check("entry fee recorded on open", entry_fee > 0, f"₹{entry_fee:.2f}")
tick("C_TOK", 110.0)
gross_before = engC.realized_pnl
net_before = engC.realized_pnl_net
exit_turnover = posC.qty * 110.0
expected_exit_fee = engC._fees(exit_turnover, is_buy=False)
engC.process_order_signal(sig("SELL", ["C_TOK"]))
gross_delta = engC.realized_pnl - gross_before
net_delta = engC.realized_pnl_net - net_before
check("net delta = gross delta - entry fee - exit fee",
      abs(net_delta - (gross_delta - entry_fee - expected_exit_fee)) < 1e-6,
      f"gross={gross_delta:.2f} net={net_delta:.2f} fees={entry_fee + expected_exit_fee:.2f}")
check("net P&L is strictly less than gross (costs are never free)", net_delta < gross_delta)
snapC = engC.get_portfolio_snapshot()
check("snapshot exposes both gross and net realized P&L",
      "realized_pnl" in snapC and "realized_pnl_net" in snapC and snapC["realized_pnl_net"] < snapC["realized_pnl"])

# --- 16. Theme two-sided maps + audit metadata (Track 7) ---
print("\n16) Theme winner/loser maps + freshness audit")
from database.supply_chain import StructuredSupplyChainDB  # noqa: E402

db = StructuredSupplyChainDB()
ethanol = db.sector_graph.get("ethanol", {})
check("base theme exposes vulnerable_tickers (possibly empty, never missing)",
      "vulnerable_tickers" in ethanol and isinstance(ethanol["vulnerable_tickers"], list))
check("ethanol beneficiary PRICOL resolves to a token (Track 1 alias fix)",
      len(ethanol.get("token_mappings", [])) >= 1, f"tokens={ethanol.get('token_mappings')}")
check("base theme tagged source=built-in with no discovered_at",
      ethanol.get("source") == "built-in" and ethanol.get("discovered_at") is None)
matched = db.matching_themes("Government pushes E20 ethanol blending mandate nationwide")
check("matching_themes finds 'ethanol' from ethanol-flavored text", "ethanol" in matched, f"matched={matched}")
vuln_syms = db.vulnerable_symbols()
check("vulnerable_symbols() runs without error and returns a list", isinstance(vuln_syms, list))

import tempfile  # noqa: E402
from agents import theme_discovery as TD  # noqa: E402
_tmp_themes = os.path.join(tempfile.gettempdir(), "alphagrid_sim_themes.json")
if os.path.exists(_tmp_themes):
    os.remove(_tmp_themes)
TD._DISCOVERED_THEMES_PATH = _tmp_themes  # redirect persistence away from the real themes.json
first = TD.persist_themes({"sim_theme": {"keywords": ["simkw"], "vulnerable_segments": [],
                                          "beneficiary_symbols": ["SBIN"], "vulnerable_symbols": []}})
discovered_at_1 = first["sim_theme"]["discovered_at"]
check("newly persisted theme stamped with discovered_at + source",
      bool(discovered_at_1) and first["sim_theme"]["source"] == "EOD theme discovery from headlines")
second = TD.persist_themes({"sim_theme": {"keywords": ["simkw", "newkw"], "vulnerable_segments": [],
                                           "beneficiary_symbols": ["SBIN", "RELIANCE"], "vulnerable_symbols": []}})
check("re-discovering the same theme keeps its original discovered_at (refresh, not reset)",
      second["sim_theme"]["discovered_at"] == discovered_at_1)
check("re-discovery still refreshes the symbol list", "RELIANCE" in second["sim_theme"]["beneficiary_symbols"])
os.remove(_tmp_themes)

# --- 17. Stricter veto floor for thesis-only (price-only) theme entries ---
# Isolate the veto_floor *logic* from indicator/price-series engineering: monkeypatch
# the directional-signal computation to a fixed, mildly-unfavorable agreement score
# (agree = -1 for a LONG) so the test is deterministic regardless of synthetic-tick
# quirks, and only the floor comparison itself is under test.
print("\n17) Always-watch guardrail: stricter veto_floor for theme-only candidates")
for _i in range(10):   # ≥ _MIN_TICKS_FOR_LIQUIDITY so the thin-history gate passes; floor logic is what's under test
    market_state.update_ticker("MILD_TOK", 100.0, volume=1000 + _i)
_orig_dirsig = ind._directional_signals
ind._directional_signals = lambda token, nifty_token: (
    {"vwap": -1, "opening_range": 0, "momentum": 0, "rel_strength": 0}, 100.0, -1)
try:
    res_default = ind.confirm_and_rank(
        [{"symbol": "MILD", "token": "MILD_TOK", "direction": "LONG", "conviction": 0.5, "source": "news"}])
    res_strict = ind.confirm_and_rank(
        [{"symbol": "MILD", "token": "MILD_TOK", "direction": "LONG", "conviction": 0.5, "source": "theme",
          "veto_floor": settings.THEME_ONLY_VETO_FLOOR}])
finally:
    ind._directional_signals = _orig_dirsig
default_survivors = [s["symbol"] for s in res_default["survivors"]]
strict_survivors = [s["symbol"] for s in res_strict["survivors"]]
check("agree=-1 survives under the default (news) veto floor of -2", "MILD" in default_survivors,
      f"survivors={default_survivors}")
check("the SAME agree=-1 candidate is vetoed under the stricter theme-only floor of 0 (thesis-only guardrail)",
      "MILD" not in strict_survivors, f"vetoed={[v['symbol'] for v in res_strict['vetoed']]}")

# --- 18. Index-token resolution: exact-match-first (regression for the Nifty 50 / Nifty
# 500 collision found while building the options chain — 'NIFTY 50' is a literal
# substring of 'NIFTY 500', and the Nifty 50 row's descriptive text lives in `symbol`,
# not `name`, so a naive substring-on-name scan silently returned the wrong index). ---
print("\n18) Index-token resolution: exact match wins over substring collision")
from core import instruments  # noqa: E402
n50 = instruments.find_index_token("Nifty 50")
n500 = instruments.find_index_token("Nifty 500")
check("Nifty 50 resolves to its own token, not Nifty 500's", n50 == "99926000", f"got {n50}")
check("Nifty 500 still resolves correctly (no regression on the real match)", n500 == "99926004", f"got {n500}")
check("Nifty 50 and Nifty 500 resolve to DIFFERENT tokens", n50 != n500)

# --- 19. Options chain (Track 5, read-only): offline resolution against the real
# scrip master — no live feed needed for nearest_expiry/atm_chain/state bookkeeping. ---
print("\n19) Options chain — offline resolution + state bookkeeping")
from core import options as opt  # noqa: E402

nifty_expiry = opt.nearest_expiry("NIFTY")
check("NIFTY has a resolvable upcoming expiry", bool(nifty_expiry), f"expiry={nifty_expiry}")
chain = opt.atm_chain("NIFTY", 24056.0, nifty_expiry, width=3)
check("ATM±3 chain returns CE+PE for 7 strikes (14 contracts)", len(chain) == 14, f"got {len(chain)}")
check("every contract resolves to a real token", all(c["token"] for c in chain))
strikes = sorted({c["strike"] for c in chain})
gaps = {b - a for a, b in zip(strikes, strikes[1:])}
check("7 distinct strikes, evenly spaced 50 points apart (the NIFTY grid)",
      len(strikes) == 7 and gaps == {50.0}, f"strikes={strikes}")
ocs = opt.OptionChainState()
ocs.register(chain)
tok0 = chain[0]["token"]
ocs.update(tok0, ltp=123.45, oi=5000)
snap = {r["token"]: r for r in ocs.snapshot()}
check("OptionChainState records ltp/oi for a registered token", snap[tok0]["ltp"] == 123.45 and snap[tok0]["oi"] == 5000)
ocs.update("NOT_A_REGISTERED_TOKEN", ltp=999.0)
check("updates for an unregistered token are ignored, not inserted",
      "NOT_A_REGISTERED_TOKEN" not in {r["token"] for r in ocs.snapshot()})

# --- 20. Frozen-feed square-off is quarantined (regression for the 2026-06-26 bug: the
# tunnel flapped, the feed froze with a *non-zero* last price, and every position squared
# off at its own entry for ₹0 gross — the cost then booked as a real strategy "loss"). A
# stale-feed exit must be excluded from strategy net P&L and the win/loss record. ---
print("\n20) Frozen-feed square-off quarantined (data-quality artifact, not strategy P&L)")
import time as _time20  # noqa: E402
from config import settings as _set20  # noqa: E402

dq = PaperTradingEngine(initial_capital=1_000_000)
dq.set_symbol_map({"FRZ": "FROZEN"})
tick("FRZ", 250.0)                                   # fresh feed
dq.process_order_signal(sig("BUY", ["FRZ"]))
check("position opened on a fresh feed", "FRZ" in dq.positions)
net_before, wins_before, losses_before = dq.realized_pnl_net, dq.wins, dq.losses
with market_state._lock:                              # FREEZE: stale, but last price still 250 (>0)
    market_state._last_tick_at = _time20.monotonic() - 9999
check("feed is now stale but price is still cached (>0)",
      (not market_state.is_fresh(_set20.FEED_STALE_SECONDS)) and market_state.get_ltp("FRZ") > 0)
dq.square_off_all("intraday auto square-off (15:15)")
check("position was closed", "FRZ" not in dq.positions)
check("strategy realized_pnl_net UNCHANGED (stale exit not counted)",
      dq.realized_pnl_net == net_before, f"net={dq.realized_pnl_net}")
check("win/loss record UNCHANGED (artifact not counted)",
      dq.wins == wins_before and dq.losses == losses_before)
check("data-quality P&L captured the quarantined cost", dq.data_quality_pnl < 0 and dq.data_quality_exits == 1,
      f"dq_pnl={dq.data_quality_pnl:.2f} exits={dq.data_quality_exits}")
check("snapshot surfaces the segregated artifact fields",
      {"data_quality_pnl", "data_quality_exits"} <= set(dq.get_portfolio_snapshot().keys()))

# --- 21. End-to-end proxy gate distinguishes a forwarding tunnel from a ZOMBIE one
# (listening on :1080 but silently dropping everything — the state that froze the feed for
# up to ~90s at a stretch). A plain TCP-listen check passed the zombie; the SOCKS5 probe
# must not. ---
print("\n21) Proxy gate: real SOCKS5 probe catches a zombie tunnel")
import socket as _sock21, threading as _thr21  # noqa: E402
from core.websocket import _proxy_alive  # noqa: E402
from config import settings as _set21  # noqa: E402


def _fake_socks(mode):
    """Spin a one-shot local server. 'healthy' completes the SOCKS5 handshake; 'zombie'
    accepts the TCP connection but never replies (data silently dropped)."""
    srv = _sock21.socket(_sock21.AF_INET, _sock21.SOCK_STREAM)
    srv.setsockopt(_sock21.SOL_SOCKET, _sock21.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        try:
            conn, _ = srv.accept()
            if mode == "healthy":
                conn.recv(3)                                # client greeting
                conn.sendall(b"\x05\x00")                   # choose no-auth
                conn.recv(512)                              # CONNECT request
                conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")  # succeeded
            _time20.sleep(2)
            conn.close()
        except Exception:
            pass
        finally:
            srv.close()

    _thr21.Thread(target=serve, daemon=True).start()
    return port


_orig21 = (_set21.PROXY_HOST, _set21.PROXY_PORT, _set21.USE_PROXY)
try:
    _set21.USE_PROXY = True
    _set21.PROXY_HOST = "127.0.0.1"
    _set21.PROXY_PORT = _fake_socks("healthy")
    check("gate True through a forwarding SOCKS5 proxy", _proxy_alive(timeout=2.0) is True)
    _set21.PROXY_PORT = _fake_socks("zombie")
    check("gate False for a ZOMBIE tunnel (accepts TCP, forwards nothing)", _proxy_alive(timeout=1.0) is False)
    _set21.PROXY_PORT = 1   # nothing listening
    check("gate False when nothing is listening on the proxy port", _proxy_alive(timeout=1.0) is False)
    _set21.USE_PROXY = False
    check("gate True (skipped) when USE_PROXY is off", _proxy_alive() is True)
finally:
    _set21.PROXY_HOST, _set21.PROXY_PORT, _set21.USE_PROXY = _orig21

# --- 22. Option band cache: a websocket *reconnect* must reuse the resolved ATM band
# instead of re-hitting the broker REST quote (on 2026-06-26 that fired ~96 needless proxy
# round-trips/day). spot_lookup runs only on a real (re)resolve, never on a cache hit. ---
print("\n22) Option band cached across reconnects (no per-reconnect REST quote)")
from core import options as opt22  # noqa: E402

opt22._ATM_CACHE.clear()
_calls = {"n": 0}


def _spot(name):
    _calls["n"] += 1
    return 24000.0 if name == "NIFTY" else 52000.0


_oexp, _ochain = opt22.nearest_expiry, opt22.atm_chain
opt22.nearest_expiry = lambda name: "30JUN2026"
opt22.atm_chain = lambda name, spot, expiry, width=3: [
    {"symbol": name + "X", "token": name + "-1", "strike": spot, "opt_type": "CE",
     "underlying": name, "expiry": expiry}]
try:
    opt22.resolve_atm_universe(_spot, ("NIFTY", "BANKNIFTY"))
    first = _calls["n"]
    opt22.resolve_atm_universe(_spot, ("NIFTY", "BANKNIFTY"))   # reconnect — should be a cache hit
    after_reconnect = _calls["n"]
    opt22.resolve_atm_universe(_spot, ("NIFTY", "BANKNIFTY"), force=True)
    after_force = _calls["n"]
finally:
    opt22.nearest_expiry, opt22.atm_chain = _oexp, _ochain
    opt22._ATM_CACHE.clear()
check("first resolve calls spot_lookup once per underlying", first == 2, f"calls={first}")
check("reconnect reuses cache — NO extra spot/REST call", after_reconnect == first, f"calls={after_reconnect}")
check("force=True re-resolves (calls spot_lookup again)", after_force == first + 2, f"calls={after_force}")

# --- 23. Feed-degradation circuit-breaker threshold logic (mirrors main.py). Below the
# minimum cycle count it never trips (avoids killing the day on a slow warm-up); past it,
# a stale fraction over the configured threshold trips the day's DATA_DEGRADED halt. ---
print("\n23) Feed-degradation circuit-breaker thresholds")
from config import settings as _set23  # noqa: E402

mn, fr = _set23.FEED_DEGRADED_MIN_CYCLES, _set23.FEED_DEGRADED_FRACTION


def _degraded(open_cycles, stale_cycles):
    frac = (stale_cycles / open_cycles) if open_cycles else 0.0
    return open_cycles >= mn and frac > fr


check("does NOT trip below the minimum cycle count (even at 100% stale)", not _degraded(mn - 1, mn - 1))
check("trips when cycles ≥ min and stale fraction is above threshold", _degraded(mn, int(fr * mn) + 1))
check("does NOT trip when stale fraction is below threshold", not _degraded(mn, max(0, int(fr * mn) - 1)))

# --- 24. Options engine (Track 8): LOT-based sizing — qty is always a whole multiple of the
# contract's lotsize (NIFTY 65, BANKNIFTY 30 …), never an arbitrary share count, and capped by
# the configured max-premium-deployed / risk-per-trade fractions and a max-open-positions cap. ---
print("\n24) Options engine — lot-based sizing + premium/position caps")
from core.options import option_chain_state as _ocs24  # noqa: E402
from execution.options_engine import OptionsPaperEngine  # noqa: E402
from config import settings as _set24  # noqa: E402

_ocs24.register([{"symbol": "NIFTYCE24", "token": "OPT24A", "strike": 24000.0, "opt_type": "CE",
                  "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
_ocs24.update("OPT24A", ltp=150.0, oi=10)
opt_eng = OptionsPaperEngine(initial_capital=500_000)
opened24 = opt_eng.open_long("OPT24A", "sim")
pos24 = opt_eng.positions.get("OPT24A")
check("position opened", opened24 and pos24 is not None)
check("qty is a whole multiple of lotsize (65)", pos24.qty % pos24.lotsize == 0 and pos24.qty > 0, f"qty={pos24.qty}")
check("qty == lots * lotsize", pos24.qty == pos24.lots * pos24.lotsize)
premium_deployed = pos24.qty * pos24.avg_entry
check("premium deployed respects the OPTION_MAX_PREMIUM_PCT cap",
      premium_deployed <= 500_000 * _set24.OPTION_MAX_PREMIUM_PCT + 1e-6,
      f"deployed={premium_deployed:.0f} cap={500_000 * _set24.OPTION_MAX_PREMIUM_PCT:.0f}")

while len(opt_eng.positions) < _set24.OPTION_MAX_POSITIONS:
    i = len(opt_eng.positions)
    tok = f"OPT24FILL{i}"
    _ocs24.register([{"symbol": tok, "token": tok, "strike": 24000.0 + i, "opt_type": "CE",
                      "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
    _ocs24.update(tok, ltp=10.0, oi=1)
    if not opt_eng.open_long(tok, "sim-fill"):
        break
check(f"engine filled up to OPTION_MAX_POSITIONS ({_set24.OPTION_MAX_POSITIONS})",
      len(opt_eng.positions) == _set24.OPTION_MAX_POSITIONS, f"open={len(opt_eng.positions)}")
extra_tok = "OPT24EXTRA"
_ocs24.register([{"symbol": extra_tok, "token": extra_tok, "strike": 25000.0, "opt_type": "CE",
                  "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
_ocs24.update(extra_tok, ltp=10.0, oi=1)
refused24 = opt_eng.open_long(extra_tok, "sim-overflow")
check("a position beyond OPTION_MAX_POSITIONS is refused",
      refused24 is False and extra_tok not in opt_eng.positions)

# --- 25. Options cost stack — net = gross − entry fee − exit fee, and STT (sell-side only on
# premium) makes the exit leg materially more expensive than the entry leg at the same
# turnover (vs equity's much smaller STT) — the reason options need their own fee model. ---
print("\n25) Options engine — cost stack: net = gross − entry − exit fee; STT sell-side only")
fe_eng = OptionsPaperEngine(initial_capital=500_000)
_ocs24.register([{"symbol": "NIFTYFEE", "token": "OPT25", "strike": 24000.0, "opt_type": "CE",
                  "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
_ocs24.update("OPT25", ltp=100.0, oi=1)
fe_eng.open_long("OPT25", "sim")
pos25 = fe_eng.positions["OPT25"]
entry_turnover = pos25.qty * pos25.avg_entry
expected_entry_fee = fe_eng._option_fees(entry_turnover, is_buy=True)
check("entry fee matches the option cost-stack formula (buy side)",
      abs(pos25.entry_fee - expected_entry_fee) < 1e-6)

_ocs24.update("OPT25", ltp=130.0)
fe_eng._close_position("OPT25", 130.0, "sim close", trigger="SIGNAL")
exit_turnover = pos25.qty * 130.0
expected_exit_fee = fe_eng._option_fees(exit_turnover, is_buy=False)
expected_gross = (130.0 - 100.0) * pos25.qty
expected_net = expected_gross - expected_exit_fee - pos25.entry_fee
check("realized gross = (exit − entry) × qty", abs(fe_eng.realized_pnl - expected_gross) < 1e-6)
check("realized net = gross − entry fee − exit fee",
      abs(fe_eng.realized_pnl_net - expected_net) < 1e-6,
      f"net={fe_eng.realized_pnl_net:.2f} expected={expected_net:.2f}")
buy_fee_same_turnover = fe_eng._option_fees(10_000.0, is_buy=True)
sell_fee_same_turnover = fe_eng._option_fees(10_000.0, is_buy=False)
check("STT (sell-side only) makes the sell fee higher than the buy fee at equal turnover",
      sell_fee_same_turnover > buy_fee_same_turnover,
      f"buy={buy_fee_same_turnover:.4f} sell={sell_fee_same_turnover:.4f}")

# --- 26. Options strategy — direction mapping (LONG→CE, SHORT→PE, MONITOR→no trade), the
# underlying-index CONFIRMATION veto (a bullish index vetoes a SHORT/PE pick — never fight the
# trend), and the time-of-day entry gate (opening warmup + entry cutoff). ---
print("\n26) Options strategy — direction mapping, index-confirmation veto, time-of-day gate")
from datetime import datetime as _dt26, date as _date26  # noqa: E402
from zoneinfo import ZoneInfo as _ZI26  # noqa: E402
from agents.options_strategy import OptionsStrategy  # noqa: E402
import core.options as _opt26  # noqa: E402

_IST26 = _ZI26("Asia/Kolkata")
IDX26 = "IDXTOK26"
for i in range(25):                                   # rising series -> index reads bullish
    p = 20000 + i * 3.0
    market_state.update_ticker(IDX26, p, volume=1000 + i, high=p, low=p, atp=19950.0)
atm26 = 20050.0
rows26 = [
    {"symbol": "NF26CE", "token": "NF26CE", "strike": atm26, "opt_type": "CE", "underlying": "NIFTY",
     "expiry": "X", "lotsize": 65, "tick_size": 0.05},
    {"symbol": "NF26PE", "token": "NF26PE", "strike": atm26, "opt_type": "PE", "underlying": "NIFTY",
     "expiry": "X", "lotsize": 65, "tick_size": 0.05},
]
_opt26.option_chain_state.register(rows26)
_opt26.option_chain_state.update("NF26CE", ltp=120.0, oi=10)
_opt26.option_chain_state.update("NF26PE", ltp=110.0, oi=10)
_opt26._ATM_CACHE["NIFTY"] = {"date": _date26.today(), "expiry": "X", "atm": atm26, "rows": rows26}

strat26 = OptionsStrategy(underlyings=["NIFTY"])
idxmap26 = {"NIFTY": IDX26}
inside_window = _dt26(2026, 6, 29, 11, 0, tzinfo=_IST26)     # Monday, OPEN, past warmup & before cutoff

long_picks = strat26.decide("LONG", idxmap26, nifty_token=IDX26, now=inside_window)["picks"]
check("bullish index + LONG mode → picks a CE",
      len(long_picks) == 1 and long_picks[0]["opt_type"] == "CE", f"picks={long_picks}")

short_picks = strat26.decide("SHORT", idxmap26, nifty_token=IDX26, now=inside_window)["picks"]
check("bullish index + SHORT mode → vetoed (index disagrees), no PE bought", short_picks == [])

monitor_picks = strat26.decide("MONITOR", idxmap26, nifty_token=IDX26, now=inside_window)["picks"]
check("MONITOR mode → no directional bias, no picks regardless of index", monitor_picks == [])

outside_window = _dt26(2026, 6, 29, 14, 50, tzinfo=_IST26)   # past the entry cutoff (14:45 default)
late_picks = strat26.decide("LONG", idxmap26, nifty_token=IDX26, now=outside_window)["picks"]
check("past the entry cutoff → no new option entries even with a confirmed bias", late_picks == [])

warmup_window = _dt26(2026, 6, 29, 9, 20, tzinfo=_IST26)     # inside the opening warmup
warmup_picks = strat26.decide("LONG", idxmap26, nifty_token=IDX26, now=warmup_window)["picks"]
check("inside the opening warmup → no new option entries", warmup_picks == [])

# --- 27. Options engine — premium-based stop/target sizing and trailing-to-breakeven (same
# discipline as the equity engine's _update_trailing_stop: once up ≥1R, the stop only moves up,
# so a winning option can't round-trip back into a real loss). ---
print("\n27) Options engine — premium stop/target + trailing-to-breakeven")
tr_eng = OptionsPaperEngine(initial_capital=500_000)
_ocs24.register([{"symbol": "NIFTYTR", "token": "OPT27", "strike": 24000.0, "opt_type": "CE",
                  "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
_ocs24.update("OPT27", ltp=100.0, oi=1)
tr_eng.open_long("OPT27", "sim")
pos27 = tr_eng.positions["OPT27"]
expected_stop27 = 100.0 * (1 - _set24.OPTION_STOP_PCT / 100.0)
expected_target27 = 100.0 + _set24.OPTION_TARGET_R * (100.0 - expected_stop27)
check("stop = entry × (1 − OPTION_STOP_PCT%)", abs(pos27.stop_loss - expected_stop27) < 1e-6,
      f"stop={pos27.stop_loss:.2f} expected={expected_stop27:.2f}")
check("target = entry + R × risk", abs(pos27.take_profit - expected_target27) < 1e-6,
      f"target={pos27.take_profit:.2f} expected={expected_target27:.2f}")

risk27 = pos27.risk
_ocs24.update("OPT27", ltp=100.0 + risk27)            # premium up exactly 1R
tr_eng.enforce_risk()
check("stop ratchets to breakeven after +1R (position still open, not yet at target)",
      "OPT27" in tr_eng.positions and abs(tr_eng.positions["OPT27"].stop_loss - 100.0) < 1e-6)

_ocs24.update("OPT27", ltp=100.0 - 0.01)              # pull back toward the OLD (much lower) stop
tr_eng.enforce_risk()
check("ratcheted stop closes the position near breakeven (loss ≪ the original 1R risk)",
      ("OPT27" not in tr_eng.positions) and abs(tr_eng.realized_pnl) < (risk27 * pos27.qty * 0.1),
      f"gross={tr_eng.realized_pnl:.2f} original_1R_total={risk27 * pos27.qty:.2f}")

# --- 28. Options engine — PER-CONTRACT feed-staleness guard (option ticks don't bump the
# global market_state clock, so a frozen option feed needs its own guard) + quarantined
# square-off, mirroring the equity engine's June-26 data-quality fix. ---
print("\n28) Options engine — stale per-contract feed guard + quarantined square-off")
import time as _time28  # noqa: E402

sg_eng = OptionsPaperEngine(initial_capital=500_000)
_ocs24.register([{"symbol": "NIFTYSG", "token": "OPT28", "strike": 24000.0, "opt_type": "CE",
                  "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
refused28 = sg_eng.open_long("OPT28", "sim")          # registered but never ticked -> stale by definition
check("open refused on a never-ticked (stale) contract", refused28 is False and "OPT28" not in sg_eng.positions)

_ocs24.update("OPT28", ltp=120.0, oi=1)
opened28 = sg_eng.open_long("OPT28", "sim")
check("open succeeds once the contract has a fresh tick", opened28 is True)

with _ocs24._lock:                                     # freeze THIS contract's feed (ltp stays cached >0)
    _ocs24._ltp_at["OPT28"] = _time28.monotonic() - 9999
check("this contract now reads as stale despite a cached >0 price",
      (not _ocs24.is_fresh("OPT28", _set24.OPTION_LTP_STALE_SECONDS)) and _ocs24.get_ltp("OPT28") > 0)

net_before28, exits_before28 = sg_eng.realized_pnl_net, sg_eng.data_quality_exits
sg_eng.square_off_all("intraday auto square-off (15:15)")
check("position closed despite the stale contract feed", "OPT28" not in sg_eng.positions)
check("strategy realized_pnl_net UNCHANGED (stale exit excluded)", sg_eng.realized_pnl_net == net_before28)
check("quarantined as a data-quality exit", sg_eng.data_quality_exits == exits_before28 + 1)

# --- 29. Isolation — the options book's P&L must NEVER touch the equity executor (the whole
# point of running it as a separate engine "ON today" alongside the equity test). ---
print("\n29) Isolation — options book P&L never touches the equity executor")
iso_eq = PaperTradingEngine(initial_capital=1_000_000)
iso_eq.set_symbol_map({"ISO": "ISOSTOCK"})
tick("ISO", 500.0)
iso_eq.process_order_signal(sig("BUY", ["ISO"]))
eq_snapshot_before = iso_eq.get_portfolio_snapshot()

iso_opt = OptionsPaperEngine(initial_capital=500_000)
_ocs24.register([{"symbol": "NIFTYISO", "token": "OPT29", "strike": 24000.0, "opt_type": "CE",
                  "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
_ocs24.update("OPT29", ltp=200.0, oi=1)
iso_opt.open_long("OPT29", "sim")
_ocs24.update("OPT29", ltp=400.0)                      # a big options "win"
iso_opt.enforce_risk()
opt_snapshot = iso_opt.get_portfolio_snapshot()
eq_snapshot_after = iso_eq.get_portfolio_snapshot()

check("equity book's cash/equity/realized fields are unchanged by options activity",
      eq_snapshot_before["cash"] == eq_snapshot_after["cash"]
      and eq_snapshot_before["equity"] == eq_snapshot_after["equity"]
      and eq_snapshot_before["realized_pnl_net"] == eq_snapshot_after["realized_pnl_net"])
check("equity snapshot has no options-book keys mixed in",
      not ({"book", "lots", "opt_type"} & set(eq_snapshot_after.keys())))
check("options snapshot is independently tagged", opt_snapshot.get("book") == "OPTIONS")
check("the two engines hold separate, non-aliased position dicts",
      iso_eq.positions is not iso_opt.positions and "ISO" not in iso_opt.positions)

# --- 30. REGRESSION (live bug, 2026-06-29): enforce_risk() must NEVER fire a stop/target off
# a stale/frozen feed. This loop runs every ~1s (the fast risk monitor) and had no freshness
# check at all — only square_off_all did. During a real tunnel drop today a BANKNIFTY option's
# stop-loss fired inside the outage window, on a price that never actually ticked. ---
print("\n30) REGRESSION — equity enforce_risk() skips stop/target on a stale feed")
import time as _time30  # noqa: E402

sr_eng = PaperTradingEngine(initial_capital=1_000_000)
sr_eng.set_symbol_map({"SRT": "STALERISK"})
tick("SRT", 100.0)
sr_eng.process_order_signal(sig("BUY", ["SRT"]))
pos30 = sr_eng.positions["SRT"]
pos30.stop_loss = 95.0   # force a known stop so we can drive price straight through it

with market_state._lock:                              # freeze the GLOBAL feed (tunnel down)
    market_state._last_tick_at = _time30.monotonic() - 9999
market_state._prices["SRT"] = 90.0                      # cached price sits PAST the stop
check("feed reads stale while a >0 price sits past the stop", not market_state.is_fresh(_set23.FEED_STALE_SECONDS))
sr_eng.enforce_risk()
check("stop-loss did NOT fire while the feed is stale (no phantom close on a frozen price)",
      "SRT" in sr_eng.positions, f"positions={list(sr_eng.positions)}")

market_state.update_ticker("SRT", 90.0)                 # a genuinely FRESH tick at the same price
sr_eng.enforce_risk()
check("the SAME price, once it arrives as a real fresh tick, correctly triggers the stop",
      "SRT" not in sr_eng.positions)

# --- 31. REGRESSION (live bug, 2026-06-29): options enforce_risk() must skip a position whose
# OWN contract feed is stale (per-contract, not global — option ticks aren't synchronized the
# way the single equity socket is). ---
print("\n31) REGRESSION — options enforce_risk() skips stop/target on a stale CONTRACT feed")
sro_eng = OptionsPaperEngine(initial_capital=500_000)
_ocs24.register([{"symbol": "NIFTYSR31", "token": "OPT31", "strike": 24000.0, "opt_type": "CE",
                  "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
_ocs24.update("OPT31", ltp=100.0, oi=1)
sro_eng.open_long("OPT31", "sim")
pos31 = sro_eng.positions["OPT31"]
frozen_price31 = pos31.stop_loss - 1.0                  # definitely past the stop

with _ocs24._lock:                                       # freeze THIS contract only
    _ocs24._chain["OPT31"]["ltp"] = frozen_price31
    _ocs24._ltp_at["OPT31"] = _time30.monotonic() - 9999
check("this contract reads stale while its cached price sits past the stop",
      not _ocs24.is_fresh("OPT31", _set24.OPTION_LTP_STALE_SECONDS))
sro_eng.enforce_risk()
check("options stop-loss did NOT fire while ITS contract feed is stale",
      "OPT31" in sro_eng.positions, f"positions={list(sro_eng.positions)}")

_ocs24.update("OPT31", ltp=frozen_price31)               # a genuinely FRESH tick, same price
sro_eng.enforce_risk()
check("the SAME price, once it arrives as a real fresh tick, correctly triggers the options stop",
      "OPT31" not in sro_eng.positions)

# --- 32. Post-stop re-entry cooldown (2026-06-29 anti-churn). After a STOP_LOSS, the same token
# must NOT re-open within the cooldown window, on BOTH engines; once it lapses, re-entry is
# allowed again. (The legacy sections above neutralized the cooldown; here we set it explicitly.) ---
print("\n32) Re-entry cooldown blocks immediate re-buy after a stop-out (both engines)")
_cfg.REENTRY_COOLDOWN_MIN = 5.0
_cfg.OPTION_REENTRY_COOLDOWN_MIN = 5.0

cd_eng = PaperTradingEngine(initial_capital=1_000_000)
cd_eng.set_symbol_map({"CDT": "COOLDOWN"})
tick("CDT", 100.0)
cd_eng.process_order_signal(sig("BUY", ["CDT"]))
cd_eng.positions["CDT"].stop_loss = 99.0
tick("CDT", 98.0); cd_eng.enforce_risk()                 # fresh tick past the stop -> real stop-out
check("equity position stopped out (cooldown armed)", "CDT" not in cd_eng.positions and "CDT" in cd_eng._last_stop_at)
check("equity engine reports the token in cooldown", cd_eng.in_cooldown("CDT"))
tick("CDT", 100.0); cd_eng.process_order_signal(sig("BUY", ["CDT"]))
check("re-BUY within the cooldown window is refused", "CDT" not in cd_eng.positions)
from datetime import timedelta as _td30  # noqa: E402
from core.state import now_ist as _now30  # noqa: E402
cd_eng._last_stop_at["CDT"] = _now30() - _td30(minutes=6)   # pretend 6 min elapsed (> 5m window)
check("token is no longer in cooldown after the window lapses", not cd_eng.in_cooldown("CDT"))
tick("CDT", 100.0); cd_eng.process_order_signal(sig("BUY", ["CDT"]))
check("re-BUY after the cooldown lapses is allowed", "CDT" in cd_eng.positions)

cdo_eng = OptionsPaperEngine(initial_capital=500_000)
_ocs24.register([{"symbol": "NIFTYCD32", "token": "OPT32", "strike": 24000.0, "opt_type": "CE",
                  "underlying": "NIFTY", "expiry": "X", "lotsize": 65, "tick_size": 0.05}])
_ocs24.update("OPT32", ltp=100.0, oi=1)
cdo_eng.open_long("OPT32", "sim")
cdo_eng.positions["OPT32"].stop_loss = 99.0
_ocs24.update("OPT32", ltp=98.0); cdo_eng.enforce_risk()  # fresh tick past stop -> real stop-out
check("option position stopped out (cooldown armed)", "OPT32" not in cdo_eng.positions and cdo_eng.in_cooldown("OPT32"))
_ocs24.update("OPT32", ltp=100.0)
check("option re-buy within the cooldown window is refused", cdo_eng.open_long("OPT32", "sim") is False)
cdo_eng._last_stop_at["OPT32"] = _now30() - _td30(minutes=6)
check("option re-buy after the cooldown lapses is allowed", cdo_eng.open_long("OPT32", "sim") is True)

_cfg.REENTRY_COOLDOWN_MIN = 0.0      # restore the neutralized defaults for any later sections
_cfg.OPTION_REENTRY_COOLDOWN_MIN = 0.0

# --- 33. DATA_DEGRADED latch persists across a restart (2026-06-29 regression: a mid-session
# restart wiped the in-RAM latch and re-opened trading into a bad feed). Saving the verdict and
# reloading it on the SAME trading day must resume degraded; a prior-day file must be ignored. ---
print("\n33) DATA_DEGRADED latch survives a restart (persisted, date-scoped)")
import os as _os33  # noqa: E402
from core import state as _state33  # noqa: E402

_os33.environ["DEGRADED_STATE_PATH"] = "/tmp/alphagrid_degraded_test.json"
if _os33.path.exists(_os33.environ["DEGRADED_STATE_PATH"]):
    _os33.remove(_os33.environ["DEGRADED_STATE_PATH"])
from datetime import date as _date33  # noqa: E402
_today33 = _date33.today().isoformat()

check("no persisted state initially", _state33.load_degraded_state() is None)
_state33.save_degraded_state(_today33, True, 0.37)
loaded = _state33.load_degraded_state()
check("persisted degraded verdict round-trips", loaded and loaded["degraded"] is True and loaded["date"] == _today33)
# Simulate the main.py startup resume logic:
def _resume_degraded(persisted, today):
    return bool(persisted and persisted.get("date") == today and persisted.get("degraded"))
check("a restart on the SAME day resumes degraded", _resume_degraded(loaded, _today33))
check("a restart on a DIFFERENT day does NOT resume degraded", not _resume_degraded(loaded, "1999-01-01"))
_state33.save_degraded_state(_today33, False, 0.0)
check("clearing the latch (new day reset) persists not-degraded", _state33.load_degraded_state()["degraded"] is False)
_os33.environ.pop("DEGRADED_STATE_PATH", None)

# --- 34. Thin-history entry gate: confirm_and_rank must VETO a name with < _MIN_TICKS_FOR_LIQUIDITY
# ticks (no basis to size a stop) rather than letting it trade, but still confirm the same name
# once it has enough history. ---
print("\n34) Thin-history candidate is vetoed by confirm_and_rank, not traded")
for _i in range(20):   # plenty of NIFTY benchmark history so RS is well-defined
    market_state.update_ticker("NIFTY34", 100.0 + _i * 0.1, volume=5000 + _i)
market_state.update_ticker("THIN34", 105.0, volume=1000)   # a SINGLE tick -> thin history
thin_res = ind.confirm_and_rank(
    [{"symbol": "THIN", "token": "THIN34", "direction": "LONG", "conviction": 0.5}], "NIFTY34")
check("thin-history name is vetoed (not enough ticks to size a stop)",
      "THIN" not in [s["symbol"] for s in thin_res["survivors"]]
      and "THIN" in [v["symbol"] for v in thin_res["vetoed"]],
      f"reason={thin_res['vetoed'][0]['reasons'] if thin_res['vetoed'] else None}")
for _i in range(12):   # now give THIN34 a rising, liquid history
    market_state.update_ticker("THIN34", 105.0 + _i * 0.2, volume=1000 + _i)
thick_res = ind.confirm_and_rank(
    [{"symbol": "THIN", "token": "THIN34", "direction": "LONG", "conviction": 0.5}], "NIFTY34")
check("the SAME name confirms once it has enough history (gate is about history, not the name)",
      "THIN" in [s["symbol"] for s in thick_res["survivors"]],
      f"survivors={[s['symbol'] for s in thick_res['survivors']]}")

# --- 35. core.strategy.build_candidates — the news-injectable decision core shared by live
# (main.py) and the backtest. Empty news => pure theme path; populated news => news+theme
# conviction STACKING on overlap (mirrors the old inline main.py logic, main.py:452-461). The
# backtest relies on the empty-news path producing exactly the theme-only candidate set. ---
print("\n35) Strategy core: build_candidates news-injection (backtest path == theme-only)")
from core import strategy as _strat  # noqa: E402

_s2t = {"ALEPHA": "T_A", "BRAVO": "T_B", "CHARLIE": "T_C"}
_ben = ["ALEPHA", "BRAVO"]          # theme beneficiaries (always-watch on LONG)
_vuln = ["CHARLIE"]                  # theme vulnerable (always-watch on SHORT)

# (a) Empty news (the BACKTEST path): candidates == theme beneficiaries only, all sourced 'theme'.
cands_noNews, _ = _strat.build_candidates("LONG", _s2t, _ben, _vuln, news_targets=[], news_conviction=0.9)
_names_noNews = sorted(c["symbol"] for c in cands_noNews)
check("empty-news LONG yields exactly the theme beneficiaries", _names_noNews == ["ALEPHA", "BRAVO"],
      f"got={_names_noNews}")
check("all empty-news candidates are sourced 'theme'",
      all(c["source"] == "theme" for c in cands_noNews))
check("theme-only candidate carries the stricter veto_floor",
      all("veto_floor" in c for c in cands_noNews))

# (b) News overlaps a theme name (BRAVO) and adds a new name (DELTA, not streamed): BRAVO stacks
# conviction (news base + THEME_BASE_CONVICTION) and is tagged 'news+theme'; ALEPHA stays theme-only.
_s2t_d = {**_s2t, "DELTA": "T_D"}
cands_news, not_streamed = _strat.build_candidates(
    "LONG", _s2t_d, _ben + ["DELTA"], _vuln, news_targets=["BRAVO", "DELTA"], news_conviction=0.5)
_by = {c["symbol"]: c for c in cands_news}
check("news+theme overlap stacks conviction on BRAVO",
      abs(_by["BRAVO"]["conviction"] - (0.5 + _cfg.THEME_BASE_CONVICTION)) < 1e-9,
      f"conviction={_by['BRAVO']['conviction']}")
check("overlapped name is tagged news+theme", _by["BRAVO"]["source"] == "news+theme")
check("news-only name (also a beneficiary) present as DELTA", "DELTA" in _by)

# (c) Non-directional modes never build candidates.
empty_mode, _ = _strat.build_candidates("MONITOR", _s2t, _ben, _vuln, news_targets=["ALEPHA"])
check("MONITOR mode yields no candidates", empty_mode == [])

print("\n" + ("ALL CHECKS PASSED ✅" if failures == 0 else f"{failures} CHECK(S) FAILED ❌"))
sys.exit(1 if failures else 0)

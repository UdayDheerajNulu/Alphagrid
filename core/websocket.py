import time
import socket
import pyotp
import logging
import websocket
from config import settings
from core.state import market_state, market_phase
from core import options as options_chain
from SmartApi import SmartConnect
from SmartApi.smartWebSocketV2 import SmartWebSocketV2

logger = logging.getLogger("WebSocket")

# --- WEBSOCKET SOCKS5 PROXY PATCH ---
# Angel One's SDK does not expose proxy args for the WebSocket, so we inject the
# SOCKS5 proxy into the underlying websocket-client call.
original_run_forever = websocket.WebSocketApp.run_forever


def patched_run_forever(self, **kwargs):
    if settings.USE_PROXY:
        kwargs['http_proxy_host'] = settings.PROXY_HOST
        kwargs['http_proxy_port'] = settings.PROXY_PORT
        kwargs['proxy_type'] = 'socks5h'
    return original_run_forever(self, **kwargs)


websocket.WebSocketApp.run_forever = patched_run_forever


# Quote mode (2) carries volume + day OHLC + average-traded-price, which the intraday
# indicators (VWAP / ATR / liquidity) need; LTP mode (1) only had last_traded_price.
_SUBSCRIBE_MODE = 2
# SNAP_QUOTE mode (3) is the only mode that carries open_interest (verified against the
# SmartApi SDK's binary tick parser) — options (Track 5, read-only) are subscribed under
# this mode, separately from the equity Quote-mode batch above.
_OPTION_SUBSCRIBE_MODE = 3
_NFO_EXCHANGE_TYPE = 2


def _proxy_alive(timeout: float = 5.0) -> bool:
    """End-to-end check that the SOCKS5 tunnel actually FORWARDS traffic — not merely that
    something is listening on the local port.

    The old check only did a TCP connect to 127.0.0.1:1080. That passes even when the
    tunnel is a *zombie*: the ssh child is alive and the port is still bound, but the
    underlying long-haul link is dead so every byte is silently dropped. On 2026-06-26
    that zombie state persisted for up to ~90s at a stretch (the SSH ServerAlive window),
    freezing the market feed and booking ₹0-gross / pure-cost trades all day.

    Here we open a real SOCKS5 CONNECT *through* the proxy to the broker host and require a
    success reply. A zombie tunnel fails this, so the supervisor backs off and waits for
    the watchdog / launchd to restore a fresh tunnel instead of authenticating into a dead
    pipe. Dependency-free (raw SOCKS5 handshake), ~one round-trip.
    """
    if not settings.USE_PROXY:
        return True
    host = settings.PROXY_HEALTHCHECK_HOST.encode()
    port = int(settings.PROXY_HEALTHCHECK_PORT)
    try:
        with socket.create_connection((settings.PROXY_HOST, int(settings.PROXY_PORT)), timeout=timeout) as s:
            s.settimeout(timeout)
            # SOCKS5 greeting: version 5, one method offered, "no authentication" (0x00).
            s.sendall(b"\x05\x01\x00")
            if s.recv(2) != b"\x05\x00":
                return False
            # CONNECT (cmd 0x01) to host:port via domain addressing (ATYP 0x03) — lets the
            # remote proxy resolve + connect, proving the tunnel carries traffic end-to-end.
            req = b"\x05\x01\x00\x03" + bytes([len(host)]) + host + port.to_bytes(2, "big")
            s.sendall(req)
            reply = s.recv(10)
            # reply[1] == 0x00 ⇒ the proxy established the connection (tunnel is forwarding).
            return len(reply) >= 2 and reply[1] == 0x00
    except OSError:
        return False


_OPTION_UNDERLYING_DISPLAY = {"NIFTY": "Nifty 50", "BANKNIFTY": "Nifty Bank"}


def _run_one_session(subscribe_tokens, vix_token, option_underlyings=None):
    """Authenticate fresh, connect, and block until the socket closes. Raises on auth
    failure so the supervisor can back off and retry. Returns when the feed drops."""
    totp = pyotp.TOTP(settings.TOTP_SECRET).now()
    obj = SmartConnect(api_key=settings.API_KEY)
    session_data = obj.generateSession(settings.CLIENT_CODE, settings.PASSWORD, totp)
    if session_data.get('status') is False:
        raise RuntimeError(f"Login failed: {session_data.get('message')}")
    jwt_token = session_data["data"]["jwtToken"]
    feed_token = obj.getfeedToken()

    # Options (Track 5, read-only): resolve the ATM strike band *before* connecting —
    # there's no live index tick yet to bootstrap from, so a one-off REST quote supplies
    # the spot price. Failure here must never block the equity stream.
    option_tokens = set()
    if option_underlyings:
        from core import instruments as _instruments

        def _spot_lookup(name):
            display = _OPTION_UNDERLYING_DISPLAY.get(name, name)
            tok = _instruments.find_index_token(display)
            if not tok:
                return 0.0
            # Prefer a live index tick already in market_state (free, no proxy round-trip)
            # over a REST quote — the per-reconnect ltpData was wasteful and returned a
            # stale spot on 2026-06-26. Fall back to REST only when no live tick exists yet.
            live = market_state.get_ltp(str(tok))
            if live and live > 0:
                return float(live)
            try:
                q = obj.ltpData("NSE", display, str(tok))
                return float(q.get("data", {}).get("ltp", 0.0)) if q.get("status") else 0.0
            except Exception:  # noqa: BLE001
                return 0.0

        try:
            option_rows = options_chain.resolve_atm_universe(_spot_lookup, option_underlyings)
            option_tokens = {r["token"] for r in option_rows}
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Option chain bootstrap failed (equity stream unaffected): {e}")

    sws = SmartWebSocketV2(jwt_token, settings.API_KEY, settings.CLIENT_CODE, feed_token)

    def on_data(wsapp, message):
        # A malformed or heartbeat/null packet (e.g. b'\x00') must never propagate out of
        # this callback — an uncaught exception here tears down the whole stream, a known
        # SmartWebSocketV2 failure mode. Guard the type and swallow any parse error.
        if not isinstance(message, dict):
            return
        try:
            token = message.get('token')
            # Angel One returns prices scaled by 100 (paise for equities, x100 for indices).
            ltp = message.get('last_traded_price', 0) / 100.0
            if not token or ltp <= 0:
                return
            if str(token) in option_tokens:
                options_chain.option_chain_state.update(token, ltp, oi=message.get('open_interest', 0) or 0)
            elif str(token) == str(vix_token):
                market_state.set_vix(ltp)
            else:
                market_state.update_ticker(
                    token, ltp,
                    volume=message.get('volume_trade_for_the_day', 0) or 0,
                    high=message.get('high_price_of_the_day', 0) / 100.0,
                    low=message.get('low_price_of_the_day', 0) / 100.0,
                    atp=message.get('average_traded_price', 0) / 100.0,
                )
        except Exception:  # noqa: BLE001
            return

    def on_open(wsapp):
        logger.info("🟢 Angel One WebSocket bound via proxy tunnel.")
        # exchangeType 1 = NSE (equities + India VIX + index). Batch into chunks to stay
        # well within Angel One's per-request token cap.
        chunk_size = 50
        for i in range(0, len(subscribe_tokens), chunk_size):
            chunk = subscribe_tokens[i:i + chunk_size]
            sws.subscribe("alpha_stream", _SUBSCRIBE_MODE, [{"exchangeType": 1, "tokens": chunk}])
        logger.info(
            f"Subscribed to {len(subscribe_tokens)} tokens (Quote mode, "
            f"{(len(subscribe_tokens) + chunk_size - 1) // chunk_size} batches, incl. VIX {vix_token})."
        )
        if option_tokens:
            opt_list = list(option_tokens)
            for i in range(0, len(opt_list), chunk_size):
                chunk = opt_list[i:i + chunk_size]
                sws.subscribe("alpha_stream_opt", _OPTION_SUBSCRIBE_MODE,
                              [{"exchangeType": _NFO_EXCHANGE_TYPE, "tokens": chunk}])
            logger.info(f"Subscribed to {len(option_tokens)} option contracts (SNAP_QUOTE mode, read-only).")

    def on_error(wsapp, error):
        logger.error(f"WebSocket Error: {error}")

    def on_close(wsapp, close_status_code=None, close_msg=None):
        logger.info(f"WebSocket closed. Code: {close_status_code}, Msg: {close_msg}")

    sws.on_open = on_open
    sws.on_data = on_data
    sws.on_error = on_error
    sws.on_close = on_close
    # Monkey-patch to fix Angel One SDK close-handler signature bug
    sws._on_close = on_close

    try:
        sws.connect()  # blocks until the socket closes / retries exhaust, then returns
    finally:
        # Release the connection promptly so a reconnect storm can't pile up against Angel
        # One's 3-concurrent-connections-per-client limit (each lingering session counts).
        try:
            sws.close_connection()
        except Exception:  # noqa: BLE001
            pass


def start_market_stream(tracked_tokens=None, vix_token=None, option_underlyings=None):
    """Supervise the Angel One feed: (re)connect forever so a mid-session drop can't
    leave the engine blind (the 2026-06-24 failure, where the socket hit "max retry
    attempts reached" and the thread silently died — freezing every mark to entry).

    tracked_tokens: NSE equity/index feed tokens to subscribe.
    vix_token: India VIX feed token (routed to market_state.set_vix).
    option_underlyings: optional iterable like ("NIFTY","BANKNIFTY") — when set, also
        resolves and streams each underlying's ATM±n option chain (read-only; Track 5).
    Run inside a daemon thread; this function never returns under normal operation.
    """
    tracked_tokens = tracked_tokens or ["3045", "2885"]
    vix_token = str(vix_token or settings.VIX_TOKEN)

    if not settings.credentials_present():
        logger.error("Angel One credentials missing in .env — cannot start live stream.")
        return

    subscribe_tokens = list(dict.fromkeys([*(str(t) for t in tracked_tokens), vix_token]))

    backoff = 5
    while True:
        # Tunnel gate: if the SOCKS proxy is down, skip the auth attempt entirely rather
        # than spamming 'Connection refused' tracebacks while launchd restores the tunnel.
        if not _proxy_alive():
            phase = market_phase()
            wait = min(backoff, 30) if phase in ("PRE_OPEN", "OPEN", "SQUARE_OFF") else 60
            logger.warning(
                f"🔌 SOCKS tunnel {settings.PROXY_HOST}:{settings.PROXY_PORT} unreachable — "
                f"waiting {wait}s for it to be restored (phase={phase}); skipping broker auth."
            )
            time.sleep(wait)
            backoff = min(backoff * 2, 60)
            continue

        started = time.monotonic()
        try:
            _run_one_session(subscribe_tokens, vix_token, option_underlyings)
            logger.warning("Market feed session ended; will reconnect.")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Market feed session error: {e}")

        # A healthy long-lived session resets the backoff; rapid failures escalate it.
        if time.monotonic() - started > 120:
            backoff = 5
        phase = market_phase()
        # Don't hammer reconnects when the market is closed — nothing is flowing anyway.
        delay = min(backoff, 60) if phase in ("PRE_OPEN", "OPEN", "SQUARE_OFF") else 60
        logger.info(f"Reconnecting market feed in {delay}s (phase={phase}).")
        time.sleep(delay)
        backoff = min(backoff * 2, 60)


# Backward-compatible alias
test_angel_one_connection = start_market_stream

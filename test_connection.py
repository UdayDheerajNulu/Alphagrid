import logging
import pyotp
import websocket
from config import settings
from SmartApi import SmartConnect
from SmartApi.smartWebSocketV2 import SmartWebSocketV2

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger("TestWS")

# --- WEBSOCKET SOCKS5 PROXY PATCH (uses configured host/port) ---
original_run_forever = websocket.WebSocketApp.run_forever


def patched_run_forever(self, **kwargs):
    if settings.USE_PROXY:
        logger.info(f"Injecting SOCKS5 proxy {settings.PROXY_HOST}:{settings.PROXY_PORT} into WebSocket...")
        kwargs['http_proxy_host'] = settings.PROXY_HOST
        kwargs['http_proxy_port'] = settings.PROXY_PORT
        kwargs['proxy_type'] = 'socks5h'
    return original_run_forever(self, **kwargs)


websocket.WebSocketApp.run_forever = patched_run_forever


def test_angel_one_connection():
    if not settings.credentials_present():
        logger.error("❌ Fill the four ANGEL_* values in .env first.")
        return

    logger.info("1. Generating TOTP via pyotp...")
    try:
        totp = pyotp.TOTP(settings.TOTP_SECRET).now()
    except Exception as e:
        logger.error(f"TOTP Generation Failed. Check ANGEL_TOTP_SECRET. Error: {e}")
        return

    logger.info("2. Initializing SmartConnect API (via proxy)...")
    try:
        obj = SmartConnect(api_key=settings.API_KEY)
        session_data = obj.generateSession(settings.CLIENT_CODE, settings.PASSWORD, totp)
        if session_data.get('status') is False:
            logger.error(f"Login Failed: {session_data.get('message')}")
            return
        logger.info("✅ Login Successful! Tokens received.")
        jwt_token = session_data["data"]["jwtToken"]
        feed_token = obj.getfeedToken()
    except Exception as e:
        logger.error(f"API Authentication Failed: {e}")
        return

    logger.info("3. Initializing SmartWebSocketV2...")
    sws = SmartWebSocketV2(jwt_token, settings.API_KEY, settings.CLIENT_CODE, feed_token)

    # Probe both India VIX token candidates so we can see which one the live feed
    # actually delivers (the scrip master lists 99926017; 26017 is the legacy form).
    vix_candidates = {"99926017", "26017", str(settings.VIX_TOKEN)}
    equity_tokens = ["3045", "2885"]  # SBI, Reliance

    def on_data(wsapp, message):
        token = str(message.get('token'))
        ltp = message.get('last_traded_price', 0) / 100.0
        tag = "📊 INDIA VIX (use this token!)" if token in vix_candidates else "🟢 EQUITY"
        logger.info(f"{tag} -> Token: {token} | Value: {ltp}")

    def on_open(wsapp):
        logger.info("✅ WebSocket Opened.")
        tokens = list(dict.fromkeys([*equity_tokens, *vix_candidates]))
        sws.subscribe("test_stream_01", 3, [{"exchangeType": 1, "tokens": tokens}])
        logger.info(f"Subscribed to {tokens}. Note which token prints a ~10-20 VIX value.")

    def on_error(wsapp, error):
        logger.error(f"WebSocket Error: {error}")

    def on_close(wsapp, close_status_code=None, close_msg=None):
        logger.info(f"WebSocket closed. Code: {close_status_code}, Msg: {close_msg}")

    sws.on_open = on_open
    sws.on_data = on_data
    sws.on_error = on_error
    sws.on_close = on_close
    sws._on_close = on_close

    logger.info("4. Connecting WebSocket...")
    sws.connect()


if __name__ == "__main__":
    logger.info(f"Using Proxy: {settings.PROXY_URL} (USE_PROXY={settings.USE_PROXY})")
    test_angel_one_connection()

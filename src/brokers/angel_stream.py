"""
Angel One live ticks over SmartAPI WebSocket 2.0 - display only.

The Live Terminal's per-second ticks for Angel come from here. Orders,
candles and every trading decision keep using the REST calls in angel.py;
nothing in the agent's logic reads these ticks.

Why not SmartApi's own SmartWebSocketV2 class: it logs every message it
receives to logs/<date>/app.log (several lines a second per symbol, all
day), and its retry loop gives up after one attempt. The wire format is
small, so this module speaks it directly with websocket-client (already
installed with smartapi-python):

  connect  wss://smartapisocket.angelone.in/smart-stream
           headers Authorization (the login's jwt), x-api-key,
           x-client-code, x-feed-token
  send     {"correlationID", "action": 1 subscribe / 0 unsubscribe,
            "params": {"mode": 2 (QUOTE), "tokenList":
                       [{"exchangeType": 1 NSE_CM / 3 BSE_CM, "tokens": [...]}]}}
  receive  little-endian binary packets; prices are in paise
  heartbeat "ping" text every 10 s, the server answers "pong"
"""
from __future__ import annotations

import json
import logging
import struct
import threading
import time

logger = logging.getLogger(__name__)

ROOT_URI = "wss://smartapisocket.angelone.in/smart-stream"
EXCHANGE_TYPE = {"NSE": 1, "BSE": 3}
MODE_LTP, MODE_QUOTE = 1, 2
HEARTBEAT_S = 10
MAX_TOKENS = 1000            # Angel: up to 1000 tokens per WebSocket session
RETRY_START_S, RETRY_MAX_S = 5, 60


def parse_packet(data: bytes) -> dict | None:
    """One binary tick -> {token, exchange_type, mode, ts_ms, ltp, ...}
    with prices in rupees. None for anything that isn't a price packet."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 51:
        return None
    mode, ex = data[0], data[1]
    if mode not in (MODE_LTP, MODE_QUOTE, 3):
        return None
    token = bytes(data[2:27]).split(b"\x00", 1)[0].decode("ascii", "ignore")
    ts_ms, ltp = struct.unpack("<qq", data[35:51])
    out = {"token": token, "exchange_type": ex, "mode": mode, "ts_ms": ts_ms, "ltp": ltp / 100.0}
    if mode >= MODE_QUOTE and len(data) >= 123:
        _ltq, _atp, vol = struct.unpack("<qqq", data[51:75])
        o, h, l, c = struct.unpack("<qqqq", data[91:123])
        out.update(volume=vol, day_open=o / 100.0, day_high=h / 100.0, day_low=l / 100.0, prev_close=c / 100.0)
    return out


class AngelTicks:
    """Background WebSocket for a set of symbols. `quotes` holds the last
    tick per symbol: {price, ts_ms, at, volume?, day_high?, ...}."""

    def __init__(self, auth_token: str, api_key: str, client_code: str, feed_token: str,
                 ws_factory=None, uri: str = ROOT_URI):
        if not all([auth_token, api_key, client_code, feed_token]):
            raise ValueError("Angel live ticks need the login's jwt, feed token, api key and client code")
        self.headers = {
            "Authorization": auth_token if auth_token.startswith("Bearer ") else f"Bearer {auth_token}",
            "x-api-key": api_key, "x-client-code": client_code, "x-feed-token": feed_token}
        self.uri = uri
        self._factory = ws_factory
        self._lock = threading.Lock()
        self._want: dict[str, tuple[int, str]] = {}      # symbol -> (exchange type, token)
        self._by_token: dict[tuple[int, str], str] = {}
        self._sent: set[tuple[int, str]] = set()        # subscribed on the open socket
        self.quotes: dict[str, dict] = {}
        self.status = "stopped"
        self.error: str | None = None
        self._ws = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- symbols --------------------------------------------------------
    def set_symbols(self, ids: dict[str, tuple[int, str]]):
        """ids: symbol -> (exchange type, token). Subscribes new ones and
        unsubscribes dropped ones on the open socket."""
        ids = dict(list(ids.items())[:MAX_TOKENS])
        with self._lock:
            self._want = ids
            self._by_token = {(ex, tok): sym for sym, (ex, tok) in ids.items()}
            for sym in list(self.quotes):
                if sym not in ids:
                    self.quotes.pop(sym, None)
        self._sync()

    def _sync(self):
        ws = self._ws
        if ws is None or self.status != "connected":
            return
        with self._lock:
            want = set(self._by_token)
            add, drop = want - self._sent, self._sent - want
        try:
            if drop:
                ws.send(json.dumps(self._request(0, drop)))
            if add:
                ws.send(json.dumps(self._request(1, add)))
            with self._lock:
                self._sent = (self._sent - drop) | add
        except Exception as exc:  # noqa: BLE001
            logger.warning("Angel live ticks: subscription update failed: %s", exc)

    @staticmethod
    def _request(action: int, keys) -> dict:
        by_ex: dict[int, list[str]] = {}
        for ex, tok in sorted(keys):
            by_ex.setdefault(ex, []).append(tok)
        return {"correlationID": "kronoslive", "action": action,
                "params": {"mode": MODE_QUOTE,
                           "tokenList": [{"exchangeType": ex, "tokens": toks} for ex, toks in by_ex.items()]}}

    # ---- socket callbacks -------------------------------------------------
    def _on_open(self, ws):
        self.status, self.error = "connected", None
        with self._lock:
            self._sent = set()
        self._sync()
        threading.Thread(target=self._heartbeat, args=(ws,), name="angel-live-ping", daemon=True).start()
        logger.info("Angel live ticks connected (%d symbols)", len(self._want))

    def _heartbeat(self, ws):
        """Angel expects a text "ping" while the socket is open."""
        while not self._stop.wait(HEARTBEAT_S):
            if self._ws is not ws or self.status != "connected":
                return
            try:
                ws.send("ping")
            except Exception:  # noqa: BLE001
                return

    def _on_message(self, ws, message):
        if isinstance(message, str):
            return                                  # "pong"
        self.on_packet(message)

    def on_packet(self, data: bytes):
        tick = parse_packet(data)
        if tick is None:
            return
        sym = self._by_token.get((tick["exchange_type"], tick["token"]))
        if sym is None or not tick["ltp"]:
            return
        q = {"price": tick["ltp"], "ts_ms": tick["ts_ms"] or int(time.time() * 1000), "at": time.time()}
        for k in ("volume", "day_high", "day_low", "prev_close"):
            if k in tick:
                q[k] = tick[k]
        self.quotes[sym] = q

    def _on_error(self, ws, error):
        self.error = str(error)[:200]

    def _on_close(self, ws, *a):
        if self.status == "connected":
            logger.info("Angel live ticks disconnected")
        self.status = "disconnected"

    # ---- lifecycle --------------------------------------------------------
    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="angel-live-ticks", daemon=True)
        self._thread.start()

    def _make(self):
        if self._factory is not None:
            return self._factory(self)
        import websocket                       # websocket-client, installed with smartapi-python
        return websocket.WebSocketApp(
            self.uri, header=self.headers, on_open=self._on_open, on_message=self._on_message,
            on_error=self._on_error, on_close=self._on_close)

    def _run(self):
        wait = RETRY_START_S
        while not self._stop.is_set():
            self.status = "connecting"
            started = time.time()
            try:
                self._ws = self._make()
                self._ws.run_forever()
            except Exception as exc:  # noqa: BLE001
                self.error = str(exc)[:200]
            self._ws = None
            if self.status != "stopped":
                self.status = "disconnected"
            if self._stop.is_set():
                break
            if time.time() - started > 120:
                wait = RETRY_START_S                 # it ran a while: retry soon
            logger.info("Angel live ticks: reconnecting in %ss (%s)", wait, self.error or "closed")
            self._stop.wait(wait)
            wait = min(wait * 2, RETRY_MAX_S)

    def stop(self):
        self._stop.set()
        self.status = "stopped"
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def summary(self) -> dict:
        return {"status": self.status, "symbols": len(self._want), "error": self.error}

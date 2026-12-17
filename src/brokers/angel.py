"""
Angel One SmartAPI adapter (pip install smartapi-python pyotp) - EXPERIMENTAL.

Ported from moomoo-ensemble-agent/src/brokers/angel.py onto this agent's
BrokerClient interface, with NSE tick bands and 5-minute candles. Tested
against a fake SmartAPI client only - Angel has no paper account, so start
with a tiny quantity and watch the first trades.

.env:
    ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_MPIN, ANGEL_TOTP_SECRET
    ANGEL_PRODUCT=INTRADAY   INTRADAY = scalping (squared off by Angel One before the close). DELIVERY = holding.
    ANGEL_LIMIT_PCT=0.5      buffer for "marketable" limit orders - see below

Exchange rules for API orders (SEBI retail-algo framework, since 1 Apr 2026):
  * orders must come from the static IP registered in the SmartAPI dashboard
    (a home connection with a changing IP will have its orders rejected);
  * MARKET and IOC orders are not allowed for algos. So this adapter never
    sends one: a market entry or close becomes a LIMIT priced ANGEL_LIMIT_PCT
    beyond the last price (fills like a market order in normal conditions),
    and the stop is STOPLOSS_LIMIT with its limit the same % past the trigger.

Login is automatic: a TOTP code is generated from ANGEL_TOTP_SECRET each
time the agent connects, and the agent reconnects by itself after Angel ends
the session (around midnight).

Symbol tokens come from Angel's public scrip master, downloaded once a day
to data/angel_scrip_master.json (~40 MB). Equity symbols carry "-EQ"
(NSE.RELIANCE -> RELIANCE-EQ); the instrument's own tick is taken from it.

Exits: stop = STOPLOSS_LIMIT, target = LIMIT, both DAY orders re-armed by
the orchestrator at every session open. If Angel rejects the second sell
order for the same delivery shares, the software monitor enforces the
target instead. Order status is only available for today's orders.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections import deque
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd

from src.brokers.base import BrokerClient, BrokerError, Capabilities, split_symbol
from src.brokers.india import TIMEFRAME_BARS, fetch_chunked, history_window, round_to_instrument, to_frame
from src.market import round_to_tick

_SCRIP_LOCK = threading.Lock()

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIP_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
SCRIP_FILE = ROOT / "data" / "angel_scrip_master.json"
INTERVAL = {"MIN_1": "ONE_MINUTE", "MIN_3": "THREE_MINUTE", "MIN_5": "FIVE_MINUTE", "MIN_15": "FIFTEEN_MINUTE",
            "HOUR_1": "ONE_HOUR", "HOUR_4": "ONE_HOUR", "DAY": "ONE_DAY"}
MAX_DAYS = {"ONE_MINUTE": 30, "THREE_MINUTE": 60, "FIVE_MINUTE": 100, "FIFTEEN_MINUTE": 200, "ONE_HOUR": 400, "ONE_DAY": 2000}
ACTIVE = {"open", "trigger pending", "open pending", "modify pending", "validation pending",
          "after market order req received", "modify validation pending"}


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(f) else f


def _data(resp) -> object:
    """SmartAPI wraps results as {"status", "message", "data"}."""
    if isinstance(resp, dict):
        if resp.get("status") is False:
            raise BrokerError(f"Angel: {resp.get('message') or resp}")
        return resp.get("data")
    return resp


# Angel's candle API allows about 3 requests a second per account. Over that it
# answers with an empty body (the SDK then fails to parse it) or an "access
# rate" message, so candle requests are spaced out and retried.
CANDLE_MIN_INTERVAL = 1.0      # seconds between candle requests (Angel refuses bursts faster than ~1/s)
CANDLE_RETRIES = 3             # extra attempts after a rate-limit style failure
CANDLE_BACKOFF = 1.0           # first wait; doubles each retry


# ---- one pace for every Angel REST call in this process -------------------
# Angel limits each account, and once tripped refuses everything for a while
# ("Access denied because of exceeding access rate"). The dashboard fires many
# small calls at once on a refresh (chart candles, forecast, Risk Model, quotes,
# positions, account, alerts) through more than one client (Angel itself and
# Zerodha's data_source: angel), so pacing per client isn't enough: all calls
# here share one budget, and a throttle pauses them all briefly.
REST_MAX_PER_SEC = 3              # Angel REST calls per second, all clients in this process
THROTTLE_COOLDOWN = 3.0           # after Angel says "access rate", everyone waits this long
CANDLE_CACHE_SECONDS = 0.0        # the dashboard sets this; the agent never caches candles
FALLBACK_BARS = None              # dashboard only: (symbol, resolution, n) -> bars when Angel refuses history
PRIMARY_BARS = None               # dashboard only: asked before Angel; returns bars, or None when not in use
_pace_lock = threading.Lock()
_recent: deque = deque()
_cool_until = 0.0
_CANDLE_LOCK = threading.Lock()   # candle requests: one at a time, CANDLE_MIN_INTERVAL apart, all clients
_last_candle = [0.0]
_candle_cache: dict = {}
_candle_cache_lock = threading.Lock()
_candle_fetch_locks: dict = {}
# Candle circuit breaker: when Angel blocks candle history ("access rate")
# it stays blocked for minutes, and every further request can extend the
# block. After a refusal survives one short retry, candle requests stop for
# CANDLE_BLOCK_FIRST s (doubling on each block in a row, up to
# CANDLE_BLOCK_MAX) and fail at once with a clear message. A success resets
# it. Live ticks, quotes, positions and orders are unaffected.
CANDLE_BLOCK_FIRST = 60.0
CANDLE_BLOCK_MAX = 900.0
ACCESS_RATE_RETRIES = 1
_candle_block = {"until": 0.0, "next": CANDLE_BLOCK_FIRST, "wall_until": 0.0}


_IST = ZoneInfo("Asia/Kolkata")


def _bar_hold_seconds(resolution: str, now: float | None = None) -> float:
    """Dashboard: how long a candle download stays good - until the current
    candle closes (NSE bars start 09:15 IST), since history only changes
    then; the forming candle follows live ticks meanwhile. 0 = use
    CANDLE_CACHE_SECONDS."""
    minutes, group = TIMEFRAME_BARS.get(resolution, (None, 1))
    now = time.time() if now is None else now
    local = datetime.fromtimestamp(now, _IST)
    open_ = local.replace(hour=9, minute=15, second=0, microsecond=0)
    close = local.replace(hour=15, minute=30, second=0, microsecond=0)
    if local < open_:
        return (open_ - local).total_seconds() + 5
    if local >= close or minutes is None:
        return 1800.0                                    # after the close / daily candles
    period = minutes * group * 60
    elapsed = (local - open_).total_seconds()
    nxt = open_.timestamp() + (int(elapsed // period) + 1) * period
    return min(nxt, close.timestamp()) - now + 5


class CandlesBlocked(BrokerError):
    """Angel is refusing candle history for now (its rate limit)."""


def candle_block_status(now: float | None = None) -> dict:
    """{"blocked": bool, "until": wall-clock epoch or None} - for the dashboard."""
    now = time.monotonic() if now is None else now
    blocked = now < _candle_block["until"]
    return {"blocked": blocked, "until": _candle_block["wall_until"] if blocked else None}


NO_PACE = {"setAccessToken", "setRefreshToken", "setFeedToken", "setUserId", "setSessionExpiryHook",
           "getfeedToken", "getAccessToken", "getUserId", "getrefreshToken"}


def _pace() -> None:
    while True:
        with _pace_lock:
            now = time.monotonic()
            while _recent and now - _recent[0] >= 1.0:
                _recent.popleft()
            wait = _cool_until - now
            if wait <= 0 and len(_recent) < REST_MAX_PER_SEC:
                _recent.append(now)
                return
            if wait <= 0:
                wait = 1.0 - (now - _recent[0])
        time.sleep(min(max(wait, 0.02), 1.0))


def _note_throttle() -> None:
    global _cool_until
    with _pace_lock:
        _cool_until = max(_cool_until, time.monotonic() + THROTTLE_COOLDOWN)


class _PacedApi:
    """SmartConnect, with every API call taking its turn (_pace) and a
    rate-limit reply pausing all of this process's Angel calls briefly."""

    def __init__(self, api):
        self._api = api

    def __getattr__(self, name):
        attr = getattr(self._api, name)
        if name.startswith("_") or name in NO_PACE or not callable(attr):
            return attr

        def call(*args, **kwargs):
            _pace()
            try:
                return attr(*args, **kwargs)
            except Exception as exc:
                if "access rate" in str(exc).lower():
                    _note_throttle()
                raise
        return call


def _rate_limited(exc: BaseException) -> bool:
    text = str(exc).lower()
    return (isinstance(exc, ValueError)                    # JSONDecodeError: empty / non-JSON reply
            or "access rate" in text or "too many" in text or "rate limit" in text
            or "couldn't parse the json" in text or "expecting value" in text)


class AngelClient(BrokerClient):
    name = "angel"
    label = "Angel One"
    capabilities = Capabilities(
        paper_trading=False, stop_orders=True, gtc_orders=False, short_selling=False,
        market_scan=True, markets=("NSE", "BSE"), status="experimental",
        notes="No paper account - start with tiny size. TOTP login is automatic. "
              "Exits are DAY orders re-armed each session.",
    )

    def __init__(self, market: str | None = None, connect_timeout: float | None = None, api=None,
                 scrip: list | None = None):
        self.market = (market or os.environ.get("ANGEL_MARKET", "NSE")).upper()
        if self.market not in ("NSE", "BSE"):
            raise BrokerError(f"Angel market must be NSE or BSE, got {self.market!r}")
        self.sandbox = False
        self.product = os.environ.get("ANGEL_PRODUCT", "INTRADAY").upper()
        self.limit_pct = float(os.environ.get("ANGEL_LIMIT_PCT", "0.5"))
        self.account = os.environ.get("ANGEL_CLIENT_CODE", "")
        self._scrip: dict[str, dict] = {}
        self._scrip_day = None
        if scrip is not None:
            self._index_scrip(scrip)
        if api is None:
            try:
                import pyotp
                from SmartApi import SmartConnect
            except ImportError as exc:
                raise BrokerError("Angel needs: pip install smartapi-python pyotp") from exc
            need = ["ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_MPIN", "ANGEL_TOTP_SECRET"]
            missing = [k for k in need if not os.environ.get(k)]
            if missing:
                raise BrokerError(f"Angel credentials missing in .env: {', '.join(missing)}")
            api = _PacedApi(SmartConnect(api_key=os.environ["ANGEL_API_KEY"], timeout=int(connect_timeout or 20)))
            totp = pyotp.TOTP(os.environ["ANGEL_TOTP_SECRET"]).now()
            resp = api.generateSession(os.environ["ANGEL_CLIENT_CODE"], os.environ["ANGEL_MPIN"], totp)
            if not resp or not resp.get("status"):
                raise BrokerError(f"Angel login failed: {(resp or {}).get('message') or resp}")
        self.api = api
        self._candle_lock = threading.Lock()
        self._last_candle_at = 0.0

    # ---- symbols ----------------------------------------------------
    def _index_scrip(self, rows: list):
        # built aside and swapped in whole: the live-ticks thread reads it too
        self._scrip = {f"{r.get('exch_seg')}.{r.get('symbol')}": r for r in rows}
        self._scrip_day = datetime.now().date()

    def _load_scrip(self):
        if self._scrip and self._scrip_day == datetime.now().date():
            return
        with _SCRIP_LOCK:
            if self._scrip and self._scrip_day == datetime.now().date():
                return
            self._load_scrip_now()

    def _load_scrip_now(self):
        if not SCRIP_FILE.exists() or time.time() - SCRIP_FILE.stat().st_mtime > 86400:
            import requests
            SCRIP_FILE.parent.mkdir(parents=True, exist_ok=True)
            resp = requests.get(SCRIP_URL, timeout=120)
            resp.raise_for_status()
            SCRIP_FILE.write_text(resp.text)
        self._index_scrip(json.loads(SCRIP_FILE.read_text()))

    def _ids(self, symbol: str) -> tuple[str, str, str, float | None]:
        """canonical -> (exchange, tradingsymbol, token, tick)."""
        market, ticker = split_symbol(symbol, self.market)
        ex = market if market in ("NSE", "BSE") else self.market
        ts = ticker if (ticker.endswith("-EQ") or ex == "BSE") else f"{ticker}-EQ"
        self._load_scrip()
        row = self._scrip.get(f"{ex}.{ts}") or self._scrip.get(f"{ex}.{ticker}")
        if not row:
            close = sorted({k.split(".", 1)[1].removesuffix("-EQ") for k in self._scrip
                            if k.startswith(f"{ex}.{ticker.removesuffix('-EQ')}")}, key=len)[:4]
            hint = f" - did you mean {', '.join(f'{ex}.{c}' for c in close)}?" if close else ""
            raise BrokerError(f"Unknown Angel instrument {symbol}{hint}")
        tick = _num(row.get("tick_size"))
        return ex, row["symbol"], str(row["token"]), (tick / 100 if tick else None)   # paise -> rupees

    @staticmethod
    def _canonical(ex: str, ts: str) -> str:
        return f"{ex}.{ts.removesuffix('-EQ')}"

    def _normalize_symbol(self, symbol: str) -> str:
        return self._ids(symbol)[1]

    def _round(self, price: float, symbol: str, mode: str = "nearest") -> float:
        try:
            tick = self._ids(symbol)[3]
        except Exception:  # noqa: BLE001
            tick = None
        return round_to_instrument(price, tick, self.market, mode)

    def _beyond(self, side: str, price: float, symbol: str) -> float:
        """A limit ANGEL_LIMIT_PCT past `price` in the trade's direction,
        rounded further that way - fills like a market order would."""
        k = self.limit_pct / 100
        if side == "BUY":
            return self._round(price * (1 + k), symbol, "up")
        return self._round(price * (1 - k), symbol, "down")

    def round_price(self, price: float) -> float:
        return round_to_tick(price, self.market)

    @property
    def exit_time_in_force(self) -> str:
        return "DAY"

    def ping(self) -> tuple[bool, str]:
        try:
            _data(self.api.rmsLimit())
            return True, "connected"
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)[:200]

    # ---- option chain (ANALYSIS ONLY - src/options_view.py; never traded) ----
    def _index_row(self, name: str) -> dict | None:
        self._load_scrip()
        for r in self._scrip.values():
            if r.get("instrumenttype") == "AMXIDX" and r.get("exch_seg") == "NSE" and str(r.get("name")).upper() == name:
                return r
        return None

    def _underlying(self, name: str) -> tuple[str, str, str]:
        """(exchange, token, label) of the stock or index the options are on."""
        row = self._index_row(name) if name in self.INDEX_UNDERLYINGS else None
        if row:
            return "NSE", str(row["token"]), row["symbol"]
        ex, ts, token, _ = self._ids(f"NSE.{name}")
        return ex, token, ts

    def _full_quotes(self, exchange: str, tokens: list[str]) -> dict[str, dict]:
        out = {}
        for i in range(0, len(tokens), 50):                      # FULL mode: 50 tokens per call
            got = _data(self.api.getMarketData("FULL", {exchange: tokens[i:i + 50]})) or {}
            for q in got.get("fetched") or []:
                out[str(q.get("symbolToken"))] = q
            if i + 50 < len(tokens):
                time.sleep(0.35)
        return out

    @staticmethod
    def _side(q: dict | None) -> dict:
        q = q or {}
        depth = q.get("depth") or {}
        bid = _num(((depth.get("buy") or [{}])[0] or {}).get("price"))
        ask = _num(((depth.get("sell") or [{}])[0] or {}).get("price"))
        return {"ltp": _num(q.get("ltp")), "close": _num(q.get("close")), "oi": _num(q.get("opnInterest")),
                "bid": bid, "ask": ask, "volume": _num(q.get("tradeVolume"))}

    def option_expiries(self, underlying: str) -> list:
        name = str(underlying).upper().split(".")[-1].split(":")[-1].removesuffix("-EQ")
        self._load_scrip()
        days = {r.get("expiry") for r in self._scrip.values() if r.get("exch_seg") == "NFO"
                and str(r.get("name")).upper() == name and r.get("instrumenttype") in ("OPTIDX", "OPTSTK")}
        out = sorted(datetime.strptime(d, "%d%b%Y").date() for d in days if d)
        return [d for d in out if d >= datetime.now().date()]

    def get_option_chain(self, underlying: str, expiry=None, span: int = 15) -> dict:
        """The `span` strikes either side of the spot for one expiry (nearest
        if none given), with OI, last price, previous close and best bid/ask
        per call and put. Two or three quote calls."""
        name = str(underlying).upper().split(".")[-1].split(":")[-1].removesuffix("-EQ")
        expiries = self.option_expiries(name)
        if not expiries:
            raise BrokerError(f"No NSE options for {name}")
        exp = expiry if expiry in expiries else expiries[0]
        uex, utoken, ulabel = self._underlying(name)
        uq = self._full_quotes(uex, [utoken]).get(utoken) or {}
        spot = _num(uq.get("ltp"))
        if not spot:
            raise BrokerError(f"No Angel price for {name}")
        tag = exp.strftime("%d%b%Y").upper()
        contracts: dict[float, dict[str, str]] = {}
        for r in self._scrip.values():
            if (r.get("exch_seg") == "NFO" and str(r.get("name")).upper() == name and r.get("expiry") == tag
                    and r.get("instrumenttype") in ("OPTIDX", "OPTSTK")):
                kind = str(r["symbol"])[-2:]
                if kind in ("CE", "PE"):
                    contracts.setdefault(_num(r["strike"]) / 100, {})[kind] = str(r["token"])   # strike is x100
        strikes = sorted(contracts)
        i = min(range(len(strikes)), key=lambda j: abs(strikes[j] - spot))
        near = strikes[max(0, i - span): i + span + 1]
        tokens = [t for k in near for t in contracts[k].values()]
        quotes = self._full_quotes("NFO", tokens)
        chain = [{"strike": k, **{kind.lower(): self._side(quotes.get(tok)) for kind, tok in contracts[k].items()}}
                 for k in near]
        return {"underlying": name, "spot": spot, "prev_close": _num(uq.get("close")), "expiry": exp,
                "expiries": expiries, "chain": chain, "daily_symbol": ("NSE", utoken, ulabel)}

    def get_futures_quotes(self, symbols: list[str]) -> dict[str, dict]:
        """Near-month stock futures for the given symbols (ANALYSIS ONLY):
        {symbol as given: {ltp, close, oi, expiry}}. Symbols without futures
        are left out. One quote call per 50 contracts."""
        self._load_scrip()
        want = {str(s).upper().split(".")[-1].split(":")[-1].removesuffix("-EQ"): s for s in symbols}
        today = datetime.now().date()
        best: dict[str, tuple] = {}
        for r in self._scrip.values():
            if r.get("exch_seg") != "NFO" or r.get("instrumenttype") != "FUTSTK":
                continue
            name = str(r.get("name")).upper()
            if name not in want:
                continue
            try:
                exp = datetime.strptime(str(r.get("expiry")), "%d%b%Y").date()
            except ValueError:
                continue
            if exp >= today and (name not in best or exp < best[name][0]):
                best[name] = (exp, str(r["token"]))
        quotes = self._full_quotes("NFO", [tok for _, tok in best.values()]) if best else {}
        out = {}
        for name, (exp, tok) in best.items():
            q = quotes.get(tok)
            if q:
                out[want[name]] = {"ltp": _num(q.get("ltp")), "close": _num(q.get("close")),
                                   "oi": _num(q.get("opnInterest")), "expiry": exp}
        return out

    def get_underlying_daily(self, underlying: str, n: int = 80) -> pd.DataFrame:
        """Daily candles of the stock or index (indices by their index token)."""
        name = str(underlying).upper().split(".")[-1].split(":")[-1].removesuffix("-EQ")
        if name not in self.INDEX_UNDERLYINGS:
            return self.get_historical_bars(f"NSE.{name}", "DAY", n)
        ex, token, label = self._underlying(name)
        end = datetime.now()
        start = end - history_window("DAY", n)
        rows = fetch_chunked(lambda a, b: self._candles({
            "exchange": ex, "symboltoken": token, "interval": INTERVAL["DAY"],
            "fromdate": a.strftime("%Y-%m-%d %H:%M"), "todate": b.strftime("%Y-%m-%d %H:%M")}),
            start, end, MAX_DAYS[INTERVAL["DAY"]], pause=0)
        return to_frame([tuple(r[:6]) for r in rows], "DAY", n, f"NSE.{name}")

    # ---- live ticks (display only: the Live Terminal) -------------------
    def start_live_ticks(self, symbols: list[str]) -> str | None:
        """Stream these symbols over Angel's WebSocket for the Live
        Terminal. None when streaming, else why not. Trading never reads it."""
        ids = {}
        for s in symbols:
            try:
                ex, _ts, token, _ = self._ids(str(s).replace(":", "."))
            except BrokerError:
                continue
            from src.brokers.angel_stream import EXCHANGE_TYPE
            if ex in EXCHANGE_TYPE:
                ids[self._canonical(ex, _ts)] = (EXCHANGE_TYPE[ex], token)
        ticks = getattr(self, "_ticks", None)
        if ticks is None:
            from src.brokers.angel_stream import AngelTicks
            feed = self.api.getfeedToken() if hasattr(self.api, "getfeedToken") else getattr(self.api, "feed_token", None)
            try:
                ticks = AngelTicks(getattr(self.api, "access_token", None) or "",
                                   os.environ.get("ANGEL_API_KEY", ""), self.account, feed or "")
            except ValueError as exc:
                return str(exc)
            self._ticks = ticks
        ticks.set_symbols(ids)
        ticks.start()
        return None

    def stop_live_ticks(self):
        ticks = getattr(self, "_ticks", None)
        if ticks is not None:
            ticks.stop()
            self._ticks = None

    def live_quotes(self) -> dict:
        ticks = getattr(self, "_ticks", None)
        return dict(ticks.quotes) if ticks is not None else {}

    def live_status(self) -> dict:
        ticks = getattr(self, "_ticks", None)
        return ticks.summary() if ticks is not None else {"status": "stopped"}

    def close(self):
        self.stop_live_ticks()

    # ---- market data ------------------------------------------------
    def get_historical_bars(self, symbol: str, resolution: str, num_points: int) -> pd.DataFrame:
        ex, ts, token, _ = self._ids(symbol)
        if CANDLE_CACHE_SECONDS > 0:
            return self._shared_bars(ex, ts, token, resolution, int(num_points))
        return self._fetch_bars(ex, ts, token, resolution, num_points)

    def _shared_bars(self, ex: str, ts: str, token: str, resolution: str, n: int) -> pd.DataFrame:
        """Dashboard only. One download per symbol and timeframe serves every
        size asked within CANDLE_CACHE_SECONDS - the chart's 400 candles also
        answer the forecast's 101 - and a request arriving while that
        download runs waits for it instead of sending a second one."""
        key = (id(self.api), ex, token, resolution)

        def cached():
            hit = _candle_cache.get(key)
            if hit and hit[3] >= n and time.monotonic() < hit[4]:
                out = self._with_ticks(hit[1].tail(n).copy(), ex, ts, resolution)
                out.attrs.update(hit[1].attrs)
                return out
            return None
        with _candle_cache_lock:
            got = cached()
            if got is not None:
                return got
            lock = _candle_fetch_locks.setdefault(key, threading.Lock())
        with lock:                                     # one download per symbol + timeframe at a time
            with _candle_cache_lock:
                got = cached()                         # it may have arrived while we waited
                if got is not None:
                    return got
                prev = _candle_cache.get(key)
            want = max(n, prev[3] if prev and time.monotonic() < prev[4] else 0)
            df = None
            if PRIMARY_BARS is not None:           # e.g. a running OpenAlgo on the same Angel key
                try:
                    df = PRIMARY_BARS(self._canonical(ex, ts), resolution, want)
                except Exception as exc:  # noqa: BLE001 - Angel directly, then Yahoo
                    logger.info("Chart history source failed for %s %s (%s) - asking Angel directly",
                                ts, resolution, exc)
                    df = None
            if df is not None:
                df.attrs["source"] = df.attrs.get("source") or "openalgo"
            else:
                try:
                    df = self._fetch_bars(ex, ts, token, resolution, want)
                    df.attrs["source"] = "angel"
                except Exception as exc:  # noqa: BLE001
                    if FALLBACK_BARS is None or not (isinstance(exc, CandlesBlocked) or _rate_limited(exc)):
                        raise
                    try:
                        df = FALLBACK_BARS(self._canonical(ex, ts), resolution, want)
                    except Exception as fb:  # noqa: BLE001
                        raise CandlesBlocked(f"{exc} (Yahoo fallback failed too: {fb})") from exc
                    df.attrs["source"] = "yahoo"
                    df.attrs["note"] = str(exc).split(" - ")[0]
                    logger.info("Angel refused candles for %s %s - drawing them from Yahoo", ts, resolution)
            hold = max(CANDLE_CACHE_SECONDS, _bar_hold_seconds(resolution))
            with _candle_cache_lock:
                if len(_candle_cache) > 200:
                    _candle_cache.clear()
                    _candle_fetch_locks.clear()
                # holding the api keeps its id unique while cached
                _candle_cache[key] = (time.monotonic(), df, self.api, want, time.monotonic() + hold)
            out = self._with_ticks(df.tail(n).copy(), ex, ts, resolution)
            out.attrs.update(df.attrs)
            return out

    def _with_ticks(self, df: pd.DataFrame, ex: str, ts: str, resolution: str) -> pd.DataFrame:
        """Dashboard: move the forming candle with the latest live tick (or
        start the next one), so cached history still looks live."""
        if df.empty:
            return df
        q = (self.live_quotes() or {}).get(self._canonical(ex, ts))
        minutes, group = TIMEFRAME_BARS.get(resolution, (None, 1))
        if not q or not q.get("price") or not q.get("ts_ms") or minutes is None:
            return df
        price, tick = float(q["price"]), int(q["ts_ms"])
        period = minutes * group * 60_000
        last_t = int(df["time"].iloc[-1])
        if tick < last_t:
            return df
        df = df.reset_index(drop=True)
        if tick < last_t + period:                                  # inside the last candle
            i = df.index[-1]
            df.loc[i, "close"] = price
            df.loc[i, "high"] = max(float(df.loc[i, "high"]), price)
            df.loc[i, "low"] = min(float(df.loc[i, "low"]), price)
        else:                                                       # a new candle has started
            start = last_t + ((tick - last_t) // period) * period
            row = {c: df[c].iloc[-1] for c in df.columns}
            row.update(time=start, open=price, high=price, low=price, close=price, volume=0.0)
            df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
        return df

    def _fetch_bars(self, ex: str, ts: str, token: str, resolution: str, num_points: int) -> pd.DataFrame:
        interval = INTERVAL[resolution]
        end = datetime.now()
        start = end - history_window(resolution, num_points)

        def fetch(a, b):
            return self._candles({
                "exchange": ex, "symboltoken": token, "interval": interval,
                "fromdate": a.strftime("%Y-%m-%d %H:%M"), "todate": b.strftime("%Y-%m-%d %H:%M"),
            })
        rows = fetch_chunked(fetch, start, end, MAX_DAYS[interval], pause=0)   # _candles paces itself
        return to_frame([tuple(r[:6]) for r in rows], resolution, num_points, self._canonical(ex, ts))

    def _candles(self, params: dict) -> list:
        """One candle request, spaced from the previous one (all threads
        share the account's limit) and retried when Angel throttles it."""
        wait = CANDLE_BACKOFF
        refusals = 0
        for attempt in range(CANDLE_RETRIES + 1):
            with _CANDLE_LOCK:
                now = time.monotonic()
                if now < _candle_block["until"]:
                    left = _candle_block["until"] - now
                    raise CandlesBlocked(
                        f"Angel is refusing candle history right now (its rate limit) - trying again in "
                        f"{left / 60:.0f} min ({time.strftime('%H:%M', time.localtime(_candle_block['wall_until']))}). "
                        "Live ticks, quotes and orders still work.")
                gap = CANDLE_MIN_INTERVAL - (now - _last_candle[0])
                if gap > 0:
                    time.sleep(gap)
                try:
                    rows = _data(self.api.getCandleData(params)) or []
                    _candle_block["next"] = CANDLE_BLOCK_FIRST          # healthy again
                    return rows
                except Exception as exc:  # noqa: BLE001
                    access_rate = "access rate" in str(exc).lower()
                    if access_rate:
                        _note_throttle()
                        refusals += 1
                        if refusals > ACCESS_RATE_RETRIES:              # still refused: stop knocking for a while
                            pause = _candle_block["next"]
                            _candle_block.update(until=time.monotonic() + pause, wall_until=time.time() + pause,
                                                 next=min(pause * 2, CANDLE_BLOCK_MAX))
                            logger.warning("Angel keeps refusing candle history (access rate) - pausing candle "
                                           "requests for %.0f s", pause)
                            raise CandlesBlocked(
                                f"Angel is refusing candle history right now (its rate limit) - paused for "
                                f"{pause / 60:.0f} min. Live ticks, quotes and orders still work.") from exc
                    if attempt == CANDLE_RETRIES or not _rate_limited(exc):
                        raise
                    logger.info("Angel throttled a candle request (%s) - retry %d/%d in %.0fs",
                                str(exc)[:80], attempt + 1, CANDLE_RETRIES, wait)
                finally:
                    _last_candle[0] = time.monotonic()
            time.sleep(wait)
            wait *= 2
        return []

    def get_current_price(self, symbol: str) -> float:
        ex, ts, token, _ = self._ids(symbol)
        price = _num((_data(self.api.ltpData(ex, ts, token)) or {}).get("ltp"))
        if not price:
            raise BrokerError(f"No Angel price for {symbol}")
        return price

    def get_snapshots(self, symbols: list[str]) -> pd.DataFrame:
        ids = {}
        for s in symbols:
            try:
                ex, ts, token, _ = self._ids(s)
                ids.setdefault(ex, {})[token] = self._canonical(ex, ts)
            except BrokerError:
                continue
        rows = []
        for ex, tokens in ids.items():
            toks = list(tokens)
            for i in range(0, len(toks), 50):            # getMarketData: 50 tokens per call
                data = _data(self.api.getMarketData("FULL", {ex: toks[i:i + 50]})) or {}
                for q in data.get("fetched", []) or []:
                    rows.append({"code": tokens.get(str(q.get("symbolToken")), q.get("tradingSymbol")),
                                 "last_price": _num(q.get("ltp")), "volume": _num(q.get("tradeVolume")),
                                 "prev_close_price": _num(q.get("close")), "open_price": _num(q.get("open")),
                                 "high_price": _num(q.get("high")), "low_price": _num(q.get("low"))})
                time.sleep(0.35)
        return pd.DataFrame(rows, columns=["code", "last_price", "volume", "prev_close_price",
                                           "open_price", "high_price", "low_price"])

    # Index futures, not stocks - left out of the F&O stock list.
    INDEX_UNDERLYINGS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"}
    MARKET_LISTS = ("fno",)

    @staticmethod
    def _real_stock(name: str) -> bool:
        """NSE lists dummy test instruments (011NSETEST, ...) among the futures."""
        return bool(name) and "NSETEST" not in name

    def get_market_list(self, source: str, count: int = 0) -> list[str]:
        """fno: every stock with futures on NSE (about 200, the most liquid),
        from the instrument list this adapter already downloads. `count` is
        ignored - the list isn't ranked."""
        if source != "fno":
            raise ValueError(f"unknown market list {source!r} (Angel One has: fno)")
        self._load_scrip()
        names = {str(r.get("name") or "").upper() for r in self._scrip.values()
                 if r.get("exch_seg") == "NFO" and r.get("instrumenttype") == "FUTSTK"}
        out = []
        for n in sorted(names - self.INDEX_UNDERLYINGS):
            if self._real_stock(n) and f"NSE.{n}-EQ" in self._scrip:
                out.append(f"NSE.{n}")
        return out

    def list_market_symbols(self) -> list[str]:
        self._load_scrip()
        return [self._canonical(r["exch_seg"], r["symbol"]) for r in self._scrip.values()
                if r.get("exch_seg") == self.market and str(r.get("symbol", "")).endswith("-EQ")]

    # ---- account ----------------------------------------------------
    def get_open_positions(self) -> list[dict]:
        out = []
        for p in _data(self.api.position()) or []:
            q = int(float(p.get("netqty") or 0))
            if q:
                out.append({"symbol": self._canonical(p["exchange"], p["tradingsymbol"]),
                            "name": p.get("symbolname") or p.get("tradingsymbol"), "quantity": q,
                            "average_cost": _num(p.get("avgnetprice") or p.get("netprice")),
                            "market_price": _num(p.get("ltp")),
                            "unrealized_pnl": _num(p.get("unrealised") or p.get("pnl")), "currency": "INR"})
        holding = _data(self.api.holding()) or []
        if isinstance(holding, dict):          # newer API: {"holdings": [...], "totalholding": {...}}
            holding = holding.get("holdings") or []
        for h in holding:
            q = int(float(h.get("quantity") or 0)) + int(float(h.get("t1quantity") or 0))
            if q:
                out.append({"symbol": self._canonical(h["exchange"], h["tradingsymbol"]),
                            "name": h.get("tradingsymbol"), "quantity": q,
                            "average_cost": _num(h.get("averageprice")), "market_price": _num(h.get("ltp")),
                            "unrealized_pnl": _num(h.get("profitandloss")), "currency": "INR"})
        return out

    def _order_record(self, o: dict) -> dict:
        st = str(o.get("status", "")).lower()
        return {"id": str(o["orderid"]), "symbol": self._canonical(o["exchange"], o["tradingsymbol"]),
                "action": o.get("transactiontype"), "order_type": o.get("ordertype"),
                "quantity": int(float(o.get("quantity") or 0)), "filled": int(float(o.get("filledshares") or 0)),
                "limit_price": _num(o.get("price")) or None, "stop_price": _num(o.get("triggerprice")) or None,
                "status": st, "time_in_force": o.get("duration"), "order_time": o.get("updatetime"),
                "variety": o.get("variety"), "avg_fill_price": _num(o.get("averageprice")) or None}

    def _book(self) -> list[dict]:
        return [self._order_record(o) for o in (_data(self.api.orderBook()) or [])]

    def get_open_orders(self) -> list[dict]:
        return [o for o in self._book() if o["status"] in ACTIVE]

    def get_account_summary(self) -> dict:
        d = _data(self.api.rmsLimit()) or {}
        return {"currency": "INR", "total_assets": _num(d.get("net")), "cash": _num(d.get("availablecash")),
                "market_val": _num(d.get("utiliseddebits")), "power": _num(d.get("net"))}

    def get_order_state(self, order_id) -> dict:
        for o in self._book():
            if o["id"] == str(order_id):
                return {"status": o["status"], "active": o["status"] in ACTIVE, "quantity": o["quantity"],
                        "filled": o["filled"], "avg_fill_price": o["avg_fill_price"]}
        # The order book holds today's orders only: an older DAY order has expired.
        return {"status": "expired", "active": False, "quantity": 0, "filled": 0, "avg_fill_price": None}

    # ---- orders -----------------------------------------------------
    def _place(self, params: dict) -> str:
        resp = self.api.placeOrder(params)
        oid = resp if isinstance(resp, str) else ((resp or {}).get("data") or {}).get("orderid")
        if not oid:
            raise BrokerError(f"Angel placeOrder failed: {resp}")
        return str(oid)

    def _base(self, symbol, side, quantity) -> dict:
        ex, ts, token, _ = self._ids(symbol)
        return {"variety": "NORMAL", "tradingsymbol": ts, "symboltoken": token, "transactiontype": side,
                "exchange": ex, "producttype": self.product, "duration": "DAY", "quantity": str(int(quantity))}

    def create_entry(self, symbol, direction, quantity, entry_limit_price=None, currency=None) -> str:
        logger.info("Angel %s entry: %s qty=%s limit=%s", direction, symbol, quantity, entry_limit_price)
        p = self._base(symbol, direction, quantity)
        if entry_limit_price is not None:
            price = self._round(entry_limit_price, symbol)
        else:   # no MARKET orders for algos: marketable limit instead
            price = self._beyond(direction, self.get_current_price(symbol), symbol)
        p.update(ordertype="LIMIT", price=str(price))
        return self._place(p)

    def place_stop_order(self, symbol, closing_direction, quantity, stop_price, currency=None) -> str:
        p = self._base(symbol, closing_direction, quantity)
        trigger = self._round(stop_price, symbol)
        p.update(variety="STOPLOSS", ordertype="STOPLOSS_LIMIT", triggerprice=str(trigger),
                 price=str(self._beyond(closing_direction, trigger, symbol)))
        return self._place(p)

    def place_target_order(self, symbol, closing_direction, quantity, limit_price, currency=None) -> str:
        p = self._base(symbol, closing_direction, quantity)
        p.update(ordertype="LIMIT", price=str(self._round(limit_price, symbol)))
        return self._place(p)

    def _find(self, order_id) -> dict:
        for o in self._book():
            if o["id"] == str(order_id):
                return o
        raise BrokerError(f"Angel order {order_id} not found")

    def modify_stop_order(self, order_id, new_stop_price: float):
        o = self._find(order_id)
        ex, ts, token, _ = self._ids(o["symbol"])
        trigger = self._round(new_stop_price, o["symbol"])
        _data(self.api.modifyOrder({
            "variety": "STOPLOSS", "orderid": str(order_id), "ordertype": "STOPLOSS_LIMIT",
            "producttype": self.product, "duration": "DAY",
            "price": str(self._beyond(o["action"], trigger, o["symbol"])),
            "triggerprice": str(trigger), "quantity": str(o["quantity"]),
            "tradingsymbol": ts, "symboltoken": token, "exchange": ex}))

    def cancel_order(self, order_id):
        o = self._find(order_id)
        return _data(self.api.cancelOrder(str(order_id), o.get("variety") or
                                          ("STOPLOSS" if o.get("stop_price") else "NORMAL")))

    def close_position(self, symbol, direction, quantity, currency=None) -> str:
        logger.info("Angel %s close (marketable limit): %s qty=%s", direction, symbol, quantity)
        p = self._base(symbol, direction, quantity)
        p.update(ordertype="LIMIT", price=str(self._beyond(direction, self.get_current_price(symbol), symbol)))
        return self._place(p)

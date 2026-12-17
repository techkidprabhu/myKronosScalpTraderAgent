"""Chart history from a running OpenAlgo (https://github.com/marketcalls/openalgo).

Dashboard only, display only. When OpenAlgo is logged in to Angel with the same
Angel API key as this agent, every candle request counts against one Angel
allowance. Asking OpenAlgo for candles makes it the only caller of Angel's
candle API: one queue at ~3 a second with its own retries, so the chart keeps
loading instead of being refused for "access rate".

Turned on in .env (nothing changes until you do):

    OPENALGO_CHART_HISTORY=true
    OPENALGO_URL=http://127.0.0.1:5000        # default
    OPENALGO_API_KEY=...                      # OpenAlgo > API Key page

Request: POST {OPENALGO_URL}/api/v1/history
    {"apikey", "symbol", "exchange", "interval", "start_date", "end_date"}
Reply:   {"status": "success", "data": [{"timestamp": <UTC seconds>, "open", "high",
          "low", "close", "volume", "oi"}, ...]}

The agent never uses this: its trading path keeps its own broker data.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

from src.brokers.india import history_window, to_frame

log = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:5000"
TIMEOUT = 20                     # OpenAlgo may queue a request behind others for a few seconds
DOWN_PAUSE = 30                  # after OpenAlgo can't be reached, skip it this long (Angel directly meanwhile)
# Our timeframes -> OpenAlgo intervals. HOUR_4 is built from 1h bars by to_frame (4 per group, from 09:15).
INTERVAL = {"MIN_1": "1m", "MIN_3": "3m", "MIN_5": "5m", "MIN_15": "15m",
            "HOUR_1": "1h", "HOUR_4": "1h", "DAY": "D"}
EXCHANGES = {"NSE", "BSE", "NFO", "BFO", "MCX", "CDS", "BCD", "NCDEX"}


class OpenAlgoError(Exception):
    """OpenAlgo couldn't give candles; the message says why."""


_down_until = 0.0
_down_lock = threading.Lock()
_session = None


def enabled() -> bool:
    return (os.getenv("OPENALGO_CHART_HISTORY", "").strip().lower() in ("1", "true", "yes", "on")
            and bool(os.getenv("OPENALGO_API_KEY", "").strip()))


def base_url() -> str:
    return (os.getenv("OPENALGO_URL", "").strip() or DEFAULT_URL).rstrip("/")


def split(symbol: str) -> tuple[str, str]:
    """'NSE.HDFCBANK' -> ('NSE', 'HDFCBANK')."""
    ex, _, sym = str(symbol).partition(".")
    if not sym or ex.upper() not in EXCHANGES:
        raise OpenAlgoError(f"OpenAlgo charts cover NSE/BSE symbols, not {symbol}")
    return ex.upper(), sym.upper()


def _http():
    global _session
    if _session is None:
        _session = requests.Session()        # keep-alive: one connection to OpenAlgo
    return _session


def get_bars(symbol: str, resolution: str, num_points: int, session=None) -> pd.DataFrame:
    """The broker's bar DataFrame (time ms UTC, open, high, low, close, volume, symbol)."""
    global _down_until
    if resolution not in INTERVAL:
        raise OpenAlgoError(f"OpenAlgo has no {resolution} candles")
    with _down_lock:
        if time.monotonic() < _down_until:
            raise OpenAlgoError("OpenAlgo wasn't reachable a moment ago - trying Angel directly")
    exchange, sym = split(symbol)
    key = os.getenv("OPENALGO_API_KEY", "").strip()
    if not key:
        raise OpenAlgoError("OPENALGO_API_KEY is not set in .env")
    end = datetime.now(timezone.utc) + timedelta(hours=6)          # today in IST, whatever the host clock
    start = end - history_window(resolution, num_points)
    body = {"apikey": key, "symbol": sym, "exchange": exchange, "interval": INTERVAL[resolution],
            "start_date": start.strftime("%Y-%m-%d"), "end_date": end.strftime("%Y-%m-%d")}
    http = session or _http()
    try:
        r = http.post(f"{base_url()}/api/v1/history", json=body, timeout=TIMEOUT)
    except requests.exceptions.ConnectionError as exc:
        with _down_lock:
            _down_until = time.monotonic() + DOWN_PAUSE
        raise OpenAlgoError(f"OpenAlgo isn't running at {base_url()} ({exc.__class__.__name__})") from exc
    except requests.exceptions.Timeout as exc:
        raise OpenAlgoError(f"OpenAlgo took over {TIMEOUT}s for {symbol}") from exc
    try:
        data = r.json()
    except ValueError as exc:
        raise OpenAlgoError(f"OpenAlgo answered HTTP {r.status_code} without JSON") from exc
    if r.status_code == 403 or (isinstance(data, dict) and "api key" in str(data.get("message", "")).lower()):
        raise OpenAlgoError("OpenAlgo refused the API key - check OPENALGO_API_KEY in .env")
    if r.status_code != 200 or not isinstance(data, dict) or data.get("status") != "success":
        msg = data.get("message") if isinstance(data, dict) else None
        raise OpenAlgoError(f"OpenAlgo couldn't get {symbol} {resolution}: {msg or f'HTTP {r.status_code}'}")
    rows = []
    for c in data.get("data") or []:
        try:
            rows.append((datetime.fromtimestamp(int(c["timestamp"]), timezone.utc), float(c["open"]),
                         float(c["high"]), float(c["low"]), float(c["close"]), float(c.get("volume") or 0)))
        except (KeyError, TypeError, ValueError):
            continue
    if not rows:
        raise OpenAlgoError(f"OpenAlgo returned no candles for {symbol} {resolution}")
    return to_frame(rows, resolution, num_points, f"{exchange}.{sym}")

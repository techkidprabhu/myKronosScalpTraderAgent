"""
NSE / BSE candles from Yahoo Finance - a DISPLAY fallback for the dashboard.

Angel One's candle-history endpoint often refuses requests ("Access denied
because of exceeding access rate"), even far below its published limits.
When it does, the dashboard draws NSE charts (and the Kronos forecast shown
on them) from Yahoo's chart endpoint instead: SYMBOL.NS / SYMBOL.BO, which
Yahoo lists as real-time for NSE. Angel's live ticks still move the forming
candle. The trading agent never uses this - Yahoo says its data is for
information, not trading - only the dashboard turns it on.

Yahoo has 1, 5, 15, 60 minute and daily candles: 3-minute candles are built
from 1-minute ones and 4-hour ones from hourly, both from 09:15 IST like the
broker's. 1-minute history goes back about a week, 5/15-minute about 60
days, hourly about two years.
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

from src.brokers.india import IST, TIMEFRAME_BARS, history_window, to_frame

log = logging.getLogger(__name__)

logger = logging.getLogger(__name__)

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
HOSTS = ("query1", "query2")                 # Yahoo's two chart servers; the second often answers when the first won't
COOKIE_URL = "https://fc.yahoo.com"          # sets Yahoo's A3 cookie (the reply itself is a 404 - that's normal)
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/126.0 Safari/537.36"}
TIMEOUT = 10
_session = None
LIMITED_PAUSE = 600              # after Yahoo answers 429 everywhere, don't ask again for 10 minutes
_limited_until = 0.0


def _shared_session():
    """One requests session for the dashboard, so Yahoo's cookie is kept between charts."""
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update(HEADERS)
    return _session


def _get_cookie(http) -> None:
    try:
        http.get(COOKIE_URL, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
    except Exception as exc:  # noqa: BLE001 - the chart call below reports what matters
        log.debug("Yahoo cookie request failed: %s", exc)


def _what_came_back(r) -> str:
    body = " ".join(str(getattr(r, "text", "") or "").split())[:80]
    return f"HTTP {getattr(r, 'status_code', '?')}" + (f" '{body}'" if body else " with an empty reply")
# resolution -> (yahoo interval, minutes to build from it, max days Yahoo serves)
PLAN = {"MIN_1": ("1m", 1, 7), "MIN_3": ("1m", 3, 7), "MIN_5": ("5m", 5, 59), "MIN_15": ("15m", 15, 59),
        "HOUR_1": ("60m", 60, 729), "HOUR_4": ("60m", 60, 729), "DAY": ("1d", None, 3650)}
SUFFIX = {"NSE": ".NS", "BSE": ".BO"}


class YahooError(Exception):
    pass


def ticker(symbol: str) -> str:
    """'NSE.ASKAUTOLTD' -> 'ASKAUTOLTD.NS'."""
    ex, _, name = str(symbol).upper().partition(".")
    if ex not in SUFFIX or not name:
        raise YahooError(f"Yahoo fallback is for NSE/BSE symbols, not {symbol}")
    return name.removesuffix("-EQ") + SUFFIX[ex]


def _bucket_rows(rows: list, minutes: int) -> list:
    """Group 1-minute rows into `minutes` candles from 09:15 IST each day."""
    out: dict = {}
    for ts, o, h, l, c, v in rows:
        local = ts.astimezone(_IST)
        start = local.replace(hour=9, minute=15, second=0, microsecond=0)
        k = int((local - start).total_seconds() // (minutes * 60))
        if k < 0:
            continue
        key = start.timestamp() + k * minutes * 60
        if key not in out:
            out[key] = [datetime.fromtimestamp(key, timezone.utc), o, h, l, c, v]
        else:
            b = out[key]
            b[2], b[3], b[4], b[5] = max(b[2], h), min(b[3], l), c, b[5] + v
    return [tuple(out[k]) for k in sorted(out)]


try:
    from zoneinfo import ZoneInfo
    _IST = ZoneInfo(IST)
except Exception:  # pragma: no cover
    _IST = timezone.utc


def get_bars(symbol: str, resolution: str, num_points: int, session=None) -> pd.DataFrame:
    """The broker's bar DataFrame (time ms UTC, open, high, low, close, volume, symbol)."""
    if resolution not in PLAN:
        raise YahooError(f"no Yahoo candles for {resolution}")
    interval, build, max_days = PLAN[resolution]
    days = min(max_days, max(2, math.ceil(history_window(resolution, num_points).days)))
    rng = f"{days}d" if days < 365 else f"{math.ceil(days / 365)}y"
    params = {"interval": interval, "range": rng, "includePrePost": "false"}
    global _limited_until
    if time.monotonic() < _limited_until:
        until = datetime.now() + timedelta(seconds=_limited_until - time.monotonic())
        raise YahooError(f"Yahoo is limiting this computer's requests - not asking again until {until:%H:%M}")
    http = session or _shared_session()
    data, problems = None, []
    # query1, then Yahoo's cookie + query1 again, then query2: scripts without Yahoo's cookie are often
    # turned away with a plain-text "Too Many Requests" that a browser never sees.
    for i, host in enumerate((HOSTS[0], HOSTS[0], HOSTS[1])):
        if i == 1:
            _get_cookie(http)
        url = URL.format(ticker=ticker(symbol)).replace("query1", host, 1)
        try:
            r = http.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{host}: {exc}")
            continue
        try:
            data = r.json()
        except ValueError:
            problems.append(f"{host}: {_what_came_back(r)}")
            continue
        if isinstance(data, dict) and "chart" in data:
            break
        problems.append(f"{host}: {_what_came_back(r)}")
        data = None
    if data is None:
        if problems and all("HTTP 429" in p for p in problems):   # Yahoo is limiting us: leave it alone
            _limited_until = time.monotonic() + LIMITED_PAUSE
        raise YahooError(f"Yahoo didn't answer for {symbol} ({'; '.join(problems)})")
    res = ((data or {}).get("chart") or {}).get("result") or []
    if not res:
        err = ((data or {}).get("chart") or {}).get("error") or {}
        raise YahooError(f"Yahoo has no candles for {ticker(symbol)}: {err.get('description') or 'empty reply'}")
    res = res[0]
    stamps = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    rows = []
    for i, t in enumerate(stamps):
        o, h, l, c = (q.get(k, [None] * len(stamps))[i] for k in ("open", "high", "low", "close"))
        v = (q.get("volume") or [0] * len(stamps))[i] or 0
        if None in (o, h, l, c):
            continue
        rows.append((datetime.fromtimestamp(int(t), timezone.utc), float(o), float(h), float(l), float(c), float(v)))
    if build:                     # snap every point to its candle from 09:15 IST: builds 3-minute candles
        rows = _bucket_rows(rows, build)   # from 1-minute ones and folds Yahoo's trailing "last trade" point in
    if not rows:
        raise YahooError(f"Yahoo returned no candles for {ticker(symbol)}")
    return to_frame(rows, resolution, num_points, str(symbol).upper())

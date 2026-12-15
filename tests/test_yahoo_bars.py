"""Yahoo .NS candles - the dashboard's display fallback when Angel refuses
candle history. Offline: a recorded-shape Yahoo reply (checked live on the
iMac: ASKAUTOLTD.NS, 15m, starts 03:45 UTC = 09:15 IST, plus a trailing
last-trade point)."""
from datetime import datetime, timezone

import pandas as pd
import pytest

from src import yahoo_bars as yb


def ts(h, m, s=0, day=15):
    return int(datetime(2026, 12, day, h, m, s, tzinfo=timezone.utc).timestamp())


class Reply:
    def __init__(self, data, status=200, text=""):
        self.data, self.status_code, self.text = data, status, text

    def json(self):
        if self.data is None:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self.data


class Session:
    def __init__(self, data):
        self.data, self.asked = data, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.asked.append((url, dict(params or {})))
        return Reply(self.data)


def chart(stamps, closes, gran="15m"):
    return {"chart": {"error": None, "result": [{
        "meta": {"symbol": "ASKAUTOLTD.NS", "exchangeTimezoneName": "Asia/Kolkata", "dataGranularity": gran},
        "timestamp": stamps,
        "indicators": {"quote": [{"open": closes, "high": [c + 1 for c in closes], "low": [c - 1 for c in closes],
                                  "close": closes, "volume": [100] * len(closes)}]}}]}}


def test_ticker_mapping():
    assert yb.ticker("NSE.ASKAUTOLTD") == "ASKAUTOLTD.NS" and yb.ticker("BSE.RELIANCE") == "RELIANCE.BO"
    with pytest.raises(yb.YahooError):
        yb.ticker("US.AAPL")


def test_15m_candles_and_the_trailing_point_folds_in():
    stamps = [ts(3, 45), ts(4, 0), ts(9, 45), ts(9, 57, 59)]               # last = Yahoo's "last trade" point
    s = Session(chart(stamps, [630.0, 631.0, 636.6, 637.15]))
    df = yb.get_bars("NSE.ASKAUTOLTD", "MIN_15", 10, session=s)
    url, params = s.asked[0]
    assert url.endswith("/ASKAUTOLTD.NS") and params["interval"] == "15m"
    assert len(df) == 3                                                    # 15:27:59 joined the 15:15 candle
    assert int(df["time"].iloc[-1]) == ts(9, 45) * 1000 and df["close"].iloc[-1] == 637.15
    assert df["high"].iloc[-1] == 638.15 and df["symbol"].iloc[0] == "NSE.ASKAUTOLTD"


def test_3m_candles_are_built_from_1m():
    stamps = [ts(3, 45) + 60 * i for i in range(7)]                         # 09:15 .. 09:21
    s = Session(chart(stamps, [100.0 + i for i in range(7)], "1m"))
    df = yb.get_bars("NSE.ASKAUTOLTD", "MIN_3", 10, session=s)
    assert s.asked[0][1]["interval"] == "1m"
    assert list(df["time"] // 1000) == [ts(3, 45), ts(3, 48), ts(3, 51)]
    assert list(df["open"]) == [100, 103, 106] and list(df["close"]) == [102, 105, 106]
    assert list(df["volume"]) == [300, 300, 100]


def test_errors_are_clear():
    with pytest.raises(yb.YahooError, match="No data found"):
        yb.get_bars("NSE.NOPE", "MIN_15", 5, session=Session(
            {"chart": {"result": None, "error": {"code": "Not Found", "description": "No data found"}}}))

    class Down:
        def get(self, *a, **k):
            raise OSError("network down")
    with pytest.raises(yb.YahooError, match="didn't answer.*network down"):
        yb.get_bars("NSE.ITC", "MIN_15", 5, session=Down())


class Picky:
    """Yahoo turning a script away until it has the cookie (what the iMac saw)."""
    def __init__(self, good, cookie_fixes=True):
        self.good, self.cookie_fixes, self.cookie, self.asked = good, cookie_fixes, False, []

    def get(self, url, params=None, headers=None, timeout=None, **kw):
        self.asked.append(url)
        if url == yb.COOKIE_URL:
            self.cookie = self.cookie_fixes
            return Reply(None, 404, "")
        if self.cookie:
            return Reply(self.good)
        return Reply(None, 429, "Too Many Requests")


def test_gets_yahoos_cookie_and_tries_again():
    s = Picky(chart([ts(3, 45)], [630.0]))
    df = yb.get_bars("NSE.ASKAUTOLTD", "MIN_15", 5, session=s)
    assert len(df) == 1 and s.asked[1] == yb.COOKIE_URL and "query1" in s.asked[2]


def test_tries_the_second_server_and_says_what_came_back():
    s = Picky(chart([ts(3, 45)], [630.0]), cookie_fixes=False)
    with pytest.raises(yb.YahooError) as e:
        yb.get_bars("NSE.ASKAUTOLTD", "MIN_15", 5, session=s)
    assert "query2" in s.asked[-1]
    assert "HTTP 429 'Too Many Requests'" in str(e.value)


def test_angel_falls_back_to_yahoo_for_the_dashboard(monkeypatch):
    import src.brokers.angel as mod
    from src.brokers.angel import AngelClient
    from tests.test_india_brokers import SCRIP, FakeSmart
    monkeypatch.setattr(mod, "CANDLE_CACHE_SECONDS", 15.0)
    monkeypatch.setattr(mod, "_candle_cache", {})
    monkeypatch.setattr(mod, "_candle_fetch_locks", {})
    monkeypatch.setattr(mod, "CANDLE_MIN_INTERVAL", 0)
    monkeypatch.setattr(mod, "_candle_block", {"until": 0.0, "next": mod.CANDLE_BLOCK_FIRST, "wall_until": 0.0})
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    asked = []

    def yahoo(symbol, resolution, n):
        asked.append((symbol, resolution, n))
        return pd.DataFrame({"time": [1, 2], "open": [1.0, 2.0], "high": [1.0, 2.0], "low": [1.0, 2.0],
                             "close": [1.0, 2.0], "volume": [0.0, 0.0], "symbol": symbol})
    monkeypatch.setattr(mod, "FALLBACK_BARS", yahoo)
    api = FakeSmart()

    def refused(params):
        raise Exception("Couldn't parse the JSON response received from the server: "
                        "b'Access denied because of exceeding access rate'")
    api.getCandleData = refused
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    df = a.get_historical_bars("NSE.RELIANCE", "MIN_15", 2)
    assert df.attrs["source"] == "yahoo" and asked == [("NSE.RELIANCE", "MIN_15", 2)]
    assert a.get_historical_bars("NSE.RELIANCE", "MIN_15", 2).attrs["source"] == "yahoo"   # cached, no new ask
    assert len(asked) == 1
    monkeypatch.setattr(mod, "FALLBACK_BARS", None)                     # the agent: no fallback, the error stands
    monkeypatch.setattr(mod, "_candle_cache", {})
    with pytest.raises(mod.CandlesBlocked):
        a.get_historical_bars("NSE.ITC", "MIN_15", 2)

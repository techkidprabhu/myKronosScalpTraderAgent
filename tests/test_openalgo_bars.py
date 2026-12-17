"""Chart history from a running OpenAlgo (dashboard only, off unless .env turns it on)."""
from datetime import datetime, timezone

import pandas as pd
import pytest
import requests

from src import openalgo_bars as oa
from src import yahoo_bars as yb


def ts(h, m, day=17):
    return int(datetime(2026, 12, day, h, m, tzinfo=timezone.utc).timestamp())


class Reply:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        if self.data is None:
            raise ValueError("not json")
        return self.data


class Session:
    def __init__(self, reply=None, raise_exc=None):
        self.reply, self.raise_exc, self.sent = reply, raise_exc, []

    def post(self, url, json=None, timeout=None):
        self.sent.append((url, json))
        if self.raise_exc:
            raise self.raise_exc
        return self.reply


def candles(stamps, start=100.0):
    return {"status": "success", "data": [
        {"timestamp": t, "open": start + i, "high": start + i + 1, "low": start + i - 1, "close": start + i + 0.5,
         "volume": 1000, "oi": 0} for i, t in enumerate(stamps)]}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("OPENALGO_CHART_HISTORY", "true")
    monkeypatch.setenv("OPENALGO_API_KEY", "test-key")
    monkeypatch.delenv("OPENALGO_URL", raising=False)
    monkeypatch.setattr(oa, "_down_until", 0.0)


def test_off_unless_turned_on_with_a_key(monkeypatch):
    assert oa.enabled()
    monkeypatch.setenv("OPENALGO_CHART_HISTORY", "false")
    assert not oa.enabled()
    monkeypatch.setenv("OPENALGO_CHART_HISTORY", "true")
    monkeypatch.setenv("OPENALGO_API_KEY", "")
    assert not oa.enabled()


def test_asks_openalgo_history_and_builds_the_frame():
    s = Session(Reply(candles([ts(3, 45), ts(4, 0), ts(4, 15)])))
    df = oa.get_bars("NSE.HDFCBANK", "MIN_15", 3, session=s)
    url, body = s.sent[0]
    assert url == "http://127.0.0.1:5000/api/v1/history"
    assert body["symbol"] == "HDFCBANK" and body["exchange"] == "NSE" and body["interval"] == "15m"
    assert body["apikey"] == "test-key" and body["start_date"] <= body["end_date"]
    assert list(df["time"] // 1000) == [ts(3, 45), ts(4, 0), ts(4, 15)]
    assert df["close"].iloc[-1] == 102.5 and df["symbol"].iloc[0] == "NSE.HDFCBANK"


def test_four_hour_bars_are_built_from_one_hour():
    stamps = [ts(3, 45) + 3600 * i for i in range(6)]           # 09:15 .. 14:15 IST
    df = oa.get_bars("NSE.ITC", "HOUR_4", 5, session=Session(Reply(candles(stamps))))
    assert len(df) == 2 and int(df["time"].iloc[0] // 1000) == ts(3, 45)
    assert df["open"].iloc[0] == 100 and df["close"].iloc[0] == 103.5


def test_custom_url(monkeypatch):
    monkeypatch.setenv("OPENALGO_URL", "http://192.168.1.5:5000/")
    s = Session(Reply(candles([ts(3, 45)])))
    oa.get_bars("NSE.ITC", "MIN_5", 1, session=s)
    assert s.sent[0][0] == "http://192.168.1.5:5000/api/v1/history"


def test_clear_errors():
    with pytest.raises(oa.OpenAlgoError, match="NSE/BSE"):
        oa.get_bars("US.AAPL", "MIN_5", 5, session=Session(Reply(candles([]))))
    with pytest.raises(oa.OpenAlgoError, match="API key"):
        oa.get_bars("NSE.ITC", "MIN_5", 5, session=Session(Reply({"status": "error", "message": "Invalid openalgo apikey"}, 403)))
    with pytest.raises(oa.OpenAlgoError, match="no candles"):
        oa.get_bars("NSE.ITC", "MIN_5", 5, session=Session(Reply({"status": "success", "data": []})))
    with pytest.raises(oa.OpenAlgoError, match="Symbol not found"):
        oa.get_bars("NSE.NOPE", "MIN_5", 5, session=Session(Reply({"status": "error", "message": "Symbol not found"}, 400)))


def test_openalgo_down_is_skipped_for_a_while():
    s = Session(raise_exc=requests.exceptions.ConnectionError("refused"))
    with pytest.raises(oa.OpenAlgoError, match="isn't running"):
        oa.get_bars("NSE.ITC", "MIN_5", 5, session=s)
    with pytest.raises(oa.OpenAlgoError, match="wasn't reachable"):
        oa.get_bars("NSE.ITC", "MIN_5", 5, session=s)
    assert len(s.sent) == 1


def _angel(monkeypatch):
    import src.brokers.angel as mod
    from src.brokers.angel import AngelClient
    from tests.test_india_brokers import SCRIP, FakeSmart
    monkeypatch.setattr(mod, "_candle_cache", {})
    monkeypatch.setattr(mod, "_candle_fetch_locks", {})
    monkeypatch.setattr(mod, "CANDLE_MIN_INTERVAL", 0)
    monkeypatch.setattr(mod, "CANDLE_CACHE_SECONDS", 15.0)            # the dashboard's shared-candle path
    monkeypatch.setattr(mod, "_candle_block", {"until": 0.0, "next": mod.CANDLE_BLOCK_FIRST, "wall_until": 0.0})
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod, "FALLBACK_BARS", None)
    api = FakeSmart()
    calls = []
    real = api.getCandleData
    api.getCandleData = lambda p: (calls.append(p), real(p))[1]
    return mod, AngelClient(market="NSE", api=api, scrip=SCRIP), calls


def frame(symbol):
    return pd.DataFrame({"time": [1, 2], "open": [1.0, 2.0], "high": [1.0, 2.0], "low": [1.0, 2.0],
                         "close": [1.0, 2.0], "volume": [0.0, 0.0], "symbol": symbol})


def test_dashboard_asks_openalgo_before_angel(monkeypatch):
    mod, a, angel_calls = _angel(monkeypatch)
    asked = []
    monkeypatch.setattr(mod, "PRIMARY_BARS", lambda s, r, n: (asked.append((s, r, n)), frame(s))[1])
    df = a.get_historical_bars("NSE.RELIANCE", "MIN_15", 2)
    assert df.attrs["source"] == "openalgo" and asked == [("NSE.RELIANCE", "MIN_15", 2)] and angel_calls == []


def test_angel_directly_when_openalgo_fails_or_is_off(monkeypatch):
    mod, a, angel_calls = _angel(monkeypatch)

    def down(s, r, n):
        raise oa.OpenAlgoError("OpenAlgo isn't running")
    monkeypatch.setattr(mod, "PRIMARY_BARS", down)
    assert a.get_historical_bars("NSE.RELIANCE", "MIN_15", 2).attrs["source"] == "angel" and angel_calls
    monkeypatch.setattr(mod, "_candle_cache", {})
    monkeypatch.setattr(mod, "PRIMARY_BARS", lambda s, r, n: None)          # .env leaves it off
    assert a.get_historical_bars("NSE.ITC", "MIN_15", 2).attrs["source"] == "angel"


def test_dashboard_wires_openalgo_only_when_turned_on(monkeypatch):
    import dashboard.app as dash
    import src.brokers.angel as mod
    assert mod.PRIMARY_BARS is dash._openalgo_history
    monkeypatch.setenv("OPENALGO_CHART_HISTORY", "false")
    assert dash._openalgo_history("NSE.ITC", "MIN_5", 10) is None


def test_yahoo_rests_after_429_everywhere(monkeypatch):
    monkeypatch.setattr(yb, "_limited_until", 0.0)

    class Limited:
        asked = 0

        def get(self, *a, **k):
            Limited.asked += 1

            class R:
                status_code, text = 429, "Too Many Requests"

                def json(self):
                    raise ValueError
            return R()
    with pytest.raises(yb.YahooError, match="429"):
        yb.get_bars("NSE.ITC", "MIN_15", 5, session=Limited())
    first = Limited.asked
    with pytest.raises(yb.YahooError, match="not asking again until"):
        yb.get_bars("NSE.ITC", "MIN_15", 5, session=Limited())
    assert Limited.asked == first

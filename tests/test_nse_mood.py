"""NSE F&O reads in the scalp loop (analysis only): the index option-mood direction
filter and the futures OI buildup screener column. Offline fakes throughout."""
from datetime import date, datetime, timedelta

import pandas as pd
import pytest
import yaml

from src import nse_mood
from src import options_view as ov
from src.brokers.angel import AngelClient
from src.brokers.zerodha import ZerodhaClient
from tests.test_india_brokers import SCRIP, FakeKite, FakeSmart
from tests.test_options_view import chain, uptrend


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(nse_mood, "STORE_PATH", tmp_path / "oi.db")
    monkeypatch.setattr(nse_mood, "_store", None)
    monkeypatch.setattr(nse_mood, "_mood", {})


def test_settings_default_off_and_yaml_bools():
    assert nse_mood.settings({}) == {"direction_filter": "off", "filter_underlying": "NIFTY",
                                     "filter_mood": 0.25, "futures_oi": False}
    raw = yaml.safe_load("options_view:\n  direction_filter: on\n  futures_oi: true\n  filter_underlying: banknifty\n")
    s = nse_mood.settings(raw)
    assert s["direction_filter"] == "on" and s["futures_oi"] and s["filter_underlying"] == "BANKNIFTY"
    assert nse_mood.settings({"options_view": {"direction_filter": "maybe"}})["direction_filter"] == "off"


def test_direction_check():
    bear = {"underlying": "NIFTY", "mood": -0.4, "mood_label": "Bearish"}
    assert nse_mood.direction_check(bear, "BUY")[0] is False
    assert "no longs" in nse_mood.direction_check(bear, "BUY")[1]
    assert nse_mood.direction_check(bear, "SELL") == (True, None)
    assert nse_mood.direction_check({"mood": 0.3, "mood_label": "Bullish"}, "SELL")[0] is False
    assert nse_mood.direction_check({"mood": 0.3}, "SELL", threshold=0.6) == (True, None)
    assert nse_mood.direction_check(None, "BUY") == (True, None)               # unreadable: let it through


class ChainBroker:
    def __init__(self, fail=False, spot=25800, put_wall=25500, call_wall=26200, closes=None, prev=None):
        self.n, self.fail = 0, fail
        self.spot, self.walls, self.closes = spot, (put_wall, call_wall), closes or uptrend()
        self.prev = prev or spot * 0.996

    def get_option_chain(self, underlying, expiry=None, span=15):
        self.n += 1
        if self.fail:
            raise RuntimeError("no session")
        return {"underlying": underlying, "spot": self.spot, "prev_close": self.prev,
                "expiry": date.today() + timedelta(days=6), "expiries": [], "chain": chain(self.spot, 0.14, *self.walls)}

    def get_underlying_daily(self, underlying, n=80):
        idx = pd.date_range(end=pd.Timestamp.now().normalize() - pd.Timedelta(days=1), periods=len(self.closes))
        return pd.DataFrame({"close": self.closes}, index=idx)


def test_index_read_is_cached_and_fails_open():
    b = ChainBroker()
    r = nse_mood.index_read(b, "NIFTY", now=1000)
    assert r["mood"] > 0 and r["support"] == 25500 and b.n == 1
    assert nse_mood.index_read(b, "NIFTY", now=1200) is r and b.n == 1           # within 5 minutes
    nse_mood.index_read(b, "NIFTY", now=1400)
    assert b.n == 2
    bad = ChainBroker(fail=True)
    assert nse_mood.index_read(bad, "BANKNIFTY", now=1000) is None
    assert nse_mood.index_read(object(), "FINNIFTY") is None                     # broker without options


def test_futures_buildup_day_over_day(tmp_path):
    st = ov.OISnapshots(tmp_path / "f.db")

    class B:
        q = {}

        def get_futures_quotes(self, symbols):
            return {s: v for s, v in self.q.items() if s in symbols}
    b, exp = B(), date(2026, 12, 29)
    b.q = {"NSE.RELIANCE": {"ltp": 1300, "close": 1290, "oi": 1_000_000, "expiry": exp},
           "NSE.SBIN": {"ltp": 800, "close": 810, "oi": 500_000, "expiry": exp}}
    d1 = nse_mood.futures_buildup(b, ["NSE.RELIANCE", "NSE.SBIN", "NSE.NOFUT"], "2026-12-11", st)
    assert set(d1) == {"NSE.RELIANCE", "NSE.SBIN"}
    assert d1["NSE.RELIANCE"]["fut_buildup"] is None and d1["NSE.RELIANCE"]["fut_oi_chg_pct"] is None
    b.q = {"NSE.RELIANCE": {"ltp": 1320, "close": 1300, "oi": 1_100_000, "expiry": exp},     # up, OI up
           "NSE.SBIN": {"ltp": 790, "close": 800, "oi": 450_000, "expiry": exp}}            # down, OI down
    d2 = nse_mood.futures_buildup(b, ["NSE.RELIANCE", "NSE.SBIN"], "2026-12-14", st)
    assert d2["NSE.RELIANCE"] == {"fut_oi": 1_100_000, "fut_oi_chg_pct": 10.0, "fut_chg_pct": 1.54,
                                  "fut_buildup": "Long buildup", "fut_bias": "up"}
    assert d2["NSE.SBIN"]["fut_buildup"] == "Long unwinding" and d2["NSE.SBIN"]["fut_bias"] == "down"
    assert nse_mood.futures_buildup(object(), ["NSE.SBIN"]) == {}


# ---------------------------------------------------------------- broker readers
def test_angel_futures_quotes(monkeypatch):
    monkeypatch.setattr("src.brokers.angel.time.sleep", lambda s: None)
    today = date.today()
    rows = list(SCRIP)
    for i, d in enumerate((today + timedelta(days=17), today + timedelta(days=45), today - timedelta(days=10))):
        rows.append({"token": f"9{i}", "symbol": f"SBIN{d:%d%b%y}FUT".upper(), "name": "SBIN", "exch_seg": "NFO",
                     "instrumenttype": "FUTSTK", "expiry": d.strftime("%d%b%Y").upper(), "strike": "-1"})
    api = FakeSmart()
    asked = []

    def market(mode, toks):
        (ex, tokens), = toks.items()
        asked.append((ex, tokens))
        return {"status": True, "data": {"fetched": [{"symbolToken": t, "ltp": 812, "close": 805, "opnInterest": 4.2e7}
                                                     for t in tokens]}}
    api.getMarketData = market
    a = AngelClient(market="NSE", api=api, scrip=rows)
    got = a.get_futures_quotes(["NSE.SBIN", "NSE.TCS"])
    assert got == {"NSE.SBIN": {"ltp": 812, "close": 805, "oi": 4.2e7, "expiry": today + timedelta(days=17)}}
    assert asked == [("NFO", ["90"])]                                           # nearest live month only


def test_zerodha_futures_quotes():
    k = FakeKite()
    today = date.today()
    k.instruments = lambda ex: [
        {"name": "RELIANCE", "instrument_type": "FUT", "expiry": today + timedelta(days=40), "tradingsymbol": "RELIANCE27JANFUT"},
        {"name": "RELIANCE", "instrument_type": "FUT", "expiry": today + timedelta(days=12), "tradingsymbol": "RELIANCE26DECFUT"},
        {"name": "RELIANCE", "instrument_type": "CE", "expiry": today + timedelta(days=12), "tradingsymbol": "RELIANCE26DEC1300CE"},
    ] if ex == "NFO" else []
    k.quote = lambda keys: {key: {"last_price": 1333, "oi": 9e6, "ohlc": {"close": 1320}} for key in keys}
    z = ZerodhaClient(market="NSE", kite=k)
    got = z.get_futures_quotes(["NSE.RELIANCE"])
    assert got == {"NSE.RELIANCE": {"ltp": 1333, "close": 1320, "oi": 9e6, "expiry": today + timedelta(days=12)}}


# ---------------------------------------------------------------- screener column
def test_screener_adds_futures_column(monkeypatch):
    from tests.test_cpr_screen import FakeBroker, falling, rising
    from src.screener import Screener

    class FB(FakeBroker):
        def get_futures_quotes(self, symbols):
            return {"UP": {"ltp": 101, "close": 100, "oi": 5000, "expiry": date(2026, 12, 29)}}
    cfg = {"timeframe": "MIN_3", "lookback_bars": 30, "risk": {},
           "screener": {"candidate_symbols": ["UP", "DOWN"], "top_n": 2, "min_avg_volume": 0},
           "options_view": {"futures_oi": True}}
    s = Screener(FB({"UP": rising(), "DOWN": falling()}), cfg)
    s.run()
    rep = s.last_report
    assert rep["futures_oi"] is True
    up = next(c for c in rep["candidates"] if c["symbol"] == "UP")
    down = next(c for c in rep["candidates"] if c["symbol"] == "DOWN")
    assert up["fut_oi"] == 5000 and up["fut_chg_pct"] == 1.0 and "fut_oi" not in down
    off = Screener(FB({"UP": rising(), "DOWN": falling()}), {**cfg, "options_view": {}})
    off.run()
    assert off.last_report["futures_oi"] is False and all("fut_oi" not in c for c in off.last_report["candidates"])


# ---------------------------------------------------------------- the order path
def test_agent_blocks_a_long_when_the_index_reads_bearish(tmp_path, market_open):
    from tests.test_orchestrator import FakeBroker as OB, engulfing_bars, make_worker

    class Broker(OB, ChainBroker):
        def __init__(self):
            OB.__init__(self)
            ChainBroker.__init__(self, spot=26150, put_wall=25100, call_wall=26200, prev=26450,
                                 closes=[28000 - 22 * i for i in range(80)])       # downtrend, down 1.1% today
    for mode, entries in (("on", []), ("log", ["entry"]), ("off", ["entry"])):
        sub = tmp_path / mode
        sub.mkdir()
        nse_mood._mood.clear()
        broker = Broker()
        broker.bars = engulfing_bars()                     # a bullish engulfing BUY that Kronos confirms
        worker, audit, _ = make_worker(sub, broker)
        worker.global_cfg["options_view"] = {"direction_filter": mode}
        worker.poll_once()
        assert broker.kinds() == entries, mode
        if mode == "on":
            row = audit.conn.execute("SELECT action, kronos_confirmed, risk_reason FROM decisions").fetchone()
            assert row[0] == "rejected" and row[1] == 1 and "no longs" in row[2]
        if mode == "off":
            assert broker.n == 0                           # never read when off


def test_agent_ignores_the_filter_on_brokers_without_options(tmp_path, market_open):
    from tests.test_orchestrator import FakeBroker as OB, engulfing_bars, make_worker
    broker = OB()
    broker.bars = engulfing_bars()
    worker, _, _ = make_worker(tmp_path, broker)
    worker.global_cfg["options_view"] = {"direction_filter": "on"}
    worker.poll_once()
    assert broker.kinds() == ["entry"]


from tests.test_orchestrator import market_open  # noqa: E402,F401  (fixture)

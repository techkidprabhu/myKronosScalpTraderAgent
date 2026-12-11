"""NSE screening ideas from Market Lab: the F&O stock list from the broker's
instrument file, move since the open against a normal day's range, and
sector strength. All off by default."""
import json
import time

import pandas as pd
import pytest

from src import momentum
from src.brokers.angel import AngelClient
from src.brokers.zerodha import ZerodhaClient
from src.nse_sectors import SectorMap, parse_csv, sector_of
from tests.test_india_brokers import SCRIP, FakeKite, FakeSmart

FNO_SCRIP = SCRIP + [
    {"token": "50001", "symbol": "RELIANCE26DECFUT", "name": "RELIANCE", "exch_seg": "NFO", "instrumenttype": "FUTSTK"},
    {"token": "50002", "symbol": "ITC26DECFUT", "name": "ITC", "exch_seg": "NFO", "instrumenttype": "FUTSTK"},
    {"token": "50003", "symbol": "NIFTY26DECFUT", "name": "NIFTY", "exch_seg": "NFO", "instrumenttype": "FUTIDX"},
    {"token": "50004", "symbol": "BANKNIFTY26DECFUT", "name": "BANKNIFTY", "exch_seg": "NFO", "instrumenttype": "FUTSTK"},
    {"token": "50005", "symbol": "NOEQ26DECFUT", "name": "NOEQ", "exch_seg": "NFO", "instrumenttype": "FUTSTK"},
    {"token": "50007", "symbol": "011NSETEST26DECFUT", "name": "011NSETEST", "exch_seg": "NFO", "instrumenttype": "FUTSTK"},
    {"token": "011", "symbol": "011NSETEST-EQ", "exch_seg": "NSE"},
    {"token": "50008", "symbol": "360ONE26DECFUT", "name": "360ONE", "exch_seg": "NFO", "instrumenttype": "FUTSTK"},
    {"token": "360", "symbol": "360ONE-EQ", "exch_seg": "NSE"},
    {"token": "50006", "symbol": "RELIANCE26DEC1400CE", "name": "RELIANCE", "exch_seg": "NFO", "instrumenttype": "OPTSTK"},
]


# ---------------------------------------------------------------- 1. the F&O list

def test_angel_fno_list_from_the_scrip_master():
    a = AngelClient(market="NSE", api=FakeSmart(), scrip=FNO_SCRIP)
    assert a.get_market_list("fno", 30) == ["NSE.360ONE", "NSE.ITC", "NSE.RELIANCE"]     # no index, no test symbol, no stock without an NSE equity
    with pytest.raises(ValueError):
        a.get_market_list("top_gainers")


def test_zerodha_fno_list_from_the_instrument_dump():
    k = FakeKite()
    nse = [{"tradingsymbol": "RELIANCE", "instrument_type": "EQ", "segment": "NSE"},
           {"tradingsymbol": "ITC", "instrument_type": "EQ", "segment": "NSE"}]
    nfo = [{"tradingsymbol": "RELIANCE25DECFUT", "name": "RELIANCE", "segment": "NFO-FUT"},
           {"tradingsymbol": "NIFTY25DECFUT", "name": "NIFTY", "segment": "NFO-FUT"},
           {"tradingsymbol": "ITC25DEC400CE", "name": "ITC", "segment": "NFO-OPT"}]
    k.instruments = lambda ex: nfo if ex == "NFO" else nse
    assert ZerodhaClient(market="NSE", kite=k).get_market_list("fno") == ["NSE.RELIANCE"]


def test_quotes_carry_the_days_open_high_low():
    api = FakeSmart()
    api.getMarketData = lambda mode, toks: {"status": True, "data": {"fetched": [
        {"symbolToken": t, "ltp": 1410, "open": 1400, "high": 1415, "low": 1398, "close": 1395, "tradeVolume": 5}
        for t in list(toks.values())[0]]}}
    df = AngelClient(market="NSE", api=api, scrip=SCRIP).get_snapshots(["NSE.RELIANCE"])
    assert df.iloc[0][["open_price", "high_price", "low_price", "prev_close_price"]].tolist() == [1400, 1415, 1398, 1395]
    k = FakeKite()
    k.quote = lambda keys: {key: {"last_price": 1410, "volume": 9, "ohlc": {"open": 1400, "high": 1415, "low": 1398, "close": 1395}}
                            for key in keys}
    z = ZerodhaClient(market="NSE", kite=k).get_snapshots(["NSE.RELIANCE"])
    assert z.iloc[0]["open_price"] == 1400 and z.iloc[0]["low_price"] == 1398


# ---------------------------------------------------------------- 2. move since open vs normal range

def daily(n=25, rng_pct=2.0, last=(102, 99, 100)):
    idx = pd.date_range("2026-11-01", periods=n, freq="B")
    rows = [[100, 100 + rng_pct / 2, 100 - rng_pct / 2, 100]] * (n - 1) + [[100, *last]]
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def test_normal_range_and_reading():
    normal, prev = momentum.normal_range_pct(daily(), 20)
    assert normal == pytest.approx((19 * 2.0 + 3.0) / 20) and prev == {"pdh": 102, "pdl": 99, "pdc": 100}
    r = momentum.reading({"last_price": 101, "open_price": 100, "high_price": 102.5, "low_price": 99.5,
                          "prev_close_price": 100}, 2.0, prev)
    assert r["from_open_pct"] == 1.0 and r["displacement"] == 0.5 and r["broke"] == ["PDH"] and r["day_change_pct"] == 1.0
    assert momentum.reading({"last_price": 101}, 2.0) == {}                  # no open in the quote (IG, moomoo)
    assert momentum.reading({"last_price": 101, "open_price": 100}, None)["displacement"] is None


def test_settings_default_off():
    assert momentum.settings({})["mode"] == "off"
    s = momentum.settings({"screener": {"momentum": {"mode": "RANK", "check_top": 0, "min_displacement": -1}}})
    assert s["mode"] == "rank" and s["check_top"] == 1 and s["min_displacement"] == 0
    assert momentum.settings({"screener": {"momentum": {"mode": False}}})["mode"] == "off"   # bare `off` in YAML


def test_score_order_and_only():
    cfg = momentum.settings({"screener": {"momentum": {"mode": "only", "use_sectors": False}}})
    rows = [{"symbol": "UP", "displacement": 0.8}, {"symbol": "SMALL", "displacement": 0.1},
            {"symbol": "DOWN", "displacement": -0.9}, {"symbol": "NONE", "displacement": None}]
    for r in rows:
        momentum.score(r, cfg, allow_long=True, allow_short=False)
    assert [r["symbol"] for r in momentum.order(rows, {**cfg, "mode": "rank"})] == ["UP", "SMALL", "DOWN", "NONE"]
    assert [r["symbol"] for r in momentum.order(rows, cfg)] == ["UP"]
    for r in rows:
        momentum.score(r, cfg, allow_long=True, allow_short=True)
    assert rows[2]["mom_side"] == "short" and rows[2]["mom_score"] == 0.9
    assert [r["symbol"] for r in momentum.order(rows, cfg)] == ["DOWN", "UP"]


def test_sector_strength():
    rows = [{"symbol": "NSE.HDFCBANK", "displacement": 0.6}, {"symbol": "NSE.ICICIBANK", "displacement": 0.4},
            {"symbol": "NSE.INFY", "displacement": -0.2}, {"symbol": "NSE.TCS", "displacement": -0.4},
            {"symbol": "NSE.SBIN", "displacement": 0.1}]
    ind = {"HDFCBANK": "Financial Services", "ICICIBANK": "Financial Services", "INFY": "Information Technology",
           "TCS": "Information Technology", "SBIN": "Financial Services"}
    out = momentum.add_sectors(rows, lambda s: sector_of(s.split(".")[1], ind.get(s.split(".")[1])))
    assert out["market_avg"] == pytest.approx(0.1)
    by = {r["symbol"]: r for r in rows}
    assert by["NSE.HDFCBANK"]["sector"] == "BANK" and by["NSE.HDFCBANK"]["sector_strength"] == pytest.approx(0.4)
    assert by["NSE.INFY"]["sector"] == "IT" and by["NSE.INFY"]["sector_strength"] == pytest.approx(-0.4)
    assert by["NSE.SBIN"]["sector"] == "PSU BANK" and by["NSE.SBIN"]["sector_strength"] is None   # alone in its sector
    cfg = momentum.settings({"screener": {"momentum": {"mode": "only"}}})
    for r in rows:
        momentum.score(r, cfg, allow_long=True)
    assert by["NSE.HDFCBANK"]["mom_score"] == pytest.approx(0.8) and by["NSE.HDFCBANK"]["mom_pass"]
    by["NSE.INFY"]["displacement"] = 0.5          # moving up, but in a weak sector
    momentum.score(by["NSE.INFY"], cfg, allow_long=True)
    assert not by["NSE.INFY"]["mom_pass"]


# ---------------------------------------------------------------- 3. the sector map

CSV = "Company Name,Industry,Symbol,Series,ISIN Code\n" + "\n".join(
    f"Co {i},{'Information Technology' if i % 2 else 'Healthcare'},SYM{i},EQ,X" for i in range(60)) + \
    "\nSun,Healthcare,SUNPHARMA,EQ,X\nHDFC Bank,Financial Services,HDFCBANK,EQ,X\n"


def test_sector_map_downloads_caches_and_explains_failures(tmp_path):
    calls = []
    m = SectorMap(cache=tmp_path / "s.json", local_csv=tmp_path / "none.csv", fetch=lambda: calls.append(1) or CSV)
    m.refresh(now=1000)
    assert m.sector("NSE.SUNPHARMA") == "PHARMA" and m.sector("HDFCBANK-EQ") == "BANK" and m.sector("NSE.SYM1") == "IT"
    assert m.sector("NSE.UNKNOWN") == "OTHERS" and len(calls) == 1
    m.refresh(now=2000)
    assert len(calls) == 1                                   # fresh for a week
    again = SectorMap(cache=tmp_path / "s.json", local_csv=tmp_path / "none.csv", fetch=lambda: 1 / 0)
    assert again.sector("NSE.SUNPHARMA") == "PHARMA"         # from the cache, no download
    stale = SectorMap(cache=tmp_path / "s.json", local_csv=tmp_path / "none.csv", fetch=lambda: 1 / 0)
    stale.refresh(now=1000 + 8 * 86400)
    assert "couldn't download" in stale.note and stale.sector("NSE.SUNPHARMA") == "PHARMA"
    empty = SectorMap(cache=tmp_path / "e.json", local_csv=tmp_path / "none.csv", fetch=lambda: 1 / 0)
    empty.refresh(now=5)
    assert "OTHERS" in empty.note and empty.sector("NSE.SUNPHARMA") == "OTHERS"
    assert empty.sector("NSE.SBIN") == "PSU BANK" and empty.sector("NSE.HAL") == "DEFENCE"   # built-in groups still apply


def test_sector_map_prefers_a_csv_you_saved(tmp_path):
    (tmp_path / "mine.csv").write_text(CSV)
    m = SectorMap(cache=tmp_path / "s.json", local_csv=tmp_path / "mine.csv", fetch=lambda: 1 / 0)
    m.refresh(now=10)
    assert m.note is None and m.sector("NSE.SYM2") == "HEALTHCARE"
    assert parse_csv("﻿Symbol,Industry\nABC,Power\n") == {"ABC": "Power"}


# ---------------------------------------------------------------- the screener

class NSEBroker:
    market = "NSE"
    label = "Fake NSE"

    def __init__(self, moves):
        self.moves = moves            # symbol -> % move since the open
        self.bar_calls = []

    def _normalize_symbol(self, s):
        return s

    def get_market_list(self, source, count=0):
        return list(self.moves)

    def get_snapshots(self, symbols):
        return pd.DataFrame([{"code": s, "last_price": 100 * (1 + self.moves[s] / 100), "volume": 1e6,
                              "prev_close_price": 100.0, "open_price": 100.0, "high_price": 101.0, "low_price": 99.0}
                             for s in symbols])

    def get_historical_bars(self, symbol, tf, n):
        if tf == "DAY":
            d = daily()
            rows = [{"time": int(t.timestamp() * 1000), "open": r.open, "high": r.high, "low": r.low, "close": r.close,
                     "volume": 1} for t, r in d.iterrows()]
            rows.append({**rows[-1], "time": int(pd.Timestamp.now("UTC").timestamp() * 1000)})
            return pd.DataFrame(rows)
        self.bar_calls.append(symbol)
        t0 = pd.Timestamp("2026-12-09 05:00")
        return pd.DataFrame([{"time": int((t0 + pd.Timedelta(minutes=3 * i)).timestamp() * 1000), "open": 100,
                              "high": 101, "low": 99, "close": 100 + (i % 3) * 0.1, "volume": 5000} for i in range(40)])


def screener(mode, moves, **mom):
    from src.screener import Screener
    cfg = {"timeframe": "MIN_3", "lookback_bars": 30, "risk": {"allow_short": False},
           "screener": {"sources": ["fno"], "per_source": 30, "top_n": 2, "min_avg_volume": 0,
                        "momentum": {"mode": mode, "use_sectors": False, "check_top": 3, **mom}}}
    return Screener(NSEBroker(moves), cfg)


def test_screener_rank_fetches_candles_only_for_the_strongest():
    moves = {"NSE.A": 0.2, "NSE.B": 1.5, "NSE.C": -2.0, "NSE.D": 0.9, "NSE.E": 0.4}
    s = screener("rank", moves)
    picked = [c["symbol"] for c in s.run()]
    assert picked == ["NSE.B", "NSE.D"]
    assert sorted(s.broker.bar_calls) == ["NSE.B", "NSE.D", "NSE.E"]          # check_top 3, not all five
    rep = s.last_report
    assert rep["ranked_by"] == "momentum" and rep["momentum"]["mode"] == "rank" and rep["momentum"]["measured"] == 5
    b = next(c for c in rep["candidates"] if c["symbol"] == "NSE.B")
    assert b["from_open_pct"] == pytest.approx(1.5) and b["displacement"] == pytest.approx(1.5 / 2.05, rel=1e-3)


def test_screener_only_and_log_and_off():
    moves = {"NSE.A": 0.2, "NSE.B": 1.5, "NSE.C": -2.0}
    only = screener("only", moves, min_displacement=0.25)
    assert [c["symbol"] for c in only.run()] == ["NSE.B"]
    log = screener("log", moves)
    log.top_n = 5
    out = log.run()
    assert len(out) == 3 and all("displacement" in c for c in out) and log.last_report["ranked_by"] != "momentum"
    off = screener("off", moves)
    off.top_n = 5
    assert all("displacement" not in c for c in off.run()) and off.last_report["momentum"] is None


def test_screener_sectors_use_the_map(monkeypatch, tmp_path):
    moves = {"NSE.HDFCBANK": 0.8, "NSE.ICICIBANK": 0.6, "NSE.INFY": 0.9, "NSE.TCS": -1.0}
    s = screener("rank", moves, use_sectors=True)
    s.sector_map = SectorMap(cache=tmp_path / "s.json", local_csv=tmp_path / "x.csv",
                             fetch=lambda: "Symbol,Industry\n" + "\n".join(
                                 [f"S{i},Power" for i in range(60)] + ["HDFCBANK,Financial Services",
                                  "ICICIBANK,Financial Services", "INFY,Information Technology", "TCS,Information Technology"]))
    s.top_n = 4
    out = s.run()
    assert out[0]["symbol"] == "NSE.HDFCBANK" and out[0]["sector"] == "BANK"      # strong stock in the strongest sector
    infy = next(c for c in out if c["symbol"] == "NSE.INFY")
    assert infy["sector"] == "IT" and infy["sector_strength"] < 0
    assert s.last_report["momentum"]["sectors"][0]["sector"] == "BANK"


def test_screener_page_has_the_columns():
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "dashboard" / "templates" / "index.html").read_text()
    assert 'class="scr-mom"' in html and "function momCell" in html and "Market Lab" in html

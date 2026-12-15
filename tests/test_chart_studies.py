"""The Live Terminal's Indicators picker: catalogue, settings and the series /api/bars returns."""
import json

import numpy as np
import pandas as pd
import pytest

from dashboard import chart_studies as cs
from src.kronos_indicators import indicators as ind
from tests.test_chart_overlays import AUTH, client  # noqa: F401  (fixture)


def frame(n=300, freq="5min", end="2026-11-03 20:55"):
    times = pd.date_range(end=pd.Timestamp(end, tz="UTC"), periods=n, freq=freq)
    rng = np.random.default_rng(3)
    close = 100 + np.cumsum(rng.normal(0, 0.4, n))
    return pd.DataFrame({"open": close - 0.1, "high": close + 0.5, "low": close - 0.5, "close": close,
                         "volume": rng.integers(100, 1000, n).astype(float)}, index=times)


def test_catalogue_offers_every_library_indicator_with_settings():
    ids = {s["id"] for s in cs.CATALOG}
    assert {"bb", "keltner", "donchian", "supertrend", "pivots", "rsi", "macd", "stoch", "adx", "atr", "obv",
            "mfi", "volratio", "ma1"} <= ids
    for s in cs.CATALOG:
        assert s["pane"] in ("price", "lower")
        for p in s["params"]:
            assert p["type"] in ("number", "choice") and "default" in p


def test_settings_are_kept_in_range_and_unknown_ids_dropped():
    got = cs.parse(json.dumps([{"id": "bb", "params": {"length": 9999, "mult": "x"}},
                               {"id": "ma1", "params": {"kind": "bogus", "length": 3.6}},
                               {"id": "nope"}, {"id": "bb"}]))
    assert got == [{"id": "bb", "params": {"length": 200, "mult": 2.0}},
                   {"id": "ma1", "params": {"kind": "ema", "length": 4}}]
    assert cs.parse("not json") == [] and cs.parse(None) == []


def test_every_indicator_works_out_and_matches_the_library():
    df = frame()
    studies = cs.parse(json.dumps([{"id": s["id"]} for s in cs.CATALOG]))
    out = cs.compute(studies, df, 80, "America/New_York")
    assert [o["id"] for o in out] == [s["id"] for s in cs.CATALOG]
    for o in out:
        assert "error" not in o, o
        assert o["series"] and all(sr["data"] for sr in o["series"]), o["id"]
    bb = next(o for o in out if o["id"] == "bb")
    upper = ind.bollinger(df["close"], 20, 2.0)["upper"].iloc[-1]
    assert bb["series"][0]["data"][-1]["value"] == pytest.approx(upper, abs=1e-3)
    assert len(bb["series"][0]["data"]) == 80
    rsi = next(o for o in out if o["id"] == "rsi")
    assert rsi["range"] == [0, 100] and rsi["guides"] == [70, 30]
    st = next(o for o in out if o["id"] == "supertrend")
    assert {pt["color"] for pt in st["series"][0]["data"]} <= {"#22c55e", "#ef4444"}


def test_pivots_come_from_the_previous_session():
    df = frame(n=200, end="2026-11-04 20:55")            # two New York sessions in 5-minute bars
    out = cs.compute(cs.parse('[{"id":"pivots","params":{"levels":"P only"}}]'), df, 150, "America/New_York")
    local = df.index.tz_convert("America/New_York")
    prev = df[local.date == local.date[-1] - pd.Timedelta(days=1)]
    p = (prev["high"].max() + prev["low"].min() + prev["close"].iloc[-1]) / 3
    line = out[0]["series"][0]
    assert line["name"] == "P" and line["data"][0]["value"] == pytest.approx(p, abs=1e-3)
    first_today = df.index[local.date == local.date[-1]][0]
    assert line["data"][0]["time"] >= int(first_today.timestamp())


def test_bars_return_the_picked_indicators(client):  # noqa: F811
    q = json.dumps([{"id": "macd", "params": {"fast": 8}}, {"id": "bb"}])
    data = client.get(f"/api/bars?symbol=US.AAPL&timeframe=MIN_5&limit=60&overlays=0&studies={q}",
                      headers=AUTH).get_json()
    assert [s["id"] for s in data["studies"]] == ["macd", "bb"]
    assert data["studies"][0]["label"] == "MACD 8 26 9"
    assert client.broker.requested[-1] > 60                 # warm-up history fetched even with overlays off
    assert len(data["studies"][1]["series"][0]["data"]) == 60
    plain = client.get("/api/bars?symbol=US.AAPL&timeframe=MIN_5&limit=60&overlays=0", headers=AUTH).get_json()
    assert plain["studies"] == [] and client.broker.requested[-1] == 60


def test_catalogue_endpoint(client):  # noqa: F811
    data = client.get("/api/chart_studies", headers=AUTH).get_json()
    assert any(s["id"] == "adx" for s in data["studies"])

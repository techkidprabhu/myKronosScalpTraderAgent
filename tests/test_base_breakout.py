"""Base-and-breakout screen: bases, pivots, the four stages, squats and
failed pokes, RS ratings, ordering, and the screener wiring (off by
default; log shows, rank orders, only keeps the wanted stages)."""
import numpy as np
import pandas as pd
import pytest

from src import base_breakout as bb
from src.screener import Screener
from tests.test_screener_score import FakeBroker

CFG = bb.settings({})


def frame(closes, highs=None, lows=None):
    c = np.asarray(closes, dtype=float)
    h = c * 1.01 if highs is None else np.asarray(highs, dtype=float)
    lo = c * 0.99 if lows is None else np.asarray(lows, dtype=float)
    idx = pd.date_range("2026-01-01", periods=len(c), freq="D")
    return pd.DataFrame({"open": np.r_[c[0], c[:-1]], "high": h, "low": lo, "close": c, "volume": 1e6}, index=idx)


def based(tail=()):
    """40 sessions rising 100 -> 140, a 30-session base that tightens under
    140 (the pivot), then `tail` closes."""
    rise = np.linspace(100, 140, 40)
    base = np.r_[np.linspace(139, 132, 12), np.linspace(132, 137, 8), np.full(10, 137.5)]
    return list(rise) + list(base) + list(tail)


def test_forming_base_near_its_pivot():
    r = bb.analyse(frame(based()), CFG)
    assert r["stage"] == "forming" and r["pivot"] == 140 and r["base_days"] == 31
    assert r["pivot_distance_pct"] == pytest.approx((137.5 / 140 - 1) * 100, abs=0.01)
    assert bb.bucket(r, CFG) == "forming_near" and not r["failed_poke"]
    assert r["prior_rise_pct"] == pytest.approx(40.0, abs=0.01)


def test_fresh_breakout_climbing_and_played_out():
    fresh = bb.analyse(frame(based([143])), CFG)
    assert fresh["stage"] == "fresh_breakout" and fresh["days_since_breakout"] == 0 and fresh["pivot"] == 140
    climbing = bb.analyse(frame(based([143, 144, 145, 146, 147, 148, 149])), CFG)
    assert climbing["stage"] == "climbing" and climbing["days_since_breakout"] == 6
    played = bb.analyse(frame(based([143, 136, 130, 125])), CFG)
    assert played["stage"] == "played_out"                    # 125 < 140 x 0.92


def test_failed_poke_never_counts_as_a_fresh_breakout():
    c = based([140.4, 138.5])
    hi = [x * 1.01 for x in c]
    hi[-2] = 140.9                                            # never cleared the base's highest high (141.4)
    r = bb.analyse(frame(c, highs=hi), CFG)
    assert r["stage"] == "fresh_breakout" and r["failed_poke"]
    assert bb.bucket(r, CFG) == "played_out"


def test_squats_are_counted():
    c = based()
    hi = [x * 1.01 for x in c]
    hi[-2] = 142.0                                            # poked above the 140 pivot, closed back under
    assert bb.analyse(frame(c, highs=hi), CFG)["squats"] == 1


def test_no_base_without_a_rise_or_when_too_deep_or_loose():
    flat = [100.0] * 40 + list(np.r_[np.linspace(101, 98, 15), np.full(15, 99.5)])
    assert bb.analyse(frame(flat), CFG)["stage"] == "none"
    deep = list(np.linspace(100, 140, 40)) + list(np.r_[np.linspace(139, 100, 15), np.full(15, 120)])
    assert bb.analyse(frame(deep), CFG)["stage"] == "none"   # 140 -> 99 low = 29% deep
    loose = based()
    loose[-10:] = [122, 137, 123, 137, 122, 137, 123, 137, 122, 137]
    assert bb.analyse(frame(loose), CFG)["stage"] == "none"  # last 10 closes 10.7% of the pivot apart
    assert bb.analyse(frame(loose), {**CFG, "max_tight_pct": 12})["stage"] == "forming"


def test_rs_ratings_and_raw():
    assert bb.rs_ratings([10.0, 30.0, None, 20.0]) == [1, 99, None, 50]
    up = frame(np.linspace(100, 200, 260))
    assert bb.rs_raw(up) > 0 and bb.rs_raw(frame(np.linspace(100, 90, 50))) is None


def test_order_rank_and_only():
    cands = [
        {"symbol": "A", "stage": "climbing", "rs_rating": 95},
        {"symbol": "B", "stage": "fresh_breakout", "rs_rating": 60},
        {"symbol": "C", "stage": "forming", "pivot_distance_pct": -2.0, "rs_rating": 80},
        {"symbol": "D", "stage": "forming", "pivot_distance_pct": -15.0, "rs_rating": 99},
        {"symbol": "E", "stage": "fresh_breakout", "failed_poke": True, "rs_rating": 99},
    ]
    rank = bb.order(cands, {**CFG, "mode": "rank"})
    assert [c["symbol"] for c in rank] == ["B", "C", "A", "D", "E"]
    only = bb.order(cands, {**CFG, "mode": "only"})
    assert [c["symbol"] for c in only] == ["B", "C"]
    floor = bb.order(cands, {**CFG, "mode": "only", "min_rs": 70})
    assert [c["symbol"] for c in floor] == ["C"]


def test_settings():
    s = bb.settings({"screener": {"base": {"mode": "RANK", "keep": "fresh_breakout, climbing", "min_base_days": 0}}})
    assert s["mode"] == "rank" and s["keep"] == ["fresh_breakout", "climbing"] and s["min_base_days"] == 1
    assert bb.settings({"screener": {"base": {"mode": False}}})["mode"] == "off"     # YAML `off`


# ---------------------------------------------------------------- the daily cache

import time  # noqa: E402

from src import ig_hours, ig_screener  # noqa: E402
from src.audit_log import AuditLog  # noqa: E402


def raw(df):
    return pd.DataFrame({"time": (df.index.astype("int64") // 10**6), **{k: df[k].values for k in df}})


class DayBroker(FakeBroker):
    """Daily candles per symbol (plus today's unclosed one) and intraday
    candles; records every request."""

    def __init__(self, daily, intraday=None):
        super().__init__(intraday or {})
        self.daily, self.asked = daily, []

    def get_historical_bars(self, symbol, timeframe, n):
        self.asked.append((symbol, timeframe, n))
        if timeframe == "DAY":
            d = self.daily[symbol]
            today = frame([float(d["close"].iloc[-1])])
            today.index = [pd.Timestamp.now().normalize()]
            return raw(pd.concat([d, today]).tail(n + 1))
        return super().get_historical_bars(symbol, timeframe, n)


def test_daily_history_fetches_once_a_day_and_then_only_5_days(tmp_path):
    d = frame(based([143]))
    d.index = pd.date_range(end=pd.Timestamp.now().normalize() - pd.Timedelta(days=1), periods=len(d), freq="D")
    broker, store = DayBroker({"X": d}), AuditLog(str(tmp_path / "a.db"))
    h = bb.DailyHistory(broker, store)
    got = h.get("X", 60)
    assert broker.asked == [("X", "DAY", 60)] and len(got) == 60          # today's unclosed candle dropped
    assert bb.analyse(got, CFG)["stage"] == "fresh_breakout"
    h.get("X", 60)
    assert len(broker.asked) == 1                                         # same day: cached
    again = bb.DailyHistory(broker, store)                                # after a restart
    again.get("X", 60)
    assert broker.asked[-1] == ("X", "DAY", 5)                            # history kept: last 5 days only
    nostore = bb.DailyHistory(broker)
    nostore.get("X", 60)
    assert broker.asked[-1] == ("X", "DAY", 60)


# ---------------------------------------------------------------- stock screener (moomoo)

def screener(mode):
    rng = np.random.default_rng(4)
    wild = 100 * np.cumprod(1 + rng.normal(0, 0.03, 80))
    daily = {"US.BREAK": frame(based([143])), "US.WILD": frame(wild), "US.BASE": frame(based())}
    intraday = {s: raw(frame(df["close"].tail(60).values)) for s, df in daily.items()}
    intraday["US.WILD"] = raw(frame(wild[-60:]))
    cfg = {"timeframe": "MIN_3", "lookback_bars": 60,
           "screener": {"candidate_symbols": list(daily), "top_n": 1, "min_avg_volume": 0}}
    if mode:
        cfg["screener"]["base"] = {"mode": mode}
    return Screener(DayBroker(daily, intraday), cfg)


def test_off_by_default_keeps_the_old_atr_ranking_and_asks_no_daily_candles():
    s = screener(None)
    assert [c["symbol"] for c in s.run()] == ["US.WILD"]
    assert "stage" not in s.last_report["candidates"][0] and s.last_report["base_mode"] == "off"
    assert all(t == "MIN_3" for _, t, _ in s.broker.asked)


def test_log_shows_daily_stages_without_changing_picks():
    s = screener("log")
    assert [c["symbol"] for c in s.run()] == ["US.WILD"]
    by = {c["symbol"]: c for c in s.last_report["candidates"]}
    assert by["US.BREAK"]["stage"] == "fresh_breakout" and by["US.BASE"]["base_bucket"] == "forming_near"
    assert by["US.WILD"]["stage"] == "none" and all(1 <= c["rs_rating"] <= 99 for c in by.values())
    assert ("US.BASE", "DAY", 260) in s.broker.asked


def test_rank_and_only_pick_from_the_daily_stage():
    s = screener("rank")
    assert [c["symbol"] for c in s.run()] == ["US.BREAK"]
    assert s.last_report["ranked_by"] == "base_stage"
    s = screener("only")
    s.top_n = 5
    assert [c["symbol"] for c in s.run()] == ["US.BREAK", "US.BASE"]


# ---------------------------------------------------------------- IG screener

class IGFake(DayBroker):
    def __init__(self, daily, snaps):
        super().__init__(daily)
        self.snaps, self.watched = snaps, []

    def market_snapshots(self, epics):
        return {e: self.snaps[e] for e in epics if e in self.snaps}

    def watch(self, epics):
        self.watched = list(epics)
        return self.watched


def ig_scr(tmp_path, mode, top=20):
    snap = lambda rng, ch: {"bid": 100.0, "offer": 100.01, "high": 100 + rng, "low": 100.0, "status": "TRADEABLE", "change_pct": ch}
    snaps = {"IX.D.BASE.IP": snap(0.5, 0.1), "IX.D.BUSY.IP": snap(2.0, 1.5), "IX.D.BREAK.IP": snap(0.8, 0.4)}
    rng = np.random.default_rng(2)
    daily = {"IX.D.BASE.IP": frame(based()), "IX.D.BREAK.IP": frame(based([143])),
             "IX.D.BUSY.IP": frame(100 * np.cumprod(1 + rng.normal(0, 0.03, 80)))}
    cfg = {"timeframe": "MIN_3", "screener": {"enabled": True, "around_the_clock": {"markets": ["indices"], "max_watch": 1,
                                                                               "min_range_pct": 0.0},
                                              **({"base": {"mode": mode, "ig_check_top": top}} if mode else {})}}
    broker = IGFake(daily, snaps)
    scr = ig_screener.IG24Screener(broker, cfg, universe_file=tmp_path / "u.json", background=False)
    scr.universe = [{"epic": e, "name": e, "class": "indices"} for e in snaps]
    scr.universe_updated = time.time()
    scr.daily_store = AuditLog(str(tmp_path / "a.db"))
    return scr


def run_open(scr):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ig_hours, "is_open", lambda cls, now=None: True)
        return [p["symbol"] for p in scr.run()]


def test_ig_off_keeps_the_ig_score_and_asks_no_daily_candles(tmp_path):
    scr = ig_scr(tmp_path, None)
    assert run_open(scr) == ["IX.D.BUSY.IP"]
    assert scr.broker.asked == [] and scr.last_report["base_mode"] == "off"


def test_ig_rank_prefers_the_fresh_breakout_and_has_no_rs(tmp_path):
    scr = ig_scr(tmp_path, "rank")
    assert run_open(scr) == ["IX.D.BREAK.IP"]
    by = {c["symbol"]: c for c in scr.last_report["candidates"]}
    assert by["IX.D.BREAK.IP"]["base_bucket"] == "fresh_breakout" and "rs_rating" not in by["IX.D.BREAK.IP"]
    assert all(n == 130 for _, t, n in scr.broker.asked if t == "DAY")


def test_ig_only_checks_the_top_n_and_drops_the_rest(tmp_path):
    scr = ig_scr(tmp_path, "only", top=2)
    run_open(scr)
    by = {c["symbol"]: c for c in scr.last_report["candidates"]}
    assert len([a for a in scr.broker.asked if a[1] == "DAY"]) == 2
    assert by["IX.D.BUSY.IP"]["excluded"] == "no wanted base stage"
    assert by["IX.D.BASE.IP"]["excluded"] == "not checked for a base"   # 3rd by IG score, over the top 2

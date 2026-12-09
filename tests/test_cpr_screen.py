"""CPR step 2a: today's CPR for the screener (rank / only) and the agent's
direction filter. Off by default."""
import pandas as pd
import pytest

from src import cpr


def daily(rows):
    idx = pd.date_range("2026-11-02", periods=len(rows), freq="B")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def rising(n=26):          # each day's range above the last: higher value
    return daily([[100 + 2 * i, 102 + 2 * i, 99.5 + 2 * i, 101.8 + 2 * i] for i in range(n)])


def falling(n=26):
    return daily([[200 - 2 * i, 200.5 - 2 * i, 198 - 2 * i, 198.2 - 2 * i] for i in range(n)])


def test_settings_default_off_and_validated():
    assert cpr.screen_settings({}) == {"screen": "off", "direction_filter": "off", "check_top": 30}
    s = cpr.screen_settings({"cpr": {"screen": "RANK", "direction_filter": "on", "screen_check_top": 5}})
    assert s == {"screen": "rank", "direction_filter": "on", "check_top": 5}
    assert cpr.screen_settings({"cpr": {"screen": "bogus", "direction_filter": "yes"}})["screen"] == "off"
    import yaml                                   # a bare `on` / `off` in config.yaml arrives as True / False
    raw = yaml.safe_load("cpr:\n  screen: rank\n  direction_filter: on\n")
    assert cpr.screen_settings(raw)["direction_filter"] == "on"
    assert cpr.screen_settings(yaml.safe_load("cpr:\n  screen: off\n  direction_filter: off\n")) == \
        {"screen": "off", "direction_filter": "off", "check_top": 30}


def test_today_is_the_cpr_for_the_session_in_progress():
    cur = cpr.today(rising())
    assert cur["current"] and cur["relationship"] == "higher_value" and cur["bias"] == 2
    last = rising().iloc[-1]
    assert cur["P"] == pytest.approx((last.high + last.low + last.close) / 3, rel=1e-6)
    assert cpr.today(rising(1)) is None


def test_fit_for_longs_only_and_both_ways():
    up, down = cpr.today(rising()), cpr.today(falling())
    f = cpr.fit(up, up["TC"] + 1, allow_long=True, allow_short=False)
    assert f["cpr_fit"] == 3 and f["cpr_side"] == "long" and f["cpr_location"] == "above"
    assert cpr.fit(up, up["BC"] - 1)["cpr_fit"] == 2                         # bias still bullish, price below
    assert cpr.fit(down, down["BC"] - 1, allow_short=False)["cpr_fit"] == -1  # bearish on a longs-only broker
    g = cpr.fit(down, down["BC"] - 1, allow_short=True)
    assert g["cpr_fit"] == 3 and g["cpr_side"] == "short"
    assert cpr.fit(None, 100) == {"cpr_fit": None}


def test_order_rank_and_only():
    c = [{"symbol": "A", "cpr_fit": -1}, {"symbol": "B", "cpr_fit": None}, {"symbol": "C", "cpr_fit": 2},
         {"symbol": "D", "cpr_fit": 0}, {"symbol": "E", "cpr_fit": 3}]
    assert [x["symbol"] for x in cpr.order(c, "rank")] == ["C", "E", "B", "D", "A"]      # groups, order kept inside
    assert [x["symbol"] for x in cpr.order(c, "only")] == ["C", "E"]


def test_direction_check():
    up, down = cpr.today(rising()), cpr.today(falling())
    assert cpr.direction_check(up, "BUY") == (True, None)
    ok, why = cpr.direction_check(down, "BUY")
    assert not ok and "Lower value" in why and "bearish" in why and "BUY" in why
    assert not cpr.direction_check(up, "SELL")[0]
    assert cpr.direction_check(None, "BUY") == (True, None)


class FakeBroker:
    market = "US"

    def __init__(self, daily_by_sym):
        self.daily = daily_by_sym

    def _normalize_symbol(self, s):
        return s

    def get_snapshot(self, symbols):
        return {s: {"last_price": 100.0, "volume": 1e6} for s in symbols}

    def get_historical_bars(self, symbol, tf, n):
        if tf == "DAY":
            d = self.daily[symbol]
            # one extra unfinished candle, like a real broker
            rows = [{"time": int(t.timestamp() * 1000), "open": r.open, "high": r.high, "low": r.low,
                     "close": r.close, "volume": 1000} for t, r in d.iterrows()]
            rows.append({**rows[-1], "time": int(pd.Timestamp.now("UTC").timestamp() * 1000)})
            return pd.DataFrame(rows)
        n = 60
        t0 = pd.Timestamp("2026-12-09 15:00")
        return pd.DataFrame([{"time": int((t0 + pd.Timedelta(minutes=3 * i)).timestamp() * 1000), "open": 100,
                              "high": 101 + (i % 3) * 0.2, "low": 99, "close": 100 + (i % 5) * 0.1, "volume": 5000}
                             for i in range(n)])


def make_screener(mode, allow_short=False, syms=("UP", "DOWN", "UP2")):
    from src.screener import Screener
    data = {"UP": rising(), "UP2": rising(), "DOWN": falling()}
    cfg = {"timeframe": "MIN_3", "lookback_bars": 30, "risk": {"allow_short": allow_short},
           "screener": {"candidate_symbols": list(syms), "top_n": 2, "min_avg_volume": 0},
           "cpr": {"screen": mode}}
    return Screener(FakeBroker(data), cfg)


def test_screener_rank_puts_bullish_first_for_longs_only():
    s = make_screener("rank")
    picked = [c["symbol"] for c in s.run()]
    assert "DOWN" not in picked and len(picked) == 2
    rep = s.last_report
    assert rep["ranked_by"] == "cpr_bias" and rep["cpr_mode"] == "rank"
    down = next(c for c in rep["candidates"] if c["symbol"] == "DOWN")
    assert down["cpr_fit"] == -1 and not down["picked"]


def test_screener_only_drops_and_off_changes_nothing():
    s = make_screener("only")
    s.top_n = 5
    assert sorted(c["symbol"] for c in s.run()) == ["UP", "UP2"]
    off = make_screener("off")
    off.top_n = 5
    out = off.run()
    assert len(out) == 3 and all("cpr_fit" not in c for c in out) and off.last_report["cpr_mode"] == "off"
    both = make_screener("only", allow_short=True)
    both.top_n = 5
    assert sorted(c["symbol"] for c in both.run()) == ["DOWN", "UP", "UP2"]


def test_agent_blocks_against_the_bias(tmp_path, monkeypatch, market_open):
    from tests.test_orchestrator import SYMBOL, FakeBroker as OB, engulfing_bars, make_worker
    broker = OB()
    broker.bars = engulfing_bars()                        # a bullish engulfing BUY that Kronos confirms
    worker, audit, _ = make_worker(tmp_path, broker)
    worker.global_cfg["cpr"] = {"direction_filter": "on"}
    d = falling()
    d.index = pd.date_range(end=pd.Timestamp.now("UTC").tz_localize(None).normalize() - pd.Timedelta(days=1),
                            periods=len(d), freq="D")
    audit.upsert_daily_bars(SYMBOL, d)
    worker.poll_once()
    assert broker.kinds() == []
    row = audit.conn.execute("SELECT action, kronos_confirmed, risk_reason FROM decisions").fetchone()
    assert row[0] == "rejected" and row[1] == 1 and row[2].startswith("CPR:")


def test_agent_log_mode_and_stale_candles_dont_block(tmp_path, monkeypatch, market_open):
    from tests.test_orchestrator import SYMBOL, FakeBroker as OB, engulfing_bars, make_worker
    for mode, days_old in (("log", 1), ("on", 30)):
        sub = tmp_path / f"{mode}{days_old}"
        sub.mkdir()
        broker = OB()
        broker.bars = engulfing_bars()
        worker, audit, _ = make_worker(sub, broker)
        worker.global_cfg["cpr"] = {"direction_filter": mode}
        d = falling()
        d.index = pd.date_range(end=pd.Timestamp.now("UTC").tz_localize(None).normalize() - pd.Timedelta(days=days_old),
                                periods=len(d), freq="D")
        audit.upsert_daily_bars(SYMBOL, d)
        worker.poll_once()
        assert broker.kinds() == ["entry"]
from tests.test_orchestrator import market_open  # noqa: E402,F401  (fixture)

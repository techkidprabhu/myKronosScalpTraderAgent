"""Live Terminal: 1-second candles built from ticks, and custom symbols the
agent streams while they're viewed (data/live_watch.json). Display only."""
import json
import time
from collections import deque
from pathlib import Path

import pytest

import dashboard.app as dash
from src import live_ticks
from tests.test_live_ticks import AUTH, FakeBroker, client  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parent.parent


def test_fold_second_builds_ohlc():
    bars = deque(maxlen=3)
    for price, ts in ((10, 100.1), (12, 100.4), (9, 100.9), (11, 101.2), (11.5, 99.0), (13, 103.0)):
        live_ticks.fold_second(bars, price, ts)
    assert list(bars) == [[100, 10, 12, 9, 9], [101, 11, 11, 11, 11], [103, 13, 13, 13, 13]]   # late tick ignored
    for s in range(104, 110):
        live_ticks.fold_second(bars, 1, s)
    assert len(bars) == 3                                                                     # capped


def test_watch_list_expires_and_caps(tmp_path):
    w = tmp_path / "watch.json"
    assert live_ticks.add_watch("ig", "cs.d.eurusd.csd.ip", w, now=1000) == ["CS.D.EURUSD.CSD.IP"]
    live_ticks.add_watch("moomoo", "US.PLTR", w, now=1000)
    assert live_ticks.watched("ig", w, now=1000 + 60) == ["CS.D.EURUSD.CSD.IP"]
    assert live_ticks.watched("ig", w, now=1000 + live_ticks.WATCH_TTL + 1) == []
    assert live_ticks.watched("moomoo", w, now=1001) == ["US.PLTR"]
    for i in range(15):
        live_ticks.add_watch("ig", f"SYM{i}", w, now=2000 + i)
    assert len(live_ticks.watched("ig", w, now=2020)) == live_ticks.MAX_WATCH


def test_publisher_streams_viewed_symbols_and_writes_seconds(tmp_path):
    b = FakeBroker()
    sw, d, w = tmp_path / "sw.json", tmp_path / "live", tmp_path / "watch.json"
    live_ticks.write_switch(True, sw)
    p = live_ticks.Publisher("moomoo", lambda: b, switch_path=sw, live_dir=d)
    p.watch_path = w
    p.symbols = ["US.AAPL"]
    live_ticks.add_watch("moomoo", "US.PLTR", w, now=time.time())
    b.quotes = {"US.PLTR": {"price": 180.0, "ts_ms": 1_000_000, "at": 1.0},
                "US.AAPL": {"price": 245.0, "ts_ms": 1_000_000, "at": 1.0}}
    t0 = time.time()
    p.step(t0)
    assert b.started == [["US.AAPL", "US.PLTR"]]                    # the custom symbol is streamed too
    b.quotes["US.PLTR"] = {"price": 181.5, "ts_ms": 1_000_400, "at": 2.0}
    p.step(t0 + 0.5)
    b.quotes["US.PLTR"] = {"price": 179.5, "ts_ms": 1_001_100, "at": 3.0}
    p.step(t0 + 2.5)
    sec = json.loads((d / "moomoo.sec.json").read_text())
    assert sec["bars"] == {"US.PLTR": [[1000, 180.0, 181.5, 180.0, 181.5], [1001, 179.5, 179.5, 179.5, 179.5]]}
    assert "US.AAPL" not in sec["bars"]                             # only viewed symbols are written
    got = live_ticks.read_seconds("us.pltr", d, now=t0 + 3)
    assert got["broker"] == "moomoo" and got["bars"][0] == {"time": 1000, "open": 180.0, "high": 181.5,
                                                            "low": 180.0, "close": 181.5}
    assert live_ticks.read_quote("US.PLTR", d, now=t0 + 3)["quote"]["price"] == 179.5  # .sec.json not read as quotes
    assert live_ticks.read_seconds("US.PLTR", d, now=t0 + 60)["bars"] == []           # stale file
    live_ticks.write_switch(False, sw)
    p.step(t0 + 4)
    assert not (d / "moomoo.sec.json").exists()


def test_dashboard_watch_and_seconds(client, monkeypatch):  # noqa: F811
    c, tmp = client
    monkeypatch.setattr(dash, "LIVE_WATCH_PATH", tmp / "watch.json")
    r = c.post("/api/ticks/watch", json={"symbol": "US.PLTR"}, headers=AUTH).get_json()
    assert r["watched"] == ["US.PLTR"] and r["broker"] == "moomoo" and r["live_ticks"] is False
    assert live_ticks.watched("moomoo", tmp / "watch.json") == ["US.PLTR"]
    assert c.post("/api/ticks/watch", json={"symbol": "../etc"}, headers=AUTH).status_code == 400
    assert c.post("/api/ticks/watch", json={"symbol": "US.PLTR"}).status_code in (401, 403)
    (tmp / "live").mkdir()
    (tmp / "live" / "moomoo.sec.json").write_text(json.dumps(
        {"broker": "moomoo", "ts": time.time(), "bars": {"US.PLTR": [[1000, 1, 2, 0.5, 1.5]]}}))
    d = c.get("/api/ticks/seconds?symbol=US.PLTR", headers=AUTH).get_json()
    assert d["bars"] == [{"time": 1000, "open": 1, "high": 2, "low": 0.5, "close": 1.5}] and d["broker"] == "moomoo"
    assert c.get("/api/ticks/seconds?symbol=US.NOPE", headers=AUTH).get_json()["bars"] == []


def test_live_terminal_has_seconds_and_custom_symbol():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert '<option value="SEC_1">' in html and 'id="sym-custom"' in html
    assert "async function loadSecondsChart" in html and "/api/ticks/watch" in html


def test_dashboard_streams_viewed_symbols_for_a_broker_without_an_agent(tmp_path, monkeypatch):
    """Angel switched off for trading has no agent: the dashboard runs its tick
    publisher for what's viewed, and stops once the agent runs or nothing is viewed."""
    import src.broker_config as bc
    from src.audit_log import AuditLog
    from src.orchestrator import PHASE_KEY
    cfg = tmp_path / "config" / "config.yaml"
    cfg.parent.mkdir()
    cfg.write_text('timeframe: "MIN_5"\nbrokers:\n  moomoo:\n    enabled: true\n  angel:\n    enabled: false\n')
    monkeypatch.setattr(dash, "CONFIG_PATH", cfg)
    monkeypatch.setattr(bc, "_default_db", lambda name: tmp_path / f"audit_{name}.db")
    monkeypatch.setattr(dash, "DB_PATH", tmp_path / "audit_moomoo.db")
    for n in ("moomoo", "angel"):
        AuditLog(str(tmp_path / f"audit_{n}.db")).close()
    sw, d, w = tmp_path / "sw.json", tmp_path / "live", tmp_path / "watch.json"
    monkeypatch.setattr(dash, "LIVE_SWITCH_PATH", sw)
    monkeypatch.setattr(dash, "LIVE_DIR", d)
    monkeypatch.setattr(dash, "LIVE_WATCH_PATH", w)
    monkeypatch.setattr(dash, "_dash_publishers", {})
    b = FakeBroker()
    b.quotes = {"NSE.ASKAUTOLTD": {"price": 641.85, "ts_ms": int(time.time() * 1000), "at": time.time()}}
    now = time.time()
    live_ticks.add_watch("angel", "NSE.ASKAUTOLTD", w, now=now)
    assert dash.dashboard_ticks_once(now, lambda n: b) == []                    # live ticks switched off
    live_ticks.write_switch(True, sw)
    try:
        assert dash.dashboard_ticks_once(now, lambda n: b) == ["angel"]
        for _ in range(40):
            if (d / "angel.json").exists():
                break
            time.sleep(0.05)
        assert b.started and b.started[0] == ["NSE.ASKAUTOLTD"]
        assert live_ticks.read_quote("NSE.ASKAUTOLTD", d)["quote"]["price"] == 641.85
        agent = AuditLog(str(tmp_path / "audit_angel.db"))
        agent.set_kv(PHASE_KEY, {"phase": "active", "ts": time.time()})       # its agent starts: hand over
        agent.close()
        assert dash.dashboard_ticks_once(time.time(), lambda n: b) == [] and b.stopped == 1
    finally:
        for p in dash._dash_publishers.values():
            p.stop()


def test_watch_says_who_streams(client, monkeypatch):  # noqa: F811
    c, tmp = client
    monkeypatch.setattr(dash, "LIVE_WATCH_PATH", tmp / "watch.json")
    r = c.post("/api/ticks/watch", json={"symbol": "US.PLTR"}, headers=AUTH).get_json()
    assert r["streamed_by"] == "dashboard" and r["agent_running"] is False


def test_bars_report_a_candle_block_as_503(client, monkeypatch):  # noqa: F811
    c, tmp = client
    from src.brokers import angel as mod

    class B:
        def get_historical_bars(self, *a):
            raise mod.CandlesBlocked("Angel is refusing candle history right now (its rate limit) - paused for 1 min.")
    monkeypatch.setattr(dash, "get_broker", lambda name=None: B())
    r = c.get("/api/bars?symbol=NSE.ASKAUTOLTD&timeframe=MIN_3", headers=AUTH)
    assert r.status_code == 503 and r.get_json()["candles_blocked"] is True and "paused" in r.get_json()["error"]

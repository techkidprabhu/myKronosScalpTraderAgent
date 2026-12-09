"""Pattern filter: the switch (per broker, off by default), the agent's gate
after Kronos, each pattern's recorded follow-through, the stats behind the
card, the stored-candle test, and the dashboard endpoint."""
import json
import shutil
import sqlite3
import time
from pathlib import Path

import pandas as pd
import pytest

import dashboard.app as dash
from tests.test_orchestrator import market_open  # noqa: F401  (fixture)
from src import pattern_filter as pf
from src.audit_log import AuditLog
from src.patterns import PatternSignal

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"Authorization": f"Bearer {dash.DASHBOARD_TOKEN}"}


def frame(closes, start="2026-12-01 09:00", freq="3min"):
    idx = pd.date_range(start, periods=len(closes), freq=freq)
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c + 0.5, "low": c - 0.5, "close": c, "volume": 100}, index=idx)


# ---------------------------------------------------------------- the switch

def test_off_by_default_and_per_broker(tmp_path):
    p = tmp_path / "pf.json"
    assert pf.read("ig", p) == {"enabled": False, "allowed": [], "changed_ts": None}
    assert pf.check("ig", "shooting_star", "SELL", p) == (True, None)
    pf.write("ig", True, ["hammer:BUY", "bullish_engulfing:BUY"], p)
    assert pf.check("ig", "hammer", "BUY", p) == (True, None)
    ok, why = pf.check("ig", "inside_bar", "sell", p)
    assert not ok and "inside_bar SELL" in why
    assert pf.check("angel", "inside_bar", "SELL", p) == (True, None)          # other broker untouched
    with pytest.raises(ValueError):
        pf.write("angel", True, [], p)
    pf.write("ig", False, ["hammer:BUY"], p)                                    # off keeps the picks
    assert pf.read("ig", p)["allowed"] == ["hammer:BUY"] and pf.check("ig", "inside_bar", "SELL", p)[0]


# ---------------------------------------------------------------- recorded follow-through

def test_detections_are_scored_as_candles_close(tmp_path):
    log = AuditLog(str(tmp_path / "a.db"))
    conn = log.conn
    df = frame([100, 101, 102])
    pf.record_detections(conn, "X", "MIN_3", df, [PatternSignal("hammer", "BUY", 0.6),
                                                   PatternSignal("inside_bar", "SELL", 0.4)])
    pf.record_detections(conn, "X", "MIN_3", df, [PatternSignal("hammer", "BUY", 0.6)])   # same candle again
    assert conn.execute("SELECT COUNT(*) FROM pattern_outcomes").fetchone()[0] == 2
    pf.update_outcomes(conn, "X", "MIN_3", frame([100, 101, 102, 104.04]))       # one candle later
    m1, m3, done = conn.execute("SELECT move1, move3, done FROM pattern_outcomes WHERE pattern='hammer'").fetchone()
    assert m1 == 2.0 and m3 is None and done == 0
    assert pf.update_outcomes(conn, "X", "MIN_3", frame([100, 101, 102, 104.04, 99.96, 103.02])) == 2
    rows = dict(conn.execute("SELECT pattern, move3 FROM pattern_outcomes").fetchall())
    assert rows == {"hammer": 1.0, "inside_bar": -1.0}                            # SELL: up is against it


def test_a_symbol_no_longer_scanned_is_given_up(tmp_path):
    conn = AuditLog(str(tmp_path / "a.db")).conn
    pf.record_detections(conn, "X", "MIN_3", frame([100, 101]), [PatternSignal("hammer", "BUY", 0.6)])
    conn.execute("UPDATE pattern_outcomes SET ts = ?", (time.time() - 3 * 86400,))
    assert pf.update_outcomes(conn, "X", "MIN_3", frame([1, 2], start="2026-12-05")) == 1


# ---------------------------------------------------------------- stats and suggestions

def seed(log, name, direction, pnls, conf=0.7):
    for i, pnl in enumerate(pnls):
        deal = f"{name}-{direction}-{i}"
        log.log_decision("X", name, direction, 0.6, True, conf, True, None, "opened", deal_id=deal)
        log.log_trade_result("X", deal, pnl)


def test_stats_join_trades_kronos_and_follow_through(tmp_path):
    log = AuditLog(str(tmp_path / "a.db"))
    seed(log, "bullish_engulfing", "BUY", [5, 4, -2, 3, 6] * 2)               # 8 of 10, +32
    seed(log, "shooting_star", "SELL", [-3, -4, 1, -2, -5] * 2)               # losing
    seed(log, "inside_bar", "BUY", [30, -2, -3, -1, -2] * 2)                  # 2 of 10, big winners
    log.log_decision("X", "hammer", "BUY", 0.6, False, 0.3, None, "kronos", "rejected")
    log.log_decision("X", "manual", "BUY", None, None, None, None, None, "opened", deal_id="m1")
    for i in range(25):                                                       # 18 of 25 went its way
        log.conn.execute("INSERT INTO pattern_outcomes (ts, symbol, timeframe, bar_time, pattern, direction, price,"
                         " move1, move2, move3, done) VALUES (?, 'X', 'MIN_3', ?, 'hammer', 'BUY', 100, ?, ?, ?, 1)",
                         (time.time(), str(i), 0.1, 0.2 if i < 18 else -0.2, 0.3))
    log.conn.commit()
    rows = {r["key"]: r for r in pf.stats(log.conn, threshold=0.6)}
    be = rows["bullish_engulfing:BUY"]
    assert be["trades"] == {"count": 10, "wins": 8, "pnl": 32.0, "win_pct": 80.0, "avg_pnl": 3.2}
    assert be["kronos"] == {"asked": 10, "confirmed": 10, "confirmed_pct": 100.0} and be["verdict"] == "win"
    ib = rows["inside_bar:BUY"]
    assert ib["verdict"] == "mixed" and "few big winners" in ib["why"]
    assert rows["shooting_star:SELL"]["verdict"] == "lose"
    h = rows["hammer:BUY"]
    assert h["kronos"]["confirmed"] == 0 and h["live"]["right2"] == 72.0 and h["live"]["samples"] == 25
    assert h["verdict"] == "good"
    assert rows["inside_bar:SELL"]["verdict"] == "few"                         # known pattern, no data
    assert "manual:BUY" not in rows
    seed(log, "scalp VWAP pullback", "SELL", [-1] * 10)
    rows = {r["key"]: r for r in pf.stats(log.conn)}
    assert rows["scalp VWAP pullback:SELL"]["filterable"] is False and rows["hammer:BUY"]["filterable"] is True
    assert pf.stats(log.conn)[-1]["key"] == "scalp VWAP pullback:SELL"           # skill setups listed last
    order = [r["verdict"] for r in pf.stats(log.conn) if r["filterable"]]
    assert order[0] == "win" and order[-1] == "lose"


def test_backtest_scores_detectors_on_stored_candles():
    # a run of hammers (long lower wick, close near the high) each followed by a rise
    rows = []
    p = 100.0
    for i in range(60):
        if i % 6 == 5:
            rows.append({"open": p, "high": p + 0.1, "low": p - 3, "close": p + 0.05})
        else:
            rows.append({"open": p, "high": p + 1.2, "low": p - 0.2, "close": p + 1})
        p = rows[-1]["close"]
    df = pd.DataFrame(rows)
    out = pf.backtest({"X": df})
    assert out["hammer:BUY"]["samples"] >= 5 and out["hammer:BUY"]["right1"] == 100.0
    assert pf.backtest({"short": df.head(10)}) == {}


# ---------------------------------------------------------------- the agent's gate

def test_agent_blocks_unpicked_patterns_after_kronos(tmp_path, monkeypatch, market_open):
    from tests.test_orchestrator import SYMBOL, FakeBroker, engulfing_bars, make_worker
    monkeypatch.setattr(pf, "SWITCH_PATH", tmp_path / "pf.json")
    broker = FakeBroker()
    broker.bars = engulfing_bars()
    worker, audit, _ = make_worker(tmp_path, broker)
    pf.write(worker._broker_label(), True, ["hammer:BUY"])
    worker.poll_once()
    assert broker.kinds() == [] and audit.get_active_position(SYMBOL) is None
    row = audit.conn.execute("SELECT action, kronos_confirmed, risk_reason FROM decisions").fetchone()
    assert row[0] == "rejected" and row[1] == 1 and "bullish_engulfing BUY" in row[2]
    # the detection is recorded either way, for the card
    assert audit.conn.execute("SELECT pattern FROM pattern_outcomes").fetchone()[0] == "bullish_engulfing"


def test_agent_trades_picked_patterns_and_everything_when_off(tmp_path, monkeypatch, market_open):
    from tests.test_orchestrator import FakeBroker, engulfing_bars, make_worker
    monkeypatch.setattr(pf, "SWITCH_PATH", tmp_path / "pf.json")
    for allowed, enabled in ((["bullish_engulfing:BUY"], True), (["hammer:BUY"], False)):
        d = tmp_path / f"{enabled}"
        d.mkdir()
        broker = FakeBroker()
        broker.bars = engulfing_bars()
        worker, _, _ = make_worker(d, broker)
        pf.write(worker._broker_label(), enabled, allowed)
        worker.poll_once()
        assert broker.kinds() == ["entry"]


# ---------------------------------------------------------------- dashboard

@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config" / "config.example.yaml", cfg_path)
    monkeypatch.setattr(dash, "CONFIG_PATH", cfg_path)
    db = tmp_path / "audit.db"
    seed(AuditLog(str(db)), "hammer", "BUY", [1, 2, 3, 4, 5] * 2)
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "PATTERN_FILTER_PATH", tmp_path / "pf.json")
    dash.app.config["TESTING"] = True
    with dash.app.test_client() as c:
        yield c, tmp_path


def test_endpoint_reads_saves_and_validates(client):
    c, tmp = client
    d = c.get("/api/pattern_filter", headers=AUTH).get_json()
    assert d["enabled"] is False and d["allowed"] == []
    rows = {r["key"]: r for r in d["rows"]}
    assert rows["hammer:BUY"]["verdict"] == "win" and rows["hammer:BUY"]["trades"]["count"] == 10
    assert c.post("/api/pattern_filter", json={"enabled": True, "allowed": []}, headers=AUTH).status_code == 400
    assert c.post("/api/pattern_filter", json={"enabled": "on", "allowed": ["hammer:BUY"]}, headers=AUTH).status_code == 400
    assert c.post("/api/pattern_filter", json={"enabled": True, "allowed": ["hammer"]}, headers=AUTH).status_code == 400
    r = c.post("/api/pattern_filter", json={"enabled": True, "allowed": ["hammer:BUY"]}, headers=AUTH)
    assert r.status_code == 200 and r.get_json()["enabled"] is True
    saved = json.loads((tmp / "pf.json").read_text())
    assert list(saved.values())[0]["allowed"] == ["hammer:BUY"]
    assert c.post("/api/pattern_filter", json={"enabled": False, "allowed": []}).status_code in (401, 403)


def test_card_is_on_the_command_center():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert 'id="pfl-card"' in html and "/api/pattern_filter" in html

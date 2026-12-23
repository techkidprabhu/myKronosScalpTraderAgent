"""Reliability fixes: snapshot retention, real close fills, session time zone,
and unfilled entries giving back the day's trade count."""
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from src import audit_log as al
from src import orchestrator as orch
from src import scalp_engine
from src.audit_log import AuditLog
from tests.test_orchestrator import SYMBOL, FakeBroker, engulfing_bars, make_worker, market_open  # noqa: F401


# ---- 1. snapshots keep 35 days of 'scanning' for the Kronos Scorecard ----------

def _rows(log, n, stage, ts):
    log.conn.executemany("INSERT INTO snapshots (ts, symbol, price, stage, details) VALUES (?, 'X', 1, ?, '{}')",
                         [(ts, stage)] * n)
    log.conn.commit()


def test_scanning_history_survives_busy_days(tmp_path):
    log = AuditLog(str(tmp_path / "a.db"))
    now = time.time()
    _rows(log, 300, "scanning", now - 20 * 86400)       # verdict prices from 20 days ago
    _rows(log, 300, "scanning", now - 40 * 86400)       # older than the scorecard window
    _rows(log, 300, "monitoring", now - 5 * 86400)      # old position heartbeats
    _rows(log, 3000, "monitoring", now - 60)            # a busy last hour
    log.prune_snapshots(now)
    left = dict(log.conn.execute("SELECT stage || ':' || CAST(? - ts > 30 * 86400 AS TEXT), COUNT(*) FROM snapshots "
                                 "GROUP BY 1", (now,)).fetchall())
    assert left.get("scanning:0") == 300                 # 20 days old: kept
    assert "scanning:1" not in left                       # 40 days old: gone
    total_mon = log.conn.execute("SELECT COUNT(*) FROM snapshots WHERE stage='monitoring'").fetchone()[0]
    assert total_mon == 3000                              # 5-day-old heartbeats gone, recent kept


def test_newest_rows_always_kept_and_hard_cap(tmp_path, monkeypatch):
    log = AuditLog(str(tmp_path / "a.db"))
    now = time.time()
    _rows(log, 50, "monitoring", now - 10 * 86400)
    log.prune_snapshots(now)                              # fewer than SNAPSHOT_MIN_RECENT: nothing goes
    assert log.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 50
    monkeypatch.setattr(al, "SNAPSHOT_MAX_ROWS", 2500)
    _rows(log, 3000, "scanning", now)
    log.prune_snapshots(now)
    assert log.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 2500


def test_writes_no_longer_cut_the_table_to_2000(tmp_path):
    log = AuditLog(str(tmp_path / "a.db"))
    for _ in range(2600):
        log.log_snapshot("X", 1.0, "scanning")
    assert log.conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 2600


# ---- 2. a software close books the broker's fill, not the last price ----------

def test_close_fill_waits_for_the_broker(tmp_path, monkeypatch):
    worker, _, _ = make_worker(tmp_path, FakeBroker())
    monkeypatch.setattr(orch.time, "sleep", lambda s: None)
    seq = iter([{"active": True, "filled": 0, "avg_fill_price": None, "status": "SUBMITTED"},
                {"active": True, "filled": 0, "avg_fill_price": None, "status": "SUBMITTED"},
                {"active": False, "filled": 10, "avg_fill_price": 204.62, "status": "FILLED"}])
    worker.broker.get_order_state = lambda oid: next(seq)
    assert worker._close_fill_price("9", 205.0) == 204.62


def test_close_fill_falls_back_after_the_wait(tmp_path, monkeypatch):
    worker, _, _ = make_worker(tmp_path, FakeBroker())
    monkeypatch.setattr(orch.time, "sleep", lambda s: None)
    worker.broker.get_order_state = lambda oid: {"active": True, "filled": 0, "avg_fill_price": None, "status": "SUBMITTED"}
    assert worker._close_fill_price("9", 205.0) == 205.0
    worker.broker.get_order_state = lambda oid: {"active": True, "filled": 4, "avg_fill_price": 204.9, "status": "PARTIAL"}
    assert worker._close_fill_price("9", 205.0) == 204.9
    def boom(oid):
        raise RuntimeError("offline")
    worker.broker.get_order_state = boom
    assert worker._close_fill_price("9", 205.0) == 205.0


# ---- 3. the scalp session starts at the market's own midnight -----------------

def _bars(start_utc, n, minutes=60):
    idx = pd.date_range(start_utc, periods=n, freq=f"{minutes}min")      # naive UTC, like bars_to_df
    c = np.linspace(100, 101, n)
    return pd.DataFrame({"open": c, "high": c + .1, "low": c - .1, "close": c, "volume": 1000.0}, index=idx)


def test_session_uses_the_market_time_zone():
    df = _bars("2026-12-21 13:00", 14)                   # 13:00 UTC day 1 .. 02:00 UTC day 2
    assert len(scalp_engine._session(df)) == 3            # UTC: only 00:00-02:00 of day 2
    tokyo = scalp_engine._session(df, ZoneInfo("Asia/Tokyo"))
    assert len(tokyo) == 12                               # 15:00 UTC onwards is day 2 in Tokyo
    ny = scalp_engine._session(df, ZoneInfo("America/New_York"))
    assert len(ny) == 14                                  # all of it is 21 Dec in New York


def test_session_without_tz_unchanged():
    df = _bars("2026-12-21 14:30", 10, minutes=3)
    assert len(scalp_engine._session(df)) == len(scalp_engine._session(df, ZoneInfo("America/New_York"))) == 10


# ---- 4. an entry that never filled doesn't use up max_trades_per_day ----------

def test_unfilled_entry_gives_the_count_back(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    broker.bars = engulfing_bars()
    worker, audit, risk = make_worker(tmp_path, broker)
    worker.poll_once()
    pos = audit.get_active_position(SYMBOL)
    assert pos["status"] == "pending_entry" and risk.state.trades_today == 1
    broker.cancel_order(int(pos["entry_order_id"]))      # expired / cancelled with nothing filled
    worker.monitor_position()
    assert audit.get_active_position(SYMBOL) is None
    assert risk.state.trades_today == 0
    assert SYMBOL in risk.state.last_trade_time           # the cooldown still runs


def test_count_give_back_only_for_today(tmp_path):
    from tests.test_prev_candle_stop import rm
    r = rm()
    r.mark_trade_opened("A")
    r.mark_trade_unfilled("A", time.time() - 3 * 86400)   # submitted on an earlier day
    assert r.state.trades_today == 1
    r.mark_trade_unfilled("A", time.time())
    assert r.state.trades_today == 0
    r.mark_trade_unfilled("A", time.time())               # never below zero
    assert r.state.trades_today == 0

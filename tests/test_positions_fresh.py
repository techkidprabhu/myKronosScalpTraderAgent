"""After a manual order finishes, the dashboard reads positions from the
broker itself (moomoo: refresh_cache=True) instead of a cache that can lag a fill."""
import sqlite3
import time
from types import SimpleNamespace

import pytest

import dashboard.app as dash
from src.audit_log import AuditLog
from tests.test_moomoo_client import RET_OK, TrdEnv, make_client


class Counting:
    def __init__(self):
        self.calls = []

    def get_open_positions(self, refresh=False):
        self.calls.append(("positions", refresh))
        return [{"symbol": "US.NFLX", "quantity": 0 if refresh else 1}]

    def get_open_orders(self, refresh=False):
        self.calls.append(("orders", refresh))
        return []


class Plain:
    """A broker with no cache of its own (no `refresh` argument)."""
    def __init__(self):
        self.calls = 0

    def get_open_positions(self):
        self.calls += 1
        return []

    def get_open_orders(self):
        return []


@pytest.fixture
def snap(monkeypatch):
    monkeypatch.setattr(dash, "_broker_cache", {})
    monkeypatch.setattr(dash, "_mirror", lambda: None)
    monkeypatch.setattr(dash, "current_spec", lambda: SimpleNamespace(name="moomoo", adapter="moomoo"))
    return dash._broker_snapshot


def test_cache_as_usual_without_a_manual_order(snap):
    c = Counting()
    snap(c)
    snap(c)
    assert c.calls == [("positions", False), ("orders", False)]          # the second call was cached


def test_fresh_read_after_a_manual_order_at_most_every_few_seconds(snap, monkeypatch):
    c = Counting()
    snap(c)                                                              # cached view: NFLX 1
    pos, _ = snap(c, fresh=True)
    assert c.calls[-2:] == [("positions", True), ("orders", True)] and pos[0]["quantity"] == 0
    n = len(c.calls)
    snap(c, fresh=True)                                                  # within FRESH_MIN_GAP_SECONDS: cache
    assert len(c.calls) == n
    real = time.time
    monkeypatch.setattr(dash.time, "time", lambda: real() + dash.FRESH_MIN_GAP_SECONDS + 1)
    snap(c, fresh=True)
    assert c.calls[-1] == ("orders", True)


def test_brokers_without_their_own_cache_are_just_asked_again(snap):
    p = Plain()
    snap(p)
    snap(p, fresh=True)
    assert p.calls == 2


def test_manual_order_just_finished(tmp_path):
    AuditLog(str(tmp_path / "a.db"))
    conn = sqlite3.connect(tmp_path / "a.db")
    assert dash._manual_order_just_finished(conn) is False
    conn.execute("INSERT INTO manual_orders (ts, symbol, action, status, done_ts) VALUES (?, 'US.NFLX', 'CLOSE', 'done', ?)",
                 (time.time() - 5, time.time() - 2))
    assert dash._manual_order_just_finished(conn) is True
    conn.execute("UPDATE manual_orders SET done_ts = ?", (time.time() - dash.FRESH_AFTER_MANUAL_SECONDS - 5,))
    assert dash._manual_order_just_finished(conn) is False
    conn.execute("INSERT INTO manual_orders (ts, symbol, action, status) VALUES (?, 'US.NFLX', 'BUY', 'queued')", (time.time(),))
    assert dash._manual_order_just_finished(conn) is False             # still queued: nothing to refresh yet


def test_moomoo_asks_the_server_only_when_told():
    import pandas as pd
    client = make_client("US")
    client.trade_ctx.position_list_query.return_value = (RET_OK, pd.DataFrame([]))
    client.trade_ctx.order_list_query.return_value = (RET_OK, pd.DataFrame([]))
    client.get_open_positions()
    assert "refresh_cache" not in client.trade_ctx.position_list_query.call_args.kwargs     # the agent's path
    client.get_open_positions(refresh=True)
    assert client.trade_ctx.position_list_query.call_args.kwargs == {"refresh_cache": True, "trd_env": TrdEnv.SIMULATE, "acc_id": 123}
    client.get_open_orders(refresh=True)
    assert client.trade_ctx.order_list_query.call_args.kwargs["refresh_cache"] is True

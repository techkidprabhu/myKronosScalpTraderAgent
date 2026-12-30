"""When the broker reports a fill without a price (IG, when its own stop or
limit closed the deal), the exit is booked at the order's level - not the
entry, which recorded those trades as P&L 0."""
import json

import pytest

from tests.test_orchestrator import SYMBOL, FakeBroker, engulfing_bars, make_worker, market_open  # noqa: F401


def open_trade(tmp_path):
    broker = FakeBroker()
    broker.bars = engulfing_bars()
    worker, audit, risk = make_worker(tmp_path, broker)
    worker.poll_once()
    pos = audit.get_active_position(SYMBOL)
    broker.fill(int(pos["entry_order_id"]), price=71.70)
    broker.held = int(pos["quantity"])
    worker.monitor_position()
    pos = audit.get_active_position(SYMBOL)
    assert pos["status"] == "open" and pos["stop_order_id"]
    return broker, worker, audit, pos


def last_result(audit):
    row = audit.conn.execute("SELECT pnl, details FROM trade_results ORDER BY id DESC LIMIT 1").fetchone()
    return row[0], json.loads(row[1])


def test_stop_filled_without_a_price_is_booked_at_the_stop(tmp_path, market_open):  # noqa: F811
    broker, worker, audit, pos = open_trade(tmp_path)
    real = broker.get_order_state
    stop_id = pos["stop_order_id"]
    broker.get_order_state = lambda oid: ({"status": "FILLED", "active": False, "quantity": pos["quantity"],
                                           "filled": pos["quantity"], "avg_fill_price": None}
                                          if str(oid) == str(stop_id) else real(oid))
    broker.held = 0
    worker.monitor_position()
    pnl, det = last_result(audit)
    assert det["reason"] == "stop-loss" and det["exit_estimated"] is True
    assert det["exit"] == pytest.approx(float(pos["current_stop"]))
    assert pnl == pytest.approx((float(pos["current_stop"]) - 71.70) * float(pos["quantity"]))
    assert pnl < 0


def test_target_filled_without_a_price_is_booked_at_the_target(tmp_path, market_open):  # noqa: F811
    broker, worker, audit, pos = open_trade(tmp_path)
    real = broker.get_order_state
    tid = pos["target_order_id"]
    broker.get_order_state = lambda oid: ({"status": "FILLED", "active": False, "quantity": pos["quantity"],
                                           "filled": pos["quantity"], "avg_fill_price": None}
                                          if str(oid) == str(tid) else real(oid))
    broker.held = 0
    worker.monitor_position()
    pnl, det = last_result(audit)
    assert det["reason"] == "target" and det["exit_estimated"] is True and pnl > 0
    assert det["exit"] == pytest.approx(float(pos["target"]))


def test_reported_price_is_used_and_not_marked(tmp_path, market_open):  # noqa: F811
    broker, worker, audit, pos = open_trade(tmp_path)
    real = broker.get_order_state
    stop_id = pos["stop_order_id"]
    broker.get_order_state = lambda oid: ({"status": "FILLED", "active": False, "quantity": pos["quantity"],
                                           "filled": pos["quantity"], "avg_fill_price": 70.5}
                                          if str(oid) == str(stop_id) else real(oid))
    broker.held = 0
    worker.monitor_position()
    pnl, det = last_result(audit)
    assert det["exit"] == 70.5 and "exit_estimated" not in det


def test_unknown_leg_falls_back_to_the_live_price_not_the_entry(tmp_path, market_open):  # noqa: F811
    broker, worker, audit, pos = open_trade(tmp_path)
    broker.price = 71.10
    worker._finish_exit(pos, "stop-loss", [(int(pos["quantity"]), None)])
    pnl, det = last_result(audit)
    assert det["exit"] == pytest.approx(71.10) and det["exit_estimated"] is True
    assert pnl == pytest.approx((71.10 - 71.70) * float(pos["quantity"]))

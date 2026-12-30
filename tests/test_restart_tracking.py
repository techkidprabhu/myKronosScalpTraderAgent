"""Trades must not be lost across restarts: IG deal levels survive on disk,
and a position that vanished is priced from the broker's own history."""
import json
import time
from types import SimpleNamespace

import pytest

from tests.test_ig_attached_exits import igp, position  # noqa: F401 - fixture


def test_ig_levels_survive_a_restart(igp, monkeypatch):  # noqa: F811
    from src.brokers.ig import IGClient
    igp.http.positions = [position("P1", "E", "BUY", 2, 100.0)]
    igp.place_stop_order("E", "SELL", 2, 99.5)
    igp.place_target_order("E", "SELL", 2, 101.25)
    saved = json.loads(igp.levels_file.read_text())
    assert saved["P1"]["stop"] == 99.5 and saved["P1"]["limit"] == 101.25 and saved["P1"]["symbol"] == "E"
    again = IGClient(market="US", session=igp.http)                # the restarted agent
    assert again._levels["P1"]["stop"] == 99.5
    igp.http.positions = []                                       # IG closed it while we were down
    leg, level, size = again._closed_by(("P1",))
    assert leg in ("STOP", "LIMIT") and level is not None and size == 2
    igp.levels_file.unlink()                                      # what a restart used to look like
    forgetful = IGClient(market="US", session=igp.http)
    assert forgetful._closed_by(("P1",))[1] is None               # no price: booked as P&L 0 / dropped


def test_old_or_damaged_levels_are_ignored(igp):  # noqa: F811
    from src.brokers.ig import IGClient, LEVELS_KEEP_DAYS
    igp.levels_file.write_text(json.dumps({"OLD": {"stop": 1, "ts": time.time() - (LEVELS_KEEP_DAYS + 1) * 86400},
                                           "NEW": {"stop": 2, "ts": time.time()}}))
    assert set(IGClient(market="US", session=igp.http)._levels) == {"NEW"}
    igp.levels_file.write_text("{not json")
    assert IGClient(market="US", session=igp.http)._levels == {}


def test_ig_history_gives_the_closing_level(igp):  # noqa: F811
    igp.http.activity = [{"date": "2026-12-30T01:48:00", "epic": "E", "level": 0.5351,
                          "details": {"level": 0.5351, "actions": [{"actionType": "POSITION_CLOSED"}]}}]
    info = igp.closed_position_info("E", "BUY", 1.25, time.time() - 900, deal_ids=["P9"])
    assert info == {"exit": 0.5351, "leg": None}
    igp.http.activity = [{"date": "2026-12-30T01:48:00", "epic": "E", "level": 99.4,
                          "details": {"level": 99.4, "actions": [{"actionType": "STOP_ORDER_FILLED"}]}}]
    assert igp.closed_position_info("E", "BUY", 2, None, deal_ids=["P1"]) == {"exit": 99.4, "leg": "STOP"}
    igp.http.activity = []
    assert igp.closed_position_info("E", "BUY", 2, None, deal_ids=["P1"]) is None


def test_tiger_closing_fills_are_averaged():
    from src.brokers.tiger import TigerClient
    t = TigerClient.__new__(TigerClient)
    t.account = "A"
    o = lambda action, filled, px: SimpleNamespace(action=action, filled=filled, avg_fill_price=px)
    t.trade_client = SimpleNamespace(get_filled_orders=lambda **kw: [o("BUY", 1200, 4.10), o("SELL", 800, 4.05),
                                                                      o("SELL", 400, 4.02)])
    info = t.closed_position_info("C6L.SI", "BUY", 1200, time.time() - 3600)
    assert info["exit"] == pytest.approx((800 * 4.05 + 400 * 4.02) / 1200)
    t.trade_client = SimpleNamespace(get_filled_orders=lambda **kw: (_ for _ in ()).throw(RuntimeError("down")))
    assert t.closed_position_info("C6L.SI", "BUY", 1200, None) is None

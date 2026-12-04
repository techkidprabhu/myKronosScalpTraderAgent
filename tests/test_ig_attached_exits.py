"""IG exits are set ON the position (stopLevel / limitLevel), so nothing is
left behind to open a new position when a trade closes another way - the
bug that left ten orphan deals on 24-25 Nov 2026. Also: an exit order the
broker can't find no longer stops the agent checking the trade, and the
unmanaged alert counts every IG deal and every stray order."""
import time
from types import SimpleNamespace

import pytest

from src.brokers.base import BrokerError
from src.brokers.ig import _handle
from tests.test_brokers import FakeIGHttp, FakeResp, ig  # noqa: F401 - fixture


class PositionsHttp(FakeIGHttp):
    """Keeps stop/limit levels the client PUTs on a position."""

    def __init__(self):
        super().__init__()
        self.puts = []

    def request(self, method, url, headers=None, json=None, params=None, timeout=None):
        path = url.split("/gateway/deal", 1)[1]
        if method == "PUT" and path.startswith("/positions/otc/"):
            self.calls.append((method, path, json, headers))
            deal = path.rsplit("/", 1)[1]
            self.puts.append((deal, json))
            for item in self.positions:
                if item["position"]["dealId"] == deal:
                    item["position"]["stopLevel"] = json["stopLevel"]
                    item["position"]["limitLevel"] = json["limitLevel"]
            return FakeResp(200, {"dealReference": "AMEND"})
        return super().request(method, url, headers, json, params, timeout)


def position(deal, epic, direction, size, level, bid=None):
    return {"position": {"dealId": deal, "size": size, "direction": direction, "level": level, "currency": "USD"},
            "market": {"epic": epic, "bid": bid or level, "offer": (bid or level) + 0.2}}


@pytest.fixture
def igp(monkeypatch):
    from src.brokers.ig import IGClient
    for k, v in {"IG_API_KEY": "key", "IG_USERNAME": "user", "IG_PASSWORD": "pw"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("src.brokers.ig.time.sleep", lambda s: None)
    return IGClient(market="US", session=PositionsHttp())


def test_stop_and_target_are_set_on_the_position_not_as_working_orders(igp):
    igp.http.positions = [position("P1", "E", "BUY", 2, 100.0)]
    stop = igp.place_stop_order("E", "SELL", 2, 99.5)
    target = igp.place_target_order("E", "SELL", 2, 101.25)
    assert stop == "STOP:P1" and target == "LIMIT:P1"
    assert igp.http.puts[-1] == ("P1", {"stopLevel": 99.5, "limitLevel": 101.25, "guaranteedStop": False,
                                        "trailingStop": False})
    assert not [c for c in igp.http.calls if c[1] == "/workingorders/otc"]
    assert igp.get_order_state(stop)["active"] and igp.get_order_state(target)["status"] == "WORKING"


def test_modify_and_cancel_keep_the_other_level(igp):
    igp.http.positions = [position("P1", "E", "BUY", 2, 100.0)]
    stop = igp.place_stop_order("E", "SELL", 2, 99.5)
    target = igp.place_target_order("E", "SELL", 2, 101.25)
    igp.modify_stop_order(stop, 99.9)
    assert igp.http.puts[-1][1]["stopLevel"] == 99.9 and igp.http.puts[-1][1]["limitLevel"] == 101.25
    igp.cancel_order(target)
    assert igp.http.puts[-1][1]["limitLevel"] is None and igp.http.puts[-1][1]["stopLevel"] == 99.9


def test_a_short_gets_its_stop_above_and_only_its_own_side_is_touched(igp):
    igp.http.positions = [position("S1", "E", "SELL", 1, 100.0), position("L9", "F", "BUY", 1, 50.0)]
    assert igp.place_stop_order("E", "BUY", 1, 100.8) == "STOP:S1"
    assert [d for d, _ in igp.http.puts] == ["S1"]
    with pytest.raises(BrokerError, match="No open long E"):
        igp.place_stop_order("E", "SELL", 1, 99.0)


def test_once_the_position_has_gone_the_leg_that_closed_it_is_filled(igp):
    igp.http.positions = [position("P1", "E", "BUY", 2, 100.0)]
    stop = igp.place_stop_order("E", "SELL", 2, 99.5)
    target = igp.place_target_order("E", "SELL", 2, 101.25)
    igp.http.positions = []
    igp.http.activity = [{"status": "ACCEPTED", "details": {"level": 101.3, "size": 2,
                                                           "actions": [{"actionType": "LIMIT_ORDER_FILLED"}]}}]
    assert igp.get_order_state(target) == {"status": "FILLED", "active": False, "quantity": 2, "filled": 2,
                                           "avg_fill_price": 101.3}
    assert igp.get_order_state(stop)["status"] == "CANCELLED"
    igp.cancel_order(stop)                                     # nothing left to cancel: no request
    assert len(igp.http.puts) == 2


def test_without_activity_a_loss_is_the_stop_and_a_profit_the_target(igp):
    igp.http.positions = [position("P1", "E", "BUY", 2, 100.0)]
    stop = igp.place_stop_order("E", "SELL", 2, 99.5)
    igp.place_target_order("E", "SELL", 2, 101.25)
    igp.http.positions, igp.http.activity = [], [{"status": "ACCEPTED", "details": {
        "level": 99.45, "size": 2, "actions": [{"actionType": "POSITION_CLOSED"}]}}]
    st = igp.get_order_state(stop)
    assert st["filled"] == 2 and st["avg_fill_price"] == 99.45


def test_old_working_order_ids_still_work(igp):
    igp.http.working = [{"workingOrderData": {"dealId": "W1", "epic": "E", "direction": "SELL",
                                              "orderSize": 2, "orderLevel": 99.5, "orderType": "STOP"}}]
    assert igp.get_order_state("W1")["active"] is True
    igp.cancel_order("W1")
    assert igp.http.calls[-1][1] == "/workingorders/otc/W1"
    assert _handle("W1") is None and _handle("STOP:A,B") == ("STOP", ["A", "B"])


# ---------------------------------------------------------------- the agent side

import src.orchestrator as orch  # noqa: E402
from tests.test_orchestrator import SYMBOL, FakeBroker, open_position  # noqa: E402


def test_an_unknown_exit_order_no_longer_stops_the_time_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(orch, "is_market_open", lambda market: True)
    broker = FakeBroker()
    worker, audit, _, stop_id, target_id = open_position(tmp_path, broker)
    worker.max_hold_minutes = 15
    real = broker.get_order_state
    broker.get_order_state = lambda oid: (_ for _ in ()).throw(BrokerError("IG order not found")) \
        if str(oid) == str(target_id) else real(oid)
    broker.price = 71.9
    audit.conn.execute("UPDATE positions SET opened_ts = opened_ts - 16*60 WHERE symbol=?", (SYMBOL,))
    audit.conn.commit()
    broker.placed.clear()
    worker.monitor_position()                     # before the fix: BrokerError, every cycle, forever
    assert broker.kinds() == ["close"] and audit.get_active_position(SYMBOL) is None


def test_unmanaged_alert_adds_up_every_deal_and_lists_stray_orders_on_traded_symbols(tmp_path):
    from src.orchestrator import Orchestrator, UNMANAGED_KEY
    from src.audit_log import AuditLog
    o = Orchestrator.__new__(Orchestrator)
    o.unmanaged_mode, o.reconcile_missing, o.broker_label = "alert", False, "IG"
    o.audit_log = AuditLog(str(tmp_path / "a.db"))
    o.reporter = SimpleNamespace(send=lambda m: setattr(o, "_sent", m))
    o.audit_log.record_pending_entry("CC.D.CL", "BUY", 1, 100.0, 99.0, 102.0, "D9")
    o.broker = SimpleNamespace(
        get_open_positions=lambda: [{"symbol": "USDSGD", "quantity": 0.5, "unrealized_pnl": 10.0}] * 7 +
                                   [{"symbol": "CC.D.CL", "quantity": 1, "unrealized_pnl": 1.0}],
        get_open_orders=lambda: [{"id": "OLD", "symbol": "CC.D.CL", "action": "SELL", "quantity": 1,
                                  "order_type": "STOP", "status": "WORKING"}])
    o._check_unmanaged(now=time.time())
    u = o.audit_log.get_kv(UNMANAGED_KEY)
    assert u["positions"] == [{"symbol": "USDSGD", "quantity": 3.5, "average_cost": None, "market_price": None,
                               "unrealized_pnl": 70.0, "deals": 7}]
    assert [x["id"] for x in u["orders"]] == ["OLD"] and u["orders"][0]["tracked_symbol"] is True
    assert "USDSGD LONG 3.5 in 7 deals" in o._sent


def test_a_network_error_is_not_mistaken_for_a_gone_order(tmp_path, monkeypatch):
    monkeypatch.setattr(orch, "is_market_open", lambda market: True)
    broker = FakeBroker()
    worker, audit, _, stop_id, target_id = open_position(tmp_path, broker)
    worker.max_hold_minutes = 15
    broker.get_order_state = lambda oid: (_ for _ in ()).throw(BrokerError("IG GET /workingorders failed (503)"))
    audit.conn.execute("UPDATE positions SET opened_ts = opened_ts - 16*60 WHERE symbol=?", (SYMBOL,))
    audit.conn.commit()
    broker.placed.clear()
    with pytest.raises(BrokerError):
        worker.monitor_position()                 # state unknown: nothing closed or re-placed this cycle
    assert broker.placed == [] and audit.get_active_position(SYMBOL) is not None


# ---------------------------------------------------------------- cancel = no longer set (4 Dec 2026)

def test_a_cancelled_level_is_cancelled_while_the_position_is_still_open(igp):
    igp.http.positions = [position("P1", "E", "BUY", 2, 100.0)]
    stop = igp.place_stop_order("E", "SELL", 2, 99.5)
    target = igp.place_target_order("E", "SELL", 2, 101.25)
    igp.cancel_order(stop)
    assert igp.get_order_state(stop) == {"status": "CANCELLED", "active": False, "quantity": 0,
                                         "filled": 0, "avg_fill_price": None}
    assert igp.get_order_state(target)["status"] == "WORKING"     # the other level is untouched
    puts = len(igp.http.puts)
    igp.cancel_order(stop)                                         # already off: no second request
    assert len(igp.http.puts) == puts


def test_a_software_exit_on_ig_closes_instead_of_waiting_forever(igp, tmp_path, monkeypatch):
    """The 4 Dec bug end to end: cancel both levels, see them cancelled,
    close at market, book the trade."""
    from tests.test_orchestrator import make_worker
    monkeypatch.setattr(orch, "is_market_open", lambda market: True)
    monkeypatch.setattr(orch, "CANCEL_SETTLE_SECONDS", 0)
    igp.http.positions = [position("P1", "E", "BUY", 2, 100.0, bid=98.0)]
    stop = igp.place_stop_order("E", "SELL", 2, 99.5)
    target = igp.place_target_order("E", "SELL", 2, 101.25)
    worker, audit, _ = make_worker(tmp_path, igp)
    worker.symbol = "E"
    audit.record_pending_entry("E", "BUY", 2, 100.0, 99.5, 101.25, "P1")
    audit.mark_position_open("E", 2, 100.0, stop, target, 99.5, 101.25)
    closed = []
    igp.close_position = lambda sym, d, q: (closed.append((sym, d, q)), igp.http.positions.clear(), "C1")[-1]
    worker._software_exit(audit.get_active_position("E"), "stop-loss", 98.0)
    assert closed == [("E", "SELL", 2)] and audit.get_active_position("E") is None


# ---------------------------------------------------------------- ghost pending entries (4 Dec 2026)

def _ghost(tmp_path, held=0):
    from tests.test_orchestrator import make_worker
    broker = FakeBroker()
    worker, audit, _ = make_worker(tmp_path, broker)
    audit.record_pending_entry(SYMBOL, "BUY", 1, 100.0, 99.0, 102.0, "GONE1")
    gone = BrokerError('IG DELETE /workingorders/otc/GONE1 failed (404): '
                       '{"errorCode":"error.service.delete.working.order.not.found"}')
    broker.get_order_state = lambda oid: (_ for _ in ()).throw(BrokerError("IG order GONE1 not found"))
    broker.cancel_order = lambda oid: (_ for _ in ()).throw(gone)
    broker.get_position_quantity = lambda sym: held
    return worker, audit


def test_a_pending_entry_whose_order_is_gone_is_cleared_when_nothing_is_held(tmp_path):
    worker, audit = _ghost(tmp_path)
    worker.monitor_position()                        # before: BrokerError every cycle, row stuck forever
    assert audit.get_active_position(SYMBOL) is None


def test_manual_close_of_such_an_entry_clears_it_instead_of_failing(tmp_path):
    worker, audit = _ghost(tmp_path)
    assert "no longer at the broker" in worker.manual_close()
    assert audit.get_active_position(SYMBOL) is None


def test_a_ghost_entry_is_kept_when_the_symbol_is_actually_held(tmp_path):
    worker, audit = _ghost(tmp_path, held=1)
    worker.monitor_position()
    assert audit.get_active_position(SYMBOL)["status"] == "pending_entry"
    with pytest.raises(RuntimeError, match="is held"):
        worker.manual_close()

"""Live ticks for the Live Terminal: Angel WebSocket packets, the IG stream's
latest tick, the agent-side publisher (off unless switched on), and the
dashboard's switch and /api/ticks stream. Display only."""
import json
import shutil
import struct
import time
from pathlib import Path

import pytest

import dashboard.app as dash
from src import live_ticks
from src.audit_log import AuditLog
from src.brokers import angel_stream, ig_stream
from src.brokers.angel import AngelClient
from src.brokers.data_source import DataRoutedBroker

from tests.test_ig24 import Update, make_stream
from tests.test_india_brokers import SCRIP, FakeSmart

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"Authorization": f"Bearer {dash.DASHBOARD_TOKEN}"}


def packet(token, ltp_paise, mode=2, ex=1, ts_ms=1_796_000_000_000, vol=12345):
    head = bytes([mode, ex]) + token.encode().ljust(25, b"\x00") + struct.pack("<qqq", 7, ts_ms, ltp_paise)
    if mode == 1:
        return head
    body = struct.pack("<qqq", 10, ltp_paise, vol) + struct.pack("<dd", 1.0, 2.0) + \
        struct.pack("<qqqq", 140000, 142000, 139000, 140500)
    return head + body


# ---------------------------------------------------------------- Angel wire format

def test_parse_ltp_and_quote_packets():
    q = angel_stream.parse_packet(packet("2885", 141025, mode=1))
    assert q == {"token": "2885", "exchange_type": 1, "mode": 1, "ts_ms": 1_796_000_000_000, "ltp": 1410.25}
    q = angel_stream.parse_packet(packet("2885", 141025))
    assert q["ltp"] == 1410.25 and q["volume"] == 12345
    assert (q["day_open"], q["day_high"], q["day_low"], q["prev_close"]) == (1400.0, 1420.0, 1390.0, 1405.0)
    assert angel_stream.parse_packet(b"pong") is None
    assert angel_stream.parse_packet(bytes([0, 1]) + b"\x00" * 60) is None      # not a price packet


class FakeWS:
    def __init__(self):
        self.sent = []

    def send(self, m):
        self.sent.append(m)


def test_angel_ticks_subscribe_unsubscribe_and_map_tokens():
    t = angel_stream.AngelTicks("jwt", "key", "C1", "feed")
    assert t.headers["Authorization"] == "Bearer jwt" and t.headers["x-feed-token"] == "feed"
    t.set_symbols({"NSE.RELIANCE": (1, "2885")})          # not connected yet: nothing sent
    ws = FakeWS()
    t._ws = ws
    t._stop.set()                                         # keep the heartbeat thread from running
    t._on_open(ws)
    sub = json.loads(ws.sent[0])
    assert sub["action"] == 1 and sub["params"]["mode"] == 2
    assert sub["params"]["tokenList"] == [{"exchangeType": 1, "tokens": ["2885"]}]
    t.set_symbols({"NSE.ITC": (1, "1660")})
    drop, add = (json.loads(m) for m in ws.sent[1:3])
    assert drop["action"] == 0 and drop["params"]["tokenList"][0]["tokens"] == ["2885"]
    assert add["action"] == 1 and add["params"]["tokenList"][0]["tokens"] == ["1660"]
    t.on_packet(packet("1660", 43210))
    t.on_packet(packet("2885", 141025))                    # no longer wanted: ignored
    assert set(t.quotes) == {"NSE.ITC"} and t.quotes["NSE.ITC"]["price"] == 432.10
    with pytest.raises(ValueError):
        angel_stream.AngelTicks("", "key", "C1", "feed")


def test_angel_client_starts_ticks_with_the_login_tokens(monkeypatch):
    started = []
    monkeypatch.setattr(angel_stream.AngelTicks, "start", lambda self: started.append(self))
    monkeypatch.setenv("ANGEL_API_KEY", "k")
    api = FakeSmart()
    api.access_token, api.feed_token = "jwt", "feed"
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    a.account = "C1"
    assert a.start_live_ticks(["NSE.RELIANCE", "NSE:ITC", "NSE.NOPE"]) is None
    t = started[0]
    assert t.headers["Authorization"] == "Bearer jwt" and t.headers["x-client-code"] == "C1"
    assert t._want == {"NSE.RELIANCE": (1, "2885"), "NSE.ITC": (1, "1660")}
    t.on_packet(packet("2885", 141025))
    assert a.live_quotes()["NSE.RELIANCE"]["price"] == 1410.25
    a.close()
    assert a.live_quotes() == {} and t.status == "stopped"


def test_angel_without_feed_token_explains():
    api = FakeSmart()
    api.access_token = "jwt"
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    assert "feed token" in a.start_live_ticks(["NSE.RELIANCE"])


def test_routed_broker_takes_ticks_from_the_data_broker():
    class Data:
        def start_live_ticks(self, s):
            self.s = s

        def live_quotes(self):
            return {"NSE.ITC": {"price": 1}}

    class Trade:
        pass
    d = Data()
    r = DataRoutedBroker(Trade(), d)
    r.start_live_ticks(["nse:itc-eq"])
    assert d.s == ["NSE.ITC"] and r.live_quotes() == {"NSE.ITC": {"price": 1}}


# ---------------------------------------------------------------- IG stream

def test_ig_stream_keeps_the_latest_tick(tmp_path):
    made = []
    s, _ = make_stream(tmp_path, made)
    s.start()
    s.set_epics(["B"])
    utm = 1_795_000_020_000
    made[0].subs[0].listeners[0].onItemUpdate(Update(
        BID_OPEN="1.0990", BID_HIGH="1.1010", BID_LOW="1.0985", BID_CLOSE="1.1000",
        OFR_OPEN="1.0992", OFR_HIGH="1.1012", OFR_LOW="1.0987", OFR_CLOSE="1.1002",
        CONS_TICK_COUNT="3", UTM=str(utm)))
    q = s.quotes["B"]
    assert round(q["price"], 4) == 1.1001 and q["bid"] == 1.1 and q["ask"] == 1.1002 and q["ts_ms"] == utm


# ---------------------------------------------------------------- publisher

class FakeBroker:
    def __init__(self):
        self.started, self.stopped, self.quotes = [], 0, {}

    def start_live_ticks(self, symbols):
        self.started.append(list(symbols))
        return None

    def stop_live_ticks(self):
        self.stopped += 1

    def live_quotes(self):
        return dict(self.quotes)

    def live_status(self):
        return {"status": "connected"}


def test_publisher_is_idle_until_switched_on(tmp_path):
    b = FakeBroker()
    sw, d = tmp_path / "sw.json", tmp_path / "live"
    p = live_ticks.Publisher("angel", lambda: b, switch_path=sw, live_dir=d)
    p.symbols = ["NSE.ITC"]
    p.step(100.0)
    assert b.started == [] and not (d / "angel.json").exists()

    live_ticks.write_switch(True, sw)
    b.quotes = {"nse:itc": {"price": 432.1, "at": 100.0}}
    p.step(101.0)
    assert b.started == [["NSE.ITC"]]
    out = json.loads((d / "angel.json").read_text())
    assert out["quotes"] == {"NSE.ITC": {"price": 432.1, "at": 100.0}} and out["broker"] == "angel"

    (d / "angel.json").unlink()
    p.step(101.5)                                   # nothing new, heartbeat not due: no write
    assert not (d / "angel.json").exists() and len(b.started) == 1
    p.symbols = ["NSE.ITC", "NSE.RELIANCE"]
    p.step(102.0)                                   # new market: re-aimed
    assert b.started[-1] == ["NSE.ITC", "NSE.RELIANCE"]
    p.step(103.2)
    assert (d / "angel.json").exists()              # heartbeat write

    live_ticks.write_switch(False, sw)
    p.step(104.5)
    assert b.stopped == 1 and not (d / "angel.json").exists() and not p.active


def test_publisher_keeps_going_when_the_broker_fails(tmp_path):
    class Bad(FakeBroker):
        def start_live_ticks(self, symbols):
            raise RuntimeError("socket refused")

        def live_quotes(self):
            raise RuntimeError("boom")
    sw, d = tmp_path / "sw.json", tmp_path / "live"
    live_ticks.write_switch(True, sw)
    p = live_ticks.Publisher("ig", Bad, switch_path=sw, live_dir=d)
    p.step(10.0)
    out = json.loads((d / "ig.json").read_text())
    assert "socket refused" in out["note"] and out["quotes"] == {}


def test_read_quote_picks_the_freshest_live_broker(tmp_path):
    d = tmp_path / "live"
    d.mkdir()
    (d / "ig.json").write_text(json.dumps({"broker": "ig", "ts": 1000, "quotes": {"X": {"price": 1, "at": 990}}}))
    (d / "angel.json").write_text(json.dumps({"broker": "angel", "ts": 1000, "quotes": {"NSE.ITC": {"price": 2, "at": 999}}}))
    (d / "old.json").write_text(json.dumps({"broker": "old", "ts": 900, "quotes": {"NSE.ITC": {"price": 9, "at": 899}}}))
    r = live_ticks.read_quote("nse:itc-eq", d, now=1001)
    assert r["broker"] == "angel" and r["quote"]["price"] == 2 and r["live"]
    assert live_ticks.read_quote("NSE.ITC", d, now=2000)["live"] is False      # every file stale


# ---------------------------------------------------------------- dashboard

@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config" / "config.example.yaml", cfg_path)
    monkeypatch.setattr(dash, "CONFIG_PATH", cfg_path)
    db = tmp_path / "audit.db"
    AuditLog(str(db)).close()
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "LIVE_SWITCH_PATH", tmp_path / "live_ticks.json")
    monkeypatch.setattr(dash, "LIVE_DIR", tmp_path / "live")
    dash.app.config["TESTING"] = True
    with dash.app.test_client() as c:
        yield c, tmp_path


def test_switch_is_off_by_default_and_toggles(client):
    c, tmp = client
    assert c.get("/api/live_ticks", headers=AUTH).get_json()["enabled"] is False
    assert c.post("/api/live_ticks", json={"enabled": "yes"}, headers=AUTH).status_code == 400
    r = c.post("/api/live_ticks", json={"enabled": True}, headers=AUTH)
    assert r.status_code == 200 and r.get_json()["enabled"] is True
    assert live_ticks.read_switch(tmp / "live_ticks.json")["enabled"] is True
    assert c.post("/api/live_ticks", json={"enabled": True}).status_code in (401, 403)   # needs the token


def test_tick_stream_sends_the_symbols_latest_tick(client):
    c, tmp = client
    assert c.get("/api/ticks", headers=AUTH).status_code == 400
    live_ticks.write_switch(True, tmp / "live_ticks.json")
    (tmp / "live").mkdir()
    (tmp / "live" / "ig.json").write_text(json.dumps({
        "broker": "ig", "ts": time.time(), "note": None,
        "quotes": {"CS.D.GBPUSD.CSD.IP": {"price": 1.27345, "ts_ms": 1, "at": time.time()}}}))
    body = c.get("/api/ticks?symbol=CS.D.GBPUSD.CSD.IP&once=1", headers=AUTH).get_data(as_text=True)
    events = {chunk.split("\n")[0].removeprefix("event: "): json.loads(chunk.split("data: ", 1)[1])
              for chunk in body.split("\n\n") if chunk.startswith("event:")}
    assert events["tick"]["price"] == 1.27345 and events["tick"]["symbol"] == "CS.D.GBPUSD.CSD.IP"
    assert events["status"] == {"live": True, "broker": "ig", "note": None, "status": None,
                                "has_quote": True, "enabled": True}


def test_live_terminal_has_the_switch():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert 'id="chart-live"' in html and "/api/ticks?symbol=" in html and "candleSeries.update(bar)" in html
    assert 'id="kr-live"' in html and "startHeroTicks" in html          # the Command Center chart too
    assert 'id="rm-live"' in html and "startRmTicks" in html            # and the Risk Model's live chart


def test_risk_chart_has_indicators_and_trade_buttons():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    for needle in ('id="rm-ind-panel"', "function rmIndCompute", "function indSupertrend", 'id="rm-buy"',
                   'id="rm-sell"', 'id="rm-close"', "openManualConfirm(action, null, { symbol: sym, qty, notes: extra })",
                   'document.body.appendChild(document.getElementById("manual-modal"))'):
        assert needle in html, needle

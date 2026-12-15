"""Price alerts + speech: the rules, the store, the alert subagent, the speech
subagent and the dashboard endpoints. Offline: fake brokers, fake speech."""
import json
import time
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

import dashboard.app as dash
from src import price_alerts as pa
from src import speech
from src.audit_log import AuditLog

AUTH = {"Authorization": f"Bearer {dash.DASHBOARD_TOKEN}"}


# ---------------------------------------------------------------- rules
def test_condition_texts():
    up = {"kind": "above", "level": 245, "symbol": "US.AAPL"}
    assert pa.condition(up, 244.9, None) == (False, "AAPL is above 245, now 244.9.")
    assert pa.condition(up, 245.3, None)[0] is True
    assert pa.condition({"kind": "below", "level": 1.085, "symbol": "CS.D.EURUSD.CSD.IP"}, 1.0849, None) == \
        (True, "EURUSD is below 1.085, now 1.0849.")
    pos = {"symbol": "US.TSLA", "direction": "BUY", "current_stop": 400.0, "target": 420.0}
    near = {"kind": "near_stop", "level": 0.5, "symbol": "US.TSLA"}
    assert pa.condition(near, 401.5, pos)[0] is True and "0.37 percent from its stop at 400" in pa.condition(near, 401.5, pos)[1]
    assert pa.condition(near, 405, pos)[0] is False
    assert "through its stop" in pa.condition(near, 399, pos)[1]
    short = {"symbol": "US.TSLA", "direction": "SELL", "current_stop": 420.0, "target": 400.0}
    assert pa.condition({"kind": "near_target", "level": 0.2, "symbol": "*"}, 399.5, short)[1].startswith("TSLA is through its target")
    assert pa.condition(near, 401, None) == (False, None)                       # no position, nothing to check
    assert pa.describe({"kind": "near_target", "level": 0.3, "symbol": "*"}) == "any open position within 0.3% of its target"


def test_step_fires_once_then_rearms_after_cross_back_and_cooldown():
    a = {"cooldown_min": 15, "_states": {}}
    assert pa.step(a, "X", True, 1000) == "fire"
    a["_states"] = {"X": {"state": "fired", "fired_ts": 1000}}
    assert pa.step(a, "X", True, 5000) == "fired"            # still true: never repeats while it stays across
    assert pa.step(a, "X", False, 1300) == "fired"            # crossed back but within 15 min
    assert pa.step(a, "X", False, 1000 + 15 * 60) == "armed"
    once = {"cooldown_min": 0, "_states": {"X": {"state": "fired", "fired_ts": 1}}}
    assert pa.step(once, "X", False, 10 ** 9) == "fired"


# ---------------------------------------------------------------- store + subagent
class Broker:
    def __init__(self, prices):
        self.px, self.calls = prices, []

    def get_snapshots(self, symbols):
        self.calls.append(list(symbols))
        return pd.DataFrame([{"code": "US." + s.split(".")[-1], "last_price": self.px[s]} for s in symbols if s in self.px])


@pytest.fixture
def store(tmp_path):
    db = tmp_path / "audit.db"
    AuditLog(str(db)).close()
    s = pa.AlertStore(db)
    yield s
    s.close()


def test_store_validation(store):
    with pytest.raises(ValueError):
        store.add("US.AAPL", "sideways", 1)
    with pytest.raises(ValueError):
        store.add("*", "above", 100)
    with pytest.raises(ValueError):
        store.add("US.AAPL", "near_stop", 80)                 # % too big
    with pytest.raises(ValueError):
        store.add("US.AAPL", "above", -1)
    aid = store.add("US.AAPL", "above", 245, cooldown_min=99999, note="breakout")
    a = store.list()[0]
    assert a["id"] == aid and a["cooldown_min"] == 1440 and a["text"] == "AAPL above 245" and a["enabled"]


def test_agent_fires_speaks_and_rearms(store):
    said = []
    b = Broker({"AAPL": 244.0})
    agent = pa.PriceAlertAgent(store, lambda: b, store.positions, lambda t, e: said.append(t))
    store.add("AAPL", "above", 245, cooldown_min=1, note="check the breakout")
    assert agent.check(now=1000) == [] and b.calls == [["AAPL"]]
    b.px["AAPL"] = 245.5
    fired = agent.check(now=1010)
    assert len(fired) == 1 and said == ["AAPL is above 245, now 245.5. check the breakout."]
    assert agent.check(now=1020) == []                         # stays above: quiet
    b.px["AAPL"] = 244.0
    agent.check(now=1030)                                      # crossed back inside the cooldown
    b.px["AAPL"] = 246.0
    assert agent.check(now=1040) == []
    b.px["AAPL"] = 244.0
    agent.check(now=1100)                                      # crossed back after 1 min: re-armed
    b.px["AAPL"] = 246.0
    assert len(agent.check(now=1110)) == 1 and len(said) == 2
    ev = store.events()
    assert [e["price"] for e in ev] == [246.0, 245.5]
    a = store.list()[0]
    assert a["last_price"] == 246.0 and a["states"]["AAPL"]["state"] == "fired"
    store.rearm(a["id"])
    assert store.list()[0]["states"] == {}
    store.set_enabled(a["id"], False)
    b.calls.clear()
    assert agent.check(now=2000) == [] and b.calls == []         # paused: not even priced


def test_near_stop_on_every_open_position(store):
    store.conn.execute("INSERT INTO positions (symbol, direction, quantity, entry_price, initial_stop, current_stop, "
                       "target, high_water, opened_ts, status) VALUES "
                       "('US.TSLA','BUY',1,410,400,400,430,410,0,'open'), ('US.AMD','SELL',1,150,155,155,140,150,0,'open'),"
                       "('US.OLD','BUY',1,10,9,9,12,10,0,'closed')")
    store.conn.commit()
    said = []
    b = Broker({"US.TSLA": 401.0, "US.AMD": 151.0})
    agent = pa.PriceAlertAgent(store, lambda: b, store.positions, lambda t, e: said.append(t))
    store.add("*", "near_stop", 0.5)
    fired = agent.check(now=10)
    assert [e["symbol"] for e in fired] == ["US.TSLA"] and "TSLA is 0.25 percent from its stop at 400" in said[0]
    assert sorted(b.calls[0]) == ["US.AMD", "US.TSLA"]           # closed position ignored
    store.conn.execute("UPDATE positions SET status='closed' WHERE symbol='US.TSLA'")
    store.conn.commit()
    agent.check(now=20)
    assert list(store.list()[0]["states"]) == ["US.AMD"]         # closed position forgotten


def test_prices_prefer_stream_then_live_ticks(store):
    b = Broker({"US.MSFT": 1.0})
    b.stream = SimpleNamespace(price=lambda s: 500.0 if s == "US.NVDA" else None)
    agent = pa.PriceAlertAgent(store, lambda: b, store.positions, lambda t, e: None,
                               live_quote=lambda s: 300.0 if s == "US.AAPL" else None)
    assert agent.prices(["US.NVDA", "US.AAPL", "US.MSFT"]) == {"US.NVDA": 500.0, "US.AAPL": 300.0, "US.MSFT": 1.0}
    assert b.calls == [["US.MSFT"]]


def test_a_failing_hand_off_never_stops_the_loop(store):
    b = Broker({"AAPL": 300.0})
    store.add("AAPL", "above", 245)

    def boom(t, e):
        raise RuntimeError("telegram down")
    assert len(pa.PriceAlertAgent(store, lambda: b, store.positions, boom).check(now=1)) == 1


# ---------------------------------------------------------------- speech
def test_speech_settings_and_quiet_hours(tmp_path):
    p = tmp_path / "speech.json"
    assert speech.read_settings(p)["enabled"] is False
    s = speech.write_settings({"enabled": True, "volume": 300, "quiet_from": "22:00", "quiet_to": "07:00",
                               "bogus": 1}, p)
    assert s["enabled"] and s["volume"] == 100 and "bogus" not in json.loads(p.read_text())
    assert speech.in_quiet_hours(s, datetime(2026, 12, 15, 23, 30)) and speech.in_quiet_hours(s, datetime(2026, 12, 15, 6, 59))
    assert not speech.in_quiet_hours(s, datetime(2026, 12, 15, 12, 0))
    with pytest.raises(ValueError):
        speech.write_settings({"quiet_from": "25:00"}, p)
    with pytest.raises(ValueError):
        speech.write_settings({"engine": "alexa"}, p)


def test_speak_now_engines(tmp_path, monkeypatch):
    monkeypatch.setattr(speech, "LOCK_PATH", tmp_path / "speech.lock")
    ran = []
    have = {"espeak-ng"}
    monkeypatch.setattr(speech.shutil, "which", lambda c: f"/usr/bin/{c}" if c in have else None)
    s = speech.read_settings(tmp_path / "none.json")
    ok, eng = speech.speak_now("Hello   there", s, run=lambda cmd, **k: ran.append(cmd))
    assert ok and eng == "espeak" and ran[-1] == ["/usr/bin/espeak-ng", "-s", "170", "-a", "200", "Hello there"]
    have.clear()
    ok, why = speech.speak_now("x", s, run=lambda cmd, **k: ran.append(cmd))
    assert not ok and "install espeak-ng" in why
    model = tmp_path / "en_US-amy-medium.onnx"
    model.write_text("x")
    have.update({"piper", "paplay", "espeak-ng"})
    s2 = {**s, "piper_model": str(model)}
    assert speech.pick_engine(s2) == "espeak"                       # the voice's .onnx.json is missing
    assert "must sit next to it" in speech.piper_status(s2)["problems"][0]
    (tmp_path / "en_US-amy-medium.onnx.json").write_text("{}")
    assert speech.pick_engine(s2) == "piper" and speech.piper_status(s2)["ok"]
    ok, eng = speech.speak_now("hi", s2, run=lambda cmd, **k: ran.append(cmd))
    assert ok and eng == "piper" and ran[-2][:3] == ["/usr/bin/piper", "--model", str(model)] and ran[-1][0] == "paplay"

    def fail(cmd, **k):
        raise OSError("no audio device")
    assert speech.speak_now("x", s2, run=fail) == (False, "piper failed: no audio device")


def test_piper_found_in_the_virtualenv_and_models_folder(tmp_path, monkeypatch):
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "piper").write_text("#!/bin/sh")
    monkeypatch.setattr(speech.sys, "executable", str(venv_bin / "python"))
    monkeypatch.setattr(speech.shutil, "which", lambda c: "/usr/bin/aplay" if c == "aplay" else None)
    assert speech.piper_exe() == str(venv_bin / "piper")            # start.sh doesn't put venv/bin on PATH
    models = tmp_path / "models" / "piper"
    models.mkdir(parents=True)
    monkeypatch.setattr(speech, "MODELS_DIR", models)
    s = speech.read_settings(tmp_path / "none.json")
    st = speech.piper_status(s)
    assert not st["ok"] and "no voice" in st["problems"][0]
    (models / "en_GB-alan-medium.onnx").write_text("x")
    (models / "en_GB-alan-medium.onnx.json").write_text("{}")
    assert speech.piper_model(s) == str(models / "en_GB-alan-medium.onnx")
    assert speech.piper_status(s)["ok"] and speech.pick_engine(s) == "piper"
    p = tmp_path / "speech.json"
    assert speech.write_settings({"piper_model": "  ~/voices/x.onnx "}, p)["piper_model"] == "~/voices/x.onnx"
    assert speech.piper_model(speech.read_settings(p)).endswith("/voices/x.onnx") and "~" not in speech.piper_model(speech.read_settings(p))


def test_speaker_queue_respects_switch(tmp_path):
    p = tmp_path / "speech.json"
    said = []
    sp = speech.Speaker(p, speak=lambda t, s: (said.append(t), (True, "fake"))[1])
    assert sp.say("one") is False and sp._thread is None          # off by default
    speech.write_settings({"enabled": True}, p)
    assert sp.say("two") is True
    for _ in range(50):
        if said:
            break
        time.sleep(0.02)
    assert said == ["two"]


# ---------------------------------------------------------------- dashboard
@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "audit.db"
    AuditLog(str(db)).close()
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "SPEECH_SETTINGS", tmp_path / "speech.json")
    monkeypatch.setattr(speech, "LOCK_PATH", tmp_path / "speech.lock")
    dash.app.config["TESTING"] = True
    with dash.app.test_client() as c:
        yield c, db


def test_dashboard_alerts_crud(client):
    c, db = client
    d = c.get("/api/alerts", headers=AUTH).get_json()
    assert d["alerts"] == [] and d["speech"]["enabled"] is False and set(d["kinds"]) == set(pa.KINDS)
    r = c.post("/api/alerts", json={"symbol": "us.aapl", "kind": "above", "level": 245, "cooldown_min": 15,
                                    "note": "breakout"}, headers=AUTH)
    j = r.get_json()
    assert r.status_code == 200 and j["alerts"][0]["symbol"] == "US.AAPL" and j["alerts"][0]["text"] == "AAPL above 245"
    aid = j["id"]
    assert c.post("/api/alerts", json={"symbol": "AAPL;DROP", "kind": "above", "level": 1}, headers=AUTH).status_code == 400
    assert c.post("/api/alerts", json={"symbol": "AAPL", "kind": "above", "level": "abc"}, headers=AUTH).status_code == 400
    assert c.post(f"/api/alerts/{aid}", json={"action": "pause"}, headers=AUTH).get_json()["alerts"][0]["enabled"] is False
    assert c.post(f"/api/alerts/{aid}", json={"action": "explode"}, headers=AUTH).status_code == 400
    assert c.post("/api/alerts/999", json={"action": "delete"}, headers=AUTH).status_code == 404
    assert c.post(f"/api/alerts/{aid}", json={"action": "delete"}, headers=AUTH).get_json()["alerts"] == []
    assert c.post("/api/alerts", json={"symbol": "AAPL", "kind": "above", "level": 1}).status_code == 401


def test_dashboard_events_for_the_browser(client):
    c, db = client
    st = pa.AlertStore(db)
    st.record(1, "US.AAPL", "above", 246.0, "AAPL is above 245, now 246.", now=1000)
    st.record(1, "US.AAPL", "above", 247.0, "again", now=2000)
    st.close()
    ev = c.get("/api/alerts/events?since_ts=1500", headers=AUTH).get_json()["events"]
    assert [e["text"] for e in ev] == ["again"] and ev[0]["broker"] == "moomoo"
    assert c.get("/api/alerts/events?since_ts=x", headers=AUTH).status_code == 400


def test_dashboard_speech_settings_and_test(client, monkeypatch):
    c, _ = client
    j = c.post("/api/speech", json={"enabled": True, "quiet_from": "22:00", "quiet_to": "07:00"}, headers=AUTH).get_json()
    assert j["speech"]["enabled"] and j["speech"]["quiet_to"] == "07:00"
    assert c.post("/api/speech", json={"quiet_from": "9pm"}, headers=AUTH).status_code == 400
    monkeypatch.setattr(speech, "speak_now", lambda text, s: (True, "espeak"))
    assert c.post("/api/speech/test", json={}, headers=AUTH).get_json() == {"ok": True, "info": "espeak"}
    monkeypatch.setattr(speech, "speak_now", lambda text, s: (False, "no speech engine found"))
    assert c.post("/api/speech/test", json={}, headers=AUTH).status_code == 400


def test_orchestrator_starts_the_subagent(tmp_path):
    from src.orchestrator import Orchestrator
    o = Orchestrator.__new__(Orchestrator)
    o.config, o.adapter, o.broker_name = {"price_alerts": {"telegram": True}}, "ig", "ig"
    o.audit_log = AuditLog(str(tmp_path / "a.db"))
    o.broker = Broker({})
    sent = []
    o.reporter = SimpleNamespace(send=sent.append)
    o.broker_label = "IG"
    o._start_price_alerts()
    assert o._alerts.poll_seconds == 15                         # IG default
    o._alerts.stop()
    o._alerts.on_fire("EURUSD is below 1.085, now 1.0849.", {})
    assert sent == ["🔔 <b>Price alert</b> (IG): EURUSD is below 1.085, now 1.0849."]
    o2 = Orchestrator.__new__(Orchestrator)
    o2.config = {"price_alerts": {"enabled": False}}
    o2._start_price_alerts()
    assert not hasattr(o2, "_alerts")


# ---------------------------------------------------------------- brokers with no agent (checked by the dashboard)
WATCH_CONFIG = """\
timeframe: "MIN_5"
brokers:
  moomoo:
    enabled: true
  angel:
    enabled: false
"""


def test_dashboard_checks_alerts_of_brokers_without_an_agent(tmp_path, monkeypatch):
    import src.broker_config as bc
    from src.orchestrator import PHASE_KEY
    cfg = tmp_path / "config" / "config.yaml"
    cfg.parent.mkdir()
    cfg.write_text(WATCH_CONFIG)
    monkeypatch.setattr(dash, "CONFIG_PATH", cfg)
    monkeypatch.setattr(bc, "_default_db", lambda name: tmp_path / f"audit_{name}.db")
    monkeypatch.setattr(dash, "DB_PATH", tmp_path / "audit_moomoo.db")
    monkeypatch.setattr(dash, "_alert_watch", {})
    said = []
    monkeypatch.setattr(dash, "_alert_speaker", SimpleNamespace(say=said.append))
    sent = []
    import src.telegram_bot as tb
    monkeypatch.setattr(tb, "TelegramReporter", lambda: SimpleNamespace(send=sent.append))
    now = time.time()
    moo = AuditLog(str(tmp_path / "audit_moomoo.db"))
    moo.set_kv(PHASE_KEY, {"phase": "active", "ts": now - 30})          # moomoo's agent is running
    moo.close()
    AuditLog(str(tmp_path / "audit_angel.db")).close()                    # angel: switched off, no agent
    for name, sym, lvl in (("moomoo", "US.AAPL", 1), ("angel", "NSE.ASKAUTO", 643)):
        s = pa.AlertStore(tmp_path / f"audit_{name}.db")
        s.add(sym, "above", lvl, 5)
        s.close()
    asked = []

    def get(name):
        asked.append(name)
        return Broker({"NSE.ASKAUTO": 644.2})
    fired = dash.alert_watch_once(now, get)
    assert [e["symbol"] for e in fired] == ["NSE.ASKAUTO"] and asked == ["angel"]   # moomoo left to its agent
    assert said == ["ASKAUTO is above 643, now 644.2."] and "(Angel One)" in sent[0]
    st = pa.AlertStore(tmp_path / "audit_angel.db")
    assert st.list()[0]["last_price"] == 644.2 and st.list()[0]["states"]["NSE.ASKAUTO"]["state"] == "fired"
    st.close()
    assert dash.alert_watch_once(now + 5, get) == []                     # stays above: quiet
    spec = dash.spec_for(dash.load_raw_config(), "angel")
    assert dash.alerts_checked_by(spec, now) == "dashboard"
    assert dash.alerts_checked_by(dash.spec_for(dash.load_raw_config(), "moomoo"), now) == "agent"
    moo = AuditLog(str(tmp_path / "audit_moomoo.db"))
    moo.set_kv(PHASE_KEY, {"phase": "active", "ts": now - 3600})        # moomoo's agent stopped: dashboard takes over
    moo.close()
    asked.clear()
    dash.alert_watch_once(now + 10, get)
    assert "moomoo" in asked


def test_unknown_symbol_is_reported(store):
    class B:
        def get_current_price(self, s):
            raise RuntimeError(f"Unknown Angel instrument {s}")
    store.add("NSE.ASKAUTO", "above", 643)
    agent = pa.PriceAlertAgent(store, lambda: B(), store.positions, lambda t, e: None)
    agent.check(now=1)
    a = store.list()[0]
    assert a["last_error"] == "Unknown Angel instrument NSE.ASKAUTO" and a["last_price"] is None and a["last_checked"] == 1
    pa.PriceAlertAgent(store, lambda: None, store.positions, lambda t, e: None).check(now=2)
    assert store.list()[0]["last_error"] == "broker not connected"
    agent.get_broker = lambda: Broker({"NSE.ASKAUTO": 600.0})
    agent.check(now=3)
    assert store.list()[0]["last_error"] is None and store.list()[0]["last_price"] == 600.0


def test_old_alert_table_gets_the_error_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.executescript(pa.SCHEMA.replace("    last_error TEXT,                  -- why it couldn't be priced last time (unknown symbol, ...)\n", ""))
    c.close()
    s = pa.AlertStore(db)
    s.add("US.AAPL", "above", 1)
    assert s.list()[0]["last_error"] is None
    s.close()

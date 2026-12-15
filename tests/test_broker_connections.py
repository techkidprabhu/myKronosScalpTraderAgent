"""Broker connections (header badge + Command Center card): the state of every
enabled broker from its agent's health check, or from the dashboard's own client."""
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import dashboard.app as dash
from src.audit_log import AuditLog
from src.orchestrator import BROKER_HEALTH_KEY, PHASE_KEY

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"Authorization": f"Bearer {dash.DASHBOARD_TOKEN}"}

CONFIG = """\
timeframe: "MIN_5"
brokers:
  moomoo:
    enabled: true
  ig:
    enabled: true
  tiger:
    enabled: true
    market: SG
  zerodha:
    enabled: false
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config" / "config.yaml"
    cfg.parent.mkdir()
    cfg.write_text(CONFIG)
    monkeypatch.setattr(dash, "CONFIG_PATH", cfg)
    import src.broker_config as bc
    monkeypatch.setattr(bc, "_default_db", lambda name: tmp_path / f"audit_{name}.db")
    db = tmp_path / "audit_moomoo.db"
    AuditLog(str(db)).close()
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "_clients", {})
    dash.app.config["TESTING"] = True

    def agent(name, ok, failures=0, detail="connected", seen=0):
        log = AuditLog(str(tmp_path / f"audit_{name}.db"))
        now = time.time()
        log.set_kv(BROKER_HEALTH_KEY, {"ok": ok, "detail": detail, "ts": now, "since": now - 300, "failures": failures})
        log.set_kv(PHASE_KEY, {"phase": "active", "ts": now - seen})
        log.close()
    with dash.app.test_client() as c:
        yield c, agent


def get(c):
    d = c.get("/api/broker_connections", headers=AUTH).get_json()
    return d, {b["name"]: b for b in d["brokers"]}


def test_states_from_agents_and_dashboard(env):
    c, agent = env
    agent("moomoo", True)
    agent("ig", False, failures=2, detail="IG session expired")
    dash._clients["tiger"] = {"client": SimpleNamespace(sandbox=True), "error": ""}
    d, b = get(c)
    assert set(b) == {"moomoo", "ig", "tiger"} and d["switched_off"] == 1        # zerodha is off
    assert b["moomoo"]["state"] == "connected" and b["moomoo"]["agent_running"] and b["moomoo"]["phase"] == "active"
    assert b["moomoo"]["source"] == "agent" and b["moomoo"]["since"] and b["moomoo"]["detail"] is None
    assert b["ig"]["state"] == "reconnecting" and b["ig"]["detail"] == "IG session expired" and b["ig"]["failures"] == 2
    assert b["tiger"]["state"] == "connected" and b["tiger"]["source"] == "dashboard" and b["tiger"]["sandbox"] is True
    assert b["tiger"]["agent_running"] is False and b["tiger"]["market"] == "SG"


def test_stopped_agent_falls_back_to_the_dashboard(env):
    c, agent = env
    agent("moomoo", True, seen=3600)                                           # agent stopped an hour ago
    dash._clients["moomoo"] = {"client": None, "error": "OpenD not reachable at 127.0.0.1:11111"}
    agent("ig", False, detail="no network", seen=3600)
    _, b = get(c)
    assert b["moomoo"]["state"] == "disconnected" and b["moomoo"]["source"] == "dashboard"
    assert "OpenD" in b["moomoo"]["detail"] and not b["moomoo"]["agent_running"] and b["moomoo"]["agent_seen"]
    assert b["ig"]["state"] == "disconnected" and b["ig"]["detail"] == "no network"
    assert b["tiger"]["state"] == "unknown" and b["tiger"]["agent_seen"] is None


def test_paper_live_without_a_dashboard_connection(env, monkeypatch):
    c, agent = env
    monkeypatch.setenv("IG_ACC_TYPE", "DEMO")
    monkeypatch.setenv("MOOMOO_TRADING_ENV", "SIMULATE")
    monkeypatch.setenv("TIGER_SANDBOX", "false")
    agent("moomoo", True)                     # agent running, dashboard never connected to any of them
    agent("ig", True)
    _, b = get(c)
    assert b["ig"]["sandbox"] is True and b["moomoo"]["sandbox"] is True and b["tiger"]["sandbox"] is False
    monkeypatch.setenv("IG_ACC_TYPE", "LIVE")
    assert get(c)[1]["ig"]["sandbox"] is False


def test_agent_recorded_mode_wins_over_env(env, monkeypatch, tmp_path):
    c, agent = env
    monkeypatch.setenv("IG_ACC_TYPE", "LIVE")
    agent("ig", True)
    log = AuditLog(str(tmp_path / "audit_ig.db"))
    h = log.get_kv(BROKER_HEALTH_KEY)
    log.set_kv(BROKER_HEALTH_KEY, {**h, "sandbox": True})
    log.close()
    assert get(c)[1]["ig"]["sandbox"] is True


def test_agent_records_paper_or_live(tmp_path):
    from src.orchestrator import Orchestrator
    o = Orchestrator.__new__(Orchestrator)
    o.audit_log = AuditLog(str(tmp_path / "a.db"))
    o.broker_ok, o._ping_failures = True, 0
    o.broker = SimpleNamespace(sandbox=True)
    o._publish_health("connected")
    assert o.audit_log.get_kv(BROKER_HEALTH_KEY)["sandbox"] is True
    o.broker = SimpleNamespace()
    o._publish_health("connected")
    assert o.audit_log.get_kv(BROKER_HEALTH_KEY)["sandbox"] is None


def test_never_opens_a_connection_and_needs_login(env, monkeypatch):
    c, _ = env
    monkeypatch.setattr(dash, "get_broker", lambda *a, **k: pytest.fail("must not connect"))
    assert c.get("/api/broker_connections").status_code == 401
    assert c.get("/api/broker_connections", headers=AUTH).status_code == 200


def test_badge_and_card_in_the_page():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert 'id="badge-conns"' in html and 'id="bc-card"' in html and "async function loadConnections" in html
    assert ".sdot.disconnected" in (ROOT / "dashboard" / "static" / "css" / "style.css").read_text()


# ---------------------------------------------------------------- switched-off brokers + Kite login
CONFIG_NSE = """\
timeframe: "MIN_5"
options_view:
  enabled: true
  broker: angel
brokers:
  moomoo:
    enabled: true
  ig:
    enabled: false
  zerodha:
    enabled: false
    data_source: angel
  angel:
    enabled: false
"""


@pytest.fixture
def nse(env, tmp_path, monkeypatch):
    c, agent = env
    (tmp_path / "config" / "config.yaml").write_text(CONFIG_NSE)
    monkeypatch.setattr(dash, "KITE_TOKEN_FILE", tmp_path / "data" / "kite_access_token")
    monkeypatch.setenv("KITE_API_KEY", "key123")
    monkeypatch.setenv("KITE_API_SECRET", "secret456")
    return c, agent


def test_switched_off_brokers_the_dashboard_uses_are_shown(nse):
    c, agent = nse
    agent("moomoo", True)
    dash._clients["angel"] = {"client": SimpleNamespace(sandbox=False), "error": ""}
    dash._clients["zerodha"] = {"client": None, "error": "No Kite access token - run `python kite_login.py`"}
    d, b = get(c)
    assert set(b) == {"moomoo", "angel", "zerodha"} and d["switched_off_names"] == ["ig"]
    assert b["angel"]["enabled"] is False and b["angel"]["state"] == "connected" and b["angel"]["sandbox"] is False
    assert b["zerodha"]["state"] == "disconnected" and "kite_login" in b["zerodha"]["detail"]
    assert b["zerodha"]["kite"] == {"keys": True, "saved_at": None, "fresh": False}
    assert b["moomoo"]["enabled"] is True and "kite" not in b["moomoo"]


def test_off_brokers_listed_by_use_not_only_by_attempt(nse, monkeypatch):
    c, _ = nse                                   # nothing tried yet: angel via the options card, zerodha via its keys
    _, b = get(c)
    assert b["angel"]["state"] == "unknown" and b["zerodha"]["state"] == "unknown" and "ig" not in b
    monkeypatch.delenv("KITE_API_KEY")
    assert "zerodha" not in get(c)[1]


class FakeKite:
    sessions = []

    def __init__(self, api_key):
        self.api_key = api_key

    def login_url(self):
        return f"https://kite.zerodha.com/connect/login?v=3&api_key={self.api_key}"

    def generate_session(self, request_token, api_secret):
        FakeKite.sessions.append((request_token, api_secret))
        if request_token == "usedtoken1":
            raise RuntimeError("Token is invalid or has expired.")
        return {"access_token": "acc_" + request_token, "user_id": "AB1234", "user_name": "Prabhu"}


def test_kite_login_flow(nse, monkeypatch, tmp_path):
    c, _ = nse
    monkeypatch.setattr(dash, "_kite_factory", FakeKite)
    dash._clients["zerodha"] = {"client": None, "error": "Kite rejected the access token", "failed_at": time.time(),
                                "checked_at": 0.0}
    j = c.get("/api/kite/login_url", headers=AUTH).get_json()
    assert j["url"].endswith("api_key=key123") and j["fresh"] is False
    url = "http://127.0.0.1:5000/?action=login&type=login&status=success&request_token=Abc123XYZ"
    r = c.post("/api/kite/token", json={"request_token": url}, headers=AUTH)
    assert r.status_code == 200 and "Prabhu" in r.get_json()["result"] and r.get_json()["fresh"] is True
    assert FakeKite.sessions[-1] == ("Abc123XYZ", "secret456")
    tok = tmp_path / "data" / "kite_access_token"
    assert tok.read_text() == "acc_Abc123XYZ" and (tok.stat().st_mode & 0o777) == 0o600
    assert dash._clients["zerodha"]["failed_at"] == 0.0 and dash._clients["zerodha"]["error"] == ""   # retry now
    assert get(c)[1]["zerodha"]["kite"]["fresh"] is True
    bad = c.post("/api/kite/token", json={"request_token": "usedtoken1"}, headers=AUTH)
    assert bad.status_code == 400 and "log in again" in bad.get_json()["error"]
    assert c.post("/api/kite/token", json={"request_token": "x; rm -rf"}, headers=AUTH).status_code == 400
    assert c.post("/api/kite/token", json={"request_token": "Abc123XYZ"}).status_code == 401           # needs login
    assert tok.read_text() == "acc_Abc123XYZ"


def test_kite_login_needs_keys(nse, monkeypatch):
    c, _ = nse
    monkeypatch.delenv("KITE_API_SECRET")
    assert c.post("/api/kite/token", json={"request_token": "Abc123XYZ"}, headers=AUTH).status_code == 400
    monkeypatch.delenv("KITE_API_KEY")
    assert c.get("/api/kite/login_url", headers=AUTH).status_code == 400
    _, b = get(c)
    assert b == {} or b.get("zerodha", {}).get("kite", {}).get("keys") is not True


def test_kite_panel_in_the_page():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert 'id="bc-kite"' in html and "async function kiteConnect" in html and "/api/kite/token" in html

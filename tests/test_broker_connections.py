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

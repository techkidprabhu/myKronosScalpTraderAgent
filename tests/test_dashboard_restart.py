"""Restart buttons on the Command Center: off unless dashboard.allow_restart,
run ./start.sh restart <target> in its own session, refuse bad targets,
overlapping and too-quick restarts, and report the log's tail."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import dashboard.app as dash
from src.audit_log import AuditLog

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"Authorization": f"Bearer {dash.DASHBOARD_TOKEN}"}


class FakeProc:
    def __init__(self, args, **kw):
        self.args, self.kw, self.pid, self.code = args, kw, 4242, None
        FakeProc.last = self

    def poll(self):
        return self.code

    @property
    def returncode(self):
        return self.code


@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config" / "config.example.yaml", cfg_path)
    monkeypatch.setattr(dash, "CONFIG_PATH", cfg_path)
    db = tmp_path / "audit.db"
    AuditLog(str(db)).close()
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "RESTART_STATE", tmp_path / "restart.json")
    monkeypatch.setattr(dash, "RESTART_LOG", tmp_path / "logs" / "restart.log")
    monkeypatch.setattr(dash, "_restart_proc", {"proc": None})
    monkeypatch.setattr(dash.subprocess, "Popen", FakeProc)
    dash.app.config["TESTING"] = True
    with dash.app.test_client() as c:
        c.cfg_path = cfg_path
        yield c


def allow(client, on=True):
    cfg = yaml.safe_load(client.cfg_path.read_text())
    cfg["dashboard"] = {"allow_restart": on}
    client.cfg_path.write_text(yaml.safe_dump(cfg))


def test_off_by_default(client):
    r = client.post("/api/restart", json={"target": "agent"}, headers=AUTH)
    assert r.status_code == 403 and "Settings" in r.get_json()["error"]
    assert client.get("/api/restart", headers=AUTH).get_json()["allowed"] is False


def test_restart_runs_start_sh_in_its_own_session(client):
    allow(client)
    r = client.post("/api/restart", json={"target": "agent"}, headers=AUTH)
    assert r.status_code == 202 and r.get_json()["target"] == "agent"
    p = FakeProc.last
    assert p.args[0] == "bash" and p.args[1].endswith("start.sh") and p.args[2:] == ["restart", "agent"]
    assert p.kw["start_new_session"] is True                     # outlives the dashboard ("all")
    assert json.loads(dash.RESTART_STATE.read_text())["target"] == "agent"
    assert "restart agent (from the dashboard)" in dash.RESTART_LOG.read_text()
    g = client.get("/api/restart", headers=AUTH).get_json()
    assert g["allowed"] and g["running"] and g["last"]["pid"] == 4242 and g["log_tail"]


def test_refuses_bad_targets_overlaps_and_quick_repeats(client):
    allow(client)
    assert client.post("/api/restart", json={"target": "everything"}, headers=AUTH).status_code == 400
    assert client.post("/api/restart", json={"target": "all"}, headers=AUTH).status_code == 202
    assert client.post("/api/restart", json={"target": "agent"}, headers=AUTH).status_code == 409   # still running
    FakeProc.last.code = 0
    assert client.post("/api/restart", json={"target": "agent"}, headers=AUTH).status_code == 429   # 30 s gap
    g = client.get("/api/restart", headers=AUTH).get_json()
    assert g["running"] is False and g["exit_code"] == 0


def test_needs_the_dashboard_token(client):
    allow(client)
    assert client.post("/api/restart", json={"target": "agent"}).status_code in (401, 403)


def test_start_sh_knows_restart_targets():
    assert subprocess.run(["bash", "-n", str(ROOT / "start.sh")]).returncode == 0
    text = (ROOT / "start.sh").read_text()
    assert "agent) stop_one agent || exit 1; start_agent ;;" in text
    assert 'echo "Usage: ./start.sh restart [agent|dashboard]" >&2; exit 2' in text

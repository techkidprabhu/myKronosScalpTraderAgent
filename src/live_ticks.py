"""
Live ticks for the dashboard's Live Terminal - display only.

The agent already receives every price change for the markets it watches
(IG: the around-the-clock Lightstreamer stream; Angel One: its WebSocket;
moomoo: OpenD quote push -
started here on demand). This module hands the latest tick per market to
the dashboard, which runs in another process:

  agent thread   every 0.5 s writes data/live/<broker>.json
                 {"broker", "ts", "status", "note", "quotes": {symbol: tick}}
  dashboard      /api/ticks streams the active chart symbol's tick to the
                 browser (server-sent events), which moves the forming candle

moomoo: OpenD quote push for the watched codes (src/brokers/moomoo_ticks.py).

Off by default. The Live Terminal's "Live ticks" switch writes
data/live_ticks.json; the agent notices within a second, no restart. With
it off, Angel's WebSocket is closed and nothing is written. Nothing that
trades reads these ticks - signals, orders and exits are unchanged.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
SWITCH_PATH = ROOT / "data" / "live_ticks.json"
LIVE_DIR = ROOT / "data" / "live"
PUBLISH_SECONDS = 0.5
HEARTBEAT_SECONDS = 2.0          # rewrite at least this often, so the dashboard knows the agent is alive
RESYNC_SECONDS = 60.0            # re-send the symbol list (restarts a dropped stream)
STALE_SECONDS = 15.0             # a file older than this = the agent isn't publishing


def read_switch(path: Path | None = None) -> dict:
    p = Path(path or SWITCH_PATH)
    try:
        d = json.loads(p.read_text())
        return {"enabled": bool(d.get("enabled")), "updated": d.get("updated")}
    except (OSError, ValueError, AttributeError):
        return {"enabled": False, "updated": None}


def write_switch(enabled: bool, path: Path | None = None) -> dict:
    p = Path(path or SWITCH_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    d = {"enabled": bool(enabled), "updated": time.time()}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d))
    os.replace(tmp, p)
    return d


def canon(symbol: str) -> str:
    """'NSE:RELIANCE' / 'nse.reliance-eq' -> 'NSE.RELIANCE'; IG epics unchanged."""
    return str(symbol).strip().upper().replace(":", ".").removesuffix("-EQ")


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in str(name)) or "broker"


def live_path(broker: str, live_dir: Path | None = None) -> Path:
    return Path(live_dir or LIVE_DIR) / f"{_safe(broker)}.json"


_running: dict[str, "Publisher"] = {}
_running_lock = threading.Lock()


class Publisher:
    """One per broker loop. `symbols` is set by the orchestrator each cycle."""

    def __init__(self, name: str, get_broker, *, switch_path: Path | None = None,
                 live_dir: Path | None = None, interval: float = PUBLISH_SECONDS):
        self.name = name
        self.get_broker = get_broker
        self.switch_path = switch_path
        self.path = live_path(name, live_dir)
        self.interval = interval
        self.symbols: list[str] = []
        self.active = False
        self.note: str | None = None
        self._sent_symbols: list[str] | None = None
        self._sent_broker = None
        self._sent_at = 0.0
        self._switch_at = 0.0
        self._enabled = False
        self._last_quotes: dict | None = None
        self._written_at = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- one pass (the thread calls this; tests call it directly) -------
    def step(self, now: float | None = None):
        now = time.time() if now is None else now
        if now - self._switch_at >= 1.0:
            self._switch_at = now
            self._enabled = read_switch(self.switch_path)["enabled"]
        broker = self.get_broker()
        if not self._enabled or broker is None:
            if self.active:
                self._off(broker)
            return
        symbols = sorted(set(self.symbols))
        if (not self.active or symbols != self._sent_symbols or broker is not self._sent_broker
                or now - self._sent_at >= RESYNC_SECONDS):
            try:
                self.note = broker.start_live_ticks(symbols)
            except Exception as exc:  # noqa: BLE001
                self.note = f"could not start live ticks: {exc}"[:200]
                logger.warning("Live ticks (%s): %s", self.name, self.note)
            if not self.active:
                logger.info("Live ticks on for %s (%d markets)%s", self.name, len(symbols),
                            f" - {self.note}" if self.note else "")
            self.active, self._sent_symbols, self._sent_broker, self._sent_at = True, symbols, broker, now
        try:
            quotes = {canon(k): v for k, v in (broker.live_quotes() or {}).items()}
        except Exception:  # noqa: BLE001
            logger.debug("Live quotes failed", exc_info=True)
            quotes = {}
        if quotes == self._last_quotes and now - self._written_at < HEARTBEAT_SECONDS:
            return
        try:
            status = broker.live_status()
        except Exception:  # noqa: BLE001
            status = {}
        self._write({"broker": self.name, "ts": now, "status": status, "note": self.note, "quotes": quotes})
        self._last_quotes, self._written_at = quotes, now

    def _write(self, payload: dict):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, separators=(",", ":")))
            os.replace(tmp, self.path)
        except OSError:
            logger.debug("Writing live ticks failed", exc_info=True)

    def _off(self, broker):
        if broker is not None:
            try:
                broker.stop_live_ticks()
            except Exception:  # noqa: BLE001
                logger.debug("Stopping live ticks failed", exc_info=True)
        try:
            self.path.unlink()
        except OSError:
            pass
        self.active, self._sent_symbols, self._sent_broker, self._last_quotes = False, None, None, None
        logger.info("Live ticks off for %s", self.name)

    # ---- thread -----------------------------------------------------------
    def start(self):
        with _running_lock:
            old = _running.get(self.name)
            if old is not None and old is not self:
                old.stop()                  # a restarted broker loop replaces its old publisher
            _running[self.name] = self
        self._thread = threading.Thread(target=self._run, name=f"live-ticks-{self.name}", daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                self.step()
            except Exception:  # noqa: BLE001
                logger.exception("Live ticks publisher failed")

    def stop(self):
        self._stop.set()


def read_quote(symbol: str, live_dir: Path | None = None, max_age: float = STALE_SECONDS,
               now: float | None = None) -> dict:
    """The dashboard's view: the freshest published tick for `symbol`
    across brokers. {"quote": tick | None, "broker", "status", "note", "live": bool}."""
    now = time.time() if now is None else now
    want = canon(symbol)
    best: dict = {"quote": None, "broker": None, "status": None, "note": None, "live": False}
    d = Path(live_dir or LIVE_DIR)
    try:
        files = sorted(d.glob("*.json"))
    except OSError:
        files = []
    for f in files:
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if now - float(data.get("ts") or 0) > max_age:
            continue
        q = (data.get("quotes") or {}).get(want)
        if best["broker"] is None or (q and (best["quote"] is None or q.get("at", 0) > best["quote"].get("at", 0))):
            best = {"quote": q, "broker": data.get("broker"), "status": data.get("status"),
                    "note": data.get("note"), "live": True}
    return best

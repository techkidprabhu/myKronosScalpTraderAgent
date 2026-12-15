"""
Price alerts you set from the dashboard (Command Center -> Price alerts),
checked by a small subagent thread inside each broker's agent. Rule-based,
never places an order. When one fires it is recorded, sent to Telegram and
handed to the speech subagent (src/speech.py).

Kinds:
  above        price >= level
  below        price <= level
  near_stop    an open agent position is within `level` % of its stop
  near_target  an open agent position is within `level` % of its target
               (near_* with symbol "*" watches every open position)

Repeat: after firing, an alert re-arms once its condition has gone false
again (price crossed back) AND `cooldown_min` minutes have passed - so it
speaks again on the next cross, at most every N minutes. cooldown_min 0 =
fire once, then stay fired until you re-arm it.

Alerts live in each broker's own database (tables price_alerts and
alert_events), so moomoo's and IG's are separate, like the rest of the
dashboard.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

KINDS = ("above", "below", "near_stop", "near_target")
ALL_POSITIONS = "*"
MAX_ALERTS = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS price_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    kind TEXT NOT NULL,
    level REAL NOT NULL,              -- a price (above/below) or a % distance (near_*)
    cooldown_min REAL NOT NULL DEFAULT 15,
    note TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    states TEXT NOT NULL DEFAULT '{}', -- per symbol: {"state", "fired_ts", "price"}
    last_price REAL,
    last_checked REAL,
    last_error TEXT,                  -- why it couldn't be priced last time (unknown symbol, ...)
    created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER,
    ts REAL NOT NULL,
    symbol TEXT NOT NULL,
    kind TEXT NOT NULL,
    price REAL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alert_events_ts ON alert_events (ts);
"""


def short_name(symbol: str) -> str:
    """'US.AAPL' -> 'AAPL', 'NSE.RELIANCE' -> 'RELIANCE', IG epics keep their middle part."""
    s = str(symbol)
    if s.count(".") >= 3:                                   # IG epic, e.g. CS.D.EURUSD.CSD.IP
        return s.split(".")[2]
    return s.split(".")[-1]


def spoken_price(p: float) -> str:
    if p is None:
        return "unknown"
    return f"{p:,.5f}".rstrip("0").rstrip(".") if abs(p) < 10 else f"{p:,.2f}".rstrip("0").rstrip(".")


def describe(alert: dict) -> str:
    k, lv = alert["kind"], alert["level"]
    who = "any open position" if alert["symbol"] == ALL_POSITIONS else short_name(alert["symbol"])
    if k == "above":
        return f"{who} above {spoken_price(lv)}"
    if k == "below":
        return f"{who} below {spoken_price(lv)}"
    return f"{who} within {lv:g}% of its {'stop' if k == 'near_stop' else 'target'}"


def condition(alert: dict, price: float | None, position: dict | None) -> tuple[bool, str | None]:
    """(true now?, spoken text if true). near_* need the open position."""
    if price is None or price <= 0:
        return False, None
    k, lv = alert["kind"], float(alert["level"])
    name = short_name(position["symbol"] if position else alert["symbol"])
    if k == "above":
        return (price >= lv), f"{name} is above {spoken_price(lv)}, now {spoken_price(price)}."
    if k == "below":
        return (price <= lv), f"{name} is below {spoken_price(lv)}, now {spoken_price(price)}."
    if not position:
        return False, None
    lvl = position.get("current_stop") if k == "near_stop" else position.get("target")
    if not lvl:
        return False, None
    lvl = float(lvl)
    dist = abs(price - lvl) / price * 100
    long = str(position.get("direction", "BUY")).upper() == "BUY"
    # already through the level counts too (a gap past the stop)
    past = (price <= lvl if long else price >= lvl) if k == "near_stop" else (price >= lvl if long else price <= lvl)
    what = "stop" if k == "near_stop" else "target"
    if past:
        return True, f"{name} is through its {what} at {spoken_price(lvl)}, now {spoken_price(price)}."
    return (dist <= lv), f"{name} is {dist:.2f} percent from its {what} at {spoken_price(lvl)}, now {spoken_price(price)}."


def step(alert: dict, sym: str, true_now: bool, now: float) -> str:
    """New state for one symbol of one alert: armed -> fire -> fired -> (cross back + cooldown) -> armed.
    Returns 'fire' when the alert should fire now, else the new state."""
    st = (alert.get("_states") or {}).get(sym) or {"state": "armed"}
    if st["state"] == "armed":
        return "fire" if true_now else "armed"
    cooldown = float(alert.get("cooldown_min") or 0) * 60
    if cooldown <= 0:                                        # once: stays fired until re-armed
        return "fired"
    if not true_now and now - float(st.get("fired_ts") or 0) >= cooldown:
        return "armed"
    return "fired"


class AlertStore:
    """price_alerts + alert_events in one broker's database. Thread-safe;
    used by the agent's alert thread and by the dashboard."""

    def __init__(self, db_path: str | Path):
        self.path = str(db_path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(price_alerts)")}
        if "last_error" not in cols:                       # tables made by the first version
            self.conn.execute("ALTER TABLE price_alerts ADD COLUMN last_error TEXT")
        self.conn.commit()

    def _rows(self, sql: str, args=()) -> list[dict]:
        cur = self.conn.execute(sql, args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def list(self) -> list[dict]:
        with self._lock:
            rows = self._rows("SELECT * FROM price_alerts ORDER BY id")
        for r in rows:
            r["states"] = json.loads(r.get("states") or "{}")
            r["enabled"] = bool(r["enabled"])
            r["text"] = describe(r)
        return rows

    def add(self, symbol: str, kind: str, level: float, cooldown_min: float = 15, note: str = "",
            now: float | None = None) -> int:
        symbol = str(symbol).strip()
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        if not symbol or len(symbol) > 64:
            raise ValueError("symbol needed")
        if symbol == ALL_POSITIONS and kind in ("above", "below"):
            raise ValueError("'*' (every open position) only works with near stop / near target")
        level = float(level)
        if level <= 0 or (kind.startswith("near_") and level > 50):
            raise ValueError("level must be a price above 0, or 0-50 % for near stop / target")
        cooldown_min = max(0.0, min(1440.0, float(cooldown_min)))
        with self._lock:
            if self.conn.execute("SELECT COUNT(*) FROM price_alerts").fetchone()[0] >= MAX_ALERTS:
                raise ValueError(f"at most {MAX_ALERTS} alerts")
            cur = self.conn.execute(
                "INSERT INTO price_alerts (symbol, kind, level, cooldown_min, note, created_ts) VALUES (?,?,?,?,?,?)",
                (symbol, kind, level, cooldown_min, str(note or "")[:120], now or time.time()))
            self.conn.commit()
            return int(cur.lastrowid)

    def delete(self, alert_id: int) -> bool:
        with self._lock:
            n = self.conn.execute("DELETE FROM price_alerts WHERE id = ?", (alert_id,)).rowcount
            self.conn.commit()
        return n > 0

    def set_enabled(self, alert_id: int, on: bool) -> bool:
        with self._lock:
            n = self.conn.execute("UPDATE price_alerts SET enabled = ? WHERE id = ?", (int(on), alert_id)).rowcount
            self.conn.commit()
        return n > 0

    def rearm(self, alert_id: int) -> bool:
        with self._lock:
            n = self.conn.execute("UPDATE price_alerts SET states = '{}' WHERE id = ?", (alert_id,)).rowcount
            self.conn.commit()
        return n > 0

    def save_state(self, alert_id: int, states: dict, price: float | None, now: float, error: str | None = None):
        with self._lock:
            self.conn.execute("UPDATE price_alerts SET states = ?, last_price = COALESCE(?, last_price), "
                              "last_checked = ?, last_error = ? WHERE id = ?",
                              (json.dumps(states), price, now, (error or None) and str(error)[:200], alert_id))
            self.conn.commit()

    def record(self, alert_id: int, symbol: str, kind: str, price: float | None, text: str,
               now: float | None = None) -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO alert_events (alert_id, ts, symbol, kind, price, text) VALUES (?,?,?,?,?,?)",
                (alert_id, now or time.time(), symbol, kind, price, text))
            self.conn.execute("DELETE FROM alert_events WHERE id <= ?", (int(cur.lastrowid) - 500,))
            self.conn.commit()
            return int(cur.lastrowid)

    def events(self, since_id: int = 0, limit: int = 30) -> list[dict]:
        with self._lock:
            return self._rows("SELECT * FROM alert_events WHERE id > ? ORDER BY id DESC LIMIT ?",
                              (int(since_id), int(limit)))

    def positions(self) -> list[dict]:
        """The agent's open positions (its own connection - safe from the alert thread)."""
        with self._lock:
            try:
                return self._rows("SELECT * FROM positions WHERE status = 'open'")
            except sqlite3.OperationalError:          # no positions table yet
                return []

    def close(self):
        with self._lock:
            self.conn.close()


class PriceAlertAgent:
    """The subagent: a daemon thread in one broker's agent. Every
    `poll_seconds` it reads the alerts (so dashboard changes apply at once),
    prices the symbols they need and fires what crossed.

    get_broker()     -> the agent's current broker client (may be swapped on reconnect)
    get_positions()  -> the agent's open positions (rows of the positions table)
    on_fire(text, event) -> speech + Telegram (best effort)"""

    def __init__(self, store: AlertStore, get_broker, get_positions, on_fire, *,
                 poll_seconds: float = 5.0, live_quote=None):
        self.store, self.get_broker, self.get_positions, self.on_fire = store, get_broker, get_positions, on_fire
        self.poll_seconds = max(1.0, float(poll_seconds))
        self.live_quote = live_quote              # symbol -> price | None (the live ticks feed)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.errors: dict[str, str] = {}          # symbol -> why it had no price on the last pass

    # ---- prices ---------------------------------------------------------------
    def prices(self, symbols: list[str]) -> dict[str, float]:
        out: dict[str, float] = {}
        self.errors = {}
        broker = self.get_broker()
        if broker is None:
            self.errors = {s: "broker not connected" for s in symbols}
            return out
        stream = getattr(broker, "stream", None)
        for s in symbols:                          # 1) the broker's own stream, 2) the live ticks feed
            p = None
            if stream is not None:
                try:
                    p = stream.price(s)
                except Exception:  # noqa: BLE001
                    p = None
            if not p and self.live_quote is not None:
                try:
                    p = self.live_quote(s)
                except Exception:  # noqa: BLE001
                    p = None
            if p:
                out[s] = float(p)
        rest = [s for s in symbols if s not in out]
        if rest and broker is not None:            # 3) one snapshot call, else one price each
            snap = getattr(broker, "get_snapshots", None)
            if callable(snap):
                back = {short_name(s).upper(): s for s in rest}          # 'US.AAPL' / 'AAPL' -> as asked
                try:
                    df = snap(rest)
                    for _, row in df.iterrows():
                        p = row.get("last_price")
                        code = str(row.get("code") or "")
                        if p and float(p) > 0 and code:
                            out[code if code in rest else back.get(short_name(code).upper(), code)] = float(p)
                except Exception:  # noqa: BLE001
                    logger.debug("Alert snapshot failed", exc_info=True)
            for s in [s for s in rest if s not in out]:
                try:
                    p = broker.get_current_price(s)
                    if p:
                        out[s] = float(p)
                    else:
                        self.errors[s] = "no price from the broker"
                except Exception as exc:  # noqa: BLE001
                    self.errors[s] = str(exc) or type(exc).__name__
                    logger.debug("No price for alert symbol %s", s, exc_info=True)
        return out

    # ---- one pass ---------------------------------------------------------------
    def check(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        alerts = [a for a in self.store.list() if a["enabled"]]
        if not alerts:
            return []
        positions = {p["symbol"]: p for p in (self.get_positions() or []) if p.get("status", "open") == "open"}
        need: set[str] = set()
        for a in alerts:
            if a["symbol"] == ALL_POSITIONS:
                need.update(positions)
            elif a["kind"].startswith("near_"):
                if a["symbol"] in positions:
                    need.add(a["symbol"])
            else:
                need.add(a["symbol"])
        prices = self.prices(sorted(need)) if need else {}
        fired = []
        for a in alerts:
            syms = list(positions) if a["symbol"] == ALL_POSITIONS else [a["symbol"]]
            states = dict(a.get("states") or {})
            a["_states"] = states
            last, err = None, None
            for sym in syms:
                price = prices.get(sym)
                if price is None:
                    err = self.errors.get(sym) or "no price"
                    continue
                last = price
                pos = positions.get(sym) if a["kind"].startswith("near_") else None
                if a["kind"].startswith("near_") and pos is None:
                    states.pop(sym, None)          # position closed: start fresh next time
                    continue
                true_now, text = condition(a, price, pos)
                new = step(a, sym, true_now, now)
                if new == "fire":
                    spoken = text + (f" {a['note']}." if a.get("note") else "")
                    eid = self.store.record(a["id"], sym, a["kind"], price, spoken, now)
                    states[sym] = {"state": "fired", "fired_ts": now, "price": price}
                    event = {"id": eid, "alert_id": a["id"], "symbol": sym, "kind": a["kind"],
                             "price": price, "text": spoken, "ts": now}
                    fired.append(event)
                    try:
                        self.on_fire(spoken, event)
                    except Exception:  # noqa: BLE001
                        logger.exception("Alert hand-off failed")
                else:
                    prev = states.get(sym) or {}
                    states[sym] = {**prev, "state": new}
            if a["symbol"] == ALL_POSITIONS:           # forget closed positions
                states = {s: v for s, v in states.items() if s in positions}
            self.store.save_state(a["id"], states, last, now, None if last is not None else err)
        return fired

    # ---- thread -----------------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="price-alerts", daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.check()
            except Exception:  # noqa: BLE001
                logger.exception("Price alert check failed")
            self._stop.wait(self.poll_seconds)

    def stop(self):
        self._stop.set()

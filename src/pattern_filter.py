"""
Pattern filter: trade only the candlestick patterns you pick.

Each closed candle can fire a pattern (bullish_engulfing, hammer,
inside_bar, ...). With the filter on, a signal Kronos has confirmed only
goes on to risk and the order if its pattern and direction are on your
allowed list. Everything else is logged as rejected
("pattern filter: ...") with Kronos's verdict, so its record keeps growing
and you can change your mind later.

Off by default, per broker (IG FX and Angel stocks behave differently).
The switch is data/pattern_filter.json; the agent reads it on every
signal, no restart:

    {"ig": {"enabled": true, "allowed": ["bullish_engulfing:BUY", "hammer:BUY"],
            "changed_ts": 1796...}}

To help pick, `stats()` gathers each pattern's record from the agent's
audit database:
  - follow-through: how often price had moved the pattern's way 1, 2 and 3
    candles after it fired (every detection, traded or not -
    the pattern_outcomes table, filled in as candles close)
  - Kronos: how many reached Kronos and how many it confirmed
  - trades: closed trades opened on that pattern, win rate and P&L
`backtest()` runs the same detectors over stored candles, so there is a
first read before the agent has collected its own.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pandas as pd

from src.patterns import DETECTORS

ROOT = Path(__file__).resolve().parent.parent
SWITCH_PATH = ROOT / "data" / "pattern_filter.json"
HORIZONS = (1, 2, 3)          # candles after the pattern
VERDICT_HORIZON = 2

# The detectors in src/patterns.py, and the focus mode's breakout signal.
KNOWN = [("bullish_engulfing", "BUY"), ("bearish_engulfing", "SELL"), ("hammer", "BUY"),
         ("shooting_star", "SELL"), ("inside_bar", "BUY"), ("inside_bar", "SELL"),
         ("volume_breakout", "BUY"), ("volume_breakout", "SELL")]

# Suggestion thresholds - shown on the card, so the user can judge them.
MIN_TRADES = 10
MIN_SAMPLES = 20
GOOD_PCT, WEAK_PCT = 55.0, 45.0


def key(name: str, direction: str) -> str:
    return f"{name}:{str(direction).upper()}"


# ---- the switch ----------------------------------------------------------------

def _load(path: Path | None) -> dict:
    try:
        raw = json.loads(Path(path or SWITCH_PATH).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def read(broker: str, path: Path | None = None) -> dict:
    d = _load(path).get(broker) or {}
    allowed = [str(k) for k in (d.get("allowed") or []) if isinstance(k, str)]
    return {"enabled": bool(d.get("enabled")), "allowed": allowed, "changed_ts": d.get("changed_ts")}


def write(broker: str, enabled: bool, allowed: list[str], path: Path | None = None) -> dict:
    p = Path(path or SWITCH_PATH)
    allowed = sorted({str(k) for k in allowed})
    if enabled and not allowed:
        raise ValueError("pick at least one pattern before turning the filter on")
    data = _load(p)
    data[broker] = {"enabled": bool(enabled), "allowed": allowed, "changed_ts": time.time()}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)
    return read(broker, p)


def check(broker: str, name: str, direction: str, path: Path | None = None) -> tuple[bool, str | None]:
    """(allowed, reason). Always allowed while the filter is off."""
    sw = read(broker, path)
    if not sw["enabled"]:
        return True, None
    k = key(name, direction)
    if k in sw["allowed"]:
        return True, None
    return False, f"pattern filter: {name} {direction.upper()} isn't on your allowed list"


# ---- follow-through, recorded by the agent ---------------------------------------

OUTCOME_SCHEMA = """
CREATE TABLE IF NOT EXISTS pattern_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT,
    bar_time TEXT NOT NULL,      -- the pattern candle's timestamp
    pattern TEXT NOT NULL,
    direction TEXT NOT NULL,
    price REAL NOT NULL,         -- that candle's close
    move1 REAL, move2 REAL, move3 REAL,   -- % move the pattern's way after 1/2/3 candles
    done INTEGER NOT NULL DEFAULT 0,
    UNIQUE (symbol, timeframe, bar_time, pattern, direction)
);
CREATE INDEX IF NOT EXISTS idx_pattern_outcomes_open ON pattern_outcomes (done, symbol);
"""
GIVE_UP_SECONDS = 2 * 86400      # a symbol no longer scanned: stop waiting for its candles


def ensure_table(conn: sqlite3.Connection):
    conn.executescript(OUTCOME_SCHEMA)


def _move(start: float, end: float, direction: str) -> float:
    change = (end - start) / start * 100.0
    return round(change if direction == "BUY" else -change, 4)


def record_detections(conn: sqlite3.Connection, symbol: str, timeframe: str, df: pd.DataFrame, signals) -> None:
    """Every pattern that fired on the last closed candle, traded or not."""
    if not signals or df is None or df.empty:
        return
    bar_time, price = str(df.index[-1]), float(df["close"].iloc[-1])
    if price <= 0:
        return
    conn.executemany(
        "INSERT OR IGNORE INTO pattern_outcomes (ts, symbol, timeframe, bar_time, pattern, direction, price) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(time.time(), symbol, timeframe, bar_time, s.name, s.direction, price) for s in signals])
    conn.commit()


def update_outcomes(conn: sqlite3.Connection, symbol: str, timeframe: str, df: pd.DataFrame) -> int:
    """Fill in the 1/2/3-candle moves for this symbol's open detections from
    the candles now available. Returns how many rows finished."""
    rows = conn.execute(
        "SELECT id, bar_time, direction, price, ts FROM pattern_outcomes WHERE done = 0 AND symbol = ? "
        "AND (timeframe = ? OR timeframe IS NULL)", (symbol, timeframe)).fetchall()
    if not rows or df is None or df.empty:
        return 0
    pos = {str(t): i for i, t in enumerate(df.index)}
    closes = df["close"].astype(float).tolist()
    finished, now = 0, time.time()
    for rid, bar_time, direction, price, ts in rows:
        i = pos.get(str(bar_time))
        if i is None:
            if now - float(ts) > GIVE_UP_SECONDS:
                conn.execute("UPDATE pattern_outcomes SET done = 1 WHERE id = ?", (rid,))
                finished += 1
            continue
        moves = [(_move(price, closes[i + k], direction) if i + k < len(closes) else None) for k in HORIZONS]
        done = int(moves[-1] is not None)
        conn.execute("UPDATE pattern_outcomes SET move1 = ?, move2 = ?, move3 = ?, done = ? WHERE id = ?",
                     (*moves, done, rid))
        finished += done
    conn.commit()
    return finished


# ---- backtest over stored candles ------------------------------------------------

def backtest(frames: dict[str, pd.DataFrame]) -> dict[str, dict]:
    """Run the detectors over every candle of each frame (as if each had just
    closed) and score the 1/2/3-candle follow-through. key -> group."""
    groups: dict[str, dict] = {}
    for _sym, df in frames.items():
        if df is None or len(df) < 25:
            continue
        df = df[["open", "high", "low", "close"]].astype(float).reset_index(drop=True)
        closes = df["close"].tolist()
        for i in range(20, len(df) - 1):
            window = df.iloc[i - 4: i + 1]          # the detectors look at the last two candles
            for det in DETECTORS:
                s = det(window)
                if s is None or closes[i] <= 0:
                    continue
                g = groups.setdefault(key(s.name, s.direction), _ft_empty())
                _ft_add(g, [(_move(closes[i], closes[i + k], s.direction) if i + k < len(closes) else None)
                            for k in HORIZONS])
    return {k: _ft_finish(g) for k, g in groups.items()}


# ---- the record per pattern ---------------------------------------------------------

def _ft_empty() -> dict:
    return {"samples": 0, "_m": {k: [] for k in HORIZONS}}


def _ft_add(g: dict, moves: list):
    g["samples"] += 1
    for k, m in zip(HORIZONS, moves):
        if m is not None:
            g["_m"][k].append(m)


def _ft_finish(g: dict) -> dict:
    out = {"samples": g["samples"]}
    for k, ms in g.pop("_m").items():
        out[f"right{k}"] = round(100.0 * sum(1 for m in ms if m > 0) / len(ms), 1) if ms else None
        out[f"avg{k}"] = round(sum(ms) / len(ms), 3) if ms else None
        out[f"n{k}"] = len(ms)
    return out


def verdict(row: dict) -> tuple[str, str]:
    """(code, plain words) - a suggestion, the user decides."""
    t = row.get("trades") or {}
    if (t.get("count") or 0) >= MIN_TRADES:
        if (t.get("pnl") or 0) > 0 and (t.get("win_pct") or 0) >= 50:
            return "win", f"winning: {t['wins']} of {t['count']} trades won, P&L {t['pnl']:+.2f}"
        if (t.get("pnl") or 0) < 0:
            return "lose", f"losing: {t['wins']} of {t['count']} trades won, P&L {t['pnl']:+.2f}"
        return "mixed", (f"{t['wins']} of {t['count']} trades won, P&L {t['pnl']:+.2f} - "
                         + ("profit came from a few big winners" if (t.get("pnl") or 0) > 0 else "about break-even"))
    for src, label in (("live", "after it fired here"), ("test", "on stored candles")):
        ft = row.get(src) or {}
        n, pct = ft.get(f"n{VERDICT_HORIZON}") or 0, ft.get(f"right{VERDICT_HORIZON}")
        if n >= MIN_SAMPLES and pct is not None:
            if pct >= GOOD_PCT:
                return "good", f"price went its way {pct:.0f}% of {n} times {label}"
            if pct <= WEAK_PCT:
                return "weak", f"price went its way only {pct:.0f}% of {n} times {label}"
            return "mixed", f"price went its way {pct:.0f}% of {n} times {label} - about a coin flip"
    return "few", f"fewer than {MIN_TRADES} closed trades and {MIN_SAMPLES} detections so far"


def stats(conn: sqlite3.Connection, *, days: float = 30, threshold: float = 0.6,
          tested: dict[str, dict] | None = None, now: float | None = None) -> list[dict]:
    """One row per pattern and direction: follow-through (live, and `tested`
    from backtest()), Kronos verdicts and closed trades over `days` days."""
    now = time.time() if now is None else now
    since = now - days * 86400
    rows: dict[str, dict] = {}

    def row(name, direction):
        k = key(name, direction)
        return rows.setdefault(k, {"key": k, "pattern": name, "direction": direction.upper(),
                                   "live": None, "test": None, "kronos": None, "trades": None})

    for name, direction in KNOWN:
        row(name, direction)

    try:
        ensure_table(conn)
        groups: dict[str, dict] = {}
        for name, direction, m1, m2, m3 in conn.execute(
                "SELECT pattern, direction, move1, move2, move3 FROM pattern_outcomes WHERE ts >= ?", (since,)):
            r = row(name, direction)
            _ft_add(groups.setdefault(r["key"], _ft_empty()), [m1, m2, m3])
        for k, g in groups.items():
            rows[k]["live"] = _ft_finish(g)
    except sqlite3.Error:
        pass

    kron: dict[str, dict] = {}
    for name, direction, confirmed, conf in conn.execute(
            "SELECT pattern, pattern_direction, kronos_confirmed, kronos_confidence FROM decisions "
            "WHERE ts >= ? AND pattern IS NOT NULL AND pattern != 'manual' AND kronos_confidence IS NOT NULL",
            (since,)):
        if not direction:
            continue
        r = row(name, direction)
        g = kron.setdefault(r["key"], {"asked": 0, "confirmed": 0})
        g["asked"] += 1
        g["confirmed"] += int(bool(confirmed) and float(conf) >= threshold)
    for k, g in kron.items():
        g["confirmed_pct"] = round(100.0 * g["confirmed"] / g["asked"], 1) if g["asked"] else None
        rows[k]["kronos"] = g

    trades: dict[str, dict] = {}
    for name, direction, pnl in conn.execute(
            "SELECT d.pattern, d.pattern_direction, t.pnl FROM decisions d "
            "JOIN trade_results t ON t.deal_id = d.deal_id "
            "WHERE d.action = 'opened' AND d.ts >= ? AND d.pattern IS NOT NULL AND d.pattern != 'manual' "
            "AND d.deal_id IS NOT NULL AND t.pnl IS NOT NULL", (since,)):
        if not direction:
            continue
        r = row(name, direction)
        g = trades.setdefault(r["key"], {"count": 0, "wins": 0, "pnl": 0.0})
        g["count"] += 1
        g["wins"] += int(float(pnl) > 0)
        g["pnl"] += float(pnl)
    for k, g in trades.items():
        g["pnl"] = round(g["pnl"], 2)
        g["win_pct"] = round(100.0 * g["wins"] / g["count"], 1)
        g["avg_pnl"] = round(g["pnl"] / g["count"], 2)
        rows[k]["trades"] = g

    for k, g in (tested or {}).items():
        if k in rows or ":" in k:
            name, direction = k.rsplit(":", 1)
            row(name, direction)["test"] = g

    filterable = {n for n, _ in KNOWN}
    out = []
    for r in rows.values():
        r["verdict"], r["why"] = verdict(r)
        r["filterable"] = r["pattern"] in filterable
        out.append(r)
    order = {"win": 0, "good": 1, "mixed": 2, "few": 3, "weak": 4, "lose": 5}
    out.sort(key=lambda r: (not r["filterable"], order[r["verdict"]], r["pattern"], r["direction"]))
    return out

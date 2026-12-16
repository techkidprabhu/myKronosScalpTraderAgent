"""Indicators you pick for the Live Terminal chart (display only).

The dashboard's Indicators picker lists CATALOG; the browser keeps your picks
and settings and sends them with each /api/bars request as
`studies=[{"id": "bb", "params": {"length": 20, "mult": 2}}, ...]`.
compute() turns them into chart series using the agent's own indicator
library (src/kronos_indicators/indicators.py), so the numbers match what the
agent would calculate. Nothing here feeds the trading path.
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd

from src.kronos_indicators import indicators as ind

MAX_STUDIES = 16
MA_KINDS = ["ema", "sma", "wma", "hma", "vwma"]


def _num(key, label, default, lo, hi, step=1):
    return {"key": key, "label": label, "type": "number", "default": default, "min": lo, "max": hi, "step": step}


def _choice(key, label, default, options):
    return {"key": key, "label": label, "type": "choice", "default": default, "options": options}


# pane: "price" draws on the candles, "lower" gets its own panel under the chart
CATALOG = [
    {"id": "ma1", "name": "Moving average 1", "pane": "price", "color": "#38bdf8",
     "params": [_choice("kind", "Type", "ema", MA_KINDS), _num("length", "Length", 9, 1, 200)]},
    {"id": "ma2", "name": "Moving average 2", "pane": "price", "color": "#f472b6",
     "params": [_choice("kind", "Type", "ema", MA_KINDS), _num("length", "Length", 21, 1, 200)]},
    {"id": "ma3", "name": "Moving average 3", "pane": "price", "color": "#fbbf24",
     "params": [_choice("kind", "Type", "sma", MA_KINDS), _num("length", "Length", 50, 1, 200)]},
    {"id": "bb", "name": "Bollinger Bands", "pane": "price", "color": "#94a3b8",
     "params": [_num("length", "Length", 20, 2, 200), _num("mult", "Std dev", 2.0, 0.1, 10, 0.1)]},
    {"id": "keltner", "name": "Keltner Channels", "pane": "price", "color": "#2dd4bf",
     "params": [_num("length", "Length", 20, 2, 200), _num("mult", "ATR ×", 1.5, 0.1, 10, 0.1)]},
    {"id": "donchian", "name": "Donchian Channels", "pane": "price", "color": "#fb923c",
     "params": [_num("length", "Length", 20, 2, 200)]},
    {"id": "supertrend", "name": "Supertrend", "pane": "price", "color": "#22c55e",
     "params": [_num("length", "ATR length", 10, 1, 200), _num("mult", "ATR ×", 3.0, 0.1, 10, 0.1)]},
    {"id": "pivots", "name": "Pivot points", "pane": "price", "color": "#a78bfa",
     "params": [_choice("levels", "Levels", "P, R1-R2, S1-S2", ["P only", "P, R1-R2, S1-S2", "P, R1-R3, S1-S3"])]},
    {"id": "rsi", "name": "RSI", "pane": "lower", "color": "#c084fc",
     "params": [_num("length", "Length", 14, 2, 200), _num("upper", "Upper line", 70, 50, 100),
                _num("lower", "Lower line", 30, 0, 50)]},
    {"id": "macd", "name": "MACD", "pane": "lower", "color": "#38bdf8",
     "params": [_num("fast", "Fast", 12, 1, 100), _num("slow", "Slow", 26, 2, 200), _num("signal", "Signal", 9, 1, 100)]},
    {"id": "stoch", "name": "Stochastic", "pane": "lower", "color": "#38bdf8",
     "params": [_num("k", "%K", 14, 1, 200), _num("d", "%D", 3, 1, 50), _num("smooth", "Smooth", 3, 1, 50)]},
    {"id": "adx", "name": "ADX / DMI", "pane": "lower", "color": "#f59e0b",
     "params": [_num("length", "Length", 14, 2, 100), _num("level", "Trend line", 25, 0, 100)]},
    {"id": "atr", "name": "ATR", "pane": "lower", "color": "#f87171",
     "params": [_num("length", "Length", 14, 1, 200)]},
    {"id": "obv", "name": "OBV", "pane": "lower", "color": "#60a5fa", "params": []},
    {"id": "mfi", "name": "MFI", "pane": "lower", "color": "#34d399",
     "params": [_num("length", "Length", 14, 2, 200), _num("upper", "Upper line", 80, 50, 100),
                _num("lower", "Lower line", 20, 0, 50)]},
    {"id": "volratio", "name": "Volume ratio", "pane": "lower", "color": "#e879f9",
     "params": [_num("length", "Average of", 20, 2, 200), _num("level", "Spike line", 1.5, 0.1, 10, 0.1)]},
]
_BY_ID = {s["id"]: s for s in CATALOG}
MA_IDS = ("ma1", "ma2", "ma3")


def clean(params: dict | None, study: dict) -> dict:
    """The study's settings with yours applied, every number kept in its range."""
    params = params if isinstance(params, dict) else {}
    out = {}
    for p in study["params"]:
        v = params.get(p["key"], p["default"])
        if p["type"] == "choice":
            out[p["key"]] = v if v in p["options"] else p["default"]
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = p["default"]
        if not math.isfinite(v):
            v = p["default"]
        v = min(p["max"], max(p["min"], v))
        out[p["key"]] = round(v, 4) if isinstance(p["step"], float) else int(round(v))
    return out


def parse(raw: str | None) -> list[dict]:
    """The `studies` query value -> [{"id", "params"}], unknown ids dropped."""
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    out, seen = [], set()
    for it in items if isinstance(items, list) else []:
        sid = it.get("id") if isinstance(it, dict) else None
        if sid in _BY_ID and sid not in seen:
            seen.add(sid)
            out.append({"id": sid, "params": clean(it.get("params"), _BY_ID[sid])})
    return out[:MAX_STUDIES]


def label(study: dict, params: dict) -> str:
    sid = study["id"]
    if sid in MA_IDS:
        return f"{params['kind'].upper()} {params['length']}"
    if sid == "pivots":
        return "Pivots"
    nums = [p for p in study["params"] if p["type"] == "number" and p["key"] not in ("upper", "lower", "level")]
    vals = " ".join(f"{params[p['key']]:g}" for p in nums)
    return f"{study['name'].split(' /')[0]} {vals}".strip()


def _pts(series: pd.Series, times: list[int], colors=None) -> list[dict]:
    out = []
    vals = series.to_numpy(dtype=float)
    for i, (t, v) in enumerate(zip(times, vals)):
        if np.isfinite(v):
            pt = {"time": t, "value": round(float(v), 4)}
            if colors is not None:
                pt["color"] = colors[i]
            out.append(pt)
    return out


def _line(name, color, series, times, **style):
    return {"name": name, "kind": "line", "color": color, "data": _pts(series, times), **style}


def _band(color, frame, times):
    return [_line("Upper", color, frame["upper"], times),
            _line("Middle", color, frame["mid"], times, dashed=True),
            _line("Lower", color, frame["lower"], times)]


def _pivot_levels(full: pd.DataFrame, tz: str | None, which: str) -> tuple[dict, pd.Timestamp] | None:
    """Floor pivots from the previous session (intraday) or the previous bar (daily),
    and the start of the bars they apply to."""
    if len(full) < 2:
        return None
    idx = full.index
    local = idx.tz_convert(tz) if (tz and idx.tz is not None) else idx
    days = pd.Series(local.date, index=idx)
    if days.nunique() >= 2 and days.iloc[-1] == days.iloc[-2]:
        today = days.iloc[-1]
        prev_day = days[days < today]
        if prev_day.empty:
            return None
        prev = full[days == prev_day.iloc[-1]]
        bar = pd.DataFrame([{"high": prev["high"].max(), "low": prev["low"].min(), "close": prev["close"].iloc[-1]}])
        start = idx[(days == today).to_numpy()][0]
    else:                                    # daily bars (or a single session): the previous bar
        bar = full.iloc[[-2]]
        start = idx[-1]
    lv = ind.pivot_points(bar)
    keys = {"P only": ["pivot"], "P, R1-R2, S1-S2": ["pivot", "r1", "r2", "s1", "s2"],
            "P, R1-R3, S1-S3": ["pivot", "r1", "r2", "r3", "s1", "s2", "s3"]}[which]
    return {k: float(lv[k]) for k in keys}, start


def compute(studies: list[dict], full: pd.DataFrame, limit: int, tz: str | None = None) -> list[dict]:
    """Chart series for each study, over the last `limit` bars (the rest is warm-up)."""
    if not studies or full.empty:
        return []
    tail = slice(-limit, None)
    times = [int(ts.timestamp()) for ts in full.index[tail]]
    out = []
    for s in studies:
        st, p = _BY_ID[s["id"]], s["params"]
        color, sid = st["color"], st["id"]
        series, guides, rng = [], [], None
        try:
            if sid in MA_IDS:
                series = [_line(label(st, p), color, ind.moving_average(full, p["length"], p["kind"]).iloc[tail], times)]
            elif sid == "bb":
                series = _band(color, ind.bollinger(full["close"], p["length"], p["mult"]).iloc[tail], times)
            elif sid == "keltner":
                series = _band(color, ind.keltner(full, p["length"], p["mult"]).iloc[tail], times)
            elif sid == "donchian":
                series = _band(color, ind.donchian(full, p["length"]).iloc[tail], times)
            elif sid == "supertrend":
                f = ind.supertrend(full, p["length"], p["mult"]).iloc[tail]
                cols = ["#22c55e" if d > 0 else "#ef4444" for d in f["direction"].fillna(1).to_numpy()]
                series = [{"name": "Supertrend", "kind": "line", "color": color, "width": 2,
                           "data": _pts(f["supertrend"], times, cols)}]
            elif sid == "pivots":
                got = _pivot_levels(full, tz, p["levels"])
                if got:
                    levels, start = got
                    t0 = max(int(start.timestamp()), times[0])
                    for k, v in levels.items():
                        c = "#a78bfa" if k == "pivot" else ("#ef4444" if k.startswith("r") else "#10b981")
                        series.append({"name": "P" if k == "pivot" else k.upper(), "kind": "line", "color": c,
                                       "dashed": k != "pivot", "axisLabel": True,
                                       "data": [{"time": t0, "value": round(v, 4)}, {"time": times[-1], "value": round(v, 4)}]
                                       if t0 < times[-1] else [{"time": times[-1], "value": round(v, 4)}]})
            elif sid == "rsi":
                series = [_line(f"RSI {p['length']}", color, ind.rsi(full["close"], p["length"]).iloc[tail], times, width=2)]
                guides, rng = [p["upper"], p["lower"]], [0, 100]
            elif sid == "macd":
                f = ind.macd(full["close"], p["fast"], p["slow"], p["signal"]).iloc[tail]
                hist_cols = ["rgba(16,185,129,0.6)" if v >= 0 else "rgba(239,68,68,0.6)" for v in f["hist"].fillna(0).to_numpy()]
                series = [{"name": "Histogram", "kind": "histogram", "color": "#94a3b8", "data": _pts(f["hist"], times, hist_cols)},
                          _line("MACD", "#38bdf8", f["macd"], times, width=2),
                          _line("Signal", "#f59e0b", f["signal"], times)]
                guides = [0]
            elif sid == "stoch":
                f = ind.stochastic(full, p["k"], p["d"], p["smooth"]).iloc[tail]
                series = [_line("%K", "#38bdf8", f["k"], times, width=2), _line("%D", "#f59e0b", f["d"], times)]
                guides, rng = [80, 20], [0, 100]
            elif sid == "adx":
                f = ind.adx(full, p["length"]).iloc[tail]
                series = [_line("ADX", color, f["adx"], times, width=2), _line("+DI", "#22c55e", f["plus_di"], times),
                          _line("-DI", "#ef4444", f["minus_di"], times)]
                guides = [p["level"]]
            elif sid == "atr":
                series = [_line(f"ATR {p['length']}", color, ind.atr(full, p["length"]).iloc[tail], times, width=2)]
            elif sid == "obv":
                series = [_line("OBV", color, ind.obv(full).iloc[tail], times, width=2)]
            elif sid == "mfi":
                series = [_line(f"MFI {p['length']}", color, ind.mfi(full, p["length"]).iloc[tail], times, width=2)]
                guides, rng = [p["upper"], p["lower"]], [0, 100]
            elif sid == "volratio":
                series = [_line(f"Vol ratio {p['length']}", color, ind.volume_ratio(full, p["length"]).iloc[tail], times, width=2)]
                guides = [p["level"], 1.0]
        except Exception as exc:  # noqa: BLE001 - one bad study must not take the chart down
            out.append({"id": sid, "pane": st["pane"], "label": label(st, p), "series": [], "error": str(exc)})
            continue
        item = {"id": sid, "pane": st["pane"], "label": label(st, p), "color": color, "series": series, "guides": guides}
        if rng:
            item["range"] = rng
        out.append(item)
    return out

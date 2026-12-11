"""
Intraday strength ranking for the stock screener - which stocks are moving
unusually hard today, and in which sectors. Idea from Market Lab's "Smart
Money" view (https://github.com/heysanjeevv/market-lab, MIT).

For each stock, from one bulk quote (open, high, low, last, previous close):

  move since open %   = last / open - 1
  displacement        = move since open % / the stock's normal daily range %
                        (average (high - low) / close of the last `range_days`
                        daily candles). 1.0 = it has already moved a whole
                        normal day's range since the open.
  broke PDH / PDL     = today's high above yesterday's high / low below
                        yesterday's low

Sector strength (optional): the average displacement of the stock's sector
minus the average of every stock in the list (the F&O market's own mood).

Modes (screener.momentum.mode), off by default:
  log  - show the readings, pick as before
  rank - order by the best direction this broker trades: displacement
         toward it plus half the sector strength toward it; only the top
         `check_top` are then fetched candle by candle
  only - also drop stocks under `min_displacement` toward a direction we
         trade, and (with sectors) whose sector is weaker than the market
This chooses which stocks are scanned; patterns, indicators, Kronos and the
risk rules still decide every trade.
"""
from __future__ import annotations

import math

import pandas as pd

MODES = ("off", "log", "rank", "only")
DEFAULTS = {"mode": "off", "min_displacement": 0.25, "use_sectors": True, "range_days": 20,
            "check_top": 40, "sector_weight": 0.5}


def settings(config: dict | None) -> dict:
    raw = (((config or {}).get("screener") or {}).get("momentum")) or {}
    s = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS and v is not None}}
    m = s["mode"]
    m = "log" if m is True else "off" if m is False else str(m).strip().lower()
    s["mode"] = m if m in MODES else "off"
    s["use_sectors"] = bool(s["use_sectors"])
    s["min_displacement"] = max(0.0, float(s["min_displacement"]))
    s["sector_weight"] = max(0.0, float(s["sector_weight"]))
    s["range_days"] = max(5, int(s["range_days"]))
    s["check_top"] = max(1, int(s["check_top"]))
    return s


def _ok(x) -> bool:
    return x is not None and not (isinstance(x, float) and math.isnan(x)) and x > 0


def normal_range_pct(daily: pd.DataFrame | None, days: int = 20) -> tuple[float | None, dict]:
    """(average daily range % over the last `days` closed candles, yesterday's
    high/low/close)."""
    if daily is None or len(daily) < 5:
        return None, {}
    d = daily.tail(days)
    rng = ((d["high"] - d["low"]) / d["close"] * 100).replace([float("inf")], float("nan")).dropna()
    last = daily.iloc[-1]
    prev = {"pdh": float(last["high"]), "pdl": float(last["low"]), "pdc": float(last["close"])}
    return (float(rng.mean()) if len(rng) else None), prev


def reading(quote: dict, normal_pct: float | None, prev: dict | None = None) -> dict:
    """Displacement and flags from one quote row. Empty without an open."""
    ltp, opn = quote.get("last_price"), quote.get("open_price")
    if not (_ok(ltp) and _ok(opn)):
        return {}
    fo = (ltp / opn - 1) * 100
    out = {"from_open_pct": round(fo, 3), "normal_range_pct": round(normal_pct, 3) if normal_pct else None,
           "displacement": round(fo / normal_pct, 3) if normal_pct else None}
    pc = quote.get("prev_close_price")
    if _ok(pc):
        out["day_change_pct"] = round((ltp / pc - 1) * 100, 3)
    prev = prev or {}
    hi, lo = quote.get("high_price"), quote.get("low_price")
    flags = []
    if prev.get("pdh") and _ok(hi) and hi > prev["pdh"]:
        flags.append("PDH")
    if prev.get("pdl") and _ok(lo) and lo < prev["pdl"]:
        flags.append("PDL")
    out["broke"] = flags
    return out


def add_sectors(rows: list[dict], sector_of) -> dict:
    """Sets row["sector"] and row["sector_strength"] (sector's average
    displacement minus the whole list's). Returns {sector: {avg, n, strength}}."""
    for r in rows:
        r["sector"] = sector_of(r["symbol"])
    vals = [r["displacement"] for r in rows if r.get("displacement") is not None]
    if not vals:
        return {}
    market = sum(vals) / len(vals)
    by: dict[str, list[float]] = {}
    for r in rows:
        if r.get("displacement") is not None:
            by.setdefault(r["sector"], []).append(r["displacement"])
    table = {k: {"avg": round(sum(v) / len(v), 3), "n": len(v), "strength": round(sum(v) / len(v) - market, 3)}
             for k, v in by.items()}
    for r in rows:
        t = table.get(r["sector"])
        r["sector_strength"] = t["strength"] if t and t["n"] >= 2 else None    # one stock isn't a sector
    return {"market_avg": round(market, 3), "sectors": table}


def score(row: dict, cfg: dict, allow_long: bool = True, allow_short: bool = False) -> None:
    """row["mom_side"] / row["mom_score"]: the best direction we trade and
    how strongly today's move points that way."""
    d = row.get("displacement")
    if d is None:
        row["mom_side"], row["mom_score"] = None, None
        return
    sec = row.get("sector_strength") if cfg["use_sectors"] else None
    best = None
    for side, sgn, allowed in (("long", 1, allow_long), ("short", -1, allow_short)):
        if not allowed:
            continue
        sc = sgn * d + cfg["sector_weight"] * sgn * (sec or 0.0)
        if best is None or sc > best[1]:
            best = (side, sc, sgn)
    if best is None:
        row["mom_side"], row["mom_score"] = None, None
        return
    side, sc, sgn = best
    row["mom_side"], row["mom_score"] = side, round(sc, 3)
    row["mom_pass"] = bool(sgn * d >= cfg["min_displacement"]
                           and (not cfg["use_sectors"] or sec is None or sgn * sec > 0))


def order(rows: list[dict], cfg: dict) -> list[dict]:
    """rank: best score first (no reading last); only: just the passing ones."""
    if cfg["mode"] == "only":
        rows = [r for r in rows if r.get("mom_pass")]
    return sorted(rows, key=lambda r: (r.get("mom_score") is None, -(r.get("mom_score") or 0.0)))

"""
Base-and-breakout screen (daily candles) - our own implementation of the
classic base / pivot / breakout method, run on the agent's own broker data.

Rules (all thresholds in `screener.base`):

  Base     A pause after a rise: price moves sideways below its highest
           close. Taking the highest close of the last `max_base_days`
           sessions as the start, the base is valid when
             - it has lasted at least `min_base_days` sessions,
             - its depth (highest close down to its lowest low) is at most
               `max_depth_pct`,
             - the last `tight_days` closes sit within `max_tight_pct` of
               each other (it has tightened), and
             - it came after a rise of at least `min_prior_rise_pct` from
               the lowest close of the `rise_lookback` sessions before it.
  Pivot    The base's highest close. A close above it is a breakout.

  Stages   forming         basing, below its pivot
           fresh_breakout  closed above its pivot within the last
                           `fresh_days` sessions
           climbing        broke out earlier and still holding
           played_out      `played_out_pct` below the pivot, or a close
                           under the `ma_period`-day moving average
           none            no base and no recent breakout

  Warnings squat       a day whose high went above the pivot but closed back
                       under it (counted over the last 10 sessions)
           failed poke a breakout close that never cleared the base's highest
                       high and fell back under the pivot within 10 sessions

  RS       Relative strength rating 1-99 across the screened symbols (not
           the whole market): a weighted return, 40% the last 3 months and
           20% each for 6, 9 and 12 months.

The screen only chooses which symbols the agent watches; patterns, Kronos
and the risk rules still decide every trade.

In the scalp agent this is a DAILY pre-filter: the daily stage decides which
symbols are watched; entries are still found on the 1-5 minute candles. On
IG only the top `ig_check_top` markets are checked and there is no RS
rating, to stay inside IG's weekly history allowance.
"""
from __future__ import annotations

import pandas as pd

MODES = ("off", "log", "rank", "only")
STAGES = ("fresh_breakout", "forming", "climbing", "played_out", "none")
LABELS = {"fresh_breakout": "Fresh breakout", "forming": "Forming", "climbing": "Climbing",
          "played_out": "Played out", "none": "No base"}

DEFAULTS = {
    "mode": "off",                 # off | log (show only) | rank (stage first, then RS) | only (keep wanted stages)
    "min_base_days": 10,
    "max_base_days": 65,
    "max_depth_pct": 25.0,
    "tight_days": 10,
    "max_tight_pct": 10.0,
    "min_prior_rise_pct": 20.0,
    "rise_lookback": 60,
    "fresh_days": 5,
    "played_out_pct": 8.0,
    "ma_period": 50,
    "track_days": 60,              # how far back to look for the last breakout
    "near_pivot_pct": 5.0,         # a forming base counts as "near" within this % under its pivot
    "keep": ["fresh_breakout", "forming_near"],   # what "only" keeps and "rank" puts first
    "min_rs": 0,                   # RS rating floor for rank / only (0 = none)
    "history_days": 260,           # daily candles read per symbol (a year, for RS)
    "ig_check_top": 20,            # IG: only the top N markets by the IG score are checked
    "ig_history_days": 130,        # IG: daily candles per market (no RS on IG)
}
RS_WEIGHTS = ((63, 0.4), (126, 0.2), (189, 0.2), (252, 0.2))


def settings(config: dict | None) -> dict:
    raw = (((config or {}).get("screener") or {}).get("base")) or {}
    s = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS and v is not None}}
    s["mode"] = str(s["mode"]).lower() if str(s["mode"]).lower() in MODES else "off"
    for k in ("min_base_days", "max_base_days", "tight_days", "rise_lookback", "fresh_days",
              "ma_period", "track_days", "history_days", "ig_check_top", "ig_history_days"):
        s[k] = max(1, int(s[k]))
    s["max_base_days"] = max(s["max_base_days"], s["min_base_days"])
    if isinstance(s["keep"], str):
        s["keep"] = [x.strip() for x in s["keep"].split(",") if x.strip()]
    return s


def find_base(close, high, low, end: int, cfg: dict) -> dict | None:
    """The base ending at bar `end` (inclusive), or None. Inputs are lists."""
    c = cfg
    if end < c["min_base_days"]:
        return None
    lo = max(0, end - c["max_base_days"] + 1)
    window = close[lo:end + 1]
    pivot = max(window)
    h = lo + window.index(pivot)                      # first bar at the highest close
    length = end - h + 1
    if length < c["min_base_days"]:
        return None
    base_low = min(low[h:end + 1])
    depth = (pivot - base_low) / pivot * 100 if pivot else 0.0
    if depth > c["max_depth_pct"]:
        return None
    recent = close[max(h, end - c["tight_days"] + 1):end + 1]
    tight = (max(recent) - min(recent)) / pivot * 100 if pivot else 0.0
    if tight > c["max_tight_pct"]:
        return None
    before = close[max(0, h - c["rise_lookback"]):h]
    if not before:
        return None
    rise = (pivot / min(before) - 1) * 100 if min(before) > 0 else 0.0
    if rise < c["min_prior_rise_pct"]:
        return None
    return {"pivot": pivot, "start": h, "length": length, "depth_pct": round(depth, 2),
            "tight_pct": round(tight, 2), "prior_rise_pct": round(rise, 2),
            "base_high": max(high[h:end + 1])}


def analyse(df: pd.DataFrame, cfg: dict | None = None) -> dict:
    """Stage, pivot and warnings for one symbol's daily candles (oldest
    first, closed candles only)."""
    c = {**DEFAULTS, **(cfg or {})}
    out = {"stage": "none", "pivot": None, "base_days": None, "base_depth_pct": None,
           "pivot_distance_pct": None, "breakout_date": None, "days_since_breakout": None,
           "squats": 0, "failed_poke": False}
    if df is None or len(df) < c["min_base_days"] + 2:
        return out
    close = df["close"].astype(float).tolist()
    high = df["high"].astype(float).tolist()
    low = df["low"].astype(float).tolist()
    t = len(close) - 1
    ma = df["close"].astype(float).rolling(c["ma_period"]).mean().iloc[-1]
    ma = None if pd.isna(ma) else float(ma)
    out["ma"] = round(ma, 6) if ma else None

    brk, base = None, None
    for b in range(t, max(c["min_base_days"], t - c["track_days"]), -1):
        bb = find_base(close, high, low, b - 1, c)
        if bb and close[b] > bb["pivot"]:
            brk, base = b, bb
            break
    if brk is None:
        base = find_base(close, high, low, t, c)
        if base is None:
            return out
        out["stage"] = "forming"
    else:
        age = t - brk
        out.update(breakout_date=str(df.index[brk])[:10], days_since_breakout=age)
        fell_back = [i for i in range(brk + 1, min(t, brk + 10) + 1) if close[i] <= base["pivot"]]
        cleared = max(high[brk:min(t, brk + 10) + 1]) > base["base_high"]
        out["failed_poke"] = bool(fell_back) and not cleared
        if close[t] < base["pivot"] * (1 - c["played_out_pct"] / 100) or (ma is not None and close[t] < ma):
            out["stage"] = "played_out"
        elif age < c["fresh_days"]:
            out["stage"] = "fresh_breakout"
        else:
            out["stage"] = "climbing"
    piv = base["pivot"]
    out.update(pivot=round(piv, 6), base_days=base["length"], base_depth_pct=base["depth_pct"],
               base_tight_pct=base["tight_pct"], prior_rise_pct=base["prior_rise_pct"],
               pivot_distance_pct=round((close[t] / piv - 1) * 100, 2),
               squats=sum(1 for i in range(max(0, t - 9), t + 1) if high[i] > piv and close[i] <= piv))
    return out


def rs_raw(df: pd.DataFrame) -> float | None:
    """Weighted return used for the RS rating (None with under 3 months)."""
    if df is None or df.empty:
        return None
    close = df["close"].astype(float)
    parts = [(w, close.iloc[-1] / close.iloc[-n - 1] - 1) for n, w in RS_WEIGHTS if len(close) > n]
    if not parts:
        return None
    tw = sum(w for w, _ in parts)
    return sum(w * r for w, r in parts) / tw * 100


def rs_ratings(values: list) -> list:
    """1-99 percentile ratings (None stays None)."""
    known = sorted(v for v in values if v is not None)
    if not known:
        return [None] * len(values)
    n = len(known)
    out = []
    for v in values:
        if v is None:
            out.append(None)
            continue
        below = sum(1 for k in known if k < v)
        out.append(max(1, min(99, round(1 + 98 * below / max(n - 1, 1)))) if n > 1 else 50)
    return out


def bucket(cand: dict, cfg: dict) -> str:
    """fresh_breakout | forming_near | forming | climbing | played_out | none
    (a failed poke never counts as a fresh breakout)."""
    st = cand.get("stage") or "none"
    if st == "fresh_breakout" and cand.get("failed_poke"):
        return "played_out"
    if st == "forming":
        d = cand.get("pivot_distance_pct")
        return "forming_near" if d is not None and d >= -float(cfg["near_pivot_pct"]) else "forming"
    return st


PRIORITY = {"fresh_breakout": 0, "forming_near": 1, "climbing": 2, "forming": 3, "none": 4, "played_out": 5}


def order(candidates: list[dict], cfg: dict) -> list[dict]:
    """rank: wanted stages first (in `keep` order), then the rest by stage,
    each by RS rating. only: just the wanted stages. RS floor in both."""
    keep = list(cfg.get("keep") or [])
    floor = float(cfg.get("min_rs") or 0)
    kept = [c for c in candidates if floor <= 0 or (c.get("rs_rating") or 0) >= floor]

    def key(c):
        b = bucket(c, cfg)
        first = keep.index(b) if b in keep else len(keep)
        return (first, PRIORITY.get(b, 9), -(c.get("rs_rating") or 0))

    if cfg["mode"] == "only":
        kept = [c for c in kept if bucket(c, cfg) in keep]
    return sorted(kept, key=key)


class DailyHistory:
    """Closed daily candles per symbol for the screen: at most one broker
    request per symbol per UTC day. With a store (the agent's AuditLog),
    candles are kept in the daily_bars table (shared with CPR) so after the
    first full download a symbol costs only its last 5 days - which keeps
    IG's weekly history allowance safe across restarts."""

    REFRESH_DAYS = 5

    def __init__(self, broker, store=None):
        self.broker, self.store = broker, store
        self._mem: dict = {}

    def get(self, symbol: str, n: int) -> pd.DataFrame:
        import time as _time
        from src.market import drop_unclosed_bar
        from src.orchestrator import bars_to_df
        today = _time.strftime("%Y-%m-%d", _time.gmtime())
        hit = self._mem.get(symbol)
        if hit and hit[0] == today:
            return hit[1]
        have = self.store.daily_bar_count(symbol) if self.store is not None else 0
        # +1: the broker's answer includes today's unfinished candle, which
        # is dropped - asking for n would store n-1 and re-download daily.
        ask = self.REFRESH_DAYS if have >= n else n + 1
        df = drop_unclosed_bar(bars_to_df(self.broker.get_historical_bars(symbol, "DAY", ask)), "DAY")
        if self.store is not None:
            self.store.upsert_daily_bars(symbol, df)
            df = self.store.get_daily_bars(symbol, n)
        self._mem[symbol] = (today, df)
        return df

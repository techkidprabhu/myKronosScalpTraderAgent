"""
NSE F&O reads for the scalp loop (Angel One / Zerodha data; ANALYSIS ONLY -
nothing here places an option or futures order). Both off by default, under
`options_view:` in config.yaml:

  direction_filter: off | log | on
      The index option chain's mood (src/options_view.py: PCR, new OI, OI
      walls, EMA trend, RSI, today's move) as a market-direction filter: with
      `on`, a BUY is skipped while the index reads at or below -filter_mood
      (Bearish or worse) and a SELL while it reads at or above +filter_mood.
      `log` only records what it would have skipped. Read at most every 5
      minutes per index, shared by every symbol's worker. If the chain can't
      be read the trade is allowed (fail open).

  futures_oi: true | false
      Near-month stock futures OI for every NSE stock the screener measures:
      today's price change and OI change against the last session give long
      buildup / short buildup / short covering / long unwinding. Shown as a
      screener column; OI is kept once a session (data/options_oi.db), so
      the first session shows OI only.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import options_view as ov

logger = logging.getLogger(__name__)

FILTER_MODES = ("off", "log", "on")
IST = timezone(timedelta(hours=5, minutes=30))
MOOD_TTL = 300.0


def settings(config: dict | None) -> dict:
    raw = (config or {}).get("options_view") or {}

    def word(v):                 # YAML reads a bare on / off as true / false
        return "on" if v is True else "off" if v in (False, None) else str(v).strip().lower()
    filt = word(raw.get("direction_filter"))
    return {"direction_filter": filt if filt in FILTER_MODES else "off",
            "filter_underlying": str(raw.get("filter_underlying") or "NIFTY").upper(),
            "filter_mood": min(1.0, max(0.05, float(raw.get("filter_mood") or 0.25))),
            "futures_oi": bool(raw.get("futures_oi", False))}


def ist_today() -> str:
    return datetime.now(IST).date().isoformat()


# ---- shared OI store ---------------------------------------------------------
_store: ov.OISnapshots | None = None
_store_lock = threading.Lock()
STORE_PATH: Path | None = None          # None = data/options_oi.db (tests point it elsewhere)


def store() -> ov.OISnapshots:
    global _store
    with _store_lock:
        if _store is None:
            _store = ov.OISnapshots(STORE_PATH or Path(__file__).resolve().parent.parent / "data" / "options_oi.db")
        return _store


# ---- index mood (direction filter) ---------------------------------------------
_mood: dict[str, tuple[float, dict | None]] = {}
_mood_lock = threading.Lock()


def index_read(broker, underlying: str = "NIFTY", now: float | None = None) -> dict | None:
    """The index option-chain read, cached MOOD_TTL seconds. None if the
    broker has no option data or the read failed (also cached, briefly)."""
    now = time.time() if now is None else now
    with _mood_lock:
        hit = _mood.get(underlying)
        if hit and now - hit[0] < MOOD_TTL:
            return hit[1]
        read = None
        if callable(getattr(broker, "get_option_chain", None)):
            try:
                got = broker.get_option_chain(underlying, None, 10)
                closes = None
                try:
                    df = broker.get_underlying_daily(underlying, 80)
                    today = datetime.now(IST).date()
                    if df is not None and len(df):
                        closes = [float(c) for d, c in zip(df.index, df["close"]) if d.date() < today]
                except Exception:  # noqa: BLE001
                    logger.debug("No daily candles for %s", underlying, exc_info=True)
                ov.attach_previous_oi(store(), ist_today(), got["underlying"], got["expiry"], got["chain"])
                read = ov.analyse(got["chain"], got["spot"], got["expiry"], datetime.now(IST).date(),
                                  underlying=got["underlying"], closes=closes, prev_close=got.get("prev_close"))
            except Exception:  # noqa: BLE001
                logger.warning("Index option read failed for %s - direction filter lets trades through",
                               underlying, exc_info=True)
        _mood[underlying] = (now, read)
        return read


def direction_check(read: dict | None, direction: str, threshold: float = 0.25) -> tuple[bool, str | None]:
    if not read:
        return True, None
    m = float(read.get("mood") or 0)
    d = str(direction).upper()
    if d in ("BUY", "LONG") and m <= -threshold:
        return False, f"{read.get('underlying')} option chain reads {read.get('mood_label')} ({m:+.2f}) - no longs"
    if d in ("SELL", "SHORT") and m >= threshold:
        return False, f"{read.get('underlying')} option chain reads {read.get('mood_label')} ({m:+.2f}) - no shorts"
    return True, None


# ---- futures OI buildup (screener column) ---------------------------------------
BUILD_SIDE = {"Long buildup": "up", "Short covering": "up", "Short buildup": "down", "Long unwinding": "down"}


def futures_buildup(broker, symbols: list[str], day: str | None = None,
                    snapshots: ov.OISnapshots | None = None) -> dict[str, dict]:
    """{symbol: {fut_oi, fut_oi_chg_pct, fut_chg_pct, fut_buildup, fut_bias}} for the
    symbols with stock futures. Records today's OI for tomorrow's comparison."""
    get = getattr(broker, "get_futures_quotes", None)
    if not callable(get) or not symbols:
        return {}
    quotes = get(symbols)
    if not quotes:
        return {}
    day = day or ist_today()
    st = snapshots or store()
    keys = {sym: f"{str(sym).upper().split('.')[-1]}|{q['expiry']}|FUT" for sym, q in quotes.items()}
    prev = st.previous(day, list(keys.values()))
    out = {}
    for sym, q in quotes.items():
        oi, ltp, close = q.get("oi"), q.get("ltp"), q.get("close")
        chg = None if not ltp or not close else round((ltp - close) / close * 100, 2)
        p = prev.get(keys[sym])
        oi_chg = None if oi is None or not p else oi - p
        build = ov.buildup(chg, oi_chg, oi)
        out[sym] = {"fut_oi": oi, "fut_oi_chg_pct": None if oi_chg is None else round(oi_chg / p * 100, 1),
                    "fut_chg_pct": chg, "fut_buildup": build, "fut_bias": BUILD_SIDE.get(build)}
    st.record(day, {keys[s]: (q.get("oi"), q.get("ltp")) for s, q in quotes.items()})
    return out

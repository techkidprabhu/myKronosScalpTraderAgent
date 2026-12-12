"""
Options view - what NSE's option chain says about where a stock or index is
heading. ANALYSIS ONLY: nothing here places or sizes an option order.

From one option-chain snapshot (open interest and prices per strike, read
through the broker - Angel One or Zerodha) plus the daily trend:

  PCR             put open interest / call open interest. Option writers
                  are mostly large players: heavy put writing (PCR high)
                  means they expect the price to hold up; heavy call writing
                  (PCR low) means they expect a cap.
  OI walls        the strike with the most put OI (support) and the most call
                  OI (resistance), and the next-biggest of each.
  Expected move   the at-the-money straddle (call + put) priced in: how far
                  the market expects the price to travel by expiry. Scaled
                  to any number of days with the square root of time.
  ATM IV          implied volatility from that straddle (Black-Scholes); a
                  weekly IV well above the monthly one = an event priced in.
  OI buildup      per strike (or for a future): price up + OI up = long
                  buildup, price down + OI up = short buildup, price up + OI
                  down = short covering, price down + OI down = long unwinding.
                  Needs the previous session's OI (kept in OISnapshots).
  Mood            a score from all of the above with the reasons behind it:
                  Strong bear ... Neutral ... Strong bull, and a confidence.

The idea of combining these into one market read comes from Options
Strategy Radar (github.com/85599/options-strategy-radar); this is an
independent implementation of standard formulas, no code taken from it.
Kept free of broker and framework imports so the same file serves the scalp,
swing and AiTradecall projects.
"""
from __future__ import annotations

import math
import sqlite3
import time
from datetime import date
from pathlib import Path

R_RATE = 0.065                       # India risk-free rate, roughly the 91-day T-bill
INDEX_UNDERLYINGS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"}


# ---- Black-Scholes ----------------------------------------------------------

def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(spot: float, strike: float, years: float, vol: float, kind: str, r: float = R_RATE) -> float:
    """European option price; vol as a fraction (0.15 = 15%)."""
    if years <= 0 or vol <= 0:
        return max(spot - strike, 0.0) if kind == "CE" else max(strike - spot, 0.0)
    sq = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + (r + vol * vol / 2) * years) / sq
    d2 = d1 - sq
    disc = strike * math.exp(-r * years)
    if kind == "CE":
        return spot * _ncdf(d1) - disc * _ncdf(d2)
    return disc * _ncdf(-d2) - spot * _ncdf(-d1)


def implied_vol(price: float, spot: float, strike: float, years: float, kind: str,
                r: float = R_RATE) -> float | None:
    """Volatility (fraction) that reproduces `price`, by bisection; None when
    the price is below intrinsic value or out of any sane range."""
    if not price or price <= 0 or years <= 0 or spot <= 0 or strike <= 0:
        return None
    intrinsic = max(spot - strike * math.exp(-r * years), 0.0) if kind == "CE" else \
        max(strike * math.exp(-r * years) - spot, 0.0)
    if price < intrinsic - 1e-9:
        return None
    lo, hi = 1e-4, 5.0
    if bs_price(spot, strike, years, hi, kind, r) < price:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if bs_price(spot, strike, years, mid, kind, r) < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


# ---- small helpers ----------------------------------------------------------

def mid_price(side: dict | None) -> float | None:
    """Mid of bid/ask when both are live, else the last trade."""
    side = side or {}
    b, a = side.get("bid") or 0, side.get("ask") or 0
    if b > 0 and a > 0 and a >= b:
        return (b + a) / 2
    return side.get("ltp") or (a or b) or None


def buildup(price_chg_pct: float | None, oi_chg: float | None, oi: float | None, min_frac: float = 0.02) -> str | None:
    """Long buildup / Short buildup / Short covering / Long unwinding, or None
    when the OI change is too small to mean anything (under 2% of OI)."""
    if price_chg_pct is None or oi_chg is None or not oi:
        return None
    if abs(oi_chg) < max(min_frac * oi, 1):
        return None
    if oi_chg > 0:
        return "Long buildup" if price_chg_pct >= 0 else "Short buildup"
    return "Short covering" if price_chg_pct >= 0 else "Long unwinding"


BUILDUP_BIAS = {"Long buildup": 1, "Short covering": 1, "Short buildup": -1, "Long unwinding": -1}


def ema(vals: list[float], n: int) -> float | None:
    if len(vals) < n:
        return None
    k, e = 2 / (n + 1), sum(vals[:n]) / n
    for v in vals[n:]:
        e = v * k + e * (1 - k)
    return e


def rsi(vals: list[float], n: int = 14) -> float | None:
    if len(vals) < n + 1:
        return None
    g = l = 0.0
    for i in range(1, n + 1):
        d = vals[i] - vals[i - 1]
        g, l = g + max(d, 0), l + max(-d, 0)
    g, l = g / n, l / n
    for i in range(n + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        g, l = (g * (n - 1) + max(d, 0)) / n, (l * (n - 1) + max(-d, 0)) / n
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


def expected_move_pct(em_pct_to_expiry: float | None, dte: int, days: float) -> float | None:
    """The straddle's move to expiry, scaled to `days` calendar days with the
    square root of time (moves grow with sqrt(t), not t)."""
    if not em_pct_to_expiry or days <= 0:
        return None
    return em_pct_to_expiry * math.sqrt(days / max(dte, 1))


# ---- the analysis ------------------------------------------------------------

def analyse(chain: list[dict], spot: float, expiry: date, today: date | None = None, *,
            underlying: str = "", closes: list[float] | None = None, prev_close: float | None = None,
            term_atm_iv: float | None = None) -> dict:
    """One option-chain snapshot -> the read.

    chain: [{"strike": 25800.0, "ce": {"ltp", "bid", "ask", "close", "oi", "oi_prev"},
             "pe": {...}}, ...]   (close = the option's previous close; oi_prev
             = OI at the previous session's last snapshot, if known)
    closes: daily closes, oldest first, ending with the last CLOSED session.
    prev_close: the underlying's previous close (for today's move).
    term_atm_iv: ATM IV (%) of the monthly expiry, when this is a weekly one.
    """
    today = today or date.today()
    rows = sorted((r for r in chain if r.get("strike")), key=lambda r: r["strike"])
    if not rows or not spot:
        raise ValueError("empty option chain or no spot price")
    strikes = [r["strike"] for r in rows]
    dte = max((expiry - today).days, 0)
    years = max(dte, 0.5) / 365.0
    is_index = underlying.upper() in INDEX_UNDERLYINGS
    reasons: list[str] = []

    def oi(r, k):
        return float((r.get(k) or {}).get("oi") or 0)

    tot_ce, tot_pe = sum(oi(r, "ce") for r in rows), sum(oi(r, "pe") for r in rows)
    pcr = round(tot_pe / tot_ce, 3) if tot_ce else None
    has_prev = any((r.get(k) or {}).get("oi_prev") is not None for r in rows for k in ("ce", "pe"))
    ch_ce = sum(oi(r, "ce") - float(r["ce"]["oi_prev"]) for r in rows
                if (r.get("ce") or {}).get("oi_prev") is not None)
    ch_pe = sum(oi(r, "pe") - float(r["pe"]["oi_prev"]) for r in rows
                if (r.get("pe") or {}).get("oi_prev") is not None)

    def wall(kind, exclude=None, side=None):
        cands = [r for r in rows if r["strike"] != exclude and (side is None or side(r["strike"]))]
        cands = [r for r in cands if oi(r, kind) > 0]
        return max(cands, key=lambda r: oi(r, kind))["strike"] if cands else None
    support = wall("pe")
    resistance = wall("ce")
    support2 = wall("pe", exclude=support, side=lambda k: k < (support or 0)) if support else None
    resistance2 = wall("ce", exclude=resistance, side=lambda k: k > (resistance or 0)) if resistance else None

    atm_row = min(rows, key=lambda r: abs(r["strike"] - spot))
    atm = atm_row["strike"]
    ce_mid, pe_mid = mid_price(atm_row.get("ce")), mid_price(atm_row.get("pe"))
    straddle = (ce_mid or 0) + (pe_mid or 0) if ce_mid and pe_mid else None
    em_pct = round(straddle / spot * 100, 3) if straddle else None
    ivs = [v for v in (implied_vol(ce_mid, spot, atm, years, "CE") if ce_mid else None,
                       implied_vol(pe_mid, spot, atm, years, "PE") if pe_mid else None) if v]
    atm_iv = round(sum(ivs) / len(ivs) * 100, 2) if ivs else None

    # per-strike view around the spot, with buildup labels
    window = [r for r in rows if abs(r["strike"] - spot) <= spot * (0.03 if is_index else 0.10)][:41]
    oi_view = []
    for r in window:
        item = {"strike": r["strike"]}
        for k in ("ce", "pe"):
            s = r.get(k) or {}
            o, op, ltp, cl = s.get("oi"), s.get("oi_prev"), s.get("ltp"), s.get("close")
            pchg = ((ltp / cl - 1) * 100) if ltp and cl else None
            item[f"{k}_oi"] = o or 0
            item[f"{k}_chg"] = (o - op) if o is not None and op is not None else None
            item[f"{k}_ltp"] = ltp
            item[f"{k}_build"] = buildup(pchg, item[f"{k}_chg"], o)
        oi_view.append(item)

    # ---- direction score ----
    score = 0.0
    if pcr is not None:
        if pcr >= 1.3:
            score += 2; reasons.append(f"PCR {pcr}: far more puts written than calls - writers expect support")
        elif pcr >= 1.1:
            score += 1; reasons.append(f"PCR {pcr}: puts written more than calls - mildly bullish")
        elif pcr <= 0.7:
            score -= 2; reasons.append(f"PCR {pcr}: far more calls written - writers expect a cap")
        elif pcr <= 0.9:
            score -= 1; reasons.append(f"PCR {pcr}: calls written more than puts - mildly bearish")
        else:
            reasons.append(f"PCR {pcr}: balanced")
    if has_prev and (ch_ce or ch_pe):
        if ch_pe > 0 and ch_pe > 1.5 * max(ch_ce, 0):
            score += 0.5; reasons.append("today's new open interest is mostly put writing")
        elif ch_ce > 0 and ch_ce > 1.5 * max(ch_pe, 0):
            score -= 0.5; reasons.append("today's new open interest is mostly call writing")
    if support and resistance and resistance > support:
        pos = (spot - support) / (resistance - support)
        if pos >= 0.85:
            score -= 1; reasons.append(f"price is near the {resistance:,.0f} call wall (resistance)")
        elif pos <= 0.15:
            score += 1; reasons.append(f"price is near the {support:,.0f} put wall (support)")
    elif support and resistance and resistance <= support:
        reasons.append(f"walls inverted (call wall {resistance:,.0f} below put wall {support:,.0f}) - a breakout or breakdown is being priced")

    trend = {"available": False}
    if closes and len(closes) >= 50:
        live = list(closes) + [spot]
        e20, e50, r14 = ema(live, 20), ema(live, 50), rsi(live)
        pc = prev_close or closes[-1]
        chg = (spot / pc - 1) * 100 if pc else None
        trend = {"available": True, "ema20": round(e20, 2), "ema50": round(e50, 2),
                 "rsi14": round(r14, 1) if r14 is not None else None,
                 "chg_pct": round(chg, 2) if chg is not None else None}
        if spot > e20 > e50:
            score += 2; reasons.append("price above the 20- and 50-day EMA - uptrend")
        elif spot < e20 < e50:
            score -= 2; reasons.append("price below the 20- and 50-day EMA - downtrend")
        elif spot > e50:
            score += 1; reasons.append("price above the 50-day EMA")
        elif spot < e50:
            score -= 1; reasons.append("price below the 50-day EMA")
        if r14 is not None:
            if r14 >= 70:
                score -= 0.5; reasons.append(f"RSI {r14:.0f}: overbought")
            elif r14 >= 55:
                score += 0.5; reasons.append(f"RSI {r14:.0f}: positive momentum")
            elif r14 <= 30:
                score += 0.5; reasons.append(f"RSI {r14:.0f}: oversold - fresh shorts risky")
            elif r14 <= 45:
                score -= 0.5; reasons.append(f"RSI {r14:.0f}: weak momentum")
        if chg is not None:
            small, big = (0.4, 1.0) if is_index else (0.8, 2.0)
            if chg >= big:
                score += 1.5; reasons.append(f"up {chg:.2f}% today - strong")
            elif chg >= small:
                score += 1; reasons.append(f"up {chg:.2f}% today")
            elif chg <= -big:
                score -= 1.5; reasons.append(f"down {abs(chg):.2f}% today - sharp sell-off")
            elif chg <= -small:
                score -= 1; reasons.append(f"down {abs(chg):.2f}% today")

    norm = max(-1.0, min(1.0, score / 5.5))
    label = ("Strong bull" if norm >= 0.6 else "Bullish" if norm >= 0.25 else "Mildly bullish" if norm >= 0.08 else
             "Strong bear" if norm <= -0.6 else "Bearish" if norm <= -0.25 else "Mildly bearish" if norm <= -0.08
             else "Neutral")

    # ---- volatility / event risk ----
    event = []
    if dte <= 1:
        event.append(f"{dte} day(s) to expiry - option prices swing hard")
    if term_atm_iv and atm_iv and atm_iv > term_atm_iv * 1.12:
        event.append(f"weekly IV {atm_iv}% vs monthly {term_atm_iv}% - an event is priced in")
    reasons += event

    return {
        "underlying": underlying, "spot": round(spot, 2), "expiry": expiry.isoformat(), "dte": dte,
        "pcr": pcr, "oi_change_ready": has_prev,
        "pcr_change": round(ch_pe / ch_ce, 2) if has_prev and ch_ce > 0 else None,
        "call_oi": tot_ce, "put_oi": tot_pe,
        "support": support, "support2": support2, "resistance": resistance, "resistance2": resistance2,
        "atm": atm, "atm_iv": atm_iv, "term_atm_iv": term_atm_iv, "straddle": round(straddle, 2) if straddle else None,
        "expected_move_pct": em_pct, "expected_move_pts": round(straddle, 2) if straddle else None,
        "expected_move_1d_pct": round(expected_move_pct(em_pct, dte, 1), 3) if em_pct else None,
        "trend": trend, "score": round(score, 2), "mood": round(norm, 3), "mood_label": label,
        "confidence": round(abs(norm) * 100), "event": event, "reasons": reasons, "oi_view": oi_view,
        "strikes": len(strikes), "is_index": is_index,
    }


# ---- previous-session OI ------------------------------------------------------

class OISnapshots:
    """Keeps the last open interest seen per contract per day, so the next
    session can tell how OI changed (brokers' quotes give OI, not its change).
    keys: "NIFTY|2026-12-29|25800|CE" (or "RELIANCE|2026-12-29|FUT")."""

    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.execute("CREATE TABLE IF NOT EXISTS oi (day TEXT NOT NULL, key TEXT NOT NULL, oi REAL, "
                          "price REAL, ts REAL, PRIMARY KEY (day, key))")
        self.conn.commit()

    def record(self, day: str, values: dict[str, tuple[float, float | None]]) -> None:
        now = time.time()
        self.conn.executemany("INSERT INTO oi (day, key, oi, price, ts) VALUES (?, ?, ?, ?, ?) "
                              "ON CONFLICT(day, key) DO UPDATE SET oi = excluded.oi, price = excluded.price, ts = excluded.ts",
                              [(day, k, v[0], v[1], now) for k, v in values.items() if v[0] is not None])
        self.conn.commit()

    def previous(self, day: str, keys: list[str]) -> dict[str, float]:
        """OI from the latest snapshot BEFORE `day`, per key."""
        out = {}
        for i in range(0, len(keys), 400):
            chunk = keys[i:i + 400]
            q = ("SELECT key, oi FROM oi o WHERE day = (SELECT MAX(day) FROM oi o2 WHERE o2.key = o.key AND o2.day < ?) "
                 f"AND key IN ({','.join('?' * len(chunk))})")
            out.update({k: v for k, v in self.conn.execute(q, (day, *chunk))})
        return out

    def prune(self, keep_days: int = 10) -> None:
        days = [d for (d,) in self.conn.execute("SELECT DISTINCT day FROM oi ORDER BY day DESC")]
        if len(days) > keep_days:
            self.conn.execute("DELETE FROM oi WHERE day < ?", (days[keep_days - 1],))
            self.conn.commit()


def chain_keys(underlying: str, expiry: date, chain: list[dict]) -> dict[str, tuple[dict, str]]:
    out = {}
    for r in chain:
        for k in ("ce", "pe"):
            if r.get(k):
                out[f"{underlying}|{expiry.isoformat()}|{r['strike']:g}|{k.upper()}"] = (r, k)
    return out


def attach_previous_oi(store: OISnapshots, day: str, underlying: str, expiry: date, chain: list[dict]) -> None:
    """Fill each side's oi_prev from the previous session and record today's."""
    keys = chain_keys(underlying, expiry, chain)
    prev = store.previous(day, list(keys))
    for key, (r, k) in keys.items():
        if key in prev:
            r[k]["oi_prev"] = prev[key]
    store.record(day, {key: (r[k].get("oi"), r[k].get("ltp")) for key, (r, k) in keys.items()})

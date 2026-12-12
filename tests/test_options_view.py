"""Options read (analysis only): Black-Scholes / implied vol, the chain
analysis (PCR, OI walls, expected move, buildup, mood), previous-session OI,
the Angel and Zerodha chain readers, and the dashboard endpoint."""
import math
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

import dashboard.app as dash
from src import options_view as ov
from src.audit_log import AuditLog
from src.brokers.angel import AngelClient
from src.brokers.zerodha import ZerodhaClient
from tests.test_india_brokers import SCRIP, FakeKite, FakeSmart

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"Authorization": f"Bearer {dash.DASHBOARD_TOKEN}"}
TODAY = date(2026, 12, 14)
EXPIRY = date(2026, 12, 22)          # 8 days


# ---------------------------------------------------------------- the maths

def test_black_scholes_and_implied_vol_round_trip():
    for kind in ("CE", "PE"):
        for strike in (24000, 25800, 27000):
            p = ov.bs_price(25800, strike, 8 / 365, 0.15, kind)
            assert ov.implied_vol(p, 25800, strike, 8 / 365, kind) == pytest.approx(0.15, abs=1e-4)
    c, p = ov.bs_price(100, 100, 1, 0.2, "CE"), ov.bs_price(100, 100, 1, 0.2, "PE")
    assert c - p == pytest.approx(100 - 100 * math.exp(-ov.R_RATE), rel=1e-9)        # put-call parity
    assert ov.implied_vol(1.0, 25800, 25000, 8 / 365, "CE") is None                   # below intrinsic
    assert ov.implied_vol(0, 25800, 25800, 0.02, "CE") is None


def test_buildup_labels_and_expected_move_scaling():
    assert ov.buildup(3.0, 500, 10_000) == "Long buildup"
    assert ov.buildup(-3.0, 500, 10_000) == "Short buildup"
    assert ov.buildup(2.0, -500, 10_000) == "Short covering"
    assert ov.buildup(-2.0, -500, 10_000) == "Long unwinding"
    assert ov.buildup(2.0, 100, 10_000) is None             # under 2% of OI: noise
    assert ov.buildup(None, 500, 10_000) is None
    assert ov.expected_move_pct(4.0, 16, 4) == pytest.approx(2.0)                      # sqrt(4/16) = 0.5
    assert ov.expected_move_pct(4.0, 0, 1) == pytest.approx(4.0)


def chain(spot=25800, iv=0.14, put_wall=25500, call_wall=26200, prev=False, step=100):
    rows, yrs = [], (EXPIRY - TODAY).days / 365
    for k in range(25000, 26700, step):
        ce_p, pe_p = ov.bs_price(spot, k, yrs, iv, "CE"), ov.bs_price(spot, k, yrs, iv, "PE")
        ce_oi = 50_000 + (400_000 if k == call_wall else 150_000 if k == 26500 else 0) + max(0, k - spot) * 20
        pe_oi = 50_000 + (600_000 if k == put_wall else 200_000 if k == 25200 else 0) + max(0, spot - k) * 20
        row = {"strike": float(k),
               "ce": {"ltp": ce_p, "bid": ce_p - 0.5, "ask": ce_p + 0.5, "close": ce_p * 0.95, "oi": ce_oi},   # calls up today
               "pe": {"ltp": pe_p, "bid": pe_p - 0.5, "ask": pe_p + 0.5, "close": pe_p * 1.1, "oi": pe_oi}}    # puts down
        if prev:
            row["ce"]["oi_prev"] = ce_oi * 0.97
            row["pe"]["oi_prev"] = pe_oi * 0.8
        rows.append(row)
    return rows


def uptrend(n=80, start=24000, step=20):
    return [start + i * step for i in range(n)]


def test_analyse_walls_pcr_expected_move_and_iv():
    out = ov.analyse(chain(), 25800, EXPIRY, TODAY, underlying="NIFTY")
    assert out["support"] == 25500 and out["resistance"] == 26200
    assert out["support2"] == 25200 and out["resistance2"] == 26500
    assert out["pcr"] == pytest.approx(out["put_oi"] / out["call_oi"], abs=1e-3) and out["pcr"] > 1
    assert out["atm"] == 25800 and out["atm_iv"] == pytest.approx(14.0, abs=0.3)
    straddle = ov.bs_price(25800, 25800, 8 / 365, 0.14, "CE") + ov.bs_price(25800, 25800, 8 / 365, 0.14, "PE")
    assert out["expected_move_pct"] == pytest.approx(straddle / 25800 * 100, abs=0.01)
    assert out["expected_move_1d_pct"] == pytest.approx(out["expected_move_pct"] / math.sqrt(8), abs=0.01)
    assert out["dte"] == 8 and out["oi_change_ready"] is False and out["trend"]["available"] is False
    assert out["is_index"] and all(abs(r["strike"] - 25800) <= 25800 * 0.03 for r in out["oi_view"])


def test_analyse_mood_with_trend_and_oi_change():
    out = ov.analyse(chain(prev=True), 25800, EXPIRY, TODAY, underlying="NIFTY",
                     closes=uptrend(), prev_close=25700)
    assert out["trend"]["available"] and out["trend"]["ema20"] > out["trend"]["ema50"]
    assert out["mood"] > 0.25 and out["mood_label"] in ("Bullish", "Strong bull")
    assert any("20- and 50-day EMA" in r for r in out["reasons"])
    assert any("put writing" in r for r in out["reasons"])                       # puts added faster than calls
    assert out["oi_change_ready"] and out["pcr_change"] > 1
    r = next(x for x in out["oi_view"] if x["strike"] == 25500)
    assert r["pe_build"] == "Short buildup"                # put price down, OI up 25%: puts written (leans up)
    assert r["ce_build"] == "Long buildup"                 # call price up, OI up 3%: calls bought


def test_analyse_bearish_near_call_wall_and_event():
    down = list(reversed(uptrend()))
    out = ov.analyse(chain(spot=26150, put_wall=25100, call_wall=26200), 26150, TODAY + timedelta(days=1), TODAY,
                     underlying="NIFTY", closes=down, prev_close=26450, term_atm_iv=10.0)
    assert any("call wall" in r for r in out["reasons"]) and out["mood"] < 0
    assert any("to expiry" in e for e in out["event"])
    assert any("event is priced in" in e for e in out["event"])                  # weekly IV > 1.12 x monthly


def test_analyse_rejects_empty():
    with pytest.raises(ValueError):
        ov.analyse([], 25800, EXPIRY, TODAY)


# ---------------------------------------------------------------- previous-session OI

def test_snapshots_give_yesterdays_oi(tmp_path):
    store = ov.OISnapshots(tmp_path / "oi.db")
    c1 = chain()
    ov.attach_previous_oi(store, "2026-12-11", "NIFTY", EXPIRY, c1)
    assert all("oi_prev" not in r["ce"] for r in c1)                            # nothing before
    c2 = chain()
    for r in c2:
        r["ce"]["oi"] += 1000
    ov.attach_previous_oi(store, "2026-12-14", "NIFTY", EXPIRY, c2)
    assert all(r["ce"]["oi"] - r["ce"]["oi_prev"] == 1000 for r in c2)
    c3 = chain()                                                                 # same day again: still yesterday's
    ov.attach_previous_oi(store, "2026-12-14", "NIFTY", EXPIRY, c3)
    assert c3[0]["ce"]["oi_prev"] == c1[0]["ce"]["oi"]
    for d in range(15, 30):
        store.record(f"2026-12-{d}", {"X|y|1|CE": (1.0, None)})
    store.prune(keep_days=10)
    assert store.conn.execute("SELECT COUNT(DISTINCT day) FROM oi").fetchone()[0] == 10


# ---------------------------------------------------------------- broker readers

def angel_scrip():
    rows = list(SCRIP) + [{"token": "99926000", "symbol": "Nifty 50", "name": "NIFTY", "exch_seg": "NSE",
                           "instrumenttype": "AMXIDX", "expiry": "", "strike": "0"}]
    tok = 70000
    for exp in EXPS:                                                             # the last one already expired
        tag = exp.strftime("%d%b%Y").upper()
        for k in range(25000, 26700, 100):
            for kind in ("CE", "PE"):
                tok += 1
                rows.append({"token": str(tok), "symbol": f"NIFTY{tag[:5]}{tag[-2:]}{k}{kind}", "name": "NIFTY",
                             "expiry": tag, "strike": f"{k * 100}.000000", "instrumenttype": "OPTIDX", "exch_seg": "NFO"})
    return rows


EXPS = [date.today() + timedelta(days=8), date.today() + timedelta(days=15), date.today() - timedelta(days=6)]


def test_angel_chain_reads_strikes_around_the_spot(monkeypatch):
    api = FakeSmart()
    calls = []

    def market(mode, toks):
        (ex, tokens), = toks.items()
        calls.append((ex, len(tokens)))
        if ex == "NSE":
            return {"status": True, "data": {"fetched": [{"symbolToken": "99926000", "ltp": 25812, "close": 25700}]}}
        return {"status": True, "data": {"fetched": [{"symbolToken": t, "ltp": 100, "close": 95, "opnInterest": 1000,
                                                      "depth": {"buy": [{"price": 99}], "sell": [{"price": 101}]}}
                                                     for t in tokens]}}
    api.getMarketData = market
    monkeypatch.setattr("src.brokers.angel.time.sleep", lambda s: None)
    a = AngelClient(market="NSE", api=api, scrip=angel_scrip())
    got = a.get_option_chain("NIFTY", span=3)
    assert got["spot"] == 25812 and got["prev_close"] == 25700 and got["expiry"] == EXPS[0]
    assert got["expiries"] == EXPS[:2]                                            # expired one left out
    assert [r["strike"] for r in got["chain"]] == [25500, 25600, 25700, 25800, 25900, 26000, 26100]
    assert got["chain"][0]["ce"] == {"ltp": 100, "close": 95, "oi": 1000, "bid": 99, "ask": 101, "volume": None}
    assert calls == [("NSE", 1), ("NFO", 14)]
    later = a.get_option_chain("NSE.NIFTY", expiry=EXPS[1], span=1)
    assert later["expiry"] == EXPS[1] and len(later["chain"]) == 3


def test_zerodha_chain():
    k = FakeKite()
    nfo = []
    for exp in EXPS:
        for s in range(1200, 1500, 20):
            for t in ("CE", "PE"):
                nfo.append({"name": "RELIANCE", "instrument_type": t, "expiry": exp, "strike": float(s),
                            "tradingsymbol": f"RELIANCE{exp:%y%b}{s}{t}".upper(), "segment": "NFO-OPT"})
    k.instruments = lambda ex: nfo if ex == "NFO" else k.instr
    k.quote = lambda keys: {key: ({"last_price": 1333, "ohlc": {"close": 1320}} if key.startswith("NSE:") else
                                  {"last_price": 12, "oi": 5000, "ohlc": {"close": 10},
                                   "depth": {"buy": [{"price": 11.9}], "sell": [{"price": 12.1}]}}) for key in keys}
    z = ZerodhaClient(market="NSE", kite=k)
    got = z.get_option_chain("RELIANCE", span=2)
    assert got["spot"] == 1333 and got["expiry"] == EXPS[0]
    assert [r["strike"] for r in got["chain"]] == [1300, 1320, 1340, 1360, 1380]
    assert got["chain"][0]["pe"]["oi"] == 5000 and got["chain"][0]["pe"]["bid"] == 11.9


# ---------------------------------------------------------------- dashboard

class FakeOptionsClient:
    def __init__(self):
        self.calls = 0

    def get_option_chain(self, underlying, expiry=None, span=15):
        self.calls += 1
        return {"underlying": underlying, "spot": 25800.0, "prev_close": 25700.0, "expiry": dash._ist_today() + timedelta(days=8),
                "expiries": [dash._ist_today() + timedelta(days=8)], "chain": chain()}

    def get_underlying_daily(self, underlying, n=80):
        idx = pd.date_range(end=pd.Timestamp(dash._ist_today()) - pd.Timedelta(days=1), periods=n, freq="D")
        return pd.DataFrame({"close": uptrend(n)}, index=idx)


@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config" / "config.example.yaml", cfg_path)
    monkeypatch.setattr(dash, "CONFIG_PATH", cfg_path)
    db = tmp_path / "audit.db"
    AuditLog(str(db)).close()
    monkeypatch.setattr(dash, "DB_PATH", db)
    monkeypatch.setattr(dash, "OPTIONS_OI_DB", tmp_path / "oi.db")
    monkeypatch.setattr(dash, "_options_store", None)
    monkeypatch.setattr(dash, "_options_cache", {})
    fake = FakeOptionsClient()
    monkeypatch.setattr(dash, "get_broker", lambda name=None: fake)
    dash.app.config["TESTING"] = True
    with dash.app.test_client() as c:
        yield c, cfg_path, fake


def enable(cfg_path):
    import yaml
    raw = yaml.safe_load(cfg_path.read_text())
    raw["options_view"] = {"enabled": True, "broker": "angel", "underlyings": ["NIFTY", "BANKNIFTY"], "span": 10}
    cfg_path.write_text(yaml.safe_dump(raw))


def test_endpoint_off_by_default(client):
    c, _, fake = client
    d = c.get("/api/options_view", headers=AUTH).get_json()
    assert d == {"enabled": False, "underlyings": ["NIFTY", "BANKNIFTY"]} and fake.calls == 0


def test_endpoint_reads_caches_and_validates(client):
    c, cfg_path, fake = client
    enable(cfg_path)
    d = c.get("/api/options_view?underlying=NIFTY", headers=AUTH).get_json()
    assert d["enabled"] and d["underlying"] == "NIFTY" and d["support"] == 25500 and d["resistance"] == 26200
    assert d["trend"]["available"] and d["mood_label"] in ("Bullish", "Strong bull") and d["broker"] == "angel"
    assert any("next session" in n for n in d["notes"])                        # first day: no OI change yet
    calls = fake.calls
    c.get("/api/options_view?underlying=NIFTY", headers=AUTH)
    assert fake.calls == calls                                                   # cached for a minute
    assert c.get("/api/options_view?underlying=NIFTY;DROP", headers=AUTH).status_code == 400
    assert c.get("/api/options_view?expiry=12-2026", headers=AUTH).status_code == 400
    assert c.get("/api/options_view").status_code in (401, 403)


def test_card_is_there_and_hidden_until_enabled():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert 'id="ov-card"' in html and 'id="ov-card" aria-labelledby="ov-h" hidden' in html
    assert "Analysis only - nothing here places an option order" in html

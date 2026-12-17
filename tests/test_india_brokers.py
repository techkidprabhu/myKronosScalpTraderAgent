"""Zerodha Kite and Angel One adapters against fake SDK clients - no
accounts needed. Also NSE ticks/sessions and the no-short guard."""
from datetime import datetime
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

import src.multi_broker as mb
from src.brokers.base import BrokerError
from src.brokers.india import round_to_instrument, to_frame
from src.market import is_market_open, tick_size

IST = ZoneInfo("Asia/Kolkata")


# ---------------------------------------------------------------- exchange rules

@pytest.mark.parametrize("price, tick", [(120.0, 0.01), (249.99, 0.01), (250.0, 0.05), (1000.0, 0.05),
                                         (1000.5, 0.10), (5000.0, 0.10), (7500.0, 0.50), (15000.0, 1.0),
                                         (25000.0, 5.0)])
def test_nse_tick_bands(price, tick):
    assert tick_size(price, "NSE") == tick



@pytest.fixture(autouse=True)
def _no_dashboard_fallback(monkeypatch):
    """The dashboard sets angel.FALLBACK_BARS (Yahoo) on import; the agent never has it."""
    import src.brokers.angel as mod
    monkeypatch.setattr(mod, "FALLBACK_BARS", None)
    monkeypatch.setattr(mod, "PRIMARY_BARS", None)

def test_nse_session_and_holidays():
    assert is_market_open("NSE", datetime(2026, 11, 5, 9, 15, tzinfo=IST))
    assert not is_market_open("NSE", datetime(2026, 11, 5, 15, 30, tzinfo=IST))
    assert not is_market_open("NSE", datetime(2026, 11, 7, 11, 0, tzinfo=IST))     # Saturday
    assert not is_market_open("NSE", datetime(2026, 11, 10, 11, 0, tzinfo=IST))    # Diwali-Balipratipada


def test_instrument_tick_wins_over_band_table():
    assert round_to_instrument(1234.567, 0.05, "NSE") == 1234.55    # instrument says 0.05
    assert round_to_instrument(1234.567, None, "NSE") == 1234.6     # band table says 0.10


def test_ist_bars_become_utc_start_times_and_group_into_4h():
    days = []
    for d in ("2026-11-03", "2026-11-04"):
        for h in range(7):     # 09:15 ... 15:15 IST hourly bars
            t = pd.Timestamp(f"{d} 09:15", tz=IST) + pd.Timedelta(hours=h)
            days.append((t, 100 + h, 101 + h, 99 + h, 100.5 + h, 1000))
    one = to_frame(days, "HOUR_1", 100, "NSE.X")
    assert pd.Timestamp(one["time"].iloc[0], unit="ms") == pd.Timestamp("2026-11-03 03:45")   # 09:15 IST
    four = to_frame(days, "HOUR_4", 100, "NSE.X")
    assert len(four) == 4                                  # 4 + 3 bars per day
    first = four.iloc[0]
    assert first["open"] == 100 and first["close"] == 103.5 and first["high"] == 104 and first["volume"] == 4000


# ---------------------------------------------------------------- Zerodha

class FakeKite:
    def __init__(self):
        self.placed, self.gtts, self.cancelled, self.deleted, self.modified = [], {}, [], [], []
        self.history = {}
        self.instr = [{"tradingsymbol": "RELIANCE", "instrument_token": 738561, "tick_size": 0.1,
                       "instrument_type": "EQ", "segment": "NSE"},
                      {"tradingsymbol": "ITC", "instrument_token": 424961, "tick_size": 0.05,
                       "instrument_type": "EQ", "segment": "NSE"},
                      {"tradingsymbol": "NIFTY26NOVFUT", "instrument_token": 1, "tick_size": 0.05,
                       "instrument_type": "FUT", "segment": "NFO-FUT"}]
        self.hist_calls = []

    def profile(self):
        return {"user_id": "AB1234"}

    def instruments(self, exchange):
        return self.instr

    def historical_data(self, token, start, end, interval):
        self.hist_calls.append((token, interval, start, end))
        out, t = [], pd.Timestamp(end).floor("D").tz_localize(IST) + pd.Timedelta(hours=9, minutes=15)
        for i in range(6):
            out.append({"date": t + pd.Timedelta(minutes=5 * i), "open": 1400.0, "high": 1401.0,
                        "low": 1399.0, "close": 1400.5, "volume": 500})
        return out

    def ltp(self, keys):
        return {k: {"last_price": 1402.3} for k in keys}

    def quote(self, keys):
        return {k: {"last_price": 1402.3, "volume": 123456} for k in keys}

    def positions(self):
        return {"net": [{"exchange": "NSE", "tradingsymbol": "RELIANCE", "quantity": 5, "average_price": 1400.0,
                         "last_price": 1402.3, "pnl": 11.5, "product": "CNC"}]}

    def holdings(self):
        return [{"exchange": "NSE", "tradingsymbol": "ITC", "quantity": 0, "t1_quantity": 10,
                 "average_price": 410.0, "last_price": 412.0, "pnl": 20.0}]

    def margins(self, segment):
        return {"net": 50000.0, "available": {"cash": 45000.0}, "utilised": {"debits": 5000.0}}

    def place_order(self, **kw):
        self.placed.append(kw)
        return f"2611{len(self.placed):08d}"

    def orders(self):
        return [{"order_id": "1", "exchange": "NSE", "tradingsymbol": "RELIANCE", "transaction_type": "SELL",
                 "order_type": "SL-M", "quantity": 5, "filled_quantity": 0, "price": 0, "trigger_price": 1390.0,
                 "status": "TRIGGER PENDING", "validity": "DAY"},
                {"order_id": "2", "exchange": "NSE", "tradingsymbol": "ITC", "transaction_type": "BUY",
                 "order_type": "LIMIT", "quantity": 10, "status": "COMPLETE"}]

    def order_history(self, order_id):
        return self.history.get(order_id, [])

    def place_gtt(self, **kw):
        tid = 9000 + len(self.gtts)
        self.gtts[tid] = {"id": tid, "status": "active", "condition": {
            "exchange": kw["exchange"], "tradingsymbol": kw["tradingsymbol"], "trigger_values": kw["trigger_values"]},
            "orders": kw["orders"], "_kw": kw}
        return {"trigger_id": tid}

    def get_gtt(self, tid):
        return self.gtts[tid]

    def get_gtts(self):
        return list(self.gtts.values())

    def modify_gtt(self, **kw):
        self.modified.append(kw)

    def delete_gtt(self, tid):
        self.deleted.append(tid)
        self.gtts[tid]["status"] = "deleted"

    def cancel_order(self, variety, order_id):
        self.cancelled.append(order_id)

    def modify_order(self, variety, order_id, **kw):
        self.modified.append((order_id, kw))


@pytest.fixture
def kite():
    from src.brokers.zerodha import ZerodhaClient
    return ZerodhaClient(market="NSE", kite=FakeKite())


@pytest.fixture
def kite_gtt(monkeypatch):
    """CNC delivery with GTT exits (the swing setup)."""
    monkeypatch.setenv("KITE_PRODUCT", "CNC")
    from src.brokers.zerodha import ZerodhaClient
    return ZerodhaClient(market="NSE", kite=FakeKite())


def test_kite_mis_defaults_to_exit_orders(kite):
    assert kite.product == "MIS" and kite.exit_mode == "order"


def test_kite_bars_prices_and_snapshots(kite):
    bars = kite.get_historical_bars("NSE.RELIANCE", "MIN_5", 6)
    assert len(bars) == 6 and bars["symbol"].iloc[0] == "NSE.RELIANCE"
    token, interval, start, end = kite.kite.hist_calls[0]
    assert token == 738561 and interval == "5minute"
    assert kite.get_current_price("RELIANCE") == 1402.3
    snaps = kite.get_snapshots(["NSE.RELIANCE", "NSE.ITC"])
    assert snaps["code"].tolist() == ["NSE.RELIANCE", "NSE.ITC"] and snaps["volume"].iloc[0] == 123456
    assert kite.list_market_symbols() == ["NSE.RELIANCE", "NSE.ITC"]
    assert kite.account == "AB1234"


def test_kite_positions_holdings_orders_and_account(kite):
    pos = {p["symbol"]: p["quantity"] for p in kite.get_open_positions()}
    assert pos == {"NSE.RELIANCE": 5, "NSE.ITC": 10}          # T1 holdings count
    assert kite.has_exposure("NSE.ITC") and kite.get_position_quantity("RELIANCE") == 5
    orders = kite.get_open_orders()
    assert [o["id"] for o in orders] == ["1"] and orders[0]["stop_price"] == 1390.0
    assert kite.get_account_summary() == {"currency": "INR", "total_assets": 50000.0, "cash": 45000.0,
                                          "market_val": 5000.0, "power": 50000.0}


def test_kite_entry_is_mis_day_with_instrument_tick(kite):
    kite.create_entry("NSE.RELIANCE", "BUY", 5, entry_limit_price=1402.37)
    o = kite.kite.placed[-1]
    assert o["product"] == "MIS" and o["validity"] == "DAY" and o["order_type"] == "LIMIT"
    assert o["price"] == 1402.4 and o["tradingsymbol"] == "RELIANCE" and o["exchange"] == "NSE"
    assert "market_protection" not in o                  # LIMIT orders don't carry it
    kite.create_entry("NSE.ITC", "BUY", 10)
    assert kite.kite.placed[-1]["order_type"] == "MARKET"
    assert kite.kite.placed[-1]["market_protection"] == -1   # mandatory since 1 Apr 2026


def test_kite_exits_are_gtts_with_buffered_stop_limit(kite_gtt):
    assert kite_gtt.exit_time_in_force == "GTC"
    stop_id, target_id = kite_gtt.place_exit_orders("NSE.RELIANCE", "SELL", 5, 1380.03, 1430.08)
    assert stop_id.startswith("gtt:") and target_id.startswith("gtt:")
    stop = kite_gtt.kite.gtts[int(stop_id[4:])]["_kw"]
    assert stop["trigger_type"] == "single" and stop["trigger_values"] == [1380.0]
    assert stop["orders"][0]["price"] == 1373.1 and stop["orders"][0]["transaction_type"] == "SELL"
    target = kite_gtt.kite.gtts[int(target_id[4:])]["_kw"]
    assert target["trigger_values"] == [1430.1] and target["orders"][0]["price"] == 1430.1
    assert {o["id"] for o in kite_gtt.get_open_orders()} >= {stop_id, target_id}


def test_kite_gtt_state_follows_the_order_it_places(kite_gtt):
    stop_id, _ = kite_gtt.place_exit_orders("NSE.RELIANCE", "SELL", 5, 1380.0, 1430.0)
    tid = int(stop_id[4:])
    assert kite_gtt.get_order_state(stop_id) == {"status": "GTT_ACTIVE", "active": True, "quantity": 5,
                                             "filled": 0, "avg_fill_price": None}
    g = kite_gtt.kite.gtts[tid]
    g["status"] = "triggered"
    g["orders"][0]["result"] = {"order_result": {"order_id": "777", "status": "success"}}
    kite_gtt.kite.history["777"] = [{"status": "OPEN", "quantity": 5, "filled_quantity": 0}]
    assert kite_gtt.get_order_state(stop_id)["active"] is True
    kite_gtt.cancel_order(stop_id)                         # triggered: cancels the working child order
    assert kite_gtt.kite.cancelled == ["777"]
    kite_gtt.kite.history["777"] = [{"status": "COMPLETE", "quantity": 5, "filled_quantity": 5, "average_price": 1379.5}]
    assert kite_gtt.get_order_state(stop_id) == {"status": "COMPLETE", "active": False, "quantity": 5,
                                             "filled": 5, "avg_fill_price": 1379.5}


def test_kite_cancel_and_modify_gtt(kite_gtt):
    stop_id, target_id = kite_gtt.place_exit_orders("NSE.RELIANCE", "SELL", 5, 1380.0, 1430.0)
    kite_gtt.modify_stop_order(stop_id, 1390.04)
    mod = kite_gtt.kite.modified[-1]
    assert mod["trigger_values"] == [1390.0] and mod["orders"][0]["price"] == 1383.0   # 1383.05 rounded away from the trigger
    kite_gtt.cancel_order(target_id)
    assert kite_gtt.kite.deleted == [int(target_id[4:])]
    assert kite_gtt.get_order_state(target_id)["active"] is False


def test_kite_old_day_order_counts_as_expired(kite):
    assert kite.get_order_state("123") == {"status": "EXPIRED", "active": False, "quantity": 0,
                                           "filled": 0, "avg_fill_price": None}


def test_kite_order_mode_uses_slm_day_orders(monkeypatch):
    from src.brokers.zerodha import ZerodhaClient
    monkeypatch.setenv("KITE_EXIT_MODE", "order")
    k = ZerodhaClient(market="NSE", kite=FakeKite())
    assert k.exit_time_in_force == "DAY"
    k.place_stop_order("NSE.RELIANCE", "SELL", 5, 1380.03)
    assert k.kite.placed[-1]["order_type"] == "SL-M" and k.kite.placed[-1]["trigger_price"] == 1380.0
    assert k.kite.placed[-1]["market_protection"] == -1


def test_kite_expired_token_says_how_to_fix():
    from src.brokers.zerodha import ZerodhaClient
    bad = FakeKite()
    bad.profile = MagicMock(side_effect=RuntimeError("Incorrect `api_key` or `access_token`."))
    with pytest.raises(BrokerError, match="kite_login.py"):
        ZerodhaClient(market="NSE", kite=bad)


def test_kite_login_parses_redirect_url():
    import kite_login
    assert kite_login.request_token_from(
        "https://127.0.0.1/?action=login&type=login&status=success&request_token=abc123XYZ") == "abc123XYZ"
    assert kite_login.request_token_from("  abc123XYZ ") == "abc123XYZ"


# ---------------------------------------------------------------- Angel

SCRIP = [{"token": "2885", "symbol": "RELIANCE-EQ", "exch_seg": "NSE", "tick_size": "10.000000"},
         {"token": "1660", "symbol": "ITC-EQ", "exch_seg": "NSE", "tick_size": "5.000000"},
         {"token": "99926000", "symbol": "Nifty 50", "exch_seg": "NSE", "tick_size": "5.000000"}]


class FakeSmart:
    def __init__(self):
        self.placed, self.cancelled, self.modified, self.candle_calls = [], [], [], []
        self.book = []

    def rmsLimit(self):
        return {"status": True, "data": {"net": "50000", "availablecash": "45000", "utiliseddebits": "5000"}}

    def getCandleData(self, params):
        self.candle_calls.append(params)
        day = params["todate"][:10]
        return {"status": True, "data": [[f"{day}T09:{15 + 5 * i:02d}:00+05:30", 1400, 1401, 1399, 1400.5, 700]
                                         for i in range(4)]}

    def ltpData(self, ex, ts, token):
        return {"status": True, "data": {"ltp": 1402.3}}

    def getMarketData(self, mode, tokens):
        (ex, toks), = tokens.items()
        return {"status": True, "data": {"fetched": [{"symbolToken": t, "ltp": 1402.3, "tradeVolume": 9999}
                                                     for t in toks]}}

    def position(self):
        return {"status": True, "data": [{"exchange": "NSE", "tradingsymbol": "RELIANCE-EQ", "netqty": "5",
                                          "avgnetprice": "1400", "ltp": "1402.3", "unrealised": "11.5"}]}

    def holding(self):
        return {"status": True, "data": {"holdings": [{"exchange": "NSE", "tradingsymbol": "ITC-EQ",
                                                       "quantity": "0", "t1quantity": "10", "averageprice": "410",
                                                       "ltp": "412", "profitandloss": "20"}]}}

    def orderBook(self):
        return {"status": True, "data": self.book}

    def placeOrder(self, params):
        self.placed.append(params)
        oid = f"26110500{len(self.placed):04d}"
        self.book.append({"orderid": oid, "exchange": params["exchange"], "tradingsymbol": params["tradingsymbol"],
                          "transactiontype": params["transactiontype"], "ordertype": params["ordertype"],
                          "quantity": params["quantity"], "filledshares": "0", "price": params.get("price"),
                          "triggerprice": params.get("triggerprice", "0"), "status": "open",
                          "duration": "DAY", "variety": params["variety"], "averageprice": "0"})
        return oid

    def modifyOrder(self, params):
        self.modified.append(params)
        return {"status": True, "data": {}}

    def cancelOrder(self, order_id, variety):
        self.cancelled.append((order_id, variety))
        return {"status": True, "data": {}}


@pytest.fixture
def angel(monkeypatch):
    from src.brokers.angel import AngelClient
    monkeypatch.setenv("ANGEL_CLIENT_CODE", "A12345")
    return AngelClient(market="NSE", api=FakeSmart(), scrip=SCRIP)


def test_angel_symbols_ticks_bars_and_prices(angel):
    assert angel._ids("NSE.RELIANCE") == ("NSE", "RELIANCE-EQ", "2885", 0.10)
    assert angel._ids("ITC")[3] == 0.05
    with pytest.raises(BrokerError, match="Unknown Angel instrument"):
        angel._ids("NSE.NOPE")
    bars = angel.get_historical_bars("NSE.RELIANCE", "MIN_5", 4)
    assert len(bars) == 4 and bars["symbol"].iloc[0] == "NSE.RELIANCE"
    assert angel.api.candle_calls[0]["interval"] == "FIVE_MINUTE" and angel.api.candle_calls[0]["symboltoken"] == "2885"
    assert angel.get_current_price("NSE.RELIANCE") == 1402.3
    snaps = angel.get_snapshots(["NSE.RELIANCE", "NSE.ITC"])
    assert sorted(snaps["code"]) == ["NSE.ITC", "NSE.RELIANCE"] and snaps["volume"].iloc[0] == 9999
    assert sorted(angel.list_market_symbols()) == ["NSE.ITC", "NSE.RELIANCE"]


def test_angel_positions_holdings_account(angel):
    pos = {p["symbol"]: p["quantity"] for p in angel.get_open_positions()}
    assert pos == {"NSE.RELIANCE": 5, "NSE.ITC": 10}
    acct = angel.get_account_summary()
    assert acct["currency"] == "INR" and acct["total_assets"] == 50000.0 and acct["cash"] == 45000.0


def test_angel_orders_stop_target_modify_cancel(angel):
    entry = angel.create_entry("NSE.RELIANCE", "BUY", 5, entry_limit_price=1402.37)
    p = angel.api.placed[-1]
    assert p["producttype"] == "INTRADAY" and p["duration"] == "DAY" and p["price"] == "1402.4"
    assert angel.get_order_state(entry)["active"] is True
    stop_id, target_id = angel.place_exit_orders("NSE.RELIANCE", "SELL", 5, 1380.03, 1430.08)
    stop = angel.api.placed[-2]
    assert stop["variety"] == "STOPLOSS" and stop["ordertype"] == "STOPLOSS_LIMIT" and stop["triggerprice"] == "1380.0"
    assert stop["price"] == "1373.1"                     # 0.5% below the trigger, rounded down
    assert angel.api.placed[-1]["ordertype"] == "LIMIT" and angel.api.placed[-1]["price"] == "1430.1"
    assert angel.exit_time_in_force == "DAY"
    angel.modify_stop_order(stop_id, 1390.04)
    mod = angel.api.modified[-1]
    assert mod["triggerprice"] == "1390.0" and mod["quantity"] == "5" and mod["ordertype"] == "STOPLOSS_LIMIT"
    assert mod["price"] == "1383.0"
    angel.cancel_order(stop_id)
    assert angel.api.cancelled[-1] == (stop_id, "STOPLOSS")
    assert {o["id"] for o in angel.get_open_orders()} == {entry, stop_id, target_id}


def test_angel_unknown_order_is_an_expired_day_order(angel):
    assert angel.get_order_state("999")["active"] is False


def test_angel_api_error_is_raised():
    from src.brokers.angel import AngelClient
    api = FakeSmart()
    api.rmsLimit = lambda: {"status": False, "message": "Invalid Token", "data": None}
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    ok, detail = a.ping()
    assert ok is False and "Invalid Token" in detail


# ---------------------------------------------------------------- guard

def test_runner_turns_off_shorting_for_brokers_that_cant(monkeypatch):
    monkeypatch.setattr(mb, "KronosAgent", lambda **kw: MagicMock())
    cfg = {"risk": {"allow_short": True, "lot_size": 1},
           "brokers": {"moomoo": {}, "zerodha": {"enabled": True, "market": "NSE"}}}
    runner = mb.MultiBrokerRunner(cfg)
    by = {s.name: s for s in runner.specs}
    assert by["moomoo"].config["risk"]["allow_short"] is True
    assert by["zerodha"].config["risk"]["allow_short"] is False


def test_angel_never_sends_market_orders(angel):
    """Algo MARKET/IOC orders are prohibited at Angel since 1 Apr 2026."""
    angel.create_entry("NSE.RELIANCE", "BUY", 5)            # LTP 1402.3
    buy = angel.api.placed[-1]
    assert buy["ordertype"] == "LIMIT" and buy["price"] == "1409.4"   # +0.5%, rounded up to 0.10
    angel.close_position("NSE.RELIANCE", "SELL", 5)
    sell = angel.api.placed[-1]
    assert sell["ordertype"] == "LIMIT" and sell["price"] == "1395.2"  # -0.5%, rounded down
    assert all(p["ordertype"] not in ("MARKET", "STOPLOSS_MARKET") for p in angel.api.placed)


# ---------------------------------------------------------------- Angel candle rate limit

def test_angel_retries_a_throttled_candle_request(angel, monkeypatch):
    import json
    import src.brokers.angel as mod
    sleeps = []
    monkeypatch.setattr(mod.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(mod, "CANDLE_MIN_INTERVAL", 0)
    real, fails = angel.api.getCandleData, {"n": 2}

    def flaky(params):
        if fails["n"]:
            fails["n"] -= 1
            raise json.JSONDecodeError("Expecting value", "", 0)      # what an empty throttled reply looks like
        return real(params)

    angel.api.getCandleData = flaky
    df = angel.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    assert len(df) == 3 and fails["n"] == 0
    assert sleeps[:2] == [1.0, 2.0]                                    # backed off, doubling


def test_angel_gives_up_after_retries_and_does_not_retry_real_errors(angel, monkeypatch):
    import json
    import src.brokers.angel as mod
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod, "CANDLE_MIN_INTERVAL", 0)
    calls = {"n": 0}

    def always_throttled(params):
        calls["n"] += 1
        raise json.JSONDecodeError("Expecting value", "", 0)

    angel.api.getCandleData = always_throttled
    with pytest.raises(ValueError):
        angel.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    assert calls["n"] == mod.CANDLE_RETRIES + 1

    calls["n"] = 0

    def refused(params):
        calls["n"] += 1
        return {"status": False, "message": "Invalid Token"}

    angel.api.getCandleData = refused
    with pytest.raises(BrokerError, match="Invalid Token"):
        angel.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    assert calls["n"] == 1                                             # a real error is not retried


def test_angel_spaces_out_candle_requests(angel, monkeypatch):
    import src.brokers.angel as mod
    clock = {"t": 100.0}
    sleeps = []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(mod.time, "sleep", lambda s: (sleeps.append(round(s, 2)), clock.__setitem__("t", clock["t"] + s)))
    angel.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    angel.get_historical_bars("NSE.ITC", "MIN_5", 3)
    assert mod.CANDLE_MIN_INTERVAL in sleeps                           # the second request waited


def test_angel_unknown_symbol_suggests_close_matches():
    from src.brokers.angel import AngelClient
    from src.brokers.base import BrokerError
    rows = list(SCRIP) + [{"token": "20152", "symbol": "ASKAUTOLTD-EQ", "name": "ASKAUTOLTD", "exch_seg": "NSE",
                           "instrumenttype": "", "expiry": "", "strike": "-1", "tick_size": "5"}]
    a = AngelClient(market="NSE", api=FakeSmart(), scrip=rows)
    with pytest.raises(BrokerError, match="did you mean NSE.ASKAUTOLTD"):
        a._ids("NSE.ASKAUTO")
    with pytest.raises(BrokerError) as e:
        a._ids("NSE.ZZZZQ")
    assert "did you mean" not in str(e.value)


# ---------------------------------------------------------------- one Angel pace per process

@pytest.fixture
def fresh_pacer(monkeypatch):
    import src.brokers.angel as mod
    clock = {"t": 1000.0}
    sleeps = []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(mod.time, "sleep", lambda s: (sleeps.append(round(s, 2)), clock.__setitem__("t", clock["t"] + s)))
    monkeypatch.setattr(mod, "_recent", mod.deque())
    monkeypatch.setattr(mod, "_cool_until", 0.0)
    monkeypatch.setattr(mod, "_last_candle", [0.0])
    monkeypatch.setattr(mod, "_candle_cache", {})
    monkeypatch.setattr(mod, "_candle_fetch_locks", {})
    monkeypatch.setattr(mod, "_bar_hold_seconds", lambda resolution, now=None: 0.0)   # plain 15 s cache here
    return mod, clock, sleeps


def test_all_angel_clients_share_one_rest_budget(fresh_pacer):
    mod, clock, sleeps = fresh_pacer

    class Api:
        def __init__(self):
            self.calls = []

        def ltpData(self, *a):
            self.calls.append(clock["t"])
            return {"status": True, "data": {"ltp": 1}}

        def setAccessToken(self, t):
            return "not paced"
    a, b = mod._PacedApi(Api()), mod._PacedApi(Api())          # two clients, e.g. Angel + Zerodha's data source
    for i in range(7):
        (a if i % 2 else b).ltpData("NSE", "ITC-EQ", "1660")
    times = sorted(a._api.calls + b._api.calls)
    assert len(times) == 7
    assert all(times[i + mod.REST_MAX_PER_SEC] - times[i] >= 1.0 for i in range(len(times) - mod.REST_MAX_PER_SEC))
    assert a.setAccessToken("x") == "not paced"


def test_a_throttle_pauses_every_angel_call(fresh_pacer):
    mod, clock, sleeps = fresh_pacer

    class Api:
        def getPosition(self):
            raise Exception("Couldn't parse the JSON response received from the server: "
                            "b'Access denied because of exceeding access rate'")

        def ltpData(self, *a):
            return clock["t"]
    api = mod._PacedApi(Api())
    with pytest.raises(Exception, match="access rate"):
        api.getPosition()
    t0 = clock["t"]
    assert api.ltpData() >= t0 + mod.THROTTLE_COOLDOWN                # waited out the cooldown


def test_dashboard_shares_one_candle_fetch(fresh_pacer, monkeypatch):
    mod, clock, sleeps = fresh_pacer
    from src.brokers.angel import AngelClient
    api = FakeSmart()
    n = {"calls": 0}
    real = api.getCandleData

    def counted(params):
        n["calls"] += 1
        return real(params)
    api.getCandleData = counted
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    monkeypatch.setattr(mod, "CANDLE_CACHE_SECONDS", 15.0)
    a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)               # chart + forecast: one fetch
    assert n["calls"] == 1
    clock["t"] += 16
    a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    assert n["calls"] == 2
    monkeypatch.setattr(mod, "CANDLE_CACHE_SECONDS", 0.0)            # the agent: never cached
    a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    assert n["calls"] == 4


def test_candle_breaker_stops_knocking_while_angel_blocks_history(fresh_pacer, monkeypatch):
    mod, clock, sleeps = fresh_pacer
    from src.brokers.angel import AngelClient
    monkeypatch.setattr(mod, "_candle_block", {"until": 0.0, "next": mod.CANDLE_BLOCK_FIRST, "wall_until": 0.0})
    api = FakeSmart()
    real = api.getCandleData
    state = {"blocked": True, "calls": 0}

    def candles(params):
        state["calls"] += 1
        if state["blocked"]:
            raise Exception("Couldn't parse the JSON response received from the server: "
                            "b'Access denied because of exceeding access rate'")
        return real(params)
    api.getCandleData = candles
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    with pytest.raises(mod.CandlesBlocked, match="paused for 1 min"):
        a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    assert state["calls"] == 1 + mod.ACCESS_RATE_RETRIES                 # one short retry, then stop
    with pytest.raises(mod.CandlesBlocked, match="trying again in"):
        a.get_historical_bars("NSE.ITC", "MIN_5", 3)
    assert state["calls"] == 2                                            # no request while paused
    assert mod.candle_block_status()["blocked"]
    clock["t"] += 61
    with pytest.raises(mod.CandlesBlocked, match="paused for 2 min"):      # still blocked: longer pause
        a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    clock["t"] += 121
    state["blocked"] = False
    assert len(a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)) == 3
    assert mod._candle_block["next"] == mod.CANDLE_BLOCK_FIRST            # healthy: reset
    assert not mod.candle_block_status()["blocked"]


def test_chart_and_forecast_share_one_download_whatever_their_size(fresh_pacer, monkeypatch):
    """The chart asks for 400 candles, the forecast for 101, at the same moment:
    one Angel request (the bigger), and the smaller is cut from it."""
    import threading
    mod, clock, sleeps = fresh_pacer
    from src.brokers.angel import AngelClient
    monkeypatch.setattr(mod, "CANDLE_CACHE_SECONDS", 15.0)
    api = FakeSmart()
    real = api.getCandleData
    asked = []

    def candles(params):
        asked.append(params["interval"])
        return real(params)
    api.getCandleData = candles
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    big = a.get_historical_bars("NSE.RELIANCE", "MIN_5", 6)
    small = a.get_historical_bars("NSE.RELIANCE", "MIN_5", 2)
    assert len(asked) == 1 and len(small) == 2
    assert small.reset_index(drop=True).equals(big.tail(2).reset_index(drop=True))
    a.get_historical_bars("NSE.RELIANCE", "MIN_15", 2)                   # another timeframe: its own download
    assert len(asked) == 2
    a.get_historical_bars("NSE.RELIANCE", "MIN_5", 8)                    # bigger than cached: fetched again
    assert len(asked) == 3
    a.get_historical_bars("NSE.RELIANCE", "MIN_5", 7)
    assert len(asked) == 3


def test_simultaneous_requests_wait_for_one_download(monkeypatch):
    import threading
    import src.brokers.angel as mod
    from src.brokers.angel import AngelClient
    monkeypatch.setattr(mod, "CANDLE_CACHE_SECONDS", 15.0)
    monkeypatch.setattr(mod, "CANDLE_MIN_INTERVAL", 0)
    monkeypatch.setattr(mod, "_candle_cache", {})
    monkeypatch.setattr(mod, "_candle_fetch_locks", {})
    monkeypatch.setattr(mod, "_candle_block", {"until": 0.0, "next": mod.CANDLE_BLOCK_FIRST, "wall_until": 0.0})
    monkeypatch.setattr(mod, "_last_candle", [0.0])
    api = FakeSmart()
    real = api.getCandleData
    gate, n = threading.Event(), {"calls": 0}

    def slow(params):
        n["calls"] += 1
        gate.wait(2)
        return real(params)
    api.getCandleData = slow
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    out = []
    ts = [threading.Thread(target=lambda k=k: out.append(len(a.get_historical_bars("NSE.ITC", "MIN_5", k))))
          for k in (5, 2)]
    for t in ts:
        t.start()
    import time as _t
    _t.sleep(0.2)
    gate.set()
    for t in ts:
        t.join(5)
    assert n["calls"] == 1 and len(out) == 2 and min(out) == 2      # one download served both



def test_dashboard_holds_history_until_the_candle_closes():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import src.brokers.angel as mod
    z = ZoneInfo("Asia/Kolkata")

    def at(h, m, s=10):
        return datetime(2026, 12, 15, h, m, s, tzinfo=z).timestamp()
    assert round(mod._bar_hold_seconds("MIN_15", at(10, 44))) == 55          # until the 10:45 close (+5 s)
    assert round(mod._bar_hold_seconds("MIN_15", at(9, 20))) == 595          # bars start 09:15
    assert round(mod._bar_hold_seconds("MIN_3", at(10, 44))) == 55
    assert round(mod._bar_hold_seconds("MIN_15", at(9, 0))) == 895           # before the open: until 09:15
    assert mod._bar_hold_seconds("MIN_3", at(16, 0)) == 1800                  # after the close


def test_cached_candles_follow_live_ticks(fresh_pacer, monkeypatch):
    mod, clock, sleeps = fresh_pacer
    from src.brokers.angel import AngelClient
    monkeypatch.setattr(mod, "CANDLE_CACHE_SECONDS", 15.0)
    monkeypatch.setattr(mod, "_bar_hold_seconds", lambda resolution, now=None: 900.0)
    api = FakeSmart()
    n = {"calls": 0}
    real = api.getCandleData
    api.getCandleData = lambda p: (n.__setitem__("calls", n["calls"] + 1), real(p))[1]
    a = AngelClient(market="NSE", api=api, scrip=SCRIP)
    base = a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    last_t, last_close = int(base["time"].iloc[-1]), float(base["close"].iloc[-1])
    ticks = {}
    a.live_quotes = lambda: ticks
    ticks["NSE.RELIANCE"] = {"price": last_close + 50, "ts_ms": last_t + 60_000}
    df = a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    assert n["calls"] == 1 and len(df) == 3                                    # still the one download
    assert df["close"].iloc[-1] == last_close + 50 and df["high"].iloc[-1] >= last_close + 50
    ticks["NSE.RELIANCE"] = {"price": last_close - 5, "ts_ms": last_t + 5 * 60_000 + 1000}
    df = a.get_historical_bars("NSE.RELIANCE", "MIN_5", 3)
    assert len(df) == 4 and int(df["time"].iloc[-1]) == last_t + 5 * 60_000  # the next candle has started
    assert df["open"].iloc[-1] == df["close"].iloc[-1] == last_close - 5
    assert n["calls"] == 1

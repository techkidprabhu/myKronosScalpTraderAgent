"""moomoo live ticks: OpenD quote pushes -> latest price per code, with
moomoo's one-minute minimum before unsubscribing. Display only."""
import time

import pandas as pd

from src.brokers import moomoo_ticks as mt


class FakeCtx:
    def __init__(self, refuse=False):
        self.subs, self.unsubs, self.refuse, self.handler = [], [], refuse, None

    def subscribe(self, codes, types, subscribe_push=True):
        if self.refuse:
            return -1, "subscription quota used up"
        self.subs.append(list(codes))
        return 0, None

    def unsubscribe(self, codes, types):
        self.unsubs.append(list(codes))
        return 0, None

    def set_handler(self, h):
        self.handler = h


def test_tick_time_is_exchange_local_converted_to_utc():
    # 10:15:30 New York on 9 Dec 2026 (EST, UTC-5) = 15:15:30 UTC
    ms = mt.tick_ms("US.AAPL", "2026-12-09", "10:15:30.250")
    assert ms == int(pd.Timestamp("2026-12-09 15:15:30.250", tz="UTC").timestamp() * 1000)
    assert mt.tick_ms("HK.00700", "2026-12-09", "10:15:30") == \
        int(pd.Timestamp("2026-12-09 02:15:30", tz="UTC").timestamp() * 1000)
    assert mt.tick_ms("SH.600519", "2026-12-09", "10:15:30") is not None
    assert mt.tick_ms("XX.FOO", "2026-12-09", "10:15:30") is None


def test_subscribe_push_and_keep_the_latest_quote():
    ctx = FakeCtx()
    t = mt.MoomooTicks(ctx, "QUOTE")
    assert t.set_codes(["us.aapl", "US.TSLA"]) is None
    assert ctx.subs == [["US.AAPL", "US.TSLA"]]
    t.on_quotes(pd.DataFrame([
        {"code": "US.AAPL", "last_price": 231.5, "data_date": "2026-12-09", "data_time": "10:15:30", "volume": 10},
        {"code": "US.MSFT", "last_price": 400.0, "data_date": "2026-12-09", "data_time": "10:15:30"},   # not wanted
        {"code": "US.TSLA", "last_price": 0.0, "data_date": "2026-12-09", "data_time": "10:15:30"}]))   # no price
    assert set(t.quotes) == {"US.AAPL"} and t.quotes["US.AAPL"]["price"] == 231.5
    assert t.set_codes(["US.AAPL", "US.TSLA"]) is None and len(ctx.subs) == 1        # nothing new to subscribe


def test_dropped_codes_wait_out_the_one_minute_minimum():
    ctx = FakeCtx()
    t = mt.MoomooTicks(ctx, "QUOTE")
    t.set_codes(["US.AAPL", "US.TSLA"])
    t.set_codes(["US.AAPL"])
    assert ctx.unsubs == [] and "US.TSLA" in t.subscribed            # too soon: moomoo would refuse
    t.subscribed["US.TSLA"] -= 61
    t.set_codes(["US.AAPL"])
    assert ctx.unsubs == [["US.TSLA"]] and "US.TSLA" not in t.subscribed
    t.subscribed["US.AAPL"] -= 61
    t.stop()
    assert ctx.unsubs[-1] == ["US.AAPL"] and t.quotes == {} and not t.active
    t.on_quotes(pd.DataFrame([{"code": "US.AAPL", "last_price": 1.0, "data_date": "2026-12-09", "data_time": "10:00:00"}]))
    assert t.quotes == {}                                             # pushes after stop are ignored


def test_refused_subscription_is_explained():
    t = mt.MoomooTicks(FakeCtx(refuse=True), "QUOTE")
    assert "quota used up" in t.set_codes(["US.AAPL"])


def test_client_wires_ticks_through(monkeypatch):
    from src.moomoo_client import MoomooClient
    c = MoomooClient.__new__(MoomooClient)
    c.quote_ctx, c.market, c.trade_ctx = FakeCtx(), "US", None
    assert c.start_live_ticks(["AAPL"]) is None
    c.quote_ctx.handler.__class__  # a quote handler was installed
    c._ticks.on_quotes(pd.DataFrame([{"code": "US.AAPL", "last_price": 231.5, "data_date": "2026-12-09", "data_time": "10:15:30"}]))
    assert c.live_quotes()["US.AAPL"]["price"] == 231.5
    c.stop_live_ticks()
    assert c.live_quotes() == {}
    c.quote_ctx = None
    assert "no moomoo quote connection" in c.start_live_ticks(["AAPL"])

"""
moomoo live ticks for the dashboard's Live Terminal - display only.

OpenD pushes a quote on every price change for codes subscribed with
SubType.QUOTE. This keeps the latest one per code for src/live_ticks.py.
Orders, candles and every trading decision keep using the request calls
in moomoo_client.py; nothing that trades reads these ticks.

moomoo rules this follows:
  - each subscribed code uses one slot of the account's subscription quota
    (the quota depends on the account's quote level), so only the agent's
    watched markets are subscribed;
  - a code must stay subscribed for at least one minute before it can be
    unsubscribed, so a dropped code younger than that is unsubscribed on a
    later pass instead.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime

from src.market import SESSIONS

logger = logging.getLogger(__name__)

MIN_SUBSCRIBED_S = 60
CN_PREFIXES = ("SH", "SZ")


def _tz(code: str):
    prefix = str(code).split(".", 1)[0].upper()
    market = "CN" if prefix in CN_PREFIXES else prefix
    return SESSIONS[market][0] if market in SESSIONS else None


def tick_ms(code: str, data_date, data_time) -> int | None:
    """moomoo stamps quotes in exchange-local time; candles are UTC epoch."""
    tz = _tz(code)
    if tz is None or not data_date or not data_time:
        return None
    try:
        dt = datetime.strptime(f"{data_date} {str(data_time)[:12]}".strip(), "%Y-%m-%d %H:%M:%S.%f")
    except ValueError:
        try:
            dt = datetime.strptime(f"{data_date} {str(data_time)[:8]}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return int(dt.replace(tzinfo=tz).timestamp() * 1000)


class MoomooTicks:
    """Subscription bookkeeping + the latest quote per code."""

    def __init__(self, quote_ctx, sub_type, handler_base=None):
        self.ctx = quote_ctx
        self.sub_type = sub_type
        self.subscribed: dict[str, float] = {}       # code -> when subscribed
        self.wanted: set[str] = set()
        self.quotes: dict[str, dict] = {}
        self.error: str | None = None
        self.active = True
        if handler_base is not None:
            ticks = self

            class _Handler(handler_base):
                def on_recv_rsp(self, rsp_pb):
                    ret, data = super().on_recv_rsp(rsp_pb)
                    if ret == 0:
                        ticks.on_quotes(data)
                    return ret, data
            quote_ctx.set_handler(_Handler())

    def on_quotes(self, df):
        if not self.active or df is None or getattr(df, "empty", True):
            return
        now = time.time()
        for row in df.to_dict("records"):
            code = str(row.get("code") or "")
            price = row.get("last_price")
            if code not in self.wanted or not price or price != price or float(price) <= 0:
                continue
            q = {"price": float(price), "at": now,
                 "ts_ms": tick_ms(code, row.get("data_date"), row.get("data_time")) or int(now * 1000)}
            if row.get("volume") is not None:
                q["volume"] = row.get("volume")
            self.quotes[code] = q

    def set_codes(self, codes: list[str]) -> str | None:
        self.active = True
        want = {str(c).upper() for c in codes}
        self.wanted = want
        for c in list(self.quotes):
            if c not in want:
                self.quotes.pop(c, None)
        add = sorted(want - set(self.subscribed))
        note = None
        if add:
            ret, data = self.ctx.subscribe(add, [self.sub_type], subscribe_push=True)
            if ret == 0:
                now = time.time()
                for c in add:
                    self.subscribed[c] = now
            else:
                note = self.error = f"moomoo refused the quote subscription: {data}"[:200]
                logger.warning("Live ticks: %s", note)
        self._drop(want)
        return note

    def _drop(self, keep: set[str]):
        now = time.time()
        old = sorted(c for c, at in self.subscribed.items() if c not in keep and now - at >= MIN_SUBSCRIBED_S)
        if old:
            ret, _data = self.ctx.unsubscribe(old, [self.sub_type])
            if ret == 0:
                for c in old:
                    self.subscribed.pop(c, None)

    def stop(self):
        """Stop using the pushes; codes are unsubscribed once moomoo allows it."""
        self.active = False
        self.wanted = set()
        self.quotes.clear()
        try:
            self._drop(set())
        except Exception:  # noqa: BLE001
            logger.debug("Unsubscribing moomoo quotes failed", exc_info=True)

    def summary(self) -> dict:
        return {"status": "subscribed" if self.subscribed and self.active else "stopped",
                "symbols": len(self.subscribed), "error": self.error}

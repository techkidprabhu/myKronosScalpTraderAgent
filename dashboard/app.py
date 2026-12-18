import argparse
import ipaddress
import html
import inspect
import json
import logging
import os
import re
from urllib.parse import parse_qs, urlparse
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from dotenv import load_dotenv
from flask import (Flask, Response, has_request_context, jsonify, render_template, request, send_file,
                   stream_with_context)

# Add root directory to sys.path so 'src' can be imported
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dashboard import auth
# Ensure Kronos vendor repo is importable
from src.kronos_agent import KronosAgent, _ensure_kronos_importable
from src import market_calendar as cal
from dashboard import analytics
from src.orchestrator import (KRONOS_TIMING_KEY, IG_STREAM_KEY, SCREENER_REPORT_KEY, ACTIVE_SYMBOLS_KEY, BROKER_HEALTH_KEY, PHASE_KEY, UNMANAGED_KEY,
                              bars_to_df)
from src.patterns import scan
from src import indicator_gate
from src import rules as rules_gate
from src import version as code_version
from src.kronos_indicators import indicators as ind_lib
from dashboard import chart_studies
from src.brokers.base import size_num
from src.market import BAR_DURATION, drop_unclosed_bar, market_timezone, trading_day_timezone
from src import sentiment
from src import kronos_scorecard
from src import brokers as broker_registry
from src.audit_log import AuditLog
from src.broker_config import broker_specs, spec_for
from src.brokers.base import base_symbol
from src.moomoo_client import RESOLUTION_MAP, MoomooClient, connect_with_timeout
from dashboard import config_writer
from dashboard.schema import schema as settings_schema

load_dotenv(ROOT_DIR / ".env")
# IG: the dashboard and the agent share the API key's request allowance (60 a
# minute per key, 30 per account). The dashboard takes the smaller share and
# never waits long for room - it shows the last known figures instead.
os.environ.setdefault("IG_REQUESTS_PER_MIN", "8")
os.environ.setdefault("IG_REQUEST_MAX_WAIT", "2")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("dashboard")

app = Flask(
    __name__,
    template_folder=str(Path(__file__).parent / "templates"),
    static_folder=str(Path(__file__).parent / "static"),
)

DB_PATH = ROOT_DIR / "data" / "audit.db"
CONFIG_PATH = ROOT_DIR / "config" / "config.yaml"

DASHBOARD_TOKEN = auth.load_or_create_token(ROOT_DIR / "data" / ".dashboard_token")
auth.install(app, DASHBOARD_TOKEN)

# Kronos inference is CPU-heavy: allow one forecast/scan at a time so
# repeated requests can't pile up and starve the machine.
_kronos_lock = threading.Lock()

# Canonical codes ("US.AAPL", "HK.00700") and IG epics ("UA.D.AAPL.CASH.IP").
SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-_]{0,39}$")

# The only settings the dashboard may change, with their allowed values.
# Everything else - above all the `risk:` section - is read-only here and
# must be edited in config/config.yaml directly.
EDITABLE_SETTINGS = {
    "timeframe": lambda v: v in RESOLUTION_MAP,
    "order_type": lambda v: v in ("LIMIT", "MARKET"),
    "kronos_confidence_threshold": lambda v: isinstance(v, (int, float)) and 0.5 <= v <= 1.0,
    "lookback_bars": lambda v: isinstance(v, int) and 20 <= v <= 512,
    "forecast_horizon": lambda v: isinstance(v, int) and 1 <= v <= 30,
}


class BadRequest(ValueError):
    pass


@app.errorhandler(BadRequest)
def handle_bad_request(exc):
    return jsonify({"error": str(exc)}), 400


def _int_param(source: dict, name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(source.get(name, default))
    except (TypeError, ValueError):
        raise BadRequest(f"{name} must be an integer")
    if not lo <= value <= hi:
        raise BadRequest(f"{name} must be between {lo} and {hi}")
    return value


def _float_param(source: dict, name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(source.get(name, default))
    except (TypeError, ValueError):
        raise BadRequest(f"{name} must be a number")
    if not lo <= value <= hi:
        raise BadRequest(f"{name} must be between {lo} and {hi}")
    return value


def _symbol_param(source: dict) -> str:
    symbol = source.get("symbol")
    if not isinstance(symbol, str) or not SYMBOL_RE.match(symbol):
        raise BadRequest("symbol is required and must be a valid ticker")
    return symbol


def active_symbols(cfg: dict) -> dict:
    """The symbols the agent is actually working, as published by the
    running orchestrator. Before the agent has published anything, falls
    back to what config says it *will* use. Symbols with a pending/open
    position are always included so they stay visible."""
    names = {s["symbol"]: s.get("name", s["symbol"]) for s in cfg.get("symbols", [])}
    published, positioned = None, []
    try:
        conn = get_db()
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (ACTIVE_SYMBOLS_KEY,)).fetchone()
        published = json.loads(row["value"]) if row else None
        positioned = [r["symbol"] for r in conn.execute(
            "SELECT symbol FROM positions WHERE status IN ('pending_entry', 'open')")]
        conn.close()
    except sqlite3.Error:
        pass  # agent not started on this database yet

    screener = cfg.get("screener", {})
    if published and published.get("symbols"):
        source, updated = published.get("source", "agent"), published.get("updated")
        symbols = [s["symbol"] for s in published["symbols"]]
        names.update({s["symbol"]: s["name"] for s in published["symbols"] if s.get("name") != s["symbol"]})
    elif screener.get("enabled"):
        # The screener picks its top_n from these when the agent runs.
        source, updated = "screener_candidates", None
        symbols = list(screener.get("candidate_symbols", []))
    else:
        source, updated = "config", None
        symbols = list(names)

    symbols += [s for s in positioned if s not in symbols]
    return {
        "source": source,
        "updated": updated,
        "symbols": [{"symbol": s, "name": names.get(s, s), "has_position": s in positioned} for s in symbols],
    }


def _timeframe_param(source: dict, default: str) -> str:
    timeframe = source.get("timeframe", default)
    if timeframe not in RESOLUTION_MAP:
        raise BadRequest(f"timeframe must be one of {sorted(RESOLUTION_MAP)}")
    return timeframe

# Global Singletons
BROKER_RETRY_SECONDS = 30  # don't probe a down OpenD on every page poll
BROKER_PING_SECONDS = 30   # how often a connected client is health-checked
# The dashboard must answer page polls quickly, so its connect gives up
# sooner than the agent's.
DASHBOARD_CONNECT_TIMEOUT = 10
_broker_init_lock = threading.Lock()
_kronos_agent = None

MARKET_LABELS = {"US": "United States", "HK": "Hong Kong (HKEX)", "SG": "Singapore (SGX)", "CN": "China A-shares",
                 "NSE": "India (NSE)", "BSE": "India (BSE)"}


MARKET_ENV = {"moomoo": "MOOMOO_TRADE_MARKET", "tiger": "TIGER_MARKET", "ig": "IG_MARKET",
              "zerodha": "KITE_MARKET", "angel": "ANGEL_MARKET"}
DEFAULT_MARKET = {"tiger": "SG", "zerodha": "NSE", "angel": "NSE"}


def load_raw_config() -> dict:
    """config.yaml as written - shared settings plus the brokers: section."""
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f) or {}


def current_spec(raw: dict | None = None):
    """The broker this request is about: ?broker=<name>, else the first
    enabled broker (moomoo when there's no brokers: section)."""
    raw = load_raw_config() if raw is None else raw
    name = request.args.get("broker") or None if has_request_context() else None
    try:
        return spec_for(raw, name)
    except KeyError:
        raise BadRequest(f"unknown broker {name!r}") from None
    except ValueError as exc:
        raise BadRequest(f"config.yaml brokers section: {exc}") from None


def load_config():
    """Effective settings for the current broker: shared settings with that
    broker's overrides applied."""
    return current_spec().config


def _db_path() -> Path:
    spec = current_spec()
    # The default moomoo DB is DB_PATH (kept as a module setting for tests
    # and for anything that imports it).
    path = DB_PATH if spec.db_path == ROOT_DIR / "data" / "audit.db" else spec.db_path
    if not Path(path).exists():
        AuditLog(str(path)).close()   # a broker that hasn't run yet: empty, valid schema
    return Path(path)


# Currency each market's prices and account are in - shown next to the money
# fields on Config & Risk so a shared value is not mistaken for one currency.
MARKET_CURRENCY = {"US": "USD", "SG": "SGD", "HK": "HKD", "CN": "CNH", "SH": "CNH", "SZ": "CNH",
                   "NSE": "INR", "BSE": "INR", "JP": "JPY", "MY": "MYR", "AU": "AUD", "CA": "CAD", "UK": "GBP"}


def _spec_market(spec) -> str:
    return (spec.market or os.environ.get(MARKET_ENV.get(spec.adapter, ""), "") or
            DEFAULT_MARKET.get(spec.adapter, "US")).upper()


def get_db():
    conn = sqlite3.connect(str(_db_path()))
    conn.row_factory = sqlite3.Row
    return conn


_clients: dict = {}   # broker name -> {"client", "failed_at", "checked_at", "error"}


def _client_state(name: str) -> dict:
    return _clients.setdefault(name, {"client": None, "failed_at": 0.0, "checked_at": 0.0, "error": ""})


def get_broker(name: str | None = None):
    """Client for the current (or named) broker, or None while it is
    unreachable. One client per broker. The connect is bounded (never freezes
    a request), a failed connect is retried at most every
    BROKER_RETRY_SECONDS, and a client that stops answering is rebuilt."""
    spec = current_spec() if name is None else spec_for(load_raw_config(), name)
    with _broker_init_lock:
        st = _client_state(spec.name)
        now = time.time()
        ping_every = SLOW_CACHE.get(spec.adapter, {}).get("ping", BROKER_PING_SECONDS)
        if st["client"] is not None and now - st["checked_at"] >= ping_every:
            st["checked_at"] = now
            ok, detail = st["client"].ping()
            if not ok:
                logger.warning("%s unhealthy (%s) - reconnecting", spec.label, detail)
                st["client"].close()
                st.update(client=None, error=detail, failed_at=0.0)
        if st["client"] is None and now - st["failed_at"] >= BROKER_RETRY_SECONDS:
            kwargs = {"connect_timeout": DASHBOARD_CONNECT_TIMEOUT}
            if spec.market:
                kwargs["market"] = spec.market
            try:
                st["client"] = broker_registry.connect(
                    spec.adapter, DASHBOARD_CONNECT_TIMEOUT + 2, data_source=spec.data_source, **kwargs)
                st.update(checked_at=time.time(), error="")
            except Exception as exc:
                st.update(failed_at=time.time(), error=str(exc))
                logger.warning("Could not connect to %s: %s", spec.label, exc)
        return st["client"]


def _value_per_point_fn():
    """For IG, where size is in contracts: what a 1.0 move per 1 size is worth
    in the account currency, per symbol (the client caches IG's figures).
    None for brokers where one unit is one share."""
    try:
        if current_spec().adapter != "ig":
            return None
    except Exception:  # noqa: BLE001
        return None
    client = get_broker()
    if client is None or not hasattr(client, "instrument_spec"):
        return None

    def value(symbol):
        try:
            return client.instrument_spec(symbol)["value_per_point"]
        except Exception:  # noqa: BLE001
            return None
    return value


def _not_connected() -> str:
    spec = current_spec()
    return _client_state(spec.name)["error"] or f"{spec.label} not connected"


def _kv(key: str, default=None):
    """Read a value the agent publishes in the kv table (None if absent)."""
    try:
        conn = get_db()
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        conn.close()
        return json.loads(row["value"]) if row else default
    except (sqlite3.Error, ValueError):
        return default


def _agent_market(cfg=None) -> str:
    phase = _kv(PHASE_KEY) or {}
    return (phase.get("market") or _spec_market(current_spec())).upper()


@app.route("/api/markets", methods=["GET"])
def get_markets():
    """Live NASDAQ / NSE sessions (plus the agent's own exchange), the
    agent's sleep/active phase, and upcoming holidays - for the market bar."""
    market = _agent_market()
    own = cal.MARKET_EXCHANGE.get(market)
    codes = ["NASDAQ", "NSE"] + ([own] if own and own not in ("NASDAQ", "NSE") else [])
    sessions = []
    for code in codes:
        sess = cal.session(code)
        sess["upcoming_holidays"] = cal.upcoming_holidays(code, 3)
        sess["agent"] = code == own
        sessions.append(sess)
    return jsonify({
        "server_time": time.time(),
        "agent_market": market,
        "agent_exchange": own,
        "phase": _kv(PHASE_KEY),
        "sessions": sessions,
    })


def get_kronos_agent():
    global _kronos_agent
    if _kronos_agent is None:
        cfg = load_config()
        kronos_cfg = cfg.get("kronos", {})
        try:
            _kronos_agent = KronosAgent(**kronos_cfg)
        except Exception as exc:
            logger.warning("Could not initialize KronosAgent: %s", exc)
    return _kronos_agent


@app.route("/")
def index():
    return render_template("index.html", asset=asset_url)


@app.route("/api/status", methods=["GET"])
def get_status():
    cfg = load_config()
    client = get_broker()
    kronos = get_kronos_agent()

    # Determine agent state from latest snapshot
    agent_status = "idle"
    last_poll_ts = None
    recent_snapshots = []
    pipeline = {"scan": None, "cycle": None}
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT ts, stage, symbol, price FROM snapshots ORDER BY id DESC LIMIT 5")
        rows = cur.fetchall()
        if rows:
            last_poll_ts = rows[0]["ts"]
            if time.time() - last_poll_ts < 300:
                agent_status = "active"
            recent_snapshots = [dict(r) for r in rows]
        try:
            pipeline = _pipeline_latest(conn, request.args.get("symbol") or None)
        except Exception:
            logger.exception("Pipeline summary failed")
        conn.close()
    except Exception:
        pass

    # account details (safely masked)
    spec = current_spec()
    account = str(client.account) if client else ""
    market = client.market if client else _spec_market(spec)
    broker_info = {
        "name": spec.name,
        "adapter": spec.adapter,
        "label": spec.label,
        "connected": client is not None,
        "account": (account[:3] + "****" + account[-3:]) if len(account) > 6 else (account or "N/A"),
        "market": MARKET_LABELS.get(market, market),
        "market_code": market,
        "sandbox": client.sandbox if client else True,
        "opend": (f"{os.environ.get('MOOMOO_OPEND_HOST', '127.0.0.1')}:{os.environ.get('MOOMOO_OPEND_PORT', '11111')}"
                  if spec.adapter == "moomoo" else None),
        "funds": None,
    }
    if client:
        try:
            broker_info["funds"] = _account_summary(client)
        except Exception as exc:
            logger.debug("accinfo_query failed: %s", exc)

    # Kronos offline model info
    kronos_info = {
        "ready": kronos is not None,
        "model_name": kronos.model.__class__.__name__ if kronos else "Kronos",
        "model_id": cfg.get("kronos", {}).get("model_name", "NeoQuasar/Kronos-base"),
        "tokenizer_id": cfg.get("kronos", {}).get("tokenizer_name", "NeoQuasar/Kronos-Tokenizer-base"),
        "device": kronos.device if kronos else "cpu",
        "offline": True,
        "max_context": kronos.max_context if kronos else 512,
    }

    # Risk info
    risk_info = {
        "max_daily_loss": cfg.get("risk", {}).get("max_daily_loss", 300.0),
        "max_open_positions": cfg.get("risk", {}).get("max_open_positions", 3),
        "stop_loss_points": cfg.get("risk", {}).get("stop_loss_points", 0.15),
        "take_profit_points": cfg.get("risk", {}).get("take_profit_points", 0.30),
    }

    active = active_symbols(cfg)

    # What the agent itself reports (it may be connected even when this
    # dashboard process isn't, and vice versa).
    agent_broker = _kv(BROKER_HEALTH_KEY)
    broker_info["error"] = None if client else _not_connected()
    unmanaged = _kv(UNMANAGED_KEY) or {"positions": [], "orders": []}

    phase = _kv(PHASE_KEY)
    if phase and time.time() - float(phase.get("ts") or 0) < 180:
        agent_status = {"active": "active", "always": "active"}.get(phase["phase"], phase["phase"])
    if agent_broker and not agent_broker.get("ok") and time.time() - float(agent_broker.get("ts") or 0) < 180:
        agent_status = "broker_down"
    return jsonify({
        "status": "ok",
        "phase": phase,
        "agent_broker": agent_broker,
        "unmanaged": unmanaged,
        "agent_status": agent_status,
        "last_poll_ts": last_poll_ts,
        "broker": broker_info,
        "kronos": kronos_info,
        "risk": risk_info,
        "symbols": [s["symbol"] for s in active["symbols"]],
        "symbol_details": active["symbols"],
        "symbols_source": active["source"],
        "symbols_updated": active["updated"],
        "timeframe": cfg.get("timeframe", "HOUR_4"),
        "forecast_horizon": cfg.get("forecast_horizon", 6),
        "confidence_threshold": cfg.get("kronos_confidence_threshold", 0.62),
        "recent_snapshots": recent_snapshots,
        "pipeline": pipeline,
        "indicator_check": str((cfg.get("indicators") or {}).get("mode") or "off")
                           if (cfg.get("indicators") or {}).get("enabled") else "off",
    })


def _pipeline_latest(conn, symbol: str | None = None) -> dict:
    """The most recent signal's trip through the pipeline, for the Live
    Terminal's Decision Pipeline card.

    Snapshots are logged per symbol as a scan moves along (scanning ->
    pattern_detected -> indicator_check -> kronos_result -> risk_check ->
    risk_plan -> entry_submitted). The card used to show only the single
    newest snapshot of any symbol, which is almost always 'scanning', so the
    later steps never lit up. This gathers every stage of the newest cycle
    that found a pattern - for `symbol` if it has one today, else for any
    symbol - plus the decision that ended it."""
    out = {"scan": None, "cycle": None}
    since = time.time() - 15 * 60
    row = conn.execute("SELECT COUNT(*) AS n, COUNT(DISTINCT symbol) AS syms, MAX(ts) AS last "
                       "FROM snapshots WHERE stage = 'scanning' AND ts >= ?", (since,)).fetchone()
    if row and row["n"]:
        out["scan"] = {"bars": row["n"], "symbols": row["syms"], "last": row["last"], "window_min": 15}

    start = None
    if symbol:
        start = conn.execute("SELECT id, ts, symbol FROM snapshots WHERE stage = 'pattern_detected' AND symbol = ? "
                             "AND ts >= ? ORDER BY id DESC LIMIT 1", (symbol, time.time() - 86400)).fetchone()
    if start is None:
        start = conn.execute("SELECT id, ts, symbol FROM snapshots WHERE stage = 'pattern_detected' "
                             "ORDER BY id DESC LIMIT 1").fetchone()
    if start is None:
        return out
    stages = {}
    for r in conn.execute("SELECT id, ts, stage, price, details FROM snapshots WHERE symbol = ? AND id >= ? "
                          "ORDER BY id LIMIT 20", (start["symbol"], start["id"])):
        if r["stage"] == "scanning":
            break                                   # the next bar's cycle has begun
        try:
            det = json.loads(r["details"]) if r["details"] else {}
        except (TypeError, ValueError):
            det = {}
        stages[r["stage"]] = {"ts": r["ts"], "price": r["price"], **(det if isinstance(det, dict) else {})}
    dec = conn.execute("SELECT action, risk_reason, kronos_confidence, details FROM decisions "
                       "WHERE epic = ? AND ts >= ? ORDER BY id LIMIT 1",
                       (start["symbol"], start["ts"] - 1)).fetchone()
    decision = None
    if dec is not None:
        try:
            ddet = json.loads(dec["details"]) if dec["details"] else {}
        except (TypeError, ValueError):
            ddet = {}
        decision = {"action": dec["action"], "reason": dec["risk_reason"],
                    "error": (ddet or {}).get("error") if isinstance(ddet, dict) else None}
    out["cycle"] = {"symbol": start["symbol"], "ts": start["ts"], "stages": stages, "decision": decision}
    return out


@app.route("/api/symbols", methods=["GET"])
def get_symbols():
    cfg = load_config()
    quantities = {s["symbol"]: s.get("quantity") for s in cfg.get("symbols", [])}
    client = get_broker()

    items = active_symbols(cfg)["symbols"]
    # One quote request for every symbol (not one each), shared with the tables.
    live = _live_prices(client, [i["symbol"] for i in items]) if client or _mirror() else {}
    results = []
    for item in items:
        sym = item["symbol"]
        price = live.get(base_symbol(sym))
        results.append({
            "symbol": sym,
            "name": item["name"],
            "quantity": quantities.get(sym) or cfg.get("default_quantity", 100),
            "latest_price": price,
        })
    return jsonify({"symbols": results})


OVERLAY_WARMUP_BARS = 250   # history beyond the visible bars, for MA/RSI warm-up
OVERLAY_COLORS = {"ma_fast": "#38bdf8", "ma_slow": "#f59e0b", "ma_200": "#e879f9",
                  "vwap": "#a3e635", "rsi": "#c084fc"}


def _series_points(series: pd.Series, times: list[int]) -> list[dict]:
    """Pair a series (aligned with the bars) with bar times, dropping NaNs."""
    out = []
    for t, v in zip(times, series.to_numpy()):
        if v is not None and np.isfinite(v):
            out.append({"time": t, "value": round(float(v), 4)})
    return out


def _chart_overlays(full_df: pd.DataFrame, cfg: dict, timeframe: str, client, limit: int) -> dict:
    """Indicator lines for the chart. Uses the indicator gate's own MA kind
    and periods, so the chart shows exactly what the filter looks at."""
    ind_cfg = indicator_gate.IndicatorConfig.from_dict(cfg.get("indicators"))
    kind = ind_cfg.ma_kind
    tail = slice(-limit, None)
    times = [int(ts.timestamp()) for ts in full_df.index[tail]]
    label = kind.upper()

    lines = []
    for key, period in (("ma_fast", ind_cfg.ma_fast), ("ma_slow", ind_cfg.ma_slow), ("ma_200", 200)):
        if key == "ma_200" and 200 in (ind_cfg.ma_fast, ind_cfg.ma_slow):
            continue
        ma = ind_lib.moving_average(full_df, period, kind)
        lines.append({"id": key, "label": f"{label} {period}", "color": OVERLAY_COLORS[key],
                      "group": "ma", "data": _series_points(ma.iloc[tail], times)})

    if timeframe in indicator_gate.INTRADAY_TIMEFRAMES and "volume" in full_df:
        try:
            tz = market_timezone(client.market)
        except Exception:
            tz = None
        local = indicator_gate._to_market_time(full_df, tz)   # VWAP resets at the local session date
        vw = pd.Series(ind_lib.vwap(local).to_numpy(), index=full_df.index)
        lines.append({"id": "vwap", "label": "VWAP", "color": OVERLAY_COLORS["vwap"],
                      "group": "vwap", "data": _series_points(vw.iloc[tail], times)})

    # Support / resistance from swing points over the loaded history. A level
    # first touched before the visible window is drawn from the left edge.
    levels = []
    try:
        from dashboard.levels import support_resistance
        offset = len(full_df) - len(times)
        for lv in support_resistance(full_df):
            start = max(lv.pop("first_index") - offset, 0)
            lv.pop("last_index", None)
            lv.pop("score", None)
            levels.append({**lv, "from": times[start], "to": times[-1]})
    except Exception:
        logger.exception("Support/resistance levels failed")

    rsi = ind_lib.rsi(full_df["close"], 14)
    return {
        "levels": levels,
        "ma_kind": kind,
        "gate": {"enabled": ind_cfg.enabled, "mode": ind_cfg.mode,
                 "require_ma_trend": ind_cfg.require_ma_trend},
        "lines": lines,
        "rsi": {"period": 14, "color": OVERLAY_COLORS["rsi"],
                "upper": ind_cfg.max_rsi_for_buy, "lower": ind_cfg.min_rsi_for_sell,
                "data": _series_points(rsi.iloc[tail], times)},
    }


PATTERN_SCAN_BARS = 10      # the charts label patterns on the latest 10 candles


def pattern_markers_for(df: pd.DataFrame, last: int = PATTERN_SCAN_BARS) -> list[dict]:
    """Chart markers for the agent's candle patterns (src/patterns.py) on the
    latest `last` candles: the strongest pattern per candle. Display only."""
    out = []
    for i in range(max(2, len(df) - last), len(df) + 1):          # as the classic chart always did
        sub_df = df.iloc[:i]
        signals = scan(sub_df)
        if signals:
            top = max(signals, key=lambda s: s.strength)
            sell = top.direction == "SELL"
            out.append({
                "time": int(sub_df.index[-1].timestamp()),
                "position": "aboveBar" if sell else "belowBar",
                "color": "#ef4444" if sell else "#10b981",
                "shape": "arrowDown" if sell else "arrowUp",
                "text": f"{top.name} ({top.direction})",
                "direction": top.direction,
                "strength": top.strength,
            })
    return out


PATTERN_POST_MAX = 60
OVERLAY_POST_MAX = 600       # the 200 MA needs warm-up candles before the first visible one


def _posted_bars(rows, cap: int) -> pd.DataFrame | None:
    """Candles the new chart posts -> a time-indexed frame (None when there are none)."""
    if not isinstance(rows, list) or not rows:
        return None
    clean = []
    for r in rows[-cap:]:
        try:
            clean.append({"time": int(r["time"]), "open": float(r["open"]), "high": float(r["high"]),
                          "low": float(r["low"]), "close": float(r["close"]),
                          "volume": float(r.get("volume") or 0)})
        except (KeyError, TypeError, ValueError, AttributeError):
            raise BadRequest("each candle needs time, open, high, low and close")
    df = pd.DataFrame(clean).drop_duplicates("time").sort_values("time")
    df.index = pd.to_datetime(df.pop("time"), unit="s", utc=True)
    return df


@app.route("/api/chart/overlays", methods=["POST"])
def chart_overlays_from_bars():
    """The indicator filter's lines (its MAs, VWAP, RSI) and S/R levels for the
    new chart, worked out from the candles it already holds - the same code as
    the classic chart's, with no broker request. Display only."""
    body = request.get_json(silent=True) or {}
    df = _posted_bars(body.get("bars") if isinstance(body, dict) else None, OVERLAY_POST_MAX)
    if df is None or len(df) < 3:
        return jsonify({"overlays": None})
    cfg = load_config()
    timeframe = _timeframe_param(body, cfg.get("timeframe", "HOUR_4"))
    try:
        client = get_broker()
    except Exception:  # noqa: BLE001 - only used for the market's time zone (VWAP sessions)
        client = None
    try:
        return jsonify({"overlays": _chart_overlays(df, cfg, timeframe, client, len(df))})
    except Exception:
        logger.exception("Chart overlays failed")
        return jsonify({"overlays": None, "error": "The indicator lines couldn't be worked out"}), 500


@app.route("/api/chart/patterns", methods=["POST"])
def chart_patterns():
    """Pattern labels for the new chart, from the candles it already holds:
    it posts its closed candles, so no broker is asked for anything."""
    body = request.get_json(silent=True) or {}
    rows = body.get("bars") if isinstance(body, dict) else None
    if not isinstance(rows, list) or not rows:
        return jsonify({"patterns": []})
    clean = []
    for r in rows[-PATTERN_POST_MAX:]:
        try:
            clean.append({"time": int(r["time"]), "open": float(r["open"]), "high": float(r["high"]),
                          "low": float(r["low"]), "close": float(r["close"]),
                          "volume": float(r.get("volume") or 0)})
        except (KeyError, TypeError, ValueError):
            raise BadRequest("each candle needs time, open, high, low and close")
    df = pd.DataFrame(clean).drop_duplicates("time").sort_values("time")
    df.index = pd.to_datetime(df.pop("time"), unit="s", utc=True)
    return jsonify({"patterns": pattern_markers_for(df)})


# History for the new Live Terminal chart (openalgo-charts). Bars only - no
# overlays: that chart works out its own indicators in the browser. `before`
# pages back for scroll-back; `have` is how many bars the chart already holds
# after it, so the broker is asked for one wider window (its shared cache keeps
# the widest download, so a page usually costs no new broker call).
CHART_HISTORY_MAX = 1500


@app.route("/api/chart/bars", methods=["GET"])
def chart_history():
    symbol = _symbol_param(request.args)
    cfg = load_config()
    timeframe = _timeframe_param(request.args, cfg.get("timeframe", "HOUR_4"))
    count = _int_param(request.args, "count", 300, 1, CHART_HISTORY_MAX)
    have = _int_param(request.args, "have", 0, 0, CHART_HISTORY_MAX)
    before = request.args.get("before")
    try:
        before = int(before) if before not in (None, "") else None
    except ValueError:
        raise BadRequest("before must be UTC seconds")
    client = get_broker()
    if not client:
        return jsonify({"error": _not_connected()}), 500
    want = min(CHART_HISTORY_MAX, count + (have if before is not None else 0))
    try:
        raw = client.get_historical_bars(symbol, timeframe, want)
    except Exception as exc:  # noqa: BLE001 - the chart shows the reason
        logger.warning("Chart history failed for %s %s: %s", symbol, timeframe, exc)
        return jsonify({"error": str(exc)}), 503
    source = (getattr(raw, "attrs", None) or {}).get("source")
    df = bars_to_df(raw)
    rows = [{"time": int(ts.timestamp()), "open": float(r["open"]), "high": float(r["high"]),
             "low": float(r["low"]), "close": float(r["close"]),
             "volume": float(r["volume"]) if "volume" in r and r["volume"] == r["volume"] else 0.0}
            for ts, r in df.iterrows()]
    fetched = len(rows)
    if before is not None:
        rows = [b for b in rows if b["time"] < before]
    rows = rows[-count:]
    # More may exist further back while the broker filled the whole window and the cap isn't reached.
    has_more = fetched >= want and want < CHART_HISTORY_MAX
    return jsonify({"bars": rows, "source": source, "has_more": has_more})


STATIC_DIR = Path(__file__).resolve().parent / "static"


def asset_url(path: str) -> str:
    """/static/<path>?v=<the file's modified time>: after an update (git pull +
    restart) the browser loads the new file instead of a cached copy."""
    try:
        version = int((STATIC_DIR / path).stat().st_mtime)
    except OSError:
        version = 0
    return f"/static/{path}?v={version}"


@app.route("/api/chart_studies", methods=["GET"])
def chart_studies_catalog():
    """The indicators the Live Terminal's Indicators picker offers, with their settings."""
    return jsonify({"studies": chart_studies.CATALOG})


@app.route("/api/bars", methods=["GET"])
def get_bars():
    symbol = _symbol_param(request.args)
    limit = _int_param(request.args, "limit", 100, 1, 500)
    cfg = load_config()
    timeframe = _timeframe_param(request.args, cfg.get("timeframe", "HOUR_4"))

    client = get_broker()
    if not client:
        return jsonify({"error": _not_connected()}), 500

    # Fetch extra history so moving averages and RSI are warmed up on the
    # first visible bar, then trim back to `limit` for display.
    want_overlays = request.args.get("overlays", "1") != "0"
    studies = chart_studies.parse(request.args.get("studies"))       # the Indicators picker's choices
    fetch_n = min(limit + OVERLAY_WARMUP_BARS, 1000) if (want_overlays or studies) else limit
    try:
        raw_bars = client.get_historical_bars(symbol, timeframe, fetch_n)
        source = (getattr(raw_bars, "attrs", None) or {}).get("source")
        full_df = bars_to_df(raw_bars)
        if full_df.empty:
            return jsonify({"bars": [], "patterns": [], "overlays": None, "studies": [], "source": source})
        overlays = None
        if want_overlays:
            try:
                overlays = _chart_overlays(full_df, cfg, timeframe, client, limit)
            except Exception:
                # An indicator bug must never take the candle chart down.
                logger.exception("Indicator overlays failed for %s", symbol)
        study_out = []
        if studies:
            try:
                try:
                    tz = market_timezone(client.market)
                except Exception:  # noqa: BLE001
                    tz = None
                study_out = chart_studies.compute(studies, full_df, min(limit, len(full_df)), tz)
            except Exception:
                logger.exception("Chart indicators failed for %s", symbol)
        df = full_df.tail(limit)

        bars_data = []
        for ts, row in df.iterrows():
            bars_data.append({
                "time": int(ts.timestamp()),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": int(row["volume"]),
            })

        pattern_markers = pattern_markers_for(df)

        return jsonify({
            "source": source,
            "symbol": symbol,
            "timeframe": timeframe,
            "bars": bars_data,
            "patterns": pattern_markers,
            "overlays": overlays,
            "studies": study_out,
            "last_close": float(df["close"].iloc[-1]),
        })
    except _angel_mod.CandlesBlocked as exc:
        logger.info("Bars for %s: %s", symbol, exc)          # expected while Angel blocks history - no traceback
        return jsonify({"error": str(exc), "candles_blocked": True,
                        "until": _angel_mod.candle_block_status()["until"]}), 503
    except Exception as exc:
        logger.exception("Failed to fetch bars for %s: %s", symbol, exc)
        return jsonify({"error": str(exc)}), 500


@app.route("/api/forecast", methods=["POST"])
def run_forecast():
    """Run an on-demand forecast with the offline Kronos model, judged the
    same way the agent judges a signal: closed bars only, the configured
    forecast horizon and Kronos sampling settings, and confirmed only when
    more than half of the forecast path - and at least the configured
    threshold - moves the pattern's way. With no pattern on the last closed
    bar there is nothing to confirm, so the reply is Kronos's outlook."""
    data = request.get_json(silent=True) or {}
    symbol = _symbol_param(data)
    cfg = load_config()
    horizon = _int_param(data, "horizon", int(cfg.get("forecast_horizon", 6)), 1, 30)
    # None = the model's own configured setting (config.yaml -> kronos:), like the agent
    sample_count = _int_param(data, "sample_count", 0, 0, 20) or None
    temperature = _float_param(data, "temperature", 0.0, 0.0, 2.0) or None

    timeframe = _timeframe_param(data, cfg.get("timeframe", "HOUR_4"))
    lookback = int(cfg.get("lookback_bars", 100))

    client = get_broker()
    kronos = get_kronos_agent()

    if not client:
        return jsonify({"error": _not_connected()}), 500
    if not kronos:
        return jsonify({"error": "Kronos offline model unavailable"}), 500
    if not _kronos_lock.acquire(blocking=False):
        return jsonify({"error": "Another Kronos forecast is running - try again shortly"}), 429

    try:
        raw_bars = client.get_historical_bars(symbol, timeframe, lookback + 1)
        # The agent never looks at the still-forming bar; neither do we.
        df = drop_unclosed_bar(bars_to_df(raw_bars), timeframe).tail(lookback)
        if df.empty:
            return jsonify({"error": f"No closed bars available for {symbol}"}), 400

        # Pattern scan
        patterns_found = scan(df)
        signal = max(patterns_found, key=lambda s: s.strength) if patterns_found else None

        # Kronos forecast
        pred_df = kronos.forecast(
            df=df,
            forecast_horizon=horizon,
            sample_count=sample_count,
            temperature=temperature,
            bar_duration=BAR_DURATION.get(timeframe),
        )

        last_close = float(df["close"].iloc[-1])
        deltas = pred_df["close"].to_numpy() - last_close
        buy_agreement = float(np.mean(deltas > 0))
        sell_agreement = float(np.mean(deltas < 0))

        threshold = float(cfg.get("kronos_confidence_threshold", 0.62))
        direction = signal.direction if signal else ("BUY" if buy_agreement >= sell_agreement else "SELL")
        confidence = buy_agreement if direction == "BUY" else sell_agreement
        # Same rule as the agent: confirm_direction() needs > 50 %, then the threshold.
        confirmed = bool(signal) and confidence > 0.5 and confidence >= threshold

        forecast_bars = []
        for ts, row in pred_df.iterrows():
            forecast_bars.append({
                "time": int(ts.timestamp()),
                "open": round(float(row["open"]), 4),
                "high": round(float(row["high"]), 4),
                "low": round(float(row["low"]), 4),
                "close": round(float(row["close"]), 4),
                "volume": int(row.get("volume", 0)),
            })

        return jsonify({
            "symbol": symbol,
            "horizon": horizon,
            "last_close": last_close,
            "pattern": {
                "name": signal.name,
                "direction": signal.direction,
                "strength": signal.strength,
            } if signal else None,
            "direction": direction,
            "mode": "confirm" if signal else "outlook",
            "confidence": round(confidence, 4),
            "confirmed": confirmed,
            "threshold": threshold,
            "timeframe": timeframe,
            "based_on_bar": int(df.index[-1].timestamp()),
            "computed_at": int(time.time()),
            "forecast_bars": forecast_bars,
        })
    except Exception as exc:
        logger.exception("Forecast failed: %s", exc)
        return jsonify({"error": str(exc)}), 500
    finally:
        _kronos_lock.release()


def _decision_price(cur, item: dict):
    """Price the agent acted on: the order's entry price for an opened
    trade, otherwise the closed-bar price it snapshotted while evaluating
    the signal (the latest snapshot for the symbol at or just before the
    decision)."""
    details = item.get("details")
    if isinstance(details, dict) and details.get("entry") is not None:
        try:
            return float(details["entry"])
        except (TypeError, ValueError):
            pass
    row = cur.execute(
        "SELECT price FROM snapshots WHERE symbol = ? AND price IS NOT NULL "
        "AND ts <= ? AND ts >= ? ORDER BY ts DESC LIMIT 1",
        (item["epic"], item["ts"] + 1, item["ts"] - 3600),
    ).fetchone()
    return float(row[0]) if row else None


def _attach_current_prices(decisions: list[dict]):
    """Live last price per symbol, plus the move since the decision in the
    signal's direction (positive = the market went the way the signal said)."""
    client = None
    try:
        client = get_broker()
    except Exception:
        pass
    prices = {}
    if client is not None and decisions:
        try:
            prices = _live_prices(client, [d["epic"] for d in decisions])
        except Exception:
            logger.warning("Could not price the audit trail", exc_info=True)
    for d in decisions:
        now = prices.get(base_symbol(d["epic"]))
        d["current_price"] = now
        then = d.get("decision_price")
        d["move_pct"] = None
        if now is not None and then:
            sign = -1 if d.get("pattern_direction") == "SELL" else 1
            d["move_pct"] = round(sign * (now - then) / then * 100, 2)


@app.route("/api/decisions", methods=["GET"])
def get_decisions():
    limit = _int_param(request.args, "limit", 50, 1, 500)
    symbol = request.args.get("symbol")

    try:
        conn = get_db()
        cur = conn.cursor()
        if symbol:
            cur.execute(
                "SELECT * FROM decisions WHERE epic = ? ORDER BY id DESC LIMIT ?",
                (symbol, limit),
            )
        else:
            cur.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,))
        rows = cur.fetchall()

        results = []
        for r in rows:
            item = dict(r)
            if item.get("details"):
                try:
                    item["details"] = json.loads(item["details"])
                except Exception:
                    pass
            item["decision_price"] = _decision_price(cur, item)
            item["stage"] = "manual" if item.get("pattern") == "manual" else analytics.decision_stage(item)
            results.append(item)
        conn.close()
        _attach_current_prices(results)
        return jsonify({"decisions": results})
    except Exception as exc:
        return jsonify({"decisions": [], "error": str(exc)})


@app.route("/api/snapshots", methods=["GET"])
def get_snapshots():
    limit = _int_param(request.args, "limit", 50, 1, 500)
    symbol = request.args.get("symbol")

    try:
        conn = get_db()
        cur = conn.cursor()
        if symbol:
            cur.execute(
                "SELECT * FROM snapshots WHERE symbol = ? ORDER BY id DESC LIMIT ?",
                (symbol, limit),
            )
        else:
            cur.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT ?", (limit,))
        rows = cur.fetchall()

        results = []
        for r in rows:
            item = dict(r)
            if item.get("details"):
                try:
                    item["details"] = json.loads(item["details"])
                except Exception:
                    pass
            results.append(item)
        conn.close()
        return jsonify({"snapshots": results})
    except Exception as exc:
        return jsonify({"snapshots": [], "error": str(exc)})


_broker_cache: dict = {}   # broker name -> {"ts", "data"}
_broker_cache_lock = threading.Lock()
BROKER_CACHE_SECONDS = 10  # the page polls every 5s; stay well inside moomoo's rate limits
# IG counts every request against a small shared allowance: refresh less often.
SLOW_CACHE = {"ig": {"broker": 30, "quotes": 15, "funds": 60, "ping": 120}}


def _cache_seconds(kind: str, default: float) -> float:
    try:
        return SLOW_CACHE.get(current_spec().adapter, {}).get(kind, default)
    except Exception:  # noqa: BLE001
        return default
_funds_cache: dict = {}    # broker name -> {"ts", "data"}
MIRROR_MAX_AGE = 90        # the agent publishes every 30 s


def _mirror() -> dict | None:
    """IG: what the running agent last fetched from IG (positions, orders,
    account, streamed prices), if recent - so the dashboard doesn't spend the
    request allowance it shares with the agent asking for the same again."""
    try:
        if current_spec().adapter != "ig":
            return None
        conn = get_db()
    except Exception:  # noqa: BLE001
        return None
    try:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", ("broker_mirror",)).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    if not row:
        return None
    try:
        m = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return m if time.time() - float(m.get("ts") or 0) <= MIRROR_MAX_AGE else None


FRESH_AFTER_MANUAL_SECONDS = 90   # after a manual order finishes, read the broker itself for this long
FRESH_MIN_GAP_SECONDS = 5         # moomoo allows 10 uncached position/order queries per 30 s


def _accepts_refresh(method) -> bool:
    try:
        return "refresh" in inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False


def _broker_snapshot(client, fresh: bool = False):
    """(positions, working orders) from the broker, cached briefly.

    fresh=True skips the dashboard's cache, and for brokers that keep their
    own (moomoo OpenD) asks the server directly - used just after a manual
    order, so a close or fill shows without a page reload. At most once per
    FRESH_MIN_GAP_SECONDS; in between, the cache answers as usual."""
    with _broker_cache_lock:
        now = time.time()
        cache = _broker_cache.setdefault(current_spec().name, {"ts": 0.0, "data": None, "fresh_ts": 0.0})
        fresh = fresh and now - cache.get("fresh_ts", 0.0) >= FRESH_MIN_GAP_SECONDS
        if not fresh and cache["data"] is not None and now - cache["ts"] < _cache_seconds("broker", BROKER_CACHE_SECONDS):
            return cache["data"]
        m = _mirror()
        if m is not None:
            return m.get("positions") or [], m.get("orders") or []
        if fresh and _accepts_refresh(client.get_open_positions):
            positions = client.get_open_positions(refresh=True)
            orders = (client.get_open_orders(refresh=True) if _accepts_refresh(client.get_open_orders)
                      else client.get_open_orders())
        else:
            positions = client.get_open_positions()
            orders = client.get_open_orders()
        cache.update(ts=now, data=(positions, orders))
        if fresh:
            cache["fresh_ts"] = now
        return positions, orders


def _manual_order_just_finished(conn) -> bool:
    """A manual order (from the trade bar, the chart or Positions) finished
    in the last FRESH_AFTER_MANUAL_SECONDS: the broker's cache may still show
    the position as it was."""
    try:
        row = conn.execute("SELECT MAX(done_ts) FROM manual_orders WHERE status IN ('done', 'failed')").fetchone()
    except sqlite3.Error:
        return False
    return bool(row and row[0] and time.time() - float(row[0]) < FRESH_AFTER_MANUAL_SECONDS)


_quote_cache: dict = {}    # broker name -> {base symbol: (fetched_at, price)}
_prev_close_cache: dict = {}  # broker name -> {base symbol: previous session close}
QUOTE_CACHE_SECONDS = 3


def _live_prices(client, symbols: list[str]) -> dict:
    """base symbol -> last traded price, from a quote snapshot.

    The position query returns the price the broker last stamped on the
    holding - with moomoo that's OpenD's cached account data, which can lag
    the tape by a minute or more. The Live Terminal reads the quote feed, so
    the positions table and the audit trail do too. Prices are cached per
    symbol for a few seconds, so both tables share one quote call."""
    symbols = sorted({s for s in symbols if s})
    if not symbols:
        return {}
    now = time.time()
    ttl = _cache_seconds("quotes", QUOTE_CACHE_SECONDS)
    with _broker_cache_lock:
        cache = _quote_cache.setdefault(current_spec().name, {})
        prices = {base_symbol(s): cache[base_symbol(s)][1] for s in symbols
                  if base_symbol(s) in cache and now - cache[base_symbol(s)][0] < ttl}
    stale = [s for s in symbols if base_symbol(s) not in prices]
    if not stale:
        return prices
    m = _mirror()
    if m is not None:                                   # IG: the agent's streamed prices first
        for s in list(stale):
            p = (m.get("prices") or {}).get(s)
            if p:
                prices[base_symbol(s)] = float(p)
                stale.remove(s)
        if not stale:
            return prices
    if client is None:
        return prices
    try:
        df = client.get_snapshots(stale)
        fetched, prev = {}, {}
        for _, r in df.iterrows():
            price = r.get("last_price")
            if price is not None and price == price and float(price) > 0:
                fetched[base_symbol(str(r["code"]))] = float(price)
            pc = r.get("prev_close_price")
            if pc is not None and pc == pc and float(pc) > 0:
                prev[base_symbol(str(r["code"]))] = float(pc)
    except Exception:
        logger.warning("Live quote snapshot failed - showing last known prices", exc_info=True)
        return prices
    with _broker_cache_lock:
        cache.update({k: (time.time(), v) for k, v in fetched.items()})
        _prev_close_cache.setdefault(current_spec().name, {}).update(prev)
    prices.update(fetched)
    return prices


def _apply_live_price(pos: dict, prices: dict) -> dict:
    price = prices.get(base_symbol(pos["symbol"]))
    if price is None:
        pos["price_source"] = "broker" if pos.get("current_price") is not None else None
        return pos
    pos["current_price"] = price
    pos["price_source"] = "live"
    if pos.get("avg_cost") is not None and pos.get("state") != "pending_entry":
        sign = 1 if pos["side"] == "LONG" else -1
        pos["unrealized_pnl"] = round(sign * (price - float(pos["avg_cost"])) * float(pos["quantity"]), 4)
    return pos


def _day_tz():
    """The time zone "today" is counted in: trading_day_timezone, else the market's."""
    return trading_day_timezone(load_config(), _spec_market(current_spec()))


def _market_day_start() -> float:
    """Midnight today, where today is counted in _day_tz() (epoch s)."""
    return datetime.now(_day_tz()).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _apply_today_pnl(pos: dict, prev_closes: dict, day_start: float) -> dict:
    """Today's share of a position's P&L, so the Command Center's
    "Today's P&L" doesn't count gains made on earlier days.

    - opened today (agent's record): all of it since entry
    - the broker reports today's P&L (moomoo): that, moved to the live price
    - the previous close is known: change since the previous close
    - otherwise: since entry, and labelled as such
    """
    broker_today = pos.pop("_broker_today", None)
    broker_price = pos.pop("_broker_price", None)
    unreal = pos.get("unrealized_pnl")
    pos["today_pnl"], pos["today_basis"] = None, None
    if unreal is None or pos.get("state") == "pending_entry":
        return pos
    sign = 1 if pos["side"] == "LONG" else -1
    qty = float(pos.get("quantity") or 0)
    price = pos.get("current_price")
    opened = pos.get("opened_ts")
    prev = prev_closes.get(base_symbol(pos["symbol"]))
    if opened and float(opened) >= day_start:
        pos["today_pnl"], pos["today_basis"] = unreal, "entry_today"
    elif broker_today is not None:
        adj = sign * (float(price) - float(broker_price)) * qty if price and broker_price else 0.0
        pos["today_pnl"], pos["today_basis"] = round(broker_today + adj, 4), "broker"
    elif prev and price:
        pos["today_pnl"], pos["today_basis"] = round(sign * (float(price) - prev) * qty, 4), "prev_close"
    else:
        pos["today_pnl"], pos["today_basis"] = unreal, "entry"
    return pos


def _invalidate_broker_cache():
    with _broker_cache_lock:
        for c in (_broker_cache, _quote_cache, _funds_cache):
            c.pop(current_spec().name, None)


def _account_summary(client):
    """Cash / total assets / buying power, cached like positions."""
    with _broker_cache_lock:
        now = time.time()
        cache = _funds_cache.setdefault(current_spec().name, {"ts": 0.0, "data": None})
        if cache["data"] is None or now - cache["ts"] >= _cache_seconds("funds", BROKER_CACHE_SECONDS):
            m = _mirror()
            if m is not None and m.get("account") and now - float(m.get("account_ts") or 0) <= 150:
                return m["account"]
            cache.update(ts=now, data=client.get_account_summary())
        return cache["data"]


def _agent_fields(row: dict | None) -> dict:
    if row is None:
        return {"stop": None, "target": None, "high_water": None, "trail_active": None,
                "initial_stop": None, "opened_ts": None}
    return {"stop": row["current_stop"], "target": row["target"],
            "high_water": row["high_water"], "trail_active": bool(row["trail_active"]),
            "initial_stop": row["initial_stop"], "opened_ts": row["opened_ts"]}


@app.route("/api/positions", methods=["GET"])
def get_positions():
    """What the broker actually holds and has working, merged with the
    agent's own tracking. Anything at the broker the agent doesn't manage
    is flagged - nothing is moving a stop or target for it."""
    cfg = load_config()
    base = base_symbol
    fresh = False
    try:
        conn = get_db()
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM positions WHERE status IN ('pending_entry', 'open')")]
        fresh = _manual_order_just_finished(conn)
        conn.close()
    except sqlite3.Error:
        rows = []
    agent_by_base = {base(r["symbol"]): r for r in rows}
    managed_order_ids = {
        str(r[k]) for r in rows for k in ("entry_order_id", "stop_order_id", "target_order_id") if r.get(k)
    }

    client = get_broker()
    broker_positions, broker_orders, broker_error = None, None, None
    if client is None:
        broker_error = _not_connected()
    else:
        try:
            broker_positions, broker_orders = _broker_snapshot(client, fresh=fresh)
        except Exception as exc:
            logger.exception("Broker position/order query failed")
            broker_error = str(exc)

    positions, orders = [], []
    if broker_positions is not None:
        at_broker = set()
        for p in broker_positions:
            qty = size_num(p["quantity"] or 0)          # IG sizes can be fractions of a contract
            if not qty:
                continue
            key = base(p["symbol"])
            at_broker.add(key)
            agent = agent_by_base.get(key)
            positions.append({
                "symbol": agent["symbol"] if agent else p["symbol"],
                "side": "LONG" if qty > 0 else "SHORT",
                "quantity": abs(qty),
                "avg_cost": p["average_cost"],
                "current_price": p["market_price"],
                "unrealized_pnl": p["unrealized_pnl"],
                "_broker_today": p.get("today_pnl"),
                "_broker_price": p["market_price"],
                "currency": p["currency"],
                "state": "managed" if agent and agent["status"] == "open" else "unmanaged",
                **_agent_fields(agent),
            })
        # Agent rows with no broker holding: entries still waiting to fill,
        # or an 'open' row the broker no longer shows (needs attention).
        for key, r in agent_by_base.items():
            if key in at_broker:
                continue
            positions.append({
                "symbol": r["symbol"], "side": "LONG" if r["direction"] == "BUY" else "SHORT",
                "quantity": r["quantity"], "avg_cost": r["entry_price"], "current_price": None,
                "unrealized_pnl": None, "currency": None,
                "state": "pending_entry" if r["status"] == "pending_entry" else "missing_at_broker",
                **_agent_fields(r),
            })
        for o in broker_orders:
            orders.append({**o, "managed": o["id"] in managed_order_ids})
    else:
        # Broker unreachable: show the agent's view only, clearly marked.
        for r in rows:
            positions.append({
                "symbol": r["symbol"], "side": "LONG" if r["direction"] == "BUY" else "SHORT",
                "quantity": r["quantity"], "avg_cost": r["entry_price"], "current_price": None,
                "unrealized_pnl": None, "currency": None,
                "state": r["status"] if r["status"] == "pending_entry" else "managed",
                **_agent_fields(r),
            })

    if client is not None and positions:
        prices = _live_prices(client, [p["symbol"] for p in positions])
        positions = [_apply_live_price(p, prices) for p in positions]
    with _broker_cache_lock:
        prev_closes = dict(_prev_close_cache.get(current_spec().name, {}))
    day_start = _market_day_start()
    positions = [_apply_today_pnl(p, prev_closes, day_start) for p in positions]

    return jsonify({
        "positions": positions,
        "orders": orders,
        "updated_at": time.time(),
        "manual_orders": _recent_manual_orders(),
        "default_quantity": cfg.get("default_quantity", 10),
        "broker_connected": broker_positions is not None,
        "broker_error": broker_error,
        "unmanaged": _kv(UNMANAGED_KEY) or {"positions": [], "orders": []},
        "agent_tracked": len(rows),
        "max_open_positions": cfg.get("risk", {}).get("max_open_positions", 3),
        "holdings_protected": not bool((cfg.get("unmanaged_positions") or {}).get("allow_manual_close", False)),
        "flat_by_minutes_before_close": cfg.get("risk", {}).get("flat_by_minutes_before_close"),
        "trailing_enabled": bool(cfg.get("trailing_stop", {}).get("enabled")),
    })


def _recent_manual_orders(limit: int = 8) -> list[dict]:
    try:
        conn = get_db()
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM manual_orders ORDER BY id DESC LIMIT ?", (limit,))]
        conn.close()
        return rows
    except sqlite3.Error:
        return []


MANUAL_ACTIONS = ("BUY", "SELL", "CLOSE")


@app.route("/api/manual_order", methods=["POST"])
def manual_order():
    """Queue a manual BUY / SELL (new agent-managed entry) or CLOSE for the
    selected broker's agent. The agent process executes it on its next
    cycle - it owns the broker session and the position records, so a
    manual trade gets the same bracket, trailing stop and audit trail."""
    body = request.get_json(silent=True) or {}
    symbol = str(body.get("symbol") or "").strip().upper()
    action = str(body.get("action") or "").strip().upper()
    if not symbol or len(symbol) > 32:
        return jsonify({"error": "symbol is required"}), 400
    if action not in MANUAL_ACTIONS:
        return jsonify({"error": f"action must be one of {', '.join(MANUAL_ACTIONS)}"}), 400
    quantity = None
    if action != "CLOSE":
        fractional = current_spec().adapter == "ig"     # IG sizes in contracts, e.g. 0.05
        try:
            quantity = size_num(float(body.get("quantity")))
        except (TypeError, ValueError):
            return jsonify({"error": "quantity must be a number"}), 400
        if quantity <= 0:
            return jsonify({"error": "quantity must be positive"}), 400
        if not fractional and quantity != int(quantity):
            return jsonify({"error": "quantity must be a whole number"}), 400
    spec = current_spec()
    if alerts_checked_by(spec) != "agent":
        # only a running agent places queued orders; don't leave one waiting to fire later at another price
        return jsonify({"error": f"No agent is running for {spec.label}, so nothing would place this order. "
                                 f"Start it (./start.sh agent) or switch to a broker whose agent runs - nothing was queued.",
                        "agent_running": False}), 409
    from src.audit_log import AuditLog
    audit = AuditLog(str(_db_path()))
    try:
        order_id = audit.queue_manual_order(symbol, action, quantity)
    finally:
        audit.close()
    _invalidate_broker_cache()
    logger.info("Manual %s %s x%s queued (#%s) for %s", action, symbol, quantity, order_id, current_spec().name)
    return jsonify({"ok": True, "id": order_id, "broker": current_spec().name,
                    "message": f"{action} {symbol} queued - the agent picks it up on its next cycle"})


@app.route("/api/scan_now", methods=["POST"])
def scan_now():
    """Trigger an immediate scan cycle across the agent's active symbols."""
    cfg = load_config()
    client = get_broker()
    kronos = get_kronos_agent()
    from src.audit_log import AuditLog

    if not client or not kronos:
        return jsonify({"error": "moomoo OpenD or Kronos model unavailable"}), 500
    if not _kronos_lock.acquire(blocking=False):
        return jsonify({"error": "A scan or forecast is already running"}), 429
    audit = AuditLog(str(_db_path()))
    try:
        return _scan_symbols(cfg, client, kronos, audit)
    finally:
        audit.close()
        _kronos_lock.release()


def _session_minutes_for(market):
    if str(market or "").upper() == "IG24":
        return None             # around the clock: every market has its own hours
    try:
        return cal.session_minutes(cal.exchange_for_market(market or "US"))
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- your rules (config/skills.md)

def _rules_stats(since: float) -> dict:
    """Per rule: signals it stopped (filter mode) and would have stopped
    (log mode) since `since`, from this broker's audit DB."""
    stats = {}
    try:
        conn = get_db()
        for r in conn.execute("SELECT details FROM snapshots WHERE stage = 'rules_check' AND ts >= ?", (since,)):
            try:
                d = json.loads(r["details"] or "{}")
            except ValueError:
                continue
            for h in d.get("hits") or []:
                s = stats.setdefault(h.get("rule", "?"), {"stopped": 0, "would_stop": 0})
                s["stopped" if d.get("mode") == "filter" else "would_stop"] += 1
        conn.close()
    except sqlite3.Error:
        logger.warning("Rules stats unavailable", exc_info=True)
    return stats


def _rules_payload(cfg: dict, text: str | None = None) -> dict:
    s = rules_gate.settings(cfg)
    path, example = rules_gate.rules_path(cfg)
    if text is None:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
    parsed, problems = rules_gate.parse(text)
    own = Path(s["file"]) if Path(s["file"]).is_absolute() else ROOT_DIR / s["file"]
    return {"enabled": bool(s["enabled"]), "mode": s["mode"], "file": str(own.relative_to(ROOT_DIR)) if own.is_relative_to(ROOT_DIR) else str(own),
            "using_example": example, "text": text, "rules": [r.summary() for r in parsed], "problems": problems,
            "metrics": [{"name": k, "kind": v[0], "help": v[1]} for k, v in rules_gate.METRICS.items()]}


def _skill_files() -> list[dict]:
    """The .md files in config/ that can drive trading (have a settings block)."""
    from src import skill_strategy, trading_mode
    out = []
    for f in sorted((trading_mode.ROOT / "config").glob("*.md")):
        if f.name.endswith(".example.md"):
            continue
        s, problems = skill_strategy.load(f)
        if s is None and problems and problems[0].startswith("No settings block"):
            continue                     # a plain notes / rules file, not a strategy
        out.append({"file": f"config/{f.name}", "ok": s is not None,
                    "strategy": s.strategy if s else None, "problems": problems})
    return out


def _trading_mode_payload() -> dict:
    from src import skill_strategy, trading_mode
    sw = trading_mode.read()
    out = {**sw, "files": _skill_files(), "settings": None, "problems": [], "setups": [], "skill_trades": [],
           "threshold": float((load_config() or {}).get("kronos_confidence_threshold", 0.62))}
    try:
        s, problems = skill_strategy.load(trading_mode.resolve_file(sw["file"]))
        out["settings"], out["problems"] = (s.summary() if s else None), problems
    except ValueError as exc:
        out["problems"] = [str(exc)]
    try:
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT symbol, ts, price, stage, details FROM snapshots WHERE id IN ("
                "SELECT MAX(id) FROM snapshots WHERE stage IN ('skill_scan','skill_error') AND ts >= ? GROUP BY symbol)"
                " ORDER BY ts DESC LIMIT 40", (time.time() - 6 * 3600,)).fetchall()
            for r in rows:
                d = json.loads(r["details"] or "{}")
                out["setups"].append({"symbol": r["symbol"], "ts": r["ts"], "price": r["price"],
                                      "status": d.get("status") or ("error" if r["stage"] == "skill_error" else None),
                                      "reason": d.get("reason") or "; ".join(d.get("problems") or []),
                                      "entry": d.get("entry"), "stop": d.get("stop"), "target": d.get("target"),
                                      "quality": d.get("quality")})
            for r in conn.execute("SELECT key, value FROM kv WHERE key LIKE 'skill_trade:%'").fetchall():
                v = json.loads(r["value"] or "null")
                if isinstance(v, dict):
                    out["skill_trades"].append({"symbol": r["key"].split(":", 1)[1], **v})
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return out


@app.route("/api/scalp_stats")
def api_scalp_stats():
    """Today's scalping figures for the selected broker: trades, win rate,
    average R and hold time, how trades ended, and what is open now."""
    day_start = _market_day_start()
    out = {"trades": 0, "wins": 0, "losses": 0, "win_rate": None, "pnl": 0.0, "avg_win": None,
           "avg_loss": None, "avg_r": None, "avg_hold_min": None, "exits": {}, "per_hour": None,
           "open": [], "last": []}
    try:
        conn = get_db()
    except sqlite3.Error:
        return jsonify(out)
    try:
        rows = conn.execute("SELECT ts, epic, pnl, details FROM trade_results WHERE ts >= ? ORDER BY ts",
                            (day_start,)).fetchall()
        wins, losses, rs, holds = [], [], [], []
        for r in rows:
            pnl = float(r["pnl"] or 0.0)
            d = json.loads(r["details"] or "{}")
            (wins if pnl > 0 else losses).append(pnl)
            reason = str(d.get("reason") or "other").replace("_", " ")
            key = ("time stop" if reason.startswith("time stop") else "skill exit" if reason.startswith("skill") else reason)
            out["exits"][key] = out["exits"].get(key, 0) + 1
            try:
                risk = abs(float(d["entry"]) - float(d["initial_stop"])) * float(d["quantity"])
                if risk > 0:
                    rs.append(pnl / risk)
            except (KeyError, TypeError, ValueError):
                pass
            if d.get("opened_ts") and d.get("closed_ts"):
                holds.append((float(d["closed_ts"]) - float(d["opened_ts"])) / 60)
            out["last"].append({"ts": r["ts"], "symbol": r["epic"], "pnl": round(pnl, 2), "reason": reason,
                                "hold_min": round(holds[-1], 1) if d.get("opened_ts") and d.get("closed_ts") else None,
                                "r": round(rs[-1], 2) if rs and d.get("initial_stop") else None})
        n = len(rows)
        out.update(trades=n, wins=len(wins), losses=len(losses), pnl=round(sum(wins) + sum(losses), 2),
                   win_rate=round(100 * len(wins) / n, 1) if n else None,
                   avg_win=round(sum(wins) / len(wins), 2) if wins else None,
                   avg_loss=round(sum(losses) / len(losses), 2) if losses else None,
                   avg_r=round(sum(rs) / len(rs), 2) if rs else None,
                   avg_hold_min=round(sum(holds) / len(holds), 1) if holds else None)
        if n and rows:
            span = max((rows[-1]["ts"] - rows[0]["ts"]) / 3600, 1.0)
            out["per_hour"] = round(n / span, 1)
        out["last"] = out["last"][-8:][::-1]
        for p in conn.execute("SELECT symbol, direction, quantity, entry_price, current_stop, initial_stop, target, "
                              "opened_ts FROM positions WHERE status='open'").fetchall():
            out["open"].append({"symbol": p["symbol"], "direction": p["direction"], "entry": p["entry_price"],
                                "stop": p["current_stop"], "target": p["target"],
                                "age_min": round((time.time() - float(p["opened_ts"])) / 60, 1),
                                "breakeven": p["current_stop"] is not None and p["initial_stop"] is not None and
                                ((p["direction"] == "BUY" and p["current_stop"] >= p["entry_price"]) or
                                 (p["direction"] == "SELL" and p["current_stop"] <= p["entry_price"]))})
    finally:
        conn.close()
    cfg = (load_config() or {}).get("scalp") or {}
    out["max_hold_minutes"] = cfg.get("max_hold_minutes")
    out["breakeven_at_r"] = cfg.get("breakeven_at_r")
    return jsonify(out)


@app.route("/api/kronos_scorecard")
def api_kronos_scorecard():
    """How often Kronos's verdicts were right `forecast_horizon` candles
    later, for the selected broker, plus how long Kronos takes here."""
    cfg = load_config() or {}
    tf = cfg.get("timeframe", "MIN_3")
    bar = BAR_DURATION.get(tf)
    days = _int_param(request.args, "days", 30, 1, 365)
    out = {"timing": None}
    try:
        conn = get_db()
    except sqlite3.Error:
        return jsonify({**out, "error": "No audit database yet"})
    try:
        out.update(kronos_scorecard.score(
            conn, horizon=int(cfg.get("forecast_horizon", 3)),
            bar_seconds=bar.total_seconds() if bar is not None else 180.0,
            threshold=float(cfg.get("kronos_confidence_threshold", 0.62)), days=days))
        out["timeframe"] = tf
        # kronos_scalp.shadow_paths: the 'paths' confidence, recorded only - scored the same way.
        paths = kronos_scorecard.score(
            conn, horizon=out["horizon"], bar_seconds=out["bar_seconds"], threshold=out["threshold"], days=days,
            conf_key="paths_confidence")
        if paths["verdicts"]:
            paths["paths"] = ((cfg.get("kronos_scalp") or {}).get("paths") or 10)
            out["paths"] = paths
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (KRONOS_TIMING_KEY,)).fetchone()
        out["timing"] = json.loads(row[0]) if row else None
    except sqlite3.Error as exc:
        out["error"] = str(exc)
    finally:
        conn.close()
    return jsonify(out)


@app.route("/api/trading_mode", methods=["GET", "POST"])
def api_trading_mode():
    """Who decides trades: Kronos (default) or a skill file. One switch for
    every broker; the agent picks it up within a cycle, no restart."""
    from src import skill_strategy, trading_mode
    if request.method == "GET":
        return jsonify(_trading_mode_payload())
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or "").lower()
    if mode not in trading_mode.MODES:
        return jsonify({"error": "mode must be kronos, skill or skill_kronos"}), 400
    file = data.get("file") or trading_mode.read()["file"]
    if mode in trading_mode.SKILL_MODES:
        try:
            path = trading_mode.resolve_file(str(file))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        s, problems = skill_strategy.load(path)
        if s is None:
            return jsonify({"error": f"{file} can't drive trading: {'; '.join(problems)}"}), 400
    trading_mode.write(mode, str(file))
    logger.info("Trading mode set to %s (%s) from the dashboard", mode, file)
    return jsonify(_trading_mode_payload())


@app.route("/api/cpr")
def api_cpr():
    """CPR step 1 (src/cpr.py): today's Central Pivot Range per watched
    symbol, from the daily candles the agent stores, and a scorecard of how
    past sessions actually went by width class and two-day relationship.
    Read-only: nothing trades on it."""
    from src import cpr
    cfg = cpr.settings(load_config() or {})
    out = {"enabled": cfg["enabled"], "settings": cfg, "symbols": [], "scorecard": cpr.scorecard([])}
    try:
        conn = get_db()
    except sqlite3.Error:
        return jsonify({**out, "error": "No audit database yet"})
    prices = {}
    try:
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT symbol, day, open, high, low, close FROM daily_bars ORDER BY symbol, day")]
        except sqlite3.OperationalError:
            rows = []                                   # the agent hasn't created the table yet
        try:
            for r in conn.execute("SELECT symbol, price FROM snapshots WHERE id IN "
                                  "(SELECT MAX(id) FROM snapshots WHERE ts > ? GROUP BY symbol)",
                                  (time.time() - 6 * 3600,)):
                prices[r["symbol"]] = r["price"]
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()
    by_sym: dict = {}
    for r in rows:
        by_sym.setdefault(r["symbol"], []).append(r)
    every = []
    for sym, rs in by_sym.items():
        days = cpr.build_days(pd.DataFrame(rs).set_index("day"), cfg)
        if not days:
            continue
        every.extend(days)
        cur, price = days[-1], prices.get(sym)
        out["symbols"].append({
            "symbol": sym, "history_days": len(rs), "price": price,
            "location": cpr.location(price, cur) if price else None,
            "relationship_label": cpr.LABELS.get(cur["relationship"]),
            **{k: cur[k] for k in ("P", "TC", "BC", "R1", "S1", "R2", "S2", "width_pct", "width_class",
                                   "relationship", "bias", "based_on")}})
    order = {"narrow": 0, "normal": 1, "wide": 2}
    out["symbols"].sort(key=lambda s: (order.get(s["width_class"], 3), s["width_pct"]))
    out["scorecard"] = cpr.scorecard(every)
    return jsonify(out)


@app.route("/api/focus_mode", methods=["GET", "POST"])
def api_focus_mode():
    """Single-stock focus: trade only the one cleanest volume breakout
    instead of every screener pick. One switch (data/focus_mode.json) for
    every broker; the agent picks it up on its next candle, no restart."""
    from src import focus
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if not isinstance(data.get("enabled"), bool):
            return jsonify({"error": "enabled must be true or false"}), 400
        focus.write_switch(data["enabled"])
        logger.info("Single-stock focus %s from the dashboard", "on" if data["enabled"] else "off")
    sw = focus.read_switch()
    cfg = load_config()
    return jsonify({**sw, "rule": focus.settings(cfg), "timeframe": cfg.get("timeframe"),
                    "screener_on": bool((cfg.get("screener") or {}).get("enabled")),
                    "state": _kv(focus.STATE_KEY) or {}})


# ---- Options view: what NSE's option chain says (ANALYSIS ONLY) --------------
OPTIONS_OI_DB = None               # None = data/options_oi.db (tests point it elsewhere)
OPTIONS_CACHE_SECONDS = 60
_options_cache: dict = {}          # (broker, underlying, expiry) -> (ts, result)
_options_store = None


def _options_cfg(cfg: dict) -> dict:
    raw = cfg.get("options_view") or {}
    unders = [str(u).upper() for u in (raw.get("underlyings") or ["NIFTY", "BANKNIFTY"])]
    return {"enabled": bool(raw.get("enabled", False)), "broker": str(raw.get("broker") or "angel").lower(),
            "underlyings": unders, "span": max(5, min(40, int(raw.get("span") or 15)))}


def _ist_today():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _monthly_expiry(expiries, near):
    """The last expiry of the first month at least 6 days away, if it isn't `near`."""
    by_month = {}
    for d in expiries:
        by_month[(d.year, d.month)] = max(by_month.get((d.year, d.month), d), d)
    for d in sorted(by_month.values()):
        if (d - _ist_today()).days >= 6:
            return d if d != near else None
    return None


def build_options_view(client, underlying: str, expiry=None, span: int = 15) -> dict:
    from src import options_view as ov
    global _options_store
    raw = client.get_option_chain(underlying, expiry, span)
    if _options_store is None:
        _options_store = ov.OISnapshots(OPTIONS_OI_DB or (Path(__file__).resolve().parent.parent / "data" / "options_oi.db"))
    day = _ist_today().isoformat()
    ov.attach_previous_oi(_options_store, day, raw["underlying"], raw["expiry"], raw["chain"])
    notes = []
    closes = None
    try:
        daily = client.get_underlying_daily(raw["underlying"], 80)
        if daily is not None and len(daily):
            daily = daily[daily.index.normalize() < pd.Timestamp(_ist_today())] if hasattr(daily.index, "normalize") else daily
            closes = [float(c) for c in daily["close"]]
    except Exception as exc:  # noqa: BLE001
        notes.append(f"daily trend unavailable ({str(exc)[:80]})")
    term = None
    mo = _monthly_expiry(raw.get("expiries") or [], raw["expiry"])
    if mo:
        try:
            t = client.get_option_chain(raw["underlying"], mo, 1)
            atm = min(t["chain"], key=lambda r: abs(r["strike"] - t["spot"]))
            yrs = max((mo - _ist_today()).days, 0.5) / 365
            ivs = [ov.implied_vol(ov.mid_price(atm.get(k)), t["spot"], atm["strike"], yrs, k.upper())
                   for k in ("ce", "pe") if atm.get(k)]
            ivs = [v for v in ivs if v]
            term = round(sum(ivs) / len(ivs) * 100, 2) if ivs else None
        except Exception as exc:  # noqa: BLE001
            notes.append(f"monthly IV unavailable ({str(exc)[:60]})")
    out = ov.analyse(raw["chain"], raw["spot"], raw["expiry"], _ist_today(), underlying=raw["underlying"],
                     closes=closes, prev_close=raw.get("prev_close"), term_atm_iv=term)
    if not out["oi_change_ready"]:
        notes.append("OI change and buildup labels start from the next session (today's OI is kept to compare with)")
    out.update(expiries=[d.isoformat() for d in (raw.get("expiries") or [])[:10]], notes=notes, at=time.time())
    try:
        _options_store.prune()
    except Exception:  # noqa: BLE001
        pass
    return out


@app.route("/api/options_view", methods=["GET"])
def api_options_view():
    """NSE option-chain read for one underlying - PCR, OI walls, expected
    move, IV, buildup and a mood score with reasons. Analysis only: no option
    order is ever placed. options_view.enabled must be on."""
    cfg = _options_cfg(load_config())
    if not cfg["enabled"]:
        return jsonify({"enabled": False, "underlyings": cfg["underlyings"]})
    und = (request.args.get("underlying") or cfg["underlyings"][0]).strip().upper()
    if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", und):
        return jsonify({"error": "underlying must be an NSE symbol such as NIFTY or RELIANCE"}), 400
    exp = None
    if request.args.get("expiry"):
        try:
            exp = date.fromisoformat(request.args["expiry"])
        except ValueError:
            return jsonify({"error": "expiry must be YYYY-MM-DD"}), 400
    key = (cfg["broker"], und, exp)
    hit = _options_cache.get(key)
    if hit and time.time() - hit[0] < OPTIONS_CACHE_SECONDS and request.args.get("fresh") != "1":
        return jsonify({**hit[1], "enabled": True, "underlyings": cfg["underlyings"], "broker": cfg["broker"]})
    client = get_broker(cfg["broker"])
    if client is None or not hasattr(client, "get_option_chain"):
        st = _client_state(cfg["broker"]) if client is None else {}
        return jsonify({"enabled": True, "underlyings": cfg["underlyings"], "broker": cfg["broker"],
                        "error": f"{cfg['broker']} isn't connected" + (f": {st.get('error')}" if st.get("error") else "")
                        if client is None else f"{cfg['broker']} has no option chain"}), 503
    try:
        out = build_options_view(client, und, exp, cfg["span"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Options view for %s failed: %s", und, exc)
        return jsonify({"enabled": True, "underlyings": cfg["underlyings"], "broker": cfg["broker"],
                        "error": str(exc)[:200]}), 502
    _options_cache[key] = (time.time(), out)
    return jsonify({**out, "enabled": True, "underlyings": cfg["underlyings"], "broker": cfg["broker"]})


# ---- Pattern filter: trade only the patterns you pick ----------------------------
PATTERN_FILTER_PATH = None          # None = data/pattern_filter.json (tests point it elsewhere)
PATTERN_TEST_SYMBOLS = 8
PATTERN_TEST_BARS = 500
PATTERN_TEST_CACHE_SECONDS = 900
_pattern_test_cache: dict = {}      # (broker, timeframe) -> (ts, result)


def _pattern_test_frames(spec, timeframe: str) -> tuple[dict, str]:
    """Candles to test the detectors on, and where they came from. IG: the
    agent's saved candle files only (no price-history allowance used).
    Others: the last PATTERN_TEST_BARS candles of the markets the agent
    watched lately."""
    from src.brokers import ig_stream
    frames: dict = {}
    if spec.adapter == "ig":
        for f in sorted(ig_stream.CANDLE_DIR.glob(f"*__{timeframe}.csv")):
            try:
                frames[f.stem.rsplit("__", 1)[0]] = bars_to_df(pd.read_csv(f)).tail(PATTERN_TEST_BARS * 4)
            except Exception:  # noqa: BLE001
                continue
        return frames, "the candles the agent saved from IG's stream"
    client = get_broker()
    if client is None:
        return frames, "no broker connection"
    try:
        conn = get_db()
        syms = [r[0] for r in conn.execute(
            "SELECT symbol, MAX(ts) m FROM snapshots WHERE stage = 'scanning' GROUP BY symbol ORDER BY m DESC LIMIT ?",
            (PATTERN_TEST_SYMBOLS,))]
        if len(syms) < PATTERN_TEST_SYMBOLS:
            syms += [r[0] for r in conn.execute(
                "SELECT epic, MAX(ts) m FROM decisions GROUP BY epic ORDER BY m DESC LIMIT ?",
                (PATTERN_TEST_SYMBOLS,)) if r[0] not in syms]
        conn.close()
    except sqlite3.Error:
        syms = []
    for sym in syms[:PATTERN_TEST_SYMBOLS]:
        try:
            frames[sym] = drop_unclosed_bar(bars_to_df(client.get_historical_bars(sym, timeframe, PATTERN_TEST_BARS)),
                                            timeframe)
        except Exception:  # noqa: BLE001
            continue
    return frames, "recent candles of the markets the agent watched"


@app.route("/api/pattern_filter", methods=["GET", "POST"])
def api_pattern_filter():
    """Each pattern's record (follow-through 1-3 candles on, Kronos, closed
    trades) and the filter for the selected broker. POST {enabled, allowed}.
    ?test=1 also runs the detectors over stored candles (cached 15 min)."""
    from src import pattern_filter, trading_mode
    spec = current_spec()
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        allowed = data.get("allowed")
        if not isinstance(data.get("enabled"), bool) or not isinstance(allowed, list) \
                or not all(isinstance(k, str) and ":" in k and len(k) < 80 for k in allowed):
            return jsonify({"error": "expected {enabled: true/false, allowed: [\"pattern:BUY\", ...]}"}), 400
        try:
            pattern_filter.write(spec.name, data["enabled"], allowed, PATTERN_FILTER_PATH)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        logger.info("Pattern filter for %s %s from the dashboard (%d allowed)", spec.name,
                    "on" if data["enabled"] else "off", len(allowed))
    cfg = load_config()
    tf = cfg.get("timeframe", "MIN_3")
    days = _int_param(request.args, "days", 30, 1, 365)
    tested, test_info = None, None
    if request.args.get("test") == "1":
        hit = _pattern_test_cache.get((spec.name, tf))
        if hit and time.time() - hit[0] < PATTERN_TEST_CACHE_SECONDS and request.args.get("fresh") != "1":
            tested, test_info = hit[1]
        else:
            frames, source = _pattern_test_frames(spec, tf)
            tested = pattern_filter.backtest(frames)
            test_info = {"markets": len(frames), "candles": int(sum(len(f) for f in frames.values())),
                         "source": source, "at": time.time()}
            _pattern_test_cache[(spec.name, tf)] = (time.time(), (tested, test_info))
    rows, error = [], None
    try:
        conn = get_db()
        try:
            rows = pattern_filter.stats(conn, days=days, tested=tested,
                                        threshold=float(cfg.get("kronos_confidence_threshold", 0.62)))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        error = str(exc)
    sw = pattern_filter.read(spec.name, PATTERN_FILTER_PATH)
    return jsonify({**sw, "broker": spec.name, "timeframe": tf, "days": days, "rows": rows, "test": test_info,
                    "error": error, "horizons": list(pattern_filter.HORIZONS),
                    "verdict_horizon": pattern_filter.VERDICT_HORIZON,
                    "thresholds": {"min_trades": pattern_filter.MIN_TRADES, "min_samples": pattern_filter.MIN_SAMPLES,
                                   "good_pct": pattern_filter.GOOD_PCT, "weak_pct": pattern_filter.WEAK_PCT},
                    "mode": trading_mode.read()["mode"]})


@app.route("/api/rules", methods=["GET", "POST"])
def api_rules():
    """GET: your rules file, parsed, with today's counts. POST {text}: save it
    (the previous file is kept in config/backups/). Rules with errors are
    saved but skipped by the agent; the reply lists them."""
    cfg = load_config()
    if request.method == "GET":
        out = _rules_payload(cfg)
        out["today"] = _rules_stats(_market_day_start())
        out["week"] = _rules_stats(time.time() - 7 * 86400)
        return jsonify(out)
    data = request.get_json(silent=True) or {}
    text = data.get("text")
    if not isinstance(text, str):
        raise BadRequest("expected {text}")
    if len(text) > 200_000:
        return jsonify({"error": "That file is too long (200 KB max)"}), 400
    s = rules_gate.settings(cfg)
    own = Path(s["file"]) if Path(s["file"]).is_absolute() else ROOT_DIR / s["file"]
    if own.suffix.lower() != ".md" or not own.resolve().is_relative_to(ROOT_DIR.resolve()):
        return jsonify({"error": f"skills.file must be a .md file inside the project, not {s['file']}"}), 400
    try:
        own.parent.mkdir(parents=True, exist_ok=True)
        if own.exists():
            backups = ROOT_DIR / "config" / "backups"
            backups.mkdir(parents=True, exist_ok=True)
            (backups / f"{own.stem}-{datetime.now():%Y%m%d-%H%M%S}.md").write_text(own.read_text(encoding="utf-8"), encoding="utf-8")
        tmp = own.with_suffix(".md.tmp")
        tmp.write_text(text.replace("\r\n", "\n"), encoding="utf-8")
        os.replace(tmp, own)
    except OSError as exc:
        logger.exception("Saving the rules file failed")
        return jsonify({"error": str(exc)}), 500
    out = _rules_payload(cfg, text)
    bad = [r for r in out["rules"] if r["error"]]
    logger.info("Dashboard saved %s (%d rules, %d with errors)", own.name, len(out["rules"]), len(bad))
    out["message"] = (f"Saved {len(out['rules'])} rules to {out['file']}." +
                      (f" {len(bad)} {'has an error and is' if len(bad) == 1 else 'have errors and are'} skipped - see below."
                       if bad else "") +
                      ("" if out["enabled"] else " Rules are off: switch them on under Config & Risk.") +
                      " The agent picks up the change by itself.")
    return jsonify({"success": True, **out})


@app.route("/api/rules/check", methods=["GET"])
def api_rules_check():
    """Try your rules on a symbol's latest closed candle, for a buy and a sell.
    Read-only: never logs a decision or places an order."""
    cfg = load_config()
    symbol = _symbol_param(request.args)
    client = get_broker()
    if not client:
        return jsonify({"error": _not_connected()}), 500
    timeframe = _timeframe_param(request.args, cfg.get("timeframe", "HOUR_4"))
    try:
        df = drop_unclosed_bar(bars_to_df(client.get_historical_bars(symbol, timeframe, max(int(cfg.get("lookback_bars", 200)), 220))), timeframe)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Could not read candles for {symbol}: {exc}"}), 500
    if df.empty:
        return jsonify({"error": f"No closed candles for {symbol}"}), 400
    try:
        tz = market_timezone(client.market)
    except Exception:
        tz = None
    rules_list, _ = rules_gate.parse(rules_gate.rules_path(cfg)[0].read_text(encoding="utf-8")) \
        if rules_gate.rules_path(cfg)[0].exists() else ([], [])
    sigs = scan(df)
    pattern = max(sigs, key=lambda s: s.strength) if sigs else None
    out = {"symbol": symbol, "timeframe": timeframe, "candle": int(df.index[-1].timestamp()),
           "pattern": pattern.name if pattern else None}
    sm = _session_minutes_for(client.market)
    for side in ("BUY", "SELL"):
        m = rules_gate.compute_metrics(df, side, pattern.name if pattern and pattern.direction == side else None,
                                       pattern.strength if pattern and pattern.direction == side else None,
                                       timeframe, tz, sm)
        v = rules_gate.evaluate(rules_list, m, "filter")
        out[side.lower()] = {"stopped_by": v.hits, "not_checked": v.unchecked, "checked": v.checked, "metrics": m}
    return jsonify(out)


def _scan_symbols(cfg, client, kronos, audit):
    """Pattern + Kronos pass over the configured symbols. Read-only with
    respect to the broker: never places orders."""
    scanned_results = []
    timeframe = cfg["timeframe"]
    lookback = cfg["lookback_bars"]
    horizon = cfg["forecast_horizon"]
    thresh = cfg["kronos_confidence_threshold"]
    ind_cfg = indicator_gate.IndicatorConfig.from_dict(cfg.get("indicators"))
    rulebook = rules_gate.RuleBook(cfg) if rules_gate.settings(cfg)["enabled"] else None
    try:
        tz = market_timezone(client.market)
    except Exception:
        tz = None

    for item in active_symbols(cfg)["symbols"]:
        sym = item["symbol"]
        try:
            raw_bars = client.get_historical_bars(sym, timeframe, lookback)
            df = bars_to_df(raw_bars)
            if df.empty:
                continue

            last_close = float(df["close"].iloc[-1])
            audit.log_snapshot(sym, last_close, "scanning")

            signals = scan(df)
            if not signals:
                scanned_results.append({
                    "symbol": sym,
                    "stage": "scanning",
                    "price": last_close,
                    "pattern": None,
                })
                continue

            top_sig = max(signals, key=lambda s: s.strength)
            audit.log_snapshot(sym, last_close, "pattern_detected", {
                "pattern": top_sig.name, "direction": top_sig.direction, "strength": top_sig.strength,
            })

            if ind_cfg.enabled:
                verdict = indicator_gate.evaluate(df, top_sig.direction, ind_cfg, timeframe=timeframe, tz=tz)
                audit.log_snapshot(sym, last_close, "indicator_check", {
                    "passed": verdict.passed, "alignment": verdict.alignment, "reasons": verdict.reasons,
                    "skipped": verdict.skipped, "mode": ind_cfg.mode, **verdict.summary,
                })
                if not verdict.passed:
                    reason = "indicators: " + "; ".join(verdict.reasons)
                    audit.log_decision(sym, top_sig.name, top_sig.direction, top_sig.strength,
                                       None, None, None, reason, "rejected",
                                       details={"indicators": verdict.summary})
                    scanned_results.append({
                        "symbol": sym, "stage": "indicator_check", "price": last_close,
                        "pattern": top_sig.name, "direction": top_sig.direction,
                        "action": "rejected", "reason": reason,
                    })
                    continue

            if rulebook is not None:
                rv = rulebook.check(df, top_sig.direction, top_sig.name, top_sig.strength, timeframe, tz,
                                    _session_minutes_for(client.market))
                audit.log_snapshot(sym, last_close, "rules_check", {"passed": rv.passed, **rv.record()})
                if not rv.passed:
                    reason = rv.reason()
                    audit.log_decision(sym, top_sig.name, top_sig.direction, top_sig.strength,
                                       None, None, None, reason, "rejected", details={"rules": rv.record()})
                    scanned_results.append({
                        "symbol": sym, "stage": "rules_check", "price": last_close,
                        "pattern": top_sig.name, "direction": top_sig.direction,
                        "action": "rejected", "reason": reason,
                    })
                    continue

            confirmed, conf = kronos.confirm_direction(df, top_sig.direction, horizon,
                                                       bar_duration=BAR_DURATION.get(timeframe))
            audit.log_snapshot(sym, last_close, "kronos_result", {
                "confirmed": confirmed, "confidence": conf,
            })

            if not confirmed or conf < thresh:
                action = "rejected"
                audit.log_decision(
                    sym, top_sig.name, top_sig.direction, top_sig.strength,
                    confirmed, conf, None, None, action,
                )
            else:
                action = "confirmed_passed"

            scanned_results.append({
                "symbol": sym,
                "stage": "kronos_result",
                "price": last_close,
                "pattern": top_sig.name,
                "direction": top_sig.direction,
                "confidence": conf,
                "action": action,
            })
        except Exception as exc:
            scanned_results.append({"symbol": sym, "error": str(exc)})

    return jsonify({"success": True, "results": scanned_results})


def _set_top_level_scalar(text: str, key: str, value) -> str:
    """Replace `key: value` on a top-level line, keeping the file's
    comments and layout intact (yaml.dump would strip every comment)."""
    rendered = json.dumps(value)  # JSON scalars are valid YAML
    pattern = re.compile(rf"^{re.escape(key)}:[^\n#]*?(\s*#.*)?$", re.MULTILINE)
    if pattern.search(text):
        return pattern.sub(lambda m: f"{key}: {rendered}{m.group(1) or ''}", text, count=1)
    return text.rstrip("\n") + f"\n{key}: {rendered}\n"


@app.route("/api/config", methods=["GET", "POST"])
def handle_config():
    if request.method == "GET":
        return jsonify(load_config())

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequest("expected a JSON object")

    # Legacy endpoint: shared top-level keys only. The full raw file may be
    # posted back (it contains brokers:), so compare against the raw file and
    # leave per-broker settings to /api/settings.
    current = {k: v for k, v in load_raw_config().items() if k != "brokers"}
    data = {k: v for k, v in data.items() if k != "brokers"}
    readonly_changes = sorted(
        k for k, v in data.items() if k not in EDITABLE_SETTINGS and current.get(k) != v
    )
    if readonly_changes:
        return jsonify({"error": "These settings can only be changed in config/config.yaml: "
                                 + ", ".join(readonly_changes)}), 403

    updates = {k: v for k, v in data.items() if k in EDITABLE_SETTINGS and current.get(k) != v}
    for key, value in updates.items():
        if not EDITABLE_SETTINGS[key](value):
            raise BadRequest(f"invalid value for {key}: {value!r}")
    if not updates:
        return jsonify({"success": True, "message": "No changes"})

    try:
        text = CONFIG_PATH.read_text()
        for key, value in updates.items():
            text = _set_top_level_scalar(text, key, value)
        if any(yaml.safe_load(text).get(k) != v for k, v in updates.items()):
            raise RuntimeError("config rewrite did not round-trip")
        CONFIG_PATH.with_suffix(".yaml.bak").write_text(CONFIG_PATH.read_text())
        tmp = CONFIG_PATH.with_suffix(".yaml.tmp")
        tmp.write_text(text)
        os.replace(tmp, CONFIG_PATH)
    except Exception as exc:
        logger.exception("Config update failed")
        return jsonify({"error": str(exc)}), 500

    logger.info("Dashboard updated config: %s", updates)
    return jsonify({"success": True,
                    "message": "Saved. Restart the agent (main.py) for changes to take effect."})


_sentiment_cache: dict = {}            # (broker, timeframe) -> {"ts", "data"}
_sentiment_lock = threading.Lock()
_sentiment_busy: set = set()


def _sentiment_bars(client, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
    # The forming bar is kept on purpose: the meter shows the market right now.
    return bars_to_df(client.get_historical_bars(symbol, timeframe, count))


def _stored_daily(symbols: list[str], n: int) -> dict:
    """Daily candles the agent stored (daily_bars), {symbol: DataFrame}."""
    out: dict = {}
    try:
        conn = get_db()
    except sqlite3.Error:
        return out
    try:
        for sym in symbols:
            try:
                rows = conn.execute("SELECT day, open, high, low, close FROM daily_bars WHERE symbol = ? "
                                    "ORDER BY day DESC LIMIT ?", (sym, int(n))).fetchall()
            except sqlite3.OperationalError:
                return out                                 # the agent hasn't created the table yet
            if rows:
                df = pd.DataFrame([dict(r) for r in rows[::-1]])
                df.index = pd.to_datetime(df.pop("day"))
                out[sym] = df
    finally:
        conn.close()
    return out


def _compute_sentiment(spec, cfg: dict, s: dict, client) -> dict:
    tf = s["timeframe"]
    market = (client.market or _spec_market(spec)).upper()
    broker = getattr(client, "name", "") or spec.name
    intraday = tf in indicator_gate.INTRADAY_TIMEFRAMES
    stored = sentiment.uses_stored_daily(broker, s)
    marks = sentiment.benchmarks_for(market, s, broker=broker)
    daily = _stored_daily([sym for sym, _ in marks], sentiment.STORED_DAILY_BARS) if stored else {}
    results = []
    for symbol, name in marks:
        try:
            if stored:
                df = daily.get(symbol)
                if df is None:
                    raise ValueError("waiting for the agent to store its daily candles (it checks every 5 minutes)")
            else:
                df = _sentiment_bars(client, symbol, tf, int(s["lookback_bars"]))
            r = sentiment.classify(df, adx_trend=float(s["adx_trend"]), slope_min_pct=float(s["slope_min_pct"]),
                                   stable_bb_percentile=float(s["stable_bb_percentile"]), intraday=intraday)
        except Exception as exc:  # noqa: BLE001 - one bad symbol mustn't hide the others
            r = {"error": str(exc)[:160]}
        results.append({"symbol": symbol, "name": name, **r})

    breadth = None
    n = int(s.get("breadth_symbols") or 0)
    if n > 0:
        syms = [item["symbol"] for item in active_symbols(cfg)["symbols"][:n]]
        if stored:
            # Only what the agent has stored (CPR / base screen); never a
            # fresh IG request per symbol per refresh.
            frames = _stored_daily(syms, 80)
        else:
            frames = {}
            for sym in syms:
                try:
                    frames[sym] = _sentiment_bars(client, sym, tf, 80)
                except Exception:  # noqa: BLE001
                    continue
        breadth = sentiment.breadth(frames)
    return {"enabled": True, "broker": spec.name, "source": spec.label, "market": market, "timeframe": tf,
            "data_from": "daily candles the agent stores (to spare IG's weekly history allowance)" if stored else None,
            "overall": sentiment.overall(results), "benchmarks": results, "breadth": breadth,
            "updated": time.time(), "refresh_seconds": int(float(s["refresh_minutes"]) * 60)}


def _clean_num(v):
    """NaN / inf can't go into JSON - send them as null."""
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return None
    return v


# ---------------------------------------------------------------- Kronos self-learning

_ft_inventory_cache = {"ts": 0.0, "rows": []}


def _finetune_in_use(cfg: dict) -> str | None:
    """run_id of the fine-tuned model the agent is configured to use, if any."""
    name = str((cfg.get("kronos") or {}).get("model_name") or "")
    return Path(name).name if name and (Path(name) / "report.json").exists() else None


@app.route("/api/finetune", methods=["GET"])
def finetune_overview():
    from src import finetune
    from src.finetune import data as ftdata, trainer
    cfg = load_config()
    ft = finetune.settings(cfg)
    if time.time() - _ft_inventory_cache["ts"] > 60:
        _ft_inventory_cache.update(ts=time.time(), rows=ftdata.inventory())
    lookback, predict = trainer.window_sizes(cfg)
    base_model, _ = trainer.original_names(cfg)
    runs = [{k: r.get(k) for k in ("run_id", "created", "minutes", "steps", "stopped", "symbols", "symbols_by_broker",
                                   "train_windows", "signal_windows", "original", "fine_tuned", "verdict", "reason",
                                   "has_weights", "base_model", "device", "imported")}
            for r in trainer.list_runs()[:12]]
    return jsonify({
        "enabled": bool(ft["enabled"]), "train_time": ft["train_time"], "train_days": ft["train_days"],
        "max_steps": ft["max_steps"], "max_minutes": ft["max_minutes"], "min_train_windows": ft["min_train_windows"],
        "lookback": lookback, "predict": predict, "base_model": base_model, "in_use": _finetune_in_use(cfg),
        "model_name": (cfg.get("kronos") or {}).get("model_name"),
        "inventory": _ft_inventory_cache["rows"], "status": trainer.read_status(), "runs": runs,
        "shadow": _shadow_summary(ft),
    })


def _shadow_summary(ft: dict) -> dict:
    from src.finetune import shadow as ft_shadow
    name = Path(str(ft.get("shadow_model"))).name if ft.get("shadow_model") else None
    try:
        rep = ft_shadow.report(model=name)
    except Exception:  # noqa: BLE001
        logger.exception("Shadow report failed")
        rep = {"signals": 0}
    return {"model": name, "report": rep}


@app.route("/api/finetune/export", methods=["GET"])
def finetune_export():
    """The training kit for a computer with a GPU: collected candles, signal
    times, window settings, the trainer and the Kronos code; with ?model=1
    also the original Kronos model and tokenizer (for networks that block
    Hugging Face). No credentials or trade records. ?check=1 only reports
    what the export would hold."""
    import tempfile
    from src.finetune import kit
    cfg = load_config()
    with_model = request.args.get("model") == "1"
    if request.args.get("check") == "1":
        return jsonify(kit.export_check(cfg, with_model))
    tmp = tempfile.TemporaryFile()
    try:
        info = kit.build_export(cfg, tmp, include_model=with_model)
    except RuntimeError as exc:
        tmp.close()
        return jsonify({"error": str(exc)}), 409
    tmp.seek(0)
    logger.info("Dashboard exported the training kit (%s candle files, model %s MB)", info["files"], info["model_mb"])
    return send_file(tmp, mimetype="application/zip", as_attachment=True, download_name=kit.export_name())


_versions_cache = {"ts": 0.0, "key": None, "data": None}


@app.route("/api/finetune/versions", methods=["GET"])
def finetune_versions():
    """Saved model versions (GitHub Releases on your repository)."""
    from src.finetune import releases, trainer
    cfg = load_config()
    repo, token = releases.target(cfg)
    job = releases.read_job()
    out = {"configured": bool(repo and token), "repo": repo, "has_token": bool(token), "versions": [], "job": job}
    if not out["configured"]:
        return jsonify(out)
    fresh = request.args.get("refresh") == "1" or job.get("state") == "running"
    if fresh or _versions_cache["key"] != repo or time.time() - _versions_cache["ts"] > 60:
        try:
            data = releases.list_versions(releases.GitHub(repo, token))
            _versions_cache.update(ts=time.time(), key=repo, data=data, error=None)
        except releases.ReleaseError as exc:
            _versions_cache.update(ts=time.time(), key=repo, data=[], error=str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Listing saved model versions failed", exc_info=True)
            _versions_cache.update(ts=time.time(), key=repo, data=[], error=f"Could not reach GitHub: {exc}")
    local = {r["run_id"]: r["has_weights"] for r in trainer.list_runs()}
    in_use = _finetune_in_use(cfg)
    out["error"] = _versions_cache.get("error")
    out["versions"] = [{**v, "local": bool(local.get(v.get("run_id"))), "in_use": v.get("run_id") == in_use}
                       for v in (_versions_cache["data"] or [])]
    return jsonify(out)


def _finetune_release(action: str):
    from src.finetune import releases, trainer
    cfg = load_config()
    repo, token = releases.target(cfg)
    if not (repo and token):
        return jsonify({"error": "Add GITHUB_TOKEN to .env and restart the dashboard to save model versions"}), 400
    data = request.get_json(silent=True) or {}
    clear = lambda: _versions_cache.update(ts=0.0)  # noqa: E731
    try:
        gh = releases.GitHub(repo, token)
        if action == "release":
            run = next((r for r in trainer.list_runs() if r["run_id"] == str(data.get("run_id") or "")), None)
            if run is None or not run["has_weights"]:
                return jsonify({"error": "That run has no saved model"}), 404
            releases.start_job("save", gh, run_dir=Path(run["path"]), note=str(data.get("note") or ""), on_done=clear)
            msg = f"Saving {run['run_id']} to GitHub. A Kronos-base model is about 400 MB, so this takes a few minutes."
        else:
            try:
                version = int(data.get("version"))
            except (TypeError, ValueError):
                return jsonify({"error": "Which version?"}), 400
            releases.start_job("restore", gh, version=version, on_done=clear)
            msg = f"Downloading v{version} from GitHub."
    except releases.ReleaseError as exc:
        return jsonify({"error": str(exc)}), 409
    logger.info("Dashboard started model %s", action)
    return jsonify({"success": True, "message": msg})


def _finetune_import():
    import tempfile
    from src.finetune import kit
    upload = request.files.get("file")
    if upload is None:
        return jsonify({"error": "Choose the result zip the GPU trainer wrote"}), 400
    with tempfile.NamedTemporaryFile(suffix=".zip") as tmp:
        upload.save(tmp)
        tmp.flush()
        try:
            rep = kit.import_run(tmp.name)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    logger.info("Dashboard imported training run %s (%s)", rep["run_id"], rep["verdict"])
    msg = (f"Imported {rep['run_id']}. Try it with Shadow test, or choose Use this model." if rep["has_weights"]
           else f"Imported the report of {rep['run_id']} (no model in the zip: it was not better than the original).")
    return jsonify({"success": True, "run_id": rep["run_id"], "message": msg})


@app.route("/api/finetune/<action>", methods=["POST"])
def finetune_action(action):
    from src import finetune
    from src.finetune import scheduler as ft_scheduler, trainer
    if action == "import":
        return _finetune_import()
    if action in ("release", "restore"):
        return _finetune_release(action)
    if action == "collect":
        finetune.COLLECT_REQUEST.parent.mkdir(parents=True, exist_ok=True)
        finetune.COLLECT_REQUEST.write_text(str(time.time()))
        return jsonify({"success": True, "message": "Asked the running agent to save candles now. "
                                                    "Each connected broker does it within a minute."})
    if action == "train":
        try:
            pid = ft_scheduler.start_training_process()
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        logger.info("Dashboard started Kronos fine-tuning (pid %s)", pid)
        return jsonify({"success": True, "message": "Training started. Progress shows here; details in logs/finetune.log."})
    if action == "shadow":
        run_id = str((request.get_json(silent=True) or {}).get("run_id") or "")
        if run_id == "off":
            model = tok = None
        else:
            run = next((r for r in trainer.list_runs() if r["run_id"] == run_id), None)
            if run is None or not run["has_weights"]:
                return jsonify({"error": "That run has no saved model"}), 404
            model = run["path"]
            tok = run.get("tokenizer") if run.get("tokenizer_tuned") else None
        try:
            config_writer.write_config(CONFIG_PATH, config_writer.set_shadow_model(CONFIG_PATH.read_text(), model, tok))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Changing the shadow model failed")
            return jsonify({"error": str(exc)}), 400
        logger.info("Dashboard set the shadow model to %s", model)
        return jsonify({"success": True, "message": ("Shadow test set up" if model else "Shadow test stopped") +
                        " in config.yaml (backup kept). Restart the agent to apply."})
    if action == "use":
        data = request.get_json(silent=True) or {}
        run_id = str(data.get("run_id") or "")
        cfg = load_config()
        if run_id == "original":
            current = Path(str((cfg.get("kronos") or {}).get("model_name") or "")) / "report.json"
            if not current.exists():
                return jsonify({"success": True, "message": "The agent already uses the original model."})
            rep = json.loads(current.read_text())
            model, tok = rep["base_model"], rep["base_tokenizer"]
        else:
            run = next((r for r in trainer.list_runs() if r["run_id"] == run_id), None)
            if run is None or not run["has_weights"]:
                return jsonify({"error": "That run has no saved model"}), 404
            model, tok = run["path"], run.get("tokenizer") or run["base_tokenizer"]
        try:
            config_writer.write_config(CONFIG_PATH, config_writer.set_kronos_model(CONFIG_PATH.read_text(), model, tok))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Switching the Kronos model failed")
            return jsonify({"error": str(exc)}), 400
        logger.info("Dashboard switched the Kronos model to %s", model)
        return jsonify({"success": True, "message": "Saved to config.yaml (backup kept). Restart the agent to load it."})
    return jsonify({"error": "unknown action"}), 404


@app.route("/api/screener", methods=["GET"])
def get_screener_report():
    """What the agent's last screener run saw: each candidate's readings,
    its score and whether it was picked. Read-only; empty until the agent
    has run the screener."""
    cfg = load_config()
    scr = cfg.get("screener", {}) or {}
    report = _kv(SCREENER_REPORT_KEY)
    out = {"enabled": bool(scr.get("enabled")),
           "mode": str((scr.get("score") or {}).get("mode") or "disabled"),
           "report": None, "ig_stream": _kv(IG_STREAM_KEY)}
    if isinstance(report, dict):
        report["candidates"] = [{k: _clean_num(v) for k, v in c.items()}
                                for c in report.get("candidates") or [] if isinstance(c, dict)]
        report["benchmark_return_pct"] = _clean_num(report.get("benchmark_return_pct"))
        out["report"] = report
    return jsonify(out)


@app.route("/api/sentiment", methods=["GET"])
def get_sentiment():
    """Market Sentiment Meter for the current broker's market: regime of its
    benchmark ETFs (Up trend / Down trend / Sideways / Stable), a -100..100
    needle, and breadth over the agent's active symbols. Cached for
    sentiment.refresh_minutes; ?refresh=1 forces a new reading. Display only."""
    cfg = load_config()
    s = sentiment.settings(cfg)
    if not s.get("enabled", True):
        return jsonify({"enabled": False})
    spec = current_spec()
    key = (spec.name, s["timeframe"])
    force = request.args.get("refresh") == "1"
    now = time.time()
    with _sentiment_lock:
        cached = _sentiment_cache.get(key)
        fresh = cached and now - cached["ts"] < float(s["refresh_minutes"]) * 60
        if cached and (fresh and not force or key in _sentiment_busy):
            return jsonify({**cached["data"], "cached": True})
        _sentiment_busy.add(key)
    try:
        client = get_broker()
        if not client:
            body = {"enabled": True, "error": _not_connected(), "source": spec.label}
            if cached:
                body.update({**cached["data"], "stale": True, "error": _not_connected()})
            return jsonify(body)
        data = _compute_sentiment(spec, cfg, s, client)
        with _sentiment_lock:
            _sentiment_cache[key] = {"ts": time.time(), "data": data}
        return jsonify({**data, "cached": False})
    finally:
        with _sentiment_lock:
            _sentiment_busy.discard(key)


@app.route("/api/brokers", methods=["GET"])
def get_brokers():
    """Configured brokers for the switcher: enabled state, market, which
    settings each overrides, the adapter's capabilities, and what that
    broker's agent last reported (health + market phase) from its own DB."""
    raw = load_raw_config()
    try:
        specs = broker_specs(raw)
    except ValueError as exc:
        raise BadRequest(f"config.yaml brokers section: {exc}") from None
    caps = broker_registry.capabilities()
    out = []
    for spec in specs:
        health = phase = None
        if spec.db_path.exists():
            try:
                conn = sqlite3.connect(str(spec.db_path))
                for key in (BROKER_HEALTH_KEY, PHASE_KEY):
                    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                    if row:
                        if key == BROKER_HEALTH_KEY:
                            health = json.loads(row[0])
                        else:
                            phase = json.loads(row[0])
                conn.close()
            except (sqlite3.Error, ValueError):
                pass
        out.append({**spec.to_dict(), "market": spec.market or _spec_market(spec),
                    "capabilities": caps.get(spec.adapter, {}), "agent_health": health, "agent_phase": phase})
    auto = cal.auto_pick([{"name": b["name"], "market": b["market"], "enabled": b["enabled"]} for b in out])
    return jsonify({"brokers": out, "current": current_spec(raw).name,
                    "multi": sum(1 for s in specs if s.enabled) > 1, "auto": auto})


def _env_sandbox(adapter: str) -> bool | None:
    """Paper (True) or live (False) from the same .env settings the broker
    clients read - so a broker shows PAPER / LIVE without a connection."""
    env = os.environ.get
    if adapter == "moomoo":
        return env("MOOMOO_TRADING_ENV", "SIMULATE").upper() != "REAL"
    if adapter == "ig":
        return env("IG_ACC_TYPE", "DEMO").upper() != "LIVE"
    if adapter == "tiger":
        return env("TIGER_SANDBOX", "true").lower() == "true"
    if adapter in ("zerodha", "angel"):
        return False                       # no paper accounts
    return None


# ---- Price alerts + speech (src/price_alerts.py, src/speech.py) ------------------------
from src import price_alerts as _pa  # noqa: E402
from src import speech as _speech  # noqa: E402

SPEECH_SETTINGS: Path | None = None          # tests point this elsewhere
_speech_test_lock = threading.Lock()


def _alert_store(path: Path | None = None) -> "_pa.AlertStore":
    return _pa.AlertStore(path or _db_path())


def _alerts_payload(store) -> dict:
    s = _speech.read_settings(SPEECH_SETTINGS)
    try:
        positions = [{"symbol": p["symbol"], "direction": p["direction"], "stop": p["current_stop"],
                      "target": p["target"], "entry": p["entry_price"]} for p in store.positions()]
    except Exception:  # noqa: BLE001
        positions = []
    return {"alerts": store.list(), "events": store.events(0, 20), "positions": positions,
            "speech": s, "engines": _speech.available_engines(s), "engine": _speech.pick_engine(s),
            "piper": _speech.piper_status(s), "checked_by": alerts_checked_by(current_spec()),
            "broker_label": current_spec().label,
            "kinds": list(_pa.KINDS)}


# Alerts for a broker with no agent running (switched off for trading, like
# Angel used only for data, or an agent that is stopped) are checked here, by
# the dashboard, through its own data connection - so they still fire and
# speak. A broker whose agent runs is left to that agent (no double alerts).
ALERT_WATCH_SECONDS = 5.0
_alert_watch: dict = {}                    # broker name -> AlertStore
_alert_thread: threading.Thread | None = None
_alert_speaker = None


def _agent_running(path: Path, now: float) -> bool:
    try:
        conn = sqlite3.connect(str(path))
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (PHASE_KEY,)).fetchone()
        conn.close()
    except sqlite3.Error:
        return False
    ts = (json.loads(row[0]) if row else {}).get("ts")
    return bool(ts and now - float(ts) < AGENT_STALE_SECONDS)


def _spec_db(spec) -> Path:
    return Path(DB_PATH if spec.db_path == ROOT_DIR / "data" / "audit.db" else spec.db_path)


def alerts_checked_by(spec, now: float | None = None) -> str:
    return "agent" if _agent_running(_spec_db(spec), time.time() if now is None else now) else "dashboard"


def alert_watch_once(now: float | None = None, get=None) -> list[dict]:
    """One pass over brokers whose agent isn't running. Returns what fired."""
    global _alert_speaker
    now = time.time() if now is None else now
    get = get or get_broker
    fired = []
    try:
        specs = broker_specs(load_raw_config())
    except ValueError:
        return fired
    for spec in specs:
        path = _spec_db(spec)
        if not path.exists() or _agent_running(path, now):
            continue
        store = _alert_watch.get(spec.name)
        if store is None or store.path != str(path):
            store = _alert_watch[spec.name] = _pa.AlertStore(path)
        if not any(a["enabled"] for a in store.list()):
            continue
        if _alert_speaker is None:
            _alert_speaker = _speech.Speaker(SPEECH_SETTINGS)
        label = spec.label

        def fire(text, event, label=label):
            logger.info("Price alert (%s, checked by the dashboard): %s", label, text)
            _alert_speaker.say(text)
            if (load_raw_config().get("price_alerts") or {}).get("telegram", True):
                from src.telegram_bot import TelegramReporter
                TelegramReporter().send(f"🔔 <b>Price alert</b> ({html.escape(label)}): {html.escape(text)}")
        try:
            fired += _pa.PriceAlertAgent(store, lambda n=spec.name: get(n), store.positions, fire).check(now)
        except Exception:  # noqa: BLE001
            logger.exception("Price alert check for %s failed", spec.label)
    return fired


# Live ticks for symbols viewed on a broker with no agent running (Angel used
# for data only): the dashboard runs that broker's tick publisher itself, on
# its own connection, only while something is viewed there. Stopped as soon
# as that broker's agent runs (it publishes then) or nothing is viewed.
_dash_publishers: dict = {}


def dashboard_ticks_once(now: float | None = None, get=None) -> list[str]:
    from src import live_ticks
    now = time.time() if now is None else now
    get = get or get_broker
    try:
        specs = broker_specs(load_raw_config())
    except ValueError:
        return sorted(_dash_publishers)
    on = live_ticks.read_switch(LIVE_SWITCH_PATH)["enabled"]
    for spec in specs:
        viewed = live_ticks.watched(spec.name, LIVE_WATCH_PATH, now)
        pub = _dash_publishers.get(spec.name)
        want = bool(on and viewed and not _agent_running(_spec_db(spec), now))
        if want and pub is None:
            pub = live_ticks.Publisher(spec.name, lambda n=spec.name: get(n),
                                       switch_path=LIVE_SWITCH_PATH, live_dir=LIVE_DIR)
            pub.watch_path = LIVE_WATCH_PATH
            pub.symbols = []                   # only what's viewed
            pub.start()
            _dash_publishers[spec.name] = pub
            logger.info("Live ticks for %s from the dashboard (no agent running): %s", spec.label, viewed)
        elif not want and pub is not None:
            pub.stop()
            try:
                pub._off(get(spec.name))
            except Exception:  # noqa: BLE001
                logger.debug("Stopping dashboard ticks for %s failed", spec.label, exc_info=True)
            _dash_publishers.pop(spec.name, None)
    return sorted(_dash_publishers)


def start_alert_watcher():
    global _alert_thread
    if _alert_thread and _alert_thread.is_alive():
        return

    def run():
        while True:
            for job in (alert_watch_once, dashboard_ticks_once):
                try:
                    job()
                except Exception:  # noqa: BLE001
                    logger.exception("Dashboard background job %s failed", job.__name__)
            time.sleep(ALERT_WATCH_SECONDS)
    _alert_thread = threading.Thread(target=run, name="price-alerts-dashboard", daemon=True)
    _alert_thread.start()


@app.route("/api/alerts", methods=["GET"])
def get_alerts():
    store = _alert_store()
    try:
        return jsonify(_alerts_payload(store))
    finally:
        store.close()


@app.route("/api/alerts", methods=["POST"])
def add_alert():
    body = request.get_json(silent=True) or {}
    symbol = str(body.get("symbol") or "").strip().upper()
    if symbol != _pa.ALL_POSITIONS and not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-_:&]{0,63}", symbol):
        raise BadRequest("Symbol looks wrong (letters, digits, . - _ : & only)")
    store = _alert_store()
    try:
        try:
            aid = store.add(symbol, str(body.get("kind") or ""), body.get("level"),
                            body.get("cooldown_min", 15), str(body.get("note") or "")[:120])
        except (TypeError, ValueError) as exc:
            raise BadRequest(str(exc)) from None
        return jsonify({"id": aid, **_alerts_payload(store)})
    finally:
        store.close()


@app.route("/api/alerts/<int:alert_id>", methods=["POST"])
def change_alert(alert_id: int):
    action = str((request.get_json(silent=True) or {}).get("action") or "")
    store = _alert_store()
    try:
        ok = {"delete": lambda: store.delete(alert_id), "pause": lambda: store.set_enabled(alert_id, False),
              "resume": lambda: store.set_enabled(alert_id, True), "rearm": lambda: store.rearm(alert_id)
              }.get(action, lambda: None)()
        if ok is None:
            raise BadRequest("action must be delete, pause, resume or rearm")
        if not ok:
            return jsonify({"error": "No such alert"}), 404
        return jsonify(_alerts_payload(store))
    finally:
        store.close()


@app.route("/api/alerts/events", methods=["GET"])
def alert_events():
    """Alerts fired since `since_ts`, across every broker's database - the
    browser speaks these when 'Speak in this browser' is on."""
    try:
        since = float(request.args.get("since_ts") or 0)
    except ValueError:
        raise BadRequest("since_ts must be a number") from None
    out = []
    for spec in broker_specs(load_raw_config()):
        path = DB_PATH if spec.db_path == ROOT_DIR / "data" / "audit.db" else spec.db_path
        if not Path(path).exists():
            continue
        try:
            conn = sqlite3.connect(str(path))
            rows = conn.execute("SELECT id, ts, symbol, kind, price, text FROM alert_events WHERE ts > ? "
                                "ORDER BY ts LIMIT 50", (since,)).fetchall()
            conn.close()
        except sqlite3.Error:
            continue                                  # no alerts table yet
        out += [{"broker": spec.name, "label": spec.label, "id": r[0], "ts": r[1], "symbol": r[2],
                 "kind": r[3], "price": r[4], "text": r[5]} for r in rows]
    out.sort(key=lambda e: e["ts"])
    return jsonify({"events": out, "now": time.time()})


@app.route("/api/speech", methods=["POST"])
def set_speech():
    try:
        s = _speech.write_settings(request.get_json(silent=True) or {}, SPEECH_SETTINGS)
    except ValueError as exc:
        raise BadRequest(str(exc)) from None
    return jsonify({"speech": s, "engines": _speech.available_engines(s), "engine": _speech.pick_engine(s),
                    "piper": _speech.piper_status(s)})


@app.route("/api/speech/test", methods=["POST"])
def test_speech():
    """Say a test line on this computer now, with the current settings
    (even while speech is switched off, so you can try it first)."""
    s = _speech.read_settings(SPEECH_SETTINGS)
    if not _speech_test_lock.acquire(blocking=False):
        return jsonify({"ok": False, "info": "already speaking"}), 409
    try:
        ok, info = _speech.speak_now("Price alerts are working. Apple is above 245, now 245 point 3.", s)
    finally:
        _speech_test_lock.release()
    return jsonify({"ok": ok, "info": info}), (200 if ok else 400)


# ---- Zerodha daily login (same flow as kite_login.py / AiTradecall's dashboard) --------
KITE_TOKEN_FILE = ROOT_DIR / "data" / "kite_access_token"
IST_TZ = timezone(timedelta(hours=5, minutes=30))
_kite_factory = None          # tests replace this; otherwise kiteconnect.KiteConnect


def _kite_cls():
    if _kite_factory is not None:
        return _kite_factory
    try:
        from kiteconnect import KiteConnect
    except ImportError:
        raise BadRequest("The Kite SDK isn't installed: pip install kiteconnect") from None
    return KiteConnect


def _kite_status() -> dict:
    """Is a Kite token saved since this morning's expiry (~06:00 IST)?"""
    has_keys = bool(os.environ.get("KITE_API_KEY") and os.environ.get("KITE_API_SECRET"))
    saved = KITE_TOKEN_FILE.stat().st_mtime if KITE_TOKEN_FILE.exists() else None
    now = datetime.now(IST_TZ)
    cutoff = now.replace(hour=6, minute=0, second=0, microsecond=0)
    if now < cutoff:
        cutoff -= timedelta(days=1)
    fresh = bool(saved and datetime.fromtimestamp(saved, IST_TZ) >= cutoff)
    return {"keys": has_keys, "saved_at": saved, "fresh": fresh}


@app.route("/api/kite/login_url", methods=["GET"])
def kite_login_url():
    key = os.environ.get("KITE_API_KEY")
    if not key:
        raise BadRequest("KITE_API_KEY missing in .env")
    return jsonify({"url": _kite_cls()(api_key=key).login_url(), **_kite_status()})


@app.route("/api/kite/token", methods=["POST"])
def kite_token():
    """Exchange the request_token (or the whole redirect URL) for today's
    access token, save it where the agent reads it, and reconnect."""
    key, secret = os.environ.get("KITE_API_KEY"), os.environ.get("KITE_API_SECRET")
    if not key or not secret:
        raise BadRequest("Set KITE_API_KEY and KITE_API_SECRET in .env first")
    text = str((request.get_json(silent=True) or {}).get("request_token") or "").strip()
    if "request_token=" in text:
        text = parse_qs(urlparse(text).query).get("request_token", [""])[0] or \
            text.split("request_token=", 1)[1].split("&", 1)[0]
    if not re.fullmatch(r"[A-Za-z0-9]{6,64}", text or ""):
        raise BadRequest("Paste the redirect URL from Kite (it has request_token=...) or the token itself")
    try:
        session = _kite_cls()(api_key=key).generate_session(text, api_secret=secret)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        return jsonify({"error": f"Kite login failed: {msg}"
                        + (" - request tokens work once and only for a few minutes; log in again"
                           if "token" in msg.lower() else "")}), 400
    KITE_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    KITE_TOKEN_FILE.write_text(session["access_token"])
    try:
        os.chmod(KITE_TOKEN_FILE, 0o600)
    except OSError:
        pass
    with _broker_init_lock:                     # the dashboard's Zerodha client reconnects now
        for name, st in _clients.items():
            if name == "zerodha" or (st.get("client") is None and "kite" in str(st.get("error", "")).lower()):
                if st.get("client") is not None:
                    try:
                        st["client"].close()
                    except Exception:  # noqa: BLE001
                        pass
                st.update(client=None, failed_at=0.0, error="")
    who = session.get("user_name") or session.get("user_id") or ""
    logger.info("Kite access token saved from the dashboard for %s", session.get("user_id", "?"))
    return jsonify({"result": f"Kite connected{f' ({who})' if who else ''}. The agent picks the token up "
                              "on its next reconnect (about 30 s).", **_kite_status()})


from src.brokers import angel as _angel_mod  # noqa: E402
_angel_mod.CANDLE_CACHE_SECONDS = 15.0   # chart, forecast and Risk Model share one Angel candle fetch
from src import yahoo_bars as _yahoo  # noqa: E402
_angel_mod.FALLBACK_BARS = _yahoo.get_bars   # NSE charts from Yahoo when Angel refuses history (display only)
from src import openalgo_bars as _openalgo  # noqa: E402


def _openalgo_history(symbol, resolution, n):
    """Chart candles from a running OpenAlgo when .env turns it on (OPENALGO_CHART_HISTORY=true):
    it shares the Angel API key, so one caller keeps Angel's candle allowance. Display only."""
    return _openalgo.get_bars(symbol, resolution, n) if _openalgo.enabled() else None


_angel_mod.PRIMARY_BARS = _openalgo_history

AGENT_STALE_SECONDS = 600     # no market-phase heartbeat for this long = that broker's agent isn't running


def _connection_view(spec, health: dict | None, phase: dict | None, now: float) -> dict:
    """One broker's connection as AiTradecall shows it: a state for the dot,
    paper/live, and the detail behind it. The agent's own health check (in
    that broker's DB) wins while the agent runs; otherwise the dashboard's
    own client for that broker says what it can."""
    st = _clients.get(spec.name) or {}
    client = st.get("client")
    agent_seen = (phase or {}).get("ts")
    agent_up = bool(agent_seen and now - float(agent_seen) < AGENT_STALE_SECONDS)
    # paper / live: the dashboard's own client, else what the agent recorded, else .env
    sandbox = getattr(client, "sandbox", None) if client is not None else None
    if not isinstance(sandbox, bool):
        sandbox = (health or {}).get("sandbox")
    if not isinstance(sandbox, bool):
        sandbox = _env_sandbox(spec.adapter)
    if agent_up and health:
        ok = bool(health.get("ok"))
        state = "connected" if ok else ("reconnecting" if health.get("failures") else "disconnected")
        detail = None if ok else health.get("detail")
        source = "agent"
    elif client is not None:
        state, detail, source = "connected", None, "dashboard"
    elif st.get("error"):
        state, detail, source = "disconnected", st.get("error"), "dashboard"
    elif health and not health.get("ok"):
        state, detail, source = "disconnected", health.get("detail"), "agent"
    else:
        state, detail, source = "unknown", None, None
    return {"name": spec.name, "label": spec.label, "adapter": spec.adapter,
            "market": spec.market or _spec_market(spec), "data_source": spec.data_source,
            "state": state, "detail": detail, "source": source, "sandbox": sandbox,
            "failures": (health or {}).get("failures") or 0,
            "since": (health or {}).get("since") if source == "agent" else None,
            "agent_running": agent_up, "agent_seen": agent_seen,
            "phase": (phase or {}).get("phase") if agent_up else None}


@app.route("/api/broker_connections", methods=["GET"])
def get_broker_connections():
    """Connection state of every enabled broker, for the header badge and the
    Command Center card. Reads only: never opens a broker connection."""
    raw = load_raw_config()
    try:
        every = broker_specs(raw)
    except ValueError as exc:
        raise BadRequest(f"config.yaml brokers section: {exc}") from None
    # enabled brokers, plus switched-off ones the dashboard still connects to
    # (the header picker, the options card, a data_source) - so a broker that
    # is off for trading but down for data still shows
    used = {s.data_source for s in every if s.enabled and s.data_source}
    opts = (raw.get("options_view") or {})
    if opts.get("enabled"):
        used.add(str(opts.get("broker") or "angel"))
    if os.environ.get("KITE_API_KEY") and os.environ.get("KITE_API_SECRET"):
        used.add("zerodha")                 # its daily login lives on its tile
    specs = [s for s in every if s.enabled or s.name in used
             or (_clients.get(s.name) or {}).get("client") is not None or (_clients.get(s.name) or {}).get("error")]
    now = time.time()
    out = []
    for spec in specs:
        health = phase = None
        if spec.db_path.exists():
            try:
                conn = sqlite3.connect(str(spec.db_path))
                for key in (BROKER_HEALTH_KEY, PHASE_KEY):
                    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
                    if row:
                        if key == BROKER_HEALTH_KEY:
                            health = json.loads(row[0])
                        else:
                            phase = json.loads(row[0])
                conn.close()
            except (sqlite3.Error, ValueError):
                pass
        view = _connection_view(spec, health, phase, now)
        view["enabled"] = spec.enabled
        if spec.adapter == "zerodha":
            view["kite"] = _kite_status()
        out.append(view)
    off = [s.name for s in every if not s.enabled and s not in specs]
    return jsonify({"brokers": out, "current": current_spec(raw).name, "switched_off": len(off),
                    "switched_off_names": off, "ts": now})


def _get_path(cfg: dict, key: str):
    cur = cfg
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None, False
        cur = cur[part]
    return cur, True


from src.risk import open_risk_at_stops  # noqa: E402


def _profit_target_view(state: dict, risk_cfg: dict, stale: bool) -> dict:
    """The daily profit target as the agent sees it (amount, % of the
    start-of-day account value, or both - the lower applies)."""
    amount, pct = risk_cfg.get("daily_profit_target"), risk_cfg.get("daily_profit_target_pct")
    start = None if stale else state.get("start_equity")
    targets = [float(amount)] if amount else []
    if pct and start:
        targets.append(float(start) * float(pct) / 100)
    return {"profit_target": round(min(targets), 2) if targets else None,
            "profit_target_pct": pct, "profit_target_amount": amount,
            "start_equity": start, "profit_locked": False if stale else bool(state.get("profit_locked")),
            "closed_pnl_today": 0.0 if stale else round(float(state.get("daily_pnl") or 0.0), 2)}


def _symbols_today(state: dict, risk_cfg: dict) -> list[dict]:
    """Per-stock results today and whether a per-stock limit now blocks it."""
    cap, n_cap = risk_cfg.get("max_symbol_loss_per_day"), risk_cfg.get("max_losses_per_symbol_per_day")
    pnl, losses = state.get("symbol_pnl") or {}, state.get("symbol_losses") or {}
    out = []
    for sym in sorted(set(pnl) | set(losses)):
        p, n = float(pnl.get(sym) or 0.0), int(losses.get(sym) or 0)
        out.append({"symbol": sym, "pnl": round(p, 2), "losses": n,
                    "blocked": bool((cap and p <= -abs(float(cap))) or (n_cap and n >= int(n_cap)))})
    return sorted(out, key=lambda r: r["pnl"])


@app.route("/api/risk_state", methods=["GET"])
def get_risk_state():
    """Today's live risk state for the Risk Model screen: the agent's
    persisted daily P&L / halt flag / cooldowns (read-only - the agent owns
    them), its open + pending positions, and optionally a live reference
    price for drawing the trade model."""
    cfg = load_config()
    risk_cfg = cfg.get("risk", {}) or {}
    state, active = {}, []
    try:
        conn = get_db()
        row = conn.execute("SELECT value FROM kv WHERE key = 'risk_state'").fetchone()
        state = json.loads(row[0]) if row else {}
        active = [dict(r) for r in conn.execute(
            "SELECT symbol, direction, status, quantity, entry_price, current_stop FROM positions "
            "WHERE status IN ('pending_entry', 'open')")]
        conn.close()
    except (sqlite3.Error, ValueError):
        pass

    # A stale day's numbers are reset by the agent at its next check;
    # show them as zero so the gauge doesn't claim yesterday's loss.
    today = None
    try:
        today = datetime.now(market_timezone(_spec_market(current_spec()))).date().isoformat()
    except Exception:
        pass
    stale = bool(today and state.get("trading_day") and state["trading_day"] != today)
    cooldown_min = float(risk_cfg.get("min_minutes_between_trades") or 0)
    now = time.time()
    cooldowns = []
    for sym, ts in (state.get("last_trade_time") or {}).items():
        left = cooldown_min - (now - float(ts)) / 60
        if left > 0:
            cooldowns.append({"symbol": sym, "minutes_left": round(left, 1)})
    cooldowns.sort(key=lambda c: c["minutes_left"])

    reference = None
    symbol = request.args.get("symbol")
    if symbol:
        try:
            client = get_broker()
            if client is not None:
                reference = _live_prices(client, [symbol]).get(base_symbol(symbol))
        except Exception:
            logger.warning("Risk model: no reference price for %s", symbol, exc_info=True)

    return jsonify({
        "daily_pnl": 0.0 if stale else float(state.get("daily_pnl") or 0.0),
        "halted": False if stale else bool(state.get("trading_halted")),
        "trading_day": today or state.get("trading_day"),
        "open_positions": len(active),
        "open_risk": round(open_risk_at_stops(active, value_per_point=_value_per_point_fn()), 2),
        "trades_today": 0 if stale else int(state.get("trades_today") or 0),
        "positions": active,
        "cooldowns": cooldowns,
        "symbols_today": [] if stale else _symbols_today(state, risk_cfg),
        **_profit_target_view(state, risk_cfg, stale),
        "reference_price": reference,
        "symbol": symbol,
    })


# ---------------------------------------------------------------------------
# Command Center: one summary of today, and a live stream of it
# ---------------------------------------------------------------------------

CLOSE_STAGES = {"entry_cancelled": "Unfilled entry cancelled", "flat_by_cancel_entry": "Entry cancelled (flat by close)",
                "position_closed_externally": "Position closed outside the agent"}


def _decision_stage(row: dict) -> str:
    return analytics.decision_stage(row)


def _overview_data() -> dict:
    """Today at a glance for the Command Center, from the agent's own
    records (audit DB) plus the cached account summary. Cheap: no broker
    calls beyond the cached account figures."""
    cfg = load_config()
    risk_cfg = cfg.get("risk", {}) or {}
    spec = current_spec()
    market = _spec_market(spec)
    tz = market_timezone(market)
    now = time.time()
    day_tz = trading_day_timezone(cfg, market)
    day_start = datetime.now(day_tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    out = {"generated_at": now, "market": market,
           "day_starts": {"tz": str(day_tz), "ts": day_start,
                          "label": datetime.fromtimestamp(day_start, day_tz).strftime("%H:%M ") +
                          (datetime.fromtimestamp(day_start, day_tz).tzname() or str(day_tz))}}

    # session clock
    try:
        code = cal.exchange_for_market(market)
        mins = cal.session_minutes(code)
        out["session"] = {
            "exchange": code, "tz": cal.EXCHANGES[code].tz, "open": mins is not None,
            "minutes_since_open": round(mins[0], 1) if mins else None,
            "minutes_to_close": round(mins[1], 1) if mins else None,
            "length": round(mins[0] + mins[1], 1) if mins else None,
            "next_open": cal.next_open(code).isoformat() if mins is None else None,
            "no_entries_first": risk_cfg.get("no_entries_first_minutes"),
            "no_entries_last": risk_cfg.get("no_entries_last_minutes"),
            "flat_by": risk_cfg.get("flat_by_minutes_before_close"),
        }
    except Exception:
        logger.warning("Session clock unavailable", exc_info=True)
        out["session"] = None

    pipeline = {"scanned": 0, "patterns": 0, "indicators": 0, "rules": 0, "kronos": 0, "risk": 0, "opened": 0, "errors": 0}
    reasons, activity, trades, today_trades = {}, [], [], []
    state, active, manual = {}, [], []
    try:
        conn = get_db()
        pipeline["scanned"] = conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE stage = 'scanning' AND ts >= ?", (day_start,)).fetchone()[0]
        for r in conn.execute("SELECT * FROM decisions WHERE ts >= ? ORDER BY id", (day_start,)):
            d = dict(r)
            if d["pattern"] == "manual":
                continue
            pipeline["patterns"] += 1
            stage = _decision_stage(d)
            if stage == "opened":
                pipeline["opened"] += 1
            elif stage == "error":
                pipeline["errors"] += 1
            else:
                pipeline[stage] += 1
                key = (stage, (d["risk_reason"] or "").split(" (")[0][:80])
                reasons[key] = reasons.get(key, 0) + 1
        for r in conn.execute("SELECT * FROM decisions ORDER BY id DESC LIMIT 15"):
            d = dict(r)
            stage = _decision_stage(d)
            activity.append({"ts": d["ts"], "symbol": d["epic"], "kind": "manual" if d["pattern"] == "manual" else stage,
                             "text": _decision_text(d, stage)})
        for r in conn.execute("SELECT * FROM trade_results ORDER BY id DESC LIMIT 15"):
            d = dict(r)
            reason = ""
            try:
                reason = (json.loads(d["details"] or "{}") or {}).get("reason", "")
            except ValueError:
                pass
            pnl = d["pnl"] or 0.0
            activity.append({"ts": d["ts"], "symbol": d["epic"], "kind": "win" if pnl >= 0 else "loss",
                             "text": f"Closed {d['epic']}{' (' + reason.replace('_', ' ') + ')' if reason else ''}",
                             "pnl": round(pnl, 2)})
        for r in conn.execute("SELECT ts, symbol, stage FROM snapshots WHERE stage IN ({}) ORDER BY id DESC LIMIT 10"
                              .format(",".join("?" * len(CLOSE_STAGES))), tuple(CLOSE_STAGES)):
            activity.append({"ts": r["ts"], "symbol": r["symbol"], "kind": "cancel",
                             "text": f"{CLOSE_STAGES[r['stage']]}: {r['symbol']}"})
        for r in conn.execute("SELECT * FROM manual_orders ORDER BY id DESC LIMIT 5"):
            d = dict(r)
            activity.append({"ts": d["done_ts"] or d["ts"], "symbol": d["symbol"], "kind": "manual",
                             "text": f"Manual {d['action']} {d['symbol']}: {d['status']}"
                                     f"{' - ' + d['result'] if d['result'] else ''}"})
        trades = [dict(r) for r in conn.execute(
            "SELECT ts, epic, pnl, details FROM trade_results WHERE ts >= ? ORDER BY ts", (now - 30 * 86400,))]
        today_trades = analytics.closed_trades(conn, day_start)       # with quantity x entry
        row = conn.execute("SELECT value FROM kv WHERE key = 'risk_state'").fetchone()
        state = json.loads(row[0]) if row else {}
        active = [dict(r) for r in conn.execute(
            "SELECT symbol, direction, status, quantity, entry_price, current_stop FROM positions "
            "WHERE status IN ('pending_entry', 'open')")]
        conn.close()
    except (sqlite3.Error, ValueError):
        logger.warning("Overview: audit DB unavailable", exc_info=True)

    out["pipeline"] = pipeline
    out["pipeline"]["watching"] = len(_kv(ACTIVE_SYMBOLS_KEY) or [])
    out["top_reasons"] = [{"stage": k[0], "reason": k[1], "count": v}
                          for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])[:4]]
    activity.sort(key=lambda a: a["ts"] or 0, reverse=True)
    out["activity"] = activity[:20]

    # results
    pnls = [t["pnl"] or 0.0 for t in trades]
    wins, losses = [p for p in pnls if p > 0], [p for p in pnls if p <= 0]
    curve, run = [], 0.0
    for t in trades:
        run += t["pnl"] or 0.0
        curve.append(round(run, 2))
    today = [t["pnl"] or 0.0 for t in trades if t["ts"] >= day_start]
    today_list = []
    for t in trades:
        if t["ts"] < day_start:
            continue
        try:
            det = json.loads(t["details"]) if t.get("details") else {}
        except (TypeError, ValueError):
            det = {}
        reason = det.get("reason") if isinstance(det, dict) else None
        today_list.append({"ts": t["ts"], "symbol": t["epic"], "pnl": round(t["pnl"] or 0.0, 2),
                           "reason": str(reason).replace("_", " ") if reason else None})
    # money in each of today's trades (quantity x entry), matched by close time + symbol
    by_key = {(round(x["ts"], 3), x["symbol"]): x for x in today_trades}
    for item in today_list:
        x = by_key.get((round(item["ts"], 3), item["symbol"])) or {}
        item.update({"quantity": x.get("quantity"), "entry": x.get("entry"), "exit": x.get("exit"),
                     "value": x.get("value"), "pnl_pct": x.get("pnl_pct")})
    out["results"] = {
        "realized_today": round(sum(today), 2), "closed_today": len(today),
        "closed_today_list": today_list[::-1],
        "funds_today": analytics.funds(today_trades),
        "pnl_30d": round(sum(pnls), 2), "trades_30d": len(pnls), "wins_30d": len(wins), "losses_30d": len(losses),
        "win_rate_30d": round(len(wins) / len(pnls) * 100, 1) if pnls else None,
        "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if wins and losses and sum(losses) else None,
        "curve_30d": curve[-60:],
    }

    stale = bool(state.get("trading_day") and state["trading_day"] != datetime.now(tz).date().isoformat())
    out["risk"] = {
        "trades_today": 0 if stale else int(state.get("trades_today") or 0),
        "max_trades_per_day": risk_cfg.get("max_trades_per_day"),
        "open_positions": len(active), "max_open_positions": risk_cfg.get("max_open_positions"),
        "open_risk": round(open_risk_at_stops(active, value_per_point=_value_per_point_fn()), 2),
        "max_daily_loss": risk_cfg.get("max_daily_loss"),
        "halted": False if stale else bool(state.get("trading_halted")),
        **_profit_target_view(state, risk_cfg, stale),
    }

    account = None
    try:
        client = get_broker()
        if client is not None:
            account = _account_summary(client)
    except Exception:
        logger.warning("Overview: account summary unavailable", exc_info=True)
    out["account"] = account
    out["agent"] = {"phase": _kv(PHASE_KEY), "broker_health": _kv(BROKER_HEALTH_KEY)}
    return out


def _decision_text(d: dict, stage: str) -> str:
    who = f"{d['epic']} {d['pattern'] or ''} {d['pattern_direction'] or ''}".strip()
    if d["pattern"] == "manual":
        return f"Manual {d['pattern_direction']} {d['epic']} submitted"
    if stage == "opened":
        conf = f" · Kronos {d['kronos_confidence'] * 100:.0f}%" if d["kronos_confidence"] is not None else ""
        return f"Entered {who}{conf}"
    if stage == "error":
        return f"Order error on {who}"
    label = {"indicators": "Indicators", "rules": "Your rules", "kronos": "Kronos", "risk": "Risk"}[stage]
    return f"{label} rejected {who}{': ' + d['risk_reason'] if d['risk_reason'] else ''}"


@app.route("/api/trade_marks", methods=["GET"])
def get_trade_marks():
    """The agent's trades on one symbol for the chart: entries (agent and
    manual), exits with P&L, and the live position's entry / stop / target.
    `since` (epoch seconds) limits it to what the chart shows."""
    symbol = request.args.get("symbol", "")
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400
    try:
        since = float(request.args.get("since") or 0)
    except ValueError:
        since = 0.0
    key = base_symbol(symbol)
    entries, exits, position = [], [], None
    try:
        conn = get_db()
        for r in conn.execute("SELECT * FROM decisions WHERE action = 'opened' AND ts >= ? ORDER BY ts", (since,)):
            d = dict(r)
            if base_symbol(d["epic"]) != key:
                continue
            det = _json_or_empty(d["details"])
            entries.append({"ts": d["ts"], "direction": d["pattern_direction"], "manual": d["pattern"] == "manual",
                            "pattern": d["pattern"], "price": det.get("entry"), "quantity": det.get("quantity"),
                            "confidence": d["kronos_confidence"]})
        for r in conn.execute("SELECT * FROM trade_results WHERE ts >= ? ORDER BY ts", (since,)):
            d = dict(r)
            if base_symbol(d["epic"]) != key:
                continue
            det = _json_or_empty(d["details"])
            exits.append({"ts": d["ts"], "pnl": d["pnl"], "price": det.get("exit"),
                          "reason": det.get("reason"), "quantity": det.get("quantity")})
        for r in conn.execute("SELECT * FROM positions WHERE status IN ('pending_entry', 'open')"):
            d = dict(r)
            if base_symbol(d["symbol"]) == key:
                position = {k: d[k] for k in ("direction", "quantity", "entry_price", "initial_stop", "current_stop",
                                              "target", "high_water", "trail_active", "status", "opened_ts")}
                position["trail_active"] = bool(position["trail_active"])
        conn.close()
    except sqlite3.Error:
        logger.warning("Trade marks: audit DB unavailable", exc_info=True)
    return jsonify({"symbol": symbol, "entries": entries, "exits": exits, "position": position})


def _json_or_empty(text) -> dict:
    try:
        v = json.loads(text or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _since_days() -> float:
    """?days=N -> epoch seconds N days ago (0 / all = everything; today = since
    today's start, the same day the Command Center counts)."""
    raw = (request.args.get("days") or "30").strip().lower()
    if raw in ("0", "all"):
        return 0.0
    if raw == "today":
        return _market_day_start()
    try:
        days = max(1, min(3650, int(raw)))
    except ValueError:
        raise BadRequest("days must be a whole number or 'all'")
    return time.time() - days * 86400


def _market_tz() -> str:
    """Days in Performance / Decisions (calendar, daily bars) are counted like
    the Command Center's Today: in trading_day_timezone, else market time."""
    try:
        return str(_day_tz())
    except Exception:
        return "UTC"


@app.route("/api/performance", methods=["GET"])
def get_performance():
    """Closed-trade analytics for the Performance tab (equity, drawdown,
    calendar, breakdowns, R distribution, Kronos confidence vs results)."""
    since = _since_days()
    try:
        conn = get_db()
        data = analytics.performance(conn, since, _market_tz())
        conn.close()
    except sqlite3.Error as exc:
        return jsonify({"error": f"audit database unavailable: {exc}"}), 500
    data["since"] = since
    data["currency"] = load_config().get("currency")
    return jsonify(data)


@app.route("/api/decision_stats", methods=["GET"])
def get_decision_stats():
    """Signal funnel and rejection analytics for the Decisions tab."""
    since = _since_days()
    try:
        conn = get_db()
        data = analytics.decision_stats(conn, since, _market_tz())
        conn.close()
    except sqlite3.Error as exc:
        return jsonify({"error": f"audit database unavailable: {exc}"}), 500
    data["since"] = since
    return jsonify(data)


_disk_version = {"ts": 0.0, "data": None}


@app.route("/api/version", methods=["GET"])
def get_version():
    """Which code is running: this dashboard (loaded at its start), the agent
    (as recorded in the selected broker's DB when it started) and what is on
    disk now - so a git pull without a restart shows up."""
    if time.time() - _disk_version["ts"] > 60:
        _disk_version.update(ts=time.time(), data=code_version.read())
    disk = _disk_version["data"]
    agent = None
    try:
        conn = get_db()
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (code_version.AGENT_VERSION_KEY,)).fetchone()
        conn.close()
        agent = json.loads(row[0]) if row else None
    except (sqlite3.Error, ValueError):
        agent = None
    dash = code_version.RUNNING
    newer = lambda v: bool(v and v.get("commit") and disk.get("commit") and v["commit"] != disk["commit"])  # noqa: E731
    notes = []
    if newer(dash) or newer(agent):
        who = " and ".join(n for n, v in (("the dashboard", dash), ("the agent", agent)) if newer(v))
        notes.append(f"Newer code is on disk ({disk['label']}). Restart {who} to run it: ./start.sh restart")
    if disk.get("modified"):
        notes.append("This folder has local changes that aren't committed.")
    return jsonify({"dashboard": dash, "agent": agent, "on_disk": disk, "notes": notes,
                    "restart_needed": newer(dash) or newer(agent)})


RESTART_STATE = ROOT_DIR / "data" / "restart.json"
RESTART_LOG = ROOT_DIR / "logs" / "restart.log"
RESTART_TARGETS = ("agent", "all")
RESTART_MIN_GAP_SECONDS = 30
_restart_proc: dict = {"proc": None}


def _restart_allowed(cfg: dict | None = None) -> bool:
    cfg = cfg if cfg is not None else (load_config() or {})
    return bool((cfg.get("dashboard") or {}).get("allow_restart", False))


def _read_restart_state() -> dict:
    try:
        return json.loads(RESTART_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _log_tail(path: Path, lines: int = 12) -> list[str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 8192))
            return fh.read().decode("utf-8", "replace").splitlines()[-lines:]
    except OSError:
        return []


@app.route("/api/restart", methods=["GET", "POST"])
def api_restart():
    """Restart the agent (every enabled broker - one process) or the agent
    and this dashboard, by running ./start.sh restart <target> in its own
    session so it outlives the dashboard. Off unless dashboard.allow_restart.
    GET: whether it's allowed, the last request and the restart log's tail."""
    if request.method == "POST":
        if not _restart_allowed():
            return jsonify({"error": "Restarting from the dashboard is off. Turn it on in Settings -> "
                                     "Dashboard -> Allow restarting the agent from the dashboard"}), 403
        data = request.get_json(silent=True) or {}
        target = data.get("target")
        if target not in RESTART_TARGETS:
            return jsonify({"error": f"target must be one of {', '.join(RESTART_TARGETS)}"}), 400
        proc = _restart_proc.get("proc")
        if proc is not None and proc.poll() is None:
            return jsonify({"error": "A restart is already running"}), 409
        last = _read_restart_state()
        if time.time() - float(last.get("ts") or 0) < RESTART_MIN_GAP_SECONDS:
            return jsonify({"error": "The agent was restarted moments ago - give it a few seconds"}), 429
        script = ROOT_DIR / "start.sh"
        if not script.exists():
            return jsonify({"error": "start.sh not found next to the dashboard"}), 500
        RESTART_LOG.parent.mkdir(parents=True, exist_ok=True)
        RESTART_STATE.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        with open(RESTART_LOG, "a", encoding="utf-8") as log:
            log.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} restart {target} (from the dashboard) ===\n")
            log.flush()
            proc = subprocess.Popen(["bash", str(script), "restart", target], cwd=str(ROOT_DIR),
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        _restart_proc["proc"] = proc
        state = {"target": target, "ts": now, "pid": proc.pid}
        RESTART_STATE.write_text(json.dumps(state), encoding="utf-8")
        logger.warning("Restart of %s requested from the dashboard", "the agent" if target == "agent"
                       else "the agent and the dashboard")
        return jsonify({"ok": True, **state}), 202
    proc = _restart_proc.get("proc")
    running = proc is not None and proc.poll() is None
    return jsonify({"allowed": _restart_allowed(), "last": _read_restart_state() or None,
                    "running": running, "exit_code": None if proc is None or running else proc.returncode,
                    "dashboard_started": code_version.RUNNING.get("read_at"),
                    "log_tail": _log_tail(RESTART_LOG)})


@app.route("/api/overview", methods=["GET"])
def get_overview():
    return jsonify(_overview_data())


STREAM_INTERVAL_SECONDS = 2.0
STREAM_LIFETIME_SECONDS = 300      # the browser reconnects on its own


@app.route("/api/stream", methods=["GET"])
def stream():
    """Server-sent events: pushes `overview` and `positions` as soon as they
    change (checked every couple of seconds), instead of the page polling.
    Ends after a few minutes; EventSource reconnects by itself."""
    once = request.args.get("once") == "1"           # tests / debugging

    def payloads():
        yield "overview", _overview_data()
        try:
            yield "positions", get_positions().get_json()
        except Exception:
            logger.warning("Stream: positions unavailable", exc_info=True)

    @stream_with_context
    def gen():
        last, started, last_beat = {}, time.time(), time.time()
        yield "retry: 3000\n\n"
        while True:
            for name, data in payloads():
                body = json.dumps(data, default=str, separators=(",", ":"))
                if last.get(name) != body:
                    last[name] = body
                    yield f"event: {name}\ndata: {body}\n\n"
            if once:
                return
            if time.time() - last_beat > 15:
                last_beat = time.time()
                yield ": ping\n\n"
            if time.time() - started > STREAM_LIFETIME_SECONDS:
                return
            time.sleep(STREAM_INTERVAL_SECONDS)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})



# ---- Live ticks: per-second prices for the Live Terminal (display only) ----
TICK_POLL_SECONDS = 0.25
TICK_STATUS_SECONDS = 2.0
LIVE_SWITCH_PATH = None            # None = src.live_ticks defaults (tests point these elsewhere)
LIVE_DIR = None
LIVE_WATCH_PATH = None


@app.route("/api/live_ticks", methods=["GET", "POST"])
def handle_live_ticks():
    """The Live ticks switch. POST {"enabled": bool}. The agent picks it up
    within a second; with it on, it publishes each watched market's latest
    tick (IG stream, Angel WebSocket) for /api/ticks. Display only."""
    from src import live_ticks
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        if not isinstance(body.get("enabled"), bool):
            return jsonify({"error": "enabled must be true or false"}), 400
        live_ticks.write_switch(body["enabled"], LIVE_SWITCH_PATH)
    sw = live_ticks.read_switch(LIVE_SWITCH_PATH)
    sym = request.args.get("symbol")
    info = live_ticks.read_quote(sym or "", LIVE_DIR) if sym else None
    return jsonify({**sw, "symbol": sym, "info": info})


@app.route("/api/ticks", methods=["GET"])
def tick_stream():
    """Server-sent events for one symbol: `tick` {price, ts_ms, bid?, ask?}
    whenever the agent publishes a newer one, and `status` every couple of
    seconds (is the agent publishing, any note). Ends after a few minutes;
    EventSource reconnects by itself."""
    from src import live_ticks
    symbol = (request.args.get("symbol") or "").strip()
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400
    once = request.args.get("once") == "1"

    @stream_with_context
    def gen():
        started, last_at, last_status, status_at = time.time(), None, None, 0.0
        yield "retry: 2000\n\n"
        while True:
            now = time.time()
            info = live_ticks.read_quote(symbol, LIVE_DIR, now=now)
            q = info.get("quote")
            if q and q.get("at") != last_at:
                last_at = q.get("at")
                yield f"event: tick\ndata: {json.dumps({**q, 'symbol': symbol}, separators=(',', ':'))}\n\n"
            if now - status_at >= TICK_STATUS_SECONDS or once:
                status_at = now
                st = {"live": info.get("live"), "broker": info.get("broker"), "note": info.get("note"),
                      "status": info.get("status"), "has_quote": bool(q),
                      "enabled": live_ticks.read_switch(LIVE_SWITCH_PATH)["enabled"]}
                body = json.dumps(st, default=str, separators=(",", ":"))
                if body != last_status or once:
                    last_status = body
                    yield f"event: status\ndata: {body}\n\n"
                else:
                    yield ": ping\n\n"
            if once or now - started > STREAM_LIFETIME_SECONDS:
                return
            time.sleep(TICK_POLL_SECONDS)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.route("/api/ticks/watch", methods=["POST"])
def watch_ticks():
    """Ask the current broker's agent to stream ticks for a symbol it isn't
    watching (a custom symbol, or the 1-second chart). Display only; renewed
    by the page every minute while viewed, dropped a few minutes after."""
    from src import live_ticks
    sym = _symbol_param(request.get_json(silent=True) or {})
    spec = current_spec()
    syms = live_ticks.add_watch(spec.name, sym, LIVE_WATCH_PATH)
    agent = alerts_checked_by(spec) == "agent"
    return jsonify({"broker": spec.name, "watched": syms,
                    "live_ticks": live_ticks.read_switch(LIVE_SWITCH_PATH)["enabled"],
                    "agent_running": agent, "streamed_by": "agent" if agent else "dashboard"})


@app.route("/api/ticks/seconds", methods=["GET"])
def tick_seconds():
    """The last ~30 min of 1-second candles the agent built from ticks."""
    from src import live_ticks
    sym = _symbol_param(request.args)
    return jsonify({"symbol": sym, **live_ticks.read_seconds(sym, LIVE_DIR)})


def _code_defaults() -> dict:
    """Built-in defaults of sections whose settings live in the code
    (fine-tuning, skills.md rules), keyed by dotted settings path."""
    from src import finetune as _ft, rules as _rules
    out = {f"finetune.{k}": v for k, v in _ft.DEFAULTS.items()}
    out.update({f"skills.{k}": v for k, v in _rules.DEFAULTS.items()})
    from src import focus as _focus
    out.update({f"screener.focus.{k}": v for k, v in _focus.DEFAULTS.items()})
    from src import cpr as _cpr
    out.update({f"cpr.{k}": v for k, v in _cpr.DEFAULTS.items()})
    out["dashboard.allow_restart"] = False
    from src import base_breakout as _bb
    out.update({f"screener.base.{k}": v for k, v in _bb.DEFAULTS.items()})
    return out


@app.route("/api/settings", methods=["GET", "POST"])
def handle_settings():
    """Schema-driven settings form. GET: the schema plus, for the shared
    scope and every broker, the effective value of each field and whether it
    is a per-broker override. POST {scope, changes: {key: value}, reset: [key]}
    writes config.yaml (comments kept, backup made). Changes apply when the
    agent is restarted."""
    raw = load_raw_config()
    try:
        specs = broker_specs(raw)
    except ValueError as exc:
        raise BadRequest(f"config.yaml brokers section: {exc}") from None

    if request.method == "GET":
        shared = {k: v for k, v in raw.items() if k != "brokers"}
        markets = sorted({m for s in specs for m in broker_registry.capabilities()
                          .get(s.adapter, {}).get("markets", [])})
        fields = [f["key"] for sec in settings_schema() for f in sec["fields"]]
        values = {"shared": {k: _get_path(shared, k)[0] for k in fields}}
        # Settings added in later versions may be missing from an older
        # config.yaml; show the value the code actually uses instead of a blank.
        for k, v in _code_defaults().items():
            if k in values["shared"] and not _get_path(shared, k)[1]:
                values["shared"][k] = v
        overrides = {}
        broker_meta = {}
        for spec in specs:
            entry = (raw.get("brokers") or {}).get(spec.name) or {}
            vals = {k: _get_path(spec.config, k)[0] for k in fields}
            vals.update(enabled=spec.enabled, market=spec.market, label=(entry.get("label") or None),
                        data_source=(str(entry["data_source"]).lower() if entry.get("data_source") else None))
            values[spec.name] = vals
            overrides[spec.name] = sorted(k for k in fields if k not in ("enabled", "market", "label", "data_source")
                                          and _get_path(entry, k)[1])
            caps = broker_registry.capabilities().get(spec.adapter, {})
            market = _spec_market(spec)
            broker_meta[spec.name] = {"adapter": spec.adapter, "label": spec.label, "enabled": spec.enabled,
                                      "market": market, "currency": MARKET_CURRENCY.get(market),
                                      "markets": caps.get("markets", []), "status": caps.get("status")}
        return jsonify({"schema": settings_schema(markets), "values": values, "overrides": overrides,
                        "brokers": broker_meta, "broker_order": [s.name for s in specs],
                        "current": current_spec(raw).name})

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequest("expected a JSON object")
    scope = str(data.get("scope") or "shared")
    changes = data.get("changes") or {}
    resets = data.get("reset") or []
    if not isinstance(changes, dict) or not isinstance(resets, list):
        raise BadRequest("changes must be an object and reset a list")
    if not changes and not resets:
        return jsonify({"success": True, "message": "No changes"})
    try:
        text = CONFIG_PATH.read_text() if CONFIG_PATH.exists() else ""
        new_text, applied = config_writer.apply_changes(text, scope, changes, resets)
        config_writer.write_config(CONFIG_PATH, new_text)
    except config_writer.SettingsError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        logger.exception("Settings update failed")
        return jsonify({"error": str(exc)}), 500
    logger.info("Dashboard settings (%s): set %s reset %s", scope, applied, resets)
    return jsonify({"success": True, "applied": applied, "reset": resets,
                    "message": "Saved to config.yaml (backup kept). Restart the agent (main.py) to apply."})


def main():
    parser = argparse.ArgumentParser(description="Kronos Scalp Agent Web Dashboard")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Interface to bind (default: this machine only). Prefer an SSH "
                             "tunnel over binding 0.0.0.0 for remote access.")
    parser.add_argument("--port", type=int, default=5010, help="Port to listen on")
    args = parser.parse_args()

    try:
        loopback = ipaddress.ip_address(args.host).is_loopback
    except ValueError:
        loopback = args.host == "localhost"
    if not loopback:
        logger.warning(
            "Dashboard is reachable from the network on %s over plain HTTP - the login "
            "token travels unencrypted. Prefer: ssh -L %d:127.0.0.1:%d <this-host>",
            args.host, args.port, args.port,
        )

    display_host = "localhost" if loopback else args.host
    print(f"\n  Dashboard login link (keep it private):\n"
          f"  http://{display_host}:{args.port}/?token={DASHBOARD_TOKEN}\n", flush=True)
    start_alert_watcher()          # price alerts for brokers with no agent running (e.g. Angel for data)
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()

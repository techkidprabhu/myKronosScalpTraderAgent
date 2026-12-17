"""The new Live Terminal chart (openalgo-charts): its history endpoint and its vendored files."""
from pathlib import Path

import pytest

import dashboard.app as dash
from tests.test_chart_overlays import AUTH, client  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "dashboard" / "static" / "vendor" / "openalgo-charts"


def get(c, **q):
    qs = "&".join(f"{k}={v}" for k, v in q.items())
    return c.get(f"/api/chart/bars?{qs}", headers=AUTH)


def test_history_is_bars_only_in_utc_seconds(client):  # noqa: F811
    r = get(client, symbol="US.AAPL", timeframe="MIN_5", count=120)
    data = r.get_json()
    assert r.status_code == 200 and len(data["bars"]) == 120
    assert set(data["bars"][0]) == {"time", "open", "high", "low", "close", "volume"}
    times = [b["time"] for b in data["bars"]]
    assert times == sorted(times) and times[1] - times[0] == 300 and times[-1] < 2_000_000_000
    assert client.broker.requested[-1] == 120                 # no indicator warm-up for this chart
    assert data["has_more"] is True


def test_scroll_back_asks_for_one_wider_window_and_returns_older_bars(client):  # noqa: F811
    first = get(client, symbol="US.AAPL", timeframe="MIN_5", count=100).get_json()["bars"]
    oldest = first[0]["time"]
    page = get(client, symbol="US.AAPL", timeframe="MIN_5", count=100, before=oldest, have=100).get_json()
    assert client.broker.requested[-1] == 200
    assert len(page["bars"]) == 100 and page["bars"][-1]["time"] < oldest
    assert page["bars"][-1]["time"] == oldest - 300


def test_history_stops_at_the_cap(client):  # noqa: F811
    cap = dash.CHART_HISTORY_MAX
    page = get(client, symbol="US.AAPL", timeframe="MIN_5", count=500, before=1, have=cap).get_json()
    assert client.broker.requested[-1] == cap and page["has_more"] is False
    assert get(client, symbol="US.AAPL", timeframe="MIN_5", count=cap + 1).status_code == 400


def test_a_broker_refusal_is_shown_not_raised(client):  # noqa: F811
    def refuse(*a, **k):
        raise RuntimeError("Angel is refusing candle history right now")
    client.broker.get_historical_bars = refuse
    r = get(client, symbol="NSE.ITC", timeframe="MIN_5", count=50)
    assert r.status_code == 503 and "refusing" in r.get_json()["error"]


def test_the_yahoo_fallback_is_named(client, monkeypatch):  # noqa: F811
    orig = client.broker.get_historical_bars

    def yahooish(*a, **k):
        df = orig(*a, **k)
        df.attrs["source"] = "yahoo"
        return df
    client.broker.get_historical_bars = yahooish
    assert get(client, symbol="NSE.ITC", timeframe="MIN_5", count=20).get_json()["source"] == "yahoo"


@pytest.mark.parametrize("name", ["openalgo-charts.standalone.js", "openalgo-charts.draw.standalone.js",
                                  "openalgo-charts.indicators.standalone.js", "openalgo-charts.widget.standalone.js"])
def test_vendored_library_is_served(client, name):  # noqa: F811
    r = client.get(f"/static/vendor/openalgo-charts/{name}", headers=AUTH)
    assert r.status_code == 200 and len(r.data) > 100_000
    r.close()


def test_licence_and_notice_ship_with_the_library():
    assert "Apache License" in (VENDOR / "LICENSE").read_text()
    assert "OpenAlgo" in (VENDOR / "NOTICE").read_text()
    assert "openalgo-charts" in (ROOT / "THIRD_PARTY_NOTICES.md").read_text()


def test_the_new_chart_is_off_by_default():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert 'id="chart-new"' in html and 'id="chart-new" checked' not in html


def test_chart_orders_go_through_the_confirm_card_market_only():
    js = (ROOT / "dashboard" / "static" / "js" / "oac_terminal.js").read_text()
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    # every chart order path ends in ltTrade -> openManualConfirm; nothing posts an order directly
    code = "\n".join(ln for ln in js.splitlines() if not ln.strip().startswith(("*", "/*", "//")))
    assert "manual_order" not in code
    assert 'orderTypes: ["MARKET"]' in js and "modify: false" in js and "cancel: false" in js
    assert "setTimeout(() => cfg.trade(order.side), 0)" in js
    assert "trade: side => ltTrade(side, { fromChart: true })" in js     # Live Terminal
    assert "trade: side => rmTrade(side)" in js                           # Risk Model
    assert "function ltTrade(action, opts = {})" in html
    # stop and target lines can't be dragged
    assert js.count("readOnly: true") >= 3
    # the confirm card names the account
    assert "LIVE account: real money." in html and "Paper account" in html


def _post(c, bars):
    return c.post("/api/chart/patterns", json={"bars": bars}, headers=AUTH)


def bar(t, o, h, low, c):
    return {"time": t, "open": o, "high": h, "low": low, "close": c, "volume": 100}


def test_pattern_labels_from_the_charts_own_candles(client):  # noqa: F811
    t0 = 1_797_400_000
    bars = [bar(t0, 100, 101, 99, 100.5), bar(t0 + 300, 100.5, 101, 99.5, 100.2),
            bar(t0 + 600, 101, 101.2, 99.8, 100.0),            # red
            bar(t0 + 900, 99.8, 102.0, 99.7, 101.5)]           # green engulfing it
    calls = len(client.broker.requested)
    data = _post(client, bars).get_json()
    last = data["patterns"][-1]
    assert last["time"] == t0 + 900 and last["text"] == "bullish_engulfing (BUY)"
    assert last["shape"] == "arrowUp" and last["position"] == "belowBar"
    assert len(client.broker.requested) == calls                    # no broker request


def test_pattern_endpoint_input_checks(client):  # noqa: F811
    assert _post(client, []).get_json() == {"patterns": []}
    assert _post(client, [{"time": 1, "open": "x"}]).status_code == 400
    assert client.post("/api/chart/patterns", data="nope", headers=AUTH).get_json() == {"patterns": []}


def test_new_chart_and_classic_chart_label_the_same_candles(client):  # noqa: F811
    classic = client.get("/api/bars?symbol=US.AAPL&timeframe=MIN_5&limit=60&overlays=0", headers=AUTH).get_json()
    again = _post(client, classic["bars"]).get_json()["patterns"]
    assert [(p["time"], p["text"]) for p in again] == [(p["time"], p["text"]) for p in classic["patterns"]]


def test_pattern_switch_only_shows_with_the_new_chart():
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    css = (ROOT / "dashboard" / "static" / "css" / "style.css").read_text()
    assert 'class="oac-only"' in html and 'id="chart-patterns"' in html
    assert ".chart-card:not(.oac-on) .oac-only" in css


def test_overlays_from_the_charts_own_candles(client):  # noqa: F811
    classic = client.get("/api/bars?symbol=US.AAPL&timeframe=MIN_5&limit=300", headers=AUTH).get_json()
    calls = len(client.broker.requested)
    data = client.post("/api/chart/overlays", json={"bars": classic["bars"], "timeframe": "MIN_5"},
                       headers=AUTH).get_json()
    ov = data["overlays"]
    assert len(client.broker.requested) == calls                           # no broker request
    assert {ln["group"] for ln in ov["lines"]} >= {"ma"}
    assert ov["rsi"]["period"] == 14 and ov["rsi"]["data"]
    # the same values the classic chart draws for the candles both see
    c_fast = {p["time"]: p["value"] for p in next(ln for ln in classic["overlays"]["lines"] if ln["id"] == "ma_fast")["data"]}
    n_fast = {p["time"]: p["value"] for p in next(ln for ln in ov["lines"] if ln["id"] == "ma_fast")["data"]}
    common = sorted(set(c_fast) & set(n_fast))[-50:]
    assert common and all(abs(c_fast[t] - n_fast[t]) < 1e-6 for t in common)


def test_overlay_endpoint_input_checks(client):  # noqa: F811
    assert client.post("/api/chart/overlays", json={"bars": []}, headers=AUTH).get_json() == {"overlays": None}
    assert client.post("/api/chart/overlays", json={"bars": [{"time": 1}]}, headers=AUTH).status_code == 400


def test_new_chart_has_kronos_and_shares_the_verdict():
    js = (ROOT / "dashboard" / "static" / "js" / "oac_terminal.js").read_text()
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert 'id="chart-kronos"' in html and "function kronosVerdict(data)" in html
    assert "/api/forecast" in js and "kronosVerdict" in js and "/api/chart/overlays" in js


def test_new_chart_drags_in_every_direction():
    js = (ROOT / "dashboard" / "static" / "js" / "oac_terminal.js").read_text()
    assert 'setNavigationOptions({ mousePan: "both" })' in js
    assert "Promise.resolve(widget.ready).then(keepFreePan, keepFreePan)" in js


def test_page_links_carry_a_version_so_updates_load(client):  # noqa: F811
    import re
    html = client.get("/", headers=AUTH).get_data(as_text=True)
    for path in ("css/style.css", "css/chronos.css", "js/lightweight-charts.js", "js/oac_terminal.js"):
        m = re.search(rf'/static/{re.escape(path)}\?v=(\d+)"', html)
        assert m and int(m.group(1)) > 0, path
    assert dash.asset_url("js/nope.js") == "/static/js/nope.js?v=0"


def test_risk_model_uses_the_same_chart_with_draggable_levels():
    js = (ROOT / "dashboard" / "static" / "js" / "oac_terminal.js").read_text()
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    # one factory, two charts; the library loads once
    assert "function makeChart(cfg)" in js and js.count("makeChart({") == 2
    assert "window.oacTerminal = makeChart(" in js and "window.oacRiskModel = makeChart(" in js
    assert 'persist: "scalp-risk-model"' in js and 'boxId: "rm-oac"' in js
    assert js.count("let loading = null") == 1
    # the Risk Model's view, its switch and the shared Patterns / Kronos boxes
    for el in ('id="rm-oac"', 'id="rm-chart-wrap"', 'id="rm-chart-new"', 'id="rm-chart-patterns"', 'id="rm-chart-kronos"'):
        assert el in html, el
    assert '["chart-kronos", "rm-chart-kronos"]' in js and '["chart-patterns", "rm-chart-patterns"]' in js
    # levels are price lines that drag; a drag only edits the page's unsaved values
    assert "ch.addPriceLine(opts)" in html and "ch.subscribeDrag(" in html
    assert 'cursor: v.drag ? "ns-resize" : undefined' in html
    assert "rmApplyDrag(m.d * (price - m.P))" in html
    start = html.index("function rmOacDrag(")
    body = html[start:html.index("function rmDrawLiveNew(")]
    assert "fetch(" not in body and "rmSave" not in body
    # the previous-candle stop drags its buffer and R, not the % stop
    assert 'c["risk.prev_candle_buffer_pct"] = rmClamp(' in html
    assert 'c["risk.prev_candle_target_r"] = rmClamp(' in html


def test_charts_refresh_only_while_on_screen():
    js = (ROOT / "dashboard" / "static" / "js" / "oac_terminal.js").read_text()
    assert "box.offsetParent === null" in js and "document.hidden" in js
    assert "if (building) return building;" in js

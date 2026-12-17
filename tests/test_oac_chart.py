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


def test_the_new_chart_is_off_by_default_and_offers_no_order_entry():
    js = (ROOT / "dashboard" / "static" / "js" / "oac_terminal.js").read_text()
    html = (ROOT / "dashboard" / "templates" / "index.html").read_text()
    assert 'id="chart-new"' in html and 'id="chart-new" checked' not in html
    assert "onOrder" not in js.replace("no order handler", "")

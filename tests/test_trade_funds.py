"""Money in each closed trade (quantity x entry) and the funds a set of trades needed."""
import pytest

from dashboard import analytics


def t(ts, value, opened=None, pnl=0.0):
    return {"ts": ts, "opened_ts": opened, "value": value, "pnl": pnl}


def test_trade_value_is_quantity_times_entry():
    assert analytics.trade_value(245.5, 10) == 2455.0
    assert analytics.trade_value("100", -3) == 300.0          # a short's quantity sign doesn't matter
    assert analytics.trade_value(None, 10) is None
    assert analytics.trade_value(100, None) is None
    assert analytics.trade_value(100, 0) is None


def test_back_to_back_trades_reuse_the_money():
    f = analytics.funds([t(200, 1000, opened=100, pnl=10), t(400, 1500, opened=300, pnl=-5)])
    assert f["traded"] == 2500 and f["peak"] == 1500 and f["largest"] == 1500 and f["avg"] == 1250
    assert f["pnl_pct_of_peak"] == pytest.approx(5 / 1500 * 100, abs=0.01)


def test_overlapping_trades_add_up():
    f = analytics.funds([t(300, 1000, opened=100), t(400, 2000, opened=200), t(500, 500, opened=350)])
    assert f["traded"] == 3500 and f["peak"] == 3000           # first two held together


def test_one_closing_as_another_opens_does_not_double_count():
    f = analytics.funds([t(200, 1000, opened=100), t(300, 1000, opened=200)])
    assert f["peak"] == 2000                                     # same second: counted as held together (cautious)


def test_trades_without_quantity_are_left_out():
    f = analytics.funds([t(200, None, opened=100), t(300, 800, opened=250)])
    assert f["with_value"] == 1 and f["traded"] == 800 and f["peak"] == 800
    assert analytics.funds([])["peak"] == 0 and analytics.funds([])["avg"] is None


def test_closed_trades_and_performance_carry_the_money():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE decisions (id INTEGER PRIMARY KEY, ts REAL, epic TEXT, action TEXT, deal_id TEXT, details TEXT,
            pattern TEXT, pattern_direction TEXT, kronos_confidence REAL, kronos_confirmed INTEGER, risk_allowed INTEGER);
        CREATE TABLE trade_results (id INTEGER PRIMARY KEY, ts REAL, epic TEXT, deal_id TEXT, pnl REAL, details TEXT);
    """)
    conn.execute("INSERT INTO decisions (ts, epic, action, deal_id, details, pattern, pattern_direction) VALUES "
                 "(1000, 'US.AAPL', 'opened', '7', '{\"entry\": 200, \"stop\": 199, \"quantity\": 10}', 'hammer', 'BUY')")
    conn.execute("INSERT INTO trade_results (ts, epic, deal_id, pnl, details) VALUES "
                 "(1600, 'US.AAPL', '7', 15, '{\"entry\": 200.5, \"exit\": 202, \"quantity\": 10, \"reason\": \"target\"}')")
    (tr,) = analytics.closed_trades(conn, 0)
    assert tr["value"] == 2005.0 and tr["pnl_pct"] == pytest.approx(15 / 2005 * 100, abs=0.01)
    perf = analytics.performance(conn, 0, "America/New_York")
    assert perf["funds"]["traded"] == 2005.0 and perf["funds"]["peak"] == 2005.0
    assert perf["daily"][0]["traded"] == 2005.0 and perf["daily"][0]["peak"] == 2005.0
    assert "list" not in perf["daily"][0]


def test_screens_show_the_money_and_the_funds():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "dashboard" / "templates" / "index.html").read_text()
    assert "Money in trade" in html and html.count("fundsNote(") >= 3
    assert "r.funds_today" in html and "pfData.funds" in html
    assert "most in use at once" in html

"""min_move_atr: Kronos's minimum forecast move in ATRs, so one setting fits
stocks and IG forex / indices alike (a fixed 0.05% blocked every IG signal)."""
import json

import numpy as np
import pandas as pd
import pytest

from src.kronos_agent import KronosAgent, is_default, kronos_options, min_move_abs
from tests.test_kronos_scalp_options import PathPredictor
from tests.test_kronos_scalp_timing import agent, session_bars
from tests.test_orchestrator import FakeBroker, engulfing_bars, make_worker, market_open  # noqa: F401


def bars(price, rng, n=40):
    """Candles around `price` whose high-low range is `rng` (ATR ~ rng)."""
    idx = pd.date_range("2026-12-28 14:30", periods=n, freq="3min")
    c = np.full(n, float(price))
    return pd.DataFrame({"open": c, "high": c + rng / 2, "low": c - rng / 2, "close": c, "volume": 1000.0}, index=idx)


def test_option_parsed_and_not_default():
    o = kronos_options({"kronos_scalp": {"min_move_atr": 0.25}})
    assert o["min_move_atr"] == 0.25 and not is_default(o)
    assert kronos_options({"kronos_scalp": {"min_move_atr": -3}})["min_move_atr"] == 0.0
    assert kronos_options({"kronos_scalp": {"min_move_atr": 99}})["min_move_atr"] == 5.0
    assert kronos_options({})["min_move_atr"] == 0.0


def test_edge_scales_with_each_markets_own_atr():
    stock = bars(250.0, 0.50)                    # ATR 0.50 on a $250 stock: 0.2 %
    fx = bars(1.0400, 0.0004)                    # ATR 4 pips on EUR/USD: 0.04 %
    assert min_move_abs(stock, 0.25) == pytest.approx(0.125, rel=1e-3)     # 0.05 % of the price
    assert min_move_abs(fx, 0.25) == pytest.approx(0.0001, rel=1e-3)       # 1 pip, 0.01 %
    assert min_move_abs(stock, 0) == 0.0


def test_fixed_pct_blocks_fx_but_atr_edge_lets_a_real_move_count():
    last = 1.0400
    pred = [last + 0.0002, last + 0.0003, last + 0.0004]          # +2..4 pips: a solid move for 9 min
    assert KronosAgent.agreement(pred, last, "BUY", min_move_pct=0.05)[1] == 0.0     # 0.05 % = 5.2 pips: none count
    edge = min_move_abs(bars(last, 0.0004), 0.25)                                   # 1 pip
    assert KronosAgent.agreement(pred, last, "BUY", min_move=edge) == (True, 1.0)


def test_larger_of_the_two_edges_counts():
    pred = [100.04, 100.08, 100.2]
    assert KronosAgent.agreement(pred, 100, "BUY", min_move_pct=0.05, min_move=0.1)[1] == pytest.approx(1 / 3)
    assert KronosAgent.agreement(pred, 100, "BUY", min_move_pct=0.05, min_move=0.0)[1] == pytest.approx(2 / 3)


def test_confirm_many_uses_the_atr_edge_in_both_methods():
    df = session_bars()
    last = float(df["close"].iloc[-1])
    edge = min_move_abs(df, 0.5)
    assert edge > 0
    small, big = last + edge * 0.5, last + edge * 2
    p = PathPredictor([small, big, big, small])                    # half the paths clear the edge
    out = agent(p).confirm_many([(df, "BUY")], 3, method="paths", paths=4, min_move_atr=0.5)
    assert out[0] == (False, 0.5)
    out = agent(PathPredictor([small])).confirm_many([(df, "BUY")], 3, min_move_atr=0.5)
    assert out[0] == (False, 0.0)                                  # bars method: below the edge
    out = agent(PathPredictor([big])).confirm_many([(df, "BUY")], 3, min_move_atr=0.5)
    assert out[0] == (True, 1.0)


def test_worker_passes_and_records_it(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    broker.bars = engulfing_bars()
    worker, audit, _ = make_worker(tmp_path, broker, kronos_scalp={"min_move_atr": 0.25})
    worker.kronos_agent.confirm_many.return_value = [(True, 0.67)]
    worker.poll_once()
    kw = worker.kronos_agent.confirm_many.call_args.kwargs
    assert kw["min_move_atr"] == 0.25 and kw["method"] == "bars"
    worker.kronos_agent.confirm_direction.assert_not_called()
    row = audit.conn.execute("SELECT details FROM decisions").fetchone()
    assert json.loads(row[0])["min_move_atr"] == 0.25


def test_not_passed_when_off(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    broker.bars = engulfing_bars()
    worker, _, _ = make_worker(tmp_path, broker, kronos_scalp={"min_move_pct": 0.05})
    worker.kronos_agent.confirm_many.return_value = [(True, 0.67)]
    worker.poll_once()
    assert "min_move_atr" not in worker.kronos_agent.confirm_many.call_args.kwargs

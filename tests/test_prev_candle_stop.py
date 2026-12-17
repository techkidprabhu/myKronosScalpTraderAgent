"""Stop at the previous candle's low (BUY) / high (SELL), target 3x that distance."""
import pytest

from src.risk import RiskConfig, RiskManager
from tests.test_orchestrator import SYMBOL, FakeBroker, engulfing_bars, make_worker, market_open  # noqa: F401


def rm(**kw):
    base = dict(max_open_positions=3, max_stake_per_point=1000, stop_loss_points=0.5, take_profit_points=1.0,
                max_daily_loss=300.0, min_minutes_between_trades=0)
    base.update(kw)
    return RiskManager(RiskConfig(**base))


def test_levels_for_buy_and_sell():
    r = rm(stop_from_prev_candle=True)
    assert r.prev_candle_levels("BUY", 100.0, 99.0, 101.0) == (99.0, 1.0, 3.0)
    level, d, t = r.prev_candle_levels("SELL", 100.0, 99.0, 100.5)
    assert (level, d, t) == (100.5, 0.5, 1.5)


def test_buffer_and_custom_r():
    r = rm(stop_from_prev_candle=True, prev_candle_buffer_pct=0.1, prev_candle_target_r=2.0)
    level, d, t = r.prev_candle_levels("BUY", 100.0, 99.0, 101.0)
    assert level == pytest.approx(98.9) and d == pytest.approx(1.1) and t == pytest.approx(2.2)


def test_price_past_the_candle_is_a_reason_not_a_level():
    r = rm(stop_from_prev_candle=True)
    why = r.prev_candle_levels("BUY", 98.5, 99.0, 101.0)
    assert isinstance(why, str) and "low" in why and "below" in why
    assert isinstance(r.prev_candle_levels("SELL", 101.5, 99.0, 101.0), str)


def test_plan_names_the_rule_and_sizes_from_the_candle():
    r = rm(stop_from_prev_candle=True, max_loss_per_trade=30.0)
    _, d, t = r.prev_candle_levels("BUY", 100.0, 99.5, 101.0)
    plan = r.plan_entry(100.0, 10, stop_distance=d, target_distance=t, rule="prev_candle")
    assert plan.allowed and plan.quantity == 60                   # $30 / $0.50 risk per share
    assert plan.details["stop_rule"] == "prev_candle" and plan.reward_risk == pytest.approx(3.0)


def test_off_by_default():
    assert RiskConfig(max_open_positions=1, max_stake_per_point=1, stop_loss_points=1, take_profit_points=1,
                      max_daily_loss=1, min_minutes_between_trades=0).stop_from_prev_candle is False


# ---- the agent ----

def worker_with_rule(tmp_path, broker, **kw):
    broker.bars = engulfing_bars()            # signal candle: low 70.90, high 71.75, close 71.70
    worker, audit, risk = make_worker(tmp_path, broker)
    risk.config.stop_from_prev_candle = True
    for k, v in kw.items():
        setattr(risk.config, k, v)
    return worker, audit, risk


def test_pattern_entry_uses_the_signal_candles_low_and_3r(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    worker, audit, _ = worker_with_rule(tmp_path, broker)
    worker.poll_once()
    pos = audit.get_active_position(SYMBOL)
    assert pos["status"] == "pending_entry"
    assert pos["initial_stop"] == pytest.approx(70.90)
    assert pos["target"] == pytest.approx(71.70 + 3 * 0.80)


def test_after_the_fill_the_stop_stays_at_the_candle_and_target_follows_the_fill(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    worker, audit, _ = worker_with_rule(tmp_path, broker)
    worker.poll_once()
    entry_id = int(audit.get_active_position(SYMBOL)["entry_order_id"])
    broker.fill(entry_id, price=71.75)
    broker.held = 100
    worker.monitor_position()
    pos = audit.get_active_position(SYMBOL)
    assert pos["status"] == "open"
    assert pos["initial_stop"] == pytest.approx(70.90)
    assert pos["target"] == pytest.approx(71.75 + 3 * 0.85)


def test_manual_entry_uses_the_candle_or_the_usual_stop_when_past_it(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    worker, audit, _ = worker_with_rule(tmp_path, broker)
    broker.price = 71.7
    worker.manual_entry("BUY", 10)
    pos = audit.get_active_position(SYMBOL)
    assert pos["initial_stop"] == pytest.approx(70.90) and pos["target"] == pytest.approx(71.7 + 3 * 0.8)

    broker2 = FakeBroker()
    worker2, audit2, _ = worker_with_rule(tmp_path / "b", broker2) if (tmp_path / "b").mkdir() is None else (None, None, None)
    broker2.price = 70.5                       # already below the candle's low
    worker2.manual_entry("BUY", 10)
    pos2 = audit2.get_active_position(SYMBOL)
    assert pos2["initial_stop"] == pytest.approx(70.0)    # the usual 0.5-point stop

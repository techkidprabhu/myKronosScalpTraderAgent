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


# ---- the floor under a small candle's stop, and the entry-fill guard ----

def test_floor_pushes_a_tiny_candle_stop_out_to_n_atr():
    r = rm(stop_from_prev_candle=True, prev_candle_min_atr=0.5)
    # PLTR, 18 Dec: inside bar low 205.00, entry 205.10, ATR 0.81
    level, d, t = r.prev_candle_levels("BUY", 205.10, 205.00, 205.30, atr=0.81)
    assert d == pytest.approx(0.405) and level == pytest.approx(204.695) and t == pytest.approx(1.215)
    level, d, _ = r.prev_candle_levels("SELL", 205.10, 204.90, 205.20, atr=0.81)
    assert d == pytest.approx(0.405) and level == pytest.approx(205.505)
    # a candle already wide enough is used as is; no ATR = no floor
    assert r.prev_candle_levels("BUY", 205.10, 204.00, 205.30, atr=0.81)[0] == 204.00
    assert r.prev_candle_levels("BUY", 205.10, 205.00, 205.30, atr=None)[1] == pytest.approx(0.10)


def test_floor_shrinks_the_trade_size():
    r = rm(stop_from_prev_candle=True, prev_candle_min_atr=0.5, max_loss_per_trade=25.0, max_stake_per_point=10000)
    _, d, t = r.prev_candle_levels("BUY", 205.10, 205.00, 205.30, atr=0.81)
    plan = r.plan_entry(205.10, 1, stop_distance=d, target_distance=t, rule="prev_candle")
    assert plan.quantity == 61                                      # was 250 with the $0.10 stop


def test_fill_guard_off_or_within_the_limit():
    assert rm(max_loss_per_trade=25.0).fill_risk_check("BUY", 205.39, 205.00, 250) is None
    r = rm(max_loss_per_trade=25.0, max_fill_risk_multiple=1.5)
    assert r.fill_risk_check("BUY", 205.12, 205.00, 250) is None    # 30 <= 37.5


def test_fill_guard_tightens_or_exits():
    r = rm(max_loss_per_trade=25.0, max_fill_risk_multiple=1.5)
    g = r.fill_risk_check("BUY", 205.39, 205.00, 250)               # the PLTR fill: 97.50 at risk
    assert g["risk"] == pytest.approx(97.5) and g["limit"] == 37.5 and g["action"] == "tighten"
    assert g["stop"] == pytest.approx(205.24)                        # 37.50 / 250 below the fill
    g = r.fill_risk_check("SELL", 100.0, 100.5, 100)
    assert g["stop"] == pytest.approx(100.375)
    r.config.fill_risk_action = "exit"
    assert r.fill_risk_check("BUY", 205.39, 205.00, 250)["action"] == "exit"


def guarded(tmp_path, broker, **kw):
    worker, audit, risk = worker_with_rule(tmp_path, broker, max_loss_per_trade=200.0, max_fill_risk_multiple=1.5, **kw)
    worker.poll_once()
    pos = audit.get_active_position(SYMBOL)
    assert pos["status"] == "pending_entry" and pos["initial_stop"] == pytest.approx(70.90)
    return worker, audit, int(pos["entry_order_id"]), int(pos["quantity"])


def test_slipped_fill_moves_the_stop_in(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    worker, audit, entry_id, qty = guarded(tmp_path, broker)
    assert qty == 200                                                 # 200 / 0.80 = 250, in lots of 100
    broker.fill(entry_id, price=72.50)                               # 1.60 above the stop: 320 at risk, limit 300
    broker.held = qty
    worker.monitor_position()
    pos = audit.get_active_position(SYMBOL)
    assert pos["status"] == "open"
    assert pos["initial_stop"] == pytest.approx(72.50 - 300.0 / 200, abs=0.01)


def test_slipped_fill_closes_when_set_to_exit(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    worker, audit, entry_id, qty = guarded(tmp_path, broker, fill_risk_action="exit")
    broker.fill(entry_id, price=72.50)
    broker.held = qty
    worker.monitor_position()
    assert broker.held == 0
    pos = audit.get_active_position(SYMBOL)
    assert pos is None or pos["status"] in ("closing", "closed")


def test_normal_fill_is_left_alone(tmp_path, market_open):  # noqa: F811
    broker = FakeBroker()
    worker, audit, entry_id, qty = guarded(tmp_path, broker)
    broker.fill(entry_id, price=71.75)
    broker.held = qty
    worker.monitor_position()
    assert audit.get_active_position(SYMBOL)["initial_stop"] == pytest.approx(70.90)


def test_floor_is_on_by_default_and_zero_turns_it_off():
    r = rm(stop_from_prev_candle=True)                               # prev_candle_min_atr unset
    assert r.prev_candle_floor_atr() == 0.5
    # NVDA, 21 Dec: inside bar low 141.97, entry 141.98, ATR 0.2477 -> 1c stop, 2500 shares
    level, d, _ = r.prev_candle_levels("BUY", 141.98, 141.97, 142.05, atr=0.2477)
    assert d == pytest.approx(0.12385) and level == pytest.approx(141.85615)
    r.config.prev_candle_min_atr = 0
    assert r.prev_candle_floor_atr() == 0
    assert r.prev_candle_levels("BUY", 141.98, 141.97, 142.05, atr=0.2477)[1] == pytest.approx(0.01)

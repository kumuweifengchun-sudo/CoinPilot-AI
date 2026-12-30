"""固定价格路径验证指标与合约仓位边界。"""
from decimal import Decimal

from coinpilot_ai.market.indicators import calculate, IndicatorState
from coinpilot_ai.trading.risk import position_plan


def candles(closes, *, confirmed=True, bar_ms=900000):
    return [[str((i+1)*bar_ms), str(close), str(close+1), str(max(.01, close-1)), str(close), "10", "0", "0",
             "1" if confirmed else "0"] for i, close in enumerate(closes)]


def test_indicator_known_values_and_warmup():
    rows = candles([1, 2, 3, 4, 5])
    ma = calculate(rows, {"kind": "MA", "params": {"period": 3}})
    assert ma.lines["value"] == (None, None, 2, 3, 4)
    boll = calculate(rows, {"kind": "BOLL", "params": {"period": 3, "deviations": 2}})
    assert boll.lines["middle"][-1] == 4
    upper, lower = boll.lines["upper"][-1], boll.lines["lower"][-1]
    assert upper is not None and lower is not None
    assert upper > 5 > lower
    rsi = calculate(candles(range(1, 20)), {"kind": "RSI", "params": {"period": 14}})
    assert rsi.lines["value"][13] is None
    assert rsi.lines["value"][14] == 100
    assert calculate(candles([5]*40), {"kind": "MACD"}).lines["histogram"][-1] == 0


def test_indicator_gap_restarts_warmup_and_exposes_validity():
    rows = candles([1, 2, 3, 4, 5, 6])
    rows[3][0] = str(5*900000)
    rows[4][0] = str(6*900000)
    rows[5][0] = str(7*900000)
    result = calculate(rows, {"kind": "MA", "params": {"period": 3}}, bar="15m")
    assert result.lines["value"] == (None, None, 2, None, None, 5)
    assert result.valid["value"] == (False, False, True, False, False, True)
    assert result.warming["value"][3]


def test_incremental_indicator_matches_full_calculation():
    base = candles(range(1, 80))
    extended = candles(range(1, 83))
    for spec in ({"kind": "EMA", "params": {"period": 20}},
                 {"kind": "MA", "params": {"period": 20}},
                 {"kind": "BOLL", "params": {"period": 20, "deviations": 2}},
                 {"kind": "VWAP"},
                 {"kind": "STOCHASTIC", "params": {"period": 14, "smooth": 3}}):
        import pytest
        state = IndicatorState(spec, bar="15m")
        state.update(base, 0)
        incremental = state.update(extended, len(base))
        expected = calculate(extended, spec, bar="15m")
        for name in expected.lines:
            assert list(incremental.lines[name]) == pytest.approx(expected.lines[name])


def test_risk_rounds_down_to_lot_and_rejects_wrong_stop():
    spec = {"instId": "BTC-USDT-SWAP", "ctType": "linear", "settleCcy": "USDT",
            "ctVal": "0.01", "ctValCcy": "BTC", "lotSz": "0.1", "minSz": "0.1"}
    plan = position_plan(equity="10000", risk_percent="1", entry="67200", stop="66500",
                         target="68950", direction="long", spec=spec)
    assert plan["contracts"] == Decimal("14.2")
    assert plan["planned_loss"] == Decimal("99.4")
    assert plan["notional"] == Decimal("9542.40")
    assert plan["risk_reward"] == Decimal("2.5")
    try:
        position_plan(equity="10000", risk_percent="1", entry="67200", stop="68000",
                      direction="long", spec=spec)
    except ValueError:
        pass
    else:
        raise AssertionError("做多止损必须低于入场价")



def test_all_indicator_states_match_full_with_gaps_corrections_and_rollover():
    import random
    import pytest
    from coinpilot_ai.market.indicators import IndicatorState, KINDS
    randomizer = random.Random(29)
    data = candles([randomizer.uniform(20, 100) for _ in range(150)])
    for i in range(55, len(data)):
        data[i][0] = str(int(data[i][0])+900000)
    for kind in KINDS:
        spec = {"kind": kind}
        state = IndicatorState(spec, bar="15m")
        for size in (1, 15, 30, 54, 55, 56, 60, 110, 150):
            state.update(data[:size], len(state.times))
            expected = calculate(data[:size], spec, bar="15m")
            assert tuple(state.times) == expected.times
            for name, values in expected.lines.items():
                assert state.lines[name] == pytest.approx(values, rel=1e-12, abs=1e-12)
            modified = [row[:] for row in data[:size]]
            modified[-1][4] = str(float(modified[-1][4])+.5)
            modified[-1][8] = "0"
            state.update(modified, size-1)
            expected = calculate(modified, spec, bar="15m")
            assert tuple(state.confirmed) == expected.confirmed
            for name, values in expected.lines.items():
                assert state.lines[name] == pytest.approx(values, rel=1e-12, abs=1e-12)
            state.update(data[:size], size-1)
        # 保留完整历史种子，滚出前缀后无需重新预热。
        state.update(data[40:], 109, dropped=40)
        expected = calculate(data, spec, bar="15m")
        for name, values in expected.lines.items():
            assert state.lines[name] == pytest.approx(values[40:], rel=1e-12, abs=1e-12)


def test_recursive_updates_reuse_buffers_and_process_only_changed_tail():
    from coinpilot_ai.market.indicators import IndicatorState
    data = candles(range(1, 1002))
    for kind in IndicatorState.RECURSIVE:
        state = IndicatorState({"kind": kind}, bar="15m")
        state.update(data[:-1], 0)
        buffers = state.times, state.confirmed, dict(state.lines)
        before = state.processed_rows
        state.update(data, len(data)-1)
        assert state.processed_rows-before == 1
        assert state.times is buffers[0] and state.confirmed is buffers[1]
        assert all(state.lines[key] is value for key, value in buffers[2].items())

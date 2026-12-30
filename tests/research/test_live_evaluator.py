"""验证 LiveStrategyEvaluator 与 run_backtest 100% 逐笔同源，以及缺口/未收盘保护。"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
import math
import pytest

from coinpilot_ai.indicators.catalog import IndicatorCatalog
from coinpilot_ai.indicators.script.compiler import compile_source
from coinpilot_ai.market.buffer import CandleRow
from coinpilot_ai.market.intervals import floor_time, shift
from coinpilot_ai.research.backtest import TradeRecord, run_backtest
from coinpilot_ai.research.evaluator import (
    CandleGapError,
    LivePosition,
    LiveStrategyEvaluator,
    StrategyVersion,
)
from coinpilot_ai.research.strategy_presets import BUILTIN_STRATEGIES, StrategyPreset, preset_strategy
from coinpilot_ai.trading.matching import execution_fee, execution_price, protective_exit
from coinpilot_ai.trading.models import number


SPEC: dict[str, object] = {
    "instId": "BTC-USDT-SWAP",
    "state": "live",
    "ctType": "linear",
    "settleCcy": "USDT",
    "ctVal": "0.01",
    "ctMult": "1",
    "ctValCcy": "BTC",
    "lotSz": "1",
    "minSz": "1",
    "tickSz": "0.1",
}


def make_wave_candles(count: int, bar: str = "4H", start: int = 1_704_067_200) -> list[CandleRow]:
    ts = floor_time(start, bar)
    rows: list[CandleRow] = []
    price = 30000.0
    for i in range(count):
        macro = 260.0 * math.sin(i / 95.0)
        swing = 180.0 * math.sin(i / 17.0) + 90.0 * math.cos(i / 7.0)
        opened = price
        closed = max(5000.0, opened + macro + swing)
        spread = 220.0 + 140.0 * abs(math.sin(i / 11.0))
        high = max(opened, closed) + spread
        low = max(1000.0, min(opened, closed) - spread)
        rows.append((ts, round(opened, 2), round(high, 2), round(low, 2), round(closed, 2), 120.0, 1.2, 50000.0, 1))
        ts = shift(ts, bar)
        price = closed
    return rows


def simulate_live_evaluator(
    rows: list[CandleRow],
    strategy: Mapping[str, object],
    spec: Mapping[str, object],
    *,
    initial: Decimal = Decimal("10000"),
    fee_rate: Decimal = Decimal("0.0005"),
    slippage_bps: Decimal = Decimal("2"),
    catalog: IndicatorCatalog | None = None,
) -> tuple[list[TradeRecord], Decimal, LivePosition | None]:
    evaluator = (
        LiveStrategyEvaluator(instance_id="inst-test-1", instrument="BTC-USDT-SWAP", strategy=strategy, catalog=catalog)
        if catalog is not None
        else LiveStrategyEvaluator(instance_id="inst-test-1", instrument="BTC-USDT-SWAP", strategy=strategy)
    )
    unit = number(spec["ctVal"], positive=True) * number(spec.get("ctMult") or "1", positive=True)
    equity = initial
    position: LivePosition | None = None
    trades: list[TradeRecord] = []

    def close_pos(pos: LivePosition, exit_time: int, raw_exit: Decimal, order_kind: str, cause: str, ambiguous: bool) -> None:
        nonlocal equity, position
        sign = Decimal(1) if pos.direction == "long" else Decimal(-1)
        exit_side = "sell" if pos.direction == "long" else "buy"
        exit_px = execution_price(raw_exit, exit_side, order_kind, slippage_bps)
        gross = (exit_px - pos.entry_price) * sign * pos.size * unit
        fees = execution_fee(pos.entry_price, pos.size, unit, fee_rate) + execution_fee(exit_px, pos.size, unit, fee_rate)
        net = gross - fees
        equity += net
        trades.append({
            "entry_time": pos.opened_at,
            "entry": pos.entry_price,
            "size": pos.size,
            "notional": pos.entry_price * pos.size * unit,
            "stop": pos.stop_price,
            "target": pos.target_price,
            "direction": pos.direction,
            "exit_time": exit_time,
            "exit": exit_px,
            "gross": gross,
            "fees": fees,
            "funding": Decimal(0),
            "net": net,
            "cause": cause,
            "ambiguous": ambiguous,
        })
        position = None

    def open_pos(direction: str, opened_px: Decimal, ts: int) -> None:
        nonlocal position
        assert direction in ("long", "short")
        entry_side = "buy" if direction == "long" else "sell"
        fill_px = execution_price(opened_px, entry_side, "market", slippage_bps)
        plan = evaluator.plan_entry(direction, fill_px, equity, spec)
        if plan is None:
            return
        position = LivePosition(
            instrument="BTC-USDT-SWAP",
            direction=plan.direction,
            entry_price=plan.entry_price,
            size=plan.size,
            stop_price=plan.stop_price,
            target_price=plan.target_price,
            extreme_price=plan.entry_price,
            opened_at=ts,
        )

    pending = evaluator.on_closed_candle(rows[0], position=None, equity=equity, spec=spec)

    for index in range(1, len(rows)):
        row = rows[index]
        bar_time = int(row[0])
        opened, high, low = (number(row[j]) for j in (1, 2, 3))

        for intent in pending.intents:
            if intent.action in ("close_long", "close_short") and position is not None:
                close_pos(position, bar_time, opened, "market", "signal", False)
            elif intent.action == "reverse_to_short" and position is not None:
                close_pos(position, bar_time, opened, "market", "reverse", False)
                open_pos("short", opened, bar_time)
            elif intent.action == "reverse_to_long" and position is not None:
                close_pos(position, bar_time, opened, "market", "reverse", False)
                open_pos("long", opened, bar_time)
            elif intent.action == "open_long" and position is None:
                open_pos("long", opened, bar_time)
            elif intent.action == "open_short" and position is None:
                open_pos("short", opened, bar_time)

        if position is not None:
            exit_plan = protective_exit(opened, high, low, position.stop_price, position.target_price, long=position.direction == "long")
            if exit_plan is not None:
                raw_exit, cause, ambiguous = exit_plan
                order_kind = "market" if cause == "stop" else "limit"
                close_pos(position, bar_time, number(raw_exit), order_kind, cause, ambiguous)

        pending = evaluator.on_closed_candle(row, position=position, equity=equity, spec=spec)
        if position is not None and pending.updated_extreme is not None:
            new_stop = pending.updated_stop if pending.updated_stop is not None else position.stop_price
            position = LivePosition(
                instrument=position.instrument,
                direction=position.direction,
                entry_price=position.entry_price,
                size=position.size,
                stop_price=new_stop,
                target_price=position.target_price,
                extreme_price=pending.updated_extreme,
                opened_at=position.opened_at,
            )

    return trades, equity, position


@pytest.mark.parametrize("preset", BUILTIN_STRATEGIES, ids=[preset.id for preset in BUILTIN_STRATEGIES])
def test_live_evaluator_matches_backtest_trade_for_trade(preset: StrategyPreset) -> None:
    strategy = preset_strategy(preset, "BTC-USDT-SWAP")
    bar = str(strategy["bar"])
    rows = make_wave_candles(1400, bar=bar)

    bt = run_backtest(rows, strategy, SPEC, initial="10000", fee_rate="0.0005", slippage_bps="2")
    live_trades, live_equity, live_pos = simulate_live_evaluator(rows, strategy, SPEC)

    assert len(bt["trades"]) > 0
    assert live_trades == bt["trades"]
    assert live_equity == bt["final_realized_equity"]
    if bt["open_position"] is None:
        assert live_pos is None
    else:
        assert live_pos is not None
        assert live_pos.direction == bt["open_position"]["direction"]
        assert live_pos.entry_price == bt["open_position"]["entry"]
        assert live_pos.size == bt["open_position"]["size"]
        assert live_pos.stop_price == bt["open_position"]["stop"]
        assert live_pos.target_price == bt["open_position"]["target"]


def test_live_evaluator_supports_custom_script_indicator() -> None:
    source = """
//@version=5
indicator("Fast Cross", overlay=true)
fast = ta.ema(close, 5)
slow = ta.ema(close, 15)
plot(fast, "fast")
plot(slow, "slow")
"""
    program = compile_source(source, identity="custom.fast_cross", revision=1)
    catalog = IndicatorCatalog()
    catalog.register_program(program)

    strategy: dict[str, object] = {
        "bar": "4H",
        "direction": "both",
        "long_conditions": [
            {
                "metric": "indicator",
                "indicator": {"definition": "custom.fast_cross", "definition_revision": 1, "inputs": {}},
                "line": "fast",
                "op": "cross_above",
                "compare": {
                    "indicator": {"definition": "custom.fast_cross", "definition_revision": 1, "inputs": {}},
                    "line": "slow",
                },
            }
        ],
        "short_conditions": [
            {
                "metric": "indicator",
                "indicator": {"definition": "custom.fast_cross", "definition_revision": 1, "inputs": {}},
                "line": "fast",
                "op": "cross_below",
                "compare": {
                    "indicator": {"definition": "custom.fast_cross", "definition_revision": 1, "inputs": {}},
                    "line": "slow",
                },
            }
        ],
        "stop_mode": "atr",
        "atr_period": 14,
        "atr_stop_mult": "2.0",
        "trailing_atr_mult": "2.5",
        "target_mode": "rr",
        "target_rr": "2.0",
        "risk_percent": "1.0",
        "reverse_on_signal": True,
    }
    rows = make_wave_candles(300, bar="4H")
    bt = run_backtest(rows, strategy, SPEC, initial="10000", fee_rate="0.0005", slippage_bps="2", catalog=catalog)
    live_trades, live_equity, _ = simulate_live_evaluator(rows, strategy, SPEC, catalog=catalog)
    assert len(bt["trades"]) > 0
    assert live_trades == bt["trades"]
    assert live_equity == bt["final_realized_equity"]


def test_strategy_version_hash_and_gap_protections() -> None:
    cfg_a = preset_strategy(BUILTIN_STRATEGIES[0], "BTC-USDT-SWAP")
    cfg_b = dict(reversed(list(cfg_a.items())))
    ver_a = StrategyVersion.create(version_id="v1", name="Supertrend", config=cfg_a)
    ver_b = StrategyVersion.create(version_id="v1", name="Supertrend", config=cfg_b)
    assert ver_a.version_hash == ver_b.version_hash

    rows = make_wave_candles(10, bar=str(cfg_a["bar"]))
    evaluator = LiveStrategyEvaluator(instance_id="inst-gap", instrument="BTC-USDT-SWAP", strategy=cfg_a)

    with pytest.raises(ValueError, match="已收盘"):
        evaluator.on_closed_candle((*rows[0][:8], 0))

    evaluator.warmup(rows[:5])
    assert evaluator.bars_seen == 5

    with pytest.raises(ValueError, match="重复或倒退"):
        evaluator.on_closed_candle(rows[4])

    with pytest.raises(CandleGapError) as exc:
        evaluator.on_closed_candle(rows[6])
    assert exc.value.previous_time == rows[4][0]
    assert exc.value.received_time == rows[6][0]

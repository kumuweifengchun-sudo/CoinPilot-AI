"""内置中低频波段策略模板库，供“策略与回测”页一键载入与研究。"""
from copy import deepcopy
from dataclasses import dataclass


def _ind(definition: str, inputs: dict[str, int | float]) -> dict[str, object]:
    return {"definition": definition, "definition_revision": 1, "inputs": inputs}


def _cond_compare(bar: str, left_def: str, left_inputs: dict[str, int | float], left_line: str,
                  op: str, right_def: str, right_inputs: dict[str, int | float], right_line: str) -> dict[str, object]:
    return {
        "metric": "indicator",
        "bar": bar,
        "indicator": _ind(left_def, left_inputs),
        "line": left_line,
        "op": op,
        "compare": {
            "indicator": _ind(right_def, right_inputs),
            "line": right_line,
        },
    }


def _cond_threshold(bar: str, definition: str, inputs: dict[str, int | float], line: str,
                    op: str, threshold: str) -> dict[str, object]:
    return {
        "metric": "indicator",
        "bar": bar,
        "indicator": _ind(definition, inputs),
        "line": line,
        "op": op,
        "threshold": threshold,
    }


@dataclass(frozen=True)
class StrategyPreset:
    id: str
    name: str
    category: str
    description: str
    strategy: dict[str, object]


BUILTIN_STRATEGIES: tuple[StrategyPreset, ...] = (
    StrategyPreset(
        id="supertrend_htf_4h",
        name="4H 大周期顺势 · Supertrend 双向波段",
        category="趋势波段",
        description=(
            "1D EMA(60) 过滤大方向（偏多只做多、偏空只做空），4H 收盘价突破 Supertrend(10,3) 且 ADX≥18 入场；"
            "ATR(14) 动态仓位与 3x ATR 追踪止损，不设固定止盈，适合降低换手、吃大波段。"
        ),
        strategy={
            "version": 2,
            "bar": "4H",
            "direction": "both",
            "trend_bar": "1D",
            "trend_ema_period": 60,
            "long_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 1}, "value", "cross_above",
                              "builtin.supertrend", {"period": 10, "multiplier": 3.0}, "value"),
                _cond_threshold("4H", "builtin.dmi", {"period": 14, "adx_period": 14}, "adx", "above", "18"),
            ],
            "long_exit_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 1}, "value", "cross_below",
                              "builtin.supertrend", {"period": 10, "multiplier": 3.0}, "value"),
            ],
            "short_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 1}, "value", "cross_below",
                              "builtin.supertrend", {"period": 10, "multiplier": 3.0}, "value"),
                _cond_threshold("4H", "builtin.dmi", {"period": 14, "adx_period": 14}, "adx", "above", "18"),
            ],
            "short_exit_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 1}, "value", "cross_above",
                              "builtin.supertrend", {"period": 10, "multiplier": 3.0}, "value"),
            ],
            "stop_mode": "atr",
            "stop_percent": "3",
            "atr_period": 14,
            "atr_stop_mult": "2.5",
            "trailing_atr_mult": "3.0",
            "target_mode": "none",
            "target_percent": "6",
            "target_rr": "3",
            "risk_percent": "1",
            "max_leverage": "1.5",
            "reverse_on_signal": True,
            "fee_rate": "0.0005",
            "slippage_bps": "2",
            "initial": "10000",
        },
    ),
    StrategyPreset(
        id="ema_cross_htf_4h",
        name="4H 大周期顺势 · EMA 双均线波段",
        category="趋势波段",
        description=(
            "1D EMA(50) 定大周期方向，4H EMA(12)/EMA(36) 金叉做多、死叉做空并反向平仓；"
            "2.5x ATR 初始止损 + 3x ATR 追踪止损，参数精简、抗过拟合，适合做基准对照策略。"
        ),
        strategy={
            "version": 2,
            "bar": "4H",
            "direction": "both",
            "trend_bar": "1D",
            "trend_ema_period": 50,
            "long_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 12}, "value", "cross_above",
                              "builtin.ema", {"period": 36}, "value"),
            ],
            "long_exit_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 12}, "value", "cross_below",
                              "builtin.ema", {"period": 36}, "value"),
            ],
            "short_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 12}, "value", "cross_below",
                              "builtin.ema", {"period": 36}, "value"),
            ],
            "short_exit_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 12}, "value", "cross_above",
                              "builtin.ema", {"period": 36}, "value"),
            ],
            "stop_mode": "atr",
            "stop_percent": "3",
            "atr_period": 14,
            "atr_stop_mult": "2.5",
            "trailing_atr_mult": "3.0",
            "target_mode": "none",
            "target_percent": "6",
            "target_rr": "3",
            "risk_percent": "1",
            "max_leverage": "1.5",
            "reverse_on_signal": True,
            "fee_rate": "0.0005",
            "slippage_bps": "2",
            "initial": "10000",
        },
    ),
    StrategyPreset(
        id="boll_adx_breakout_4h",
        name="4H 布林带突破 · ADX 趋势过滤",
        category="波动突破",
        description=(
            "1D EMA(60) 顺势过滤，4H 收盘价突破布林带(20,2)上下轨且 ADX≥20 时入场，跌破/突破中轨平仓；"
            "利用 ADX 过滤窄幅横盘假突破，减少震荡市手续费磨损。"
        ),
        strategy={
            "version": 2,
            "bar": "4H",
            "direction": "both",
            "trend_bar": "1D",
            "trend_ema_period": 60,
            "long_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 1}, "value", "cross_above",
                              "builtin.boll", {"period": 20, "deviations": 2.0}, "upper"),
                _cond_threshold("4H", "builtin.dmi", {"period": 14, "adx_period": 14}, "adx", "above", "20"),
            ],
            "long_exit_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 1}, "value", "cross_below",
                              "builtin.boll", {"period": 20, "deviations": 2.0}, "middle"),
            ],
            "short_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 1}, "value", "cross_below",
                              "builtin.boll", {"period": 20, "deviations": 2.0}, "lower"),
                _cond_threshold("4H", "builtin.dmi", {"period": 14, "adx_period": 14}, "adx", "above", "20"),
            ],
            "short_exit_conditions": [
                _cond_compare("4H", "builtin.ema", {"period": 1}, "value", "cross_above",
                              "builtin.boll", {"period": 20, "deviations": 2.0}, "middle"),
            ],
            "stop_mode": "atr",
            "stop_percent": "2.5",
            "atr_period": 14,
            "atr_stop_mult": "2.0",
            "trailing_atr_mult": "2.8",
            "target_mode": "none",
            "target_percent": "6",
            "target_rr": "3",
            "risk_percent": "1",
            "max_leverage": "1.5",
            "reverse_on_signal": False,
            "fee_rate": "0.0005",
            "slippage_bps": "2",
            "initial": "10000",
        },
    ),
    StrategyPreset(
        id="dmi_rr_swing_4h",
        name="4H DMI 动向波段 · 3R 盈亏比",
        category="动量波段",
        description=(
            "1D EMA(60) 过滤大趋势，4H +DI/-DI 交叉且 ADX≥20 入场；"
            "2.2x ATR 初始止损配合 3 倍盈亏比目标止盈与 3x ATR 追踪止损，适合检验固定盈亏比表现。"
        ),
        strategy={
            "version": 2,
            "bar": "4H",
            "direction": "both",
            "trend_bar": "1D",
            "trend_ema_period": 60,
            "long_conditions": [
                _cond_compare("4H", "builtin.dmi", {"period": 14, "adx_period": 14}, "plus_di", "cross_above",
                              "builtin.dmi", {"period": 14, "adx_period": 14}, "minus_di"),
                _cond_threshold("4H", "builtin.dmi", {"period": 14, "adx_period": 14}, "adx", "above", "20"),
            ],
            "long_exit_conditions": [],
            "short_conditions": [
                _cond_compare("4H", "builtin.dmi", {"period": 14, "adx_period": 14}, "minus_di", "cross_above",
                              "builtin.dmi", {"period": 14, "adx_period": 14}, "plus_di"),
                _cond_threshold("4H", "builtin.dmi", {"period": 14, "adx_period": 14}, "adx", "above", "20"),
            ],
            "short_exit_conditions": [],
            "stop_mode": "atr",
            "stop_percent": "2.5",
            "atr_period": 14,
            "atr_stop_mult": "2.2",
            "trailing_atr_mult": "3.0",
            "target_mode": "rr",
            "target_percent": "6",
            "target_rr": "3",
            "risk_percent": "1",
            "max_leverage": "1.5",
            "reverse_on_signal": False,
            "fee_rate": "0.0005",
            "slippage_bps": "2",
            "initial": "10000",
        },
    ),
    StrategyPreset(
        id="donchian_daily_long",
        name="1D 日线低频 · 唐奇安中轨纯多波段",
        category="低频稳健",
        description=(
            "极低换手日线策略：EMA(20)≥EMA(60) 处于多头结构时，收盘价上穿唐奇安(20)中轨做多、下穿中轨离场；"
            "1x 杠杆上限 + ATR 追踪止损，大幅压低交易次数与手续费拖累，适合做长周期多头基线。"
        ),
        strategy={
            "version": 2,
            "bar": "1D",
            "direction": "long",
            "trend_bar": "",
            "trend_ema_period": 60,
            "long_conditions": [
                _cond_compare("1D", "builtin.ema", {"period": 1}, "value", "cross_above",
                              "builtin.donchian", {"period": 20}, "middle"),
                _cond_compare("1D", "builtin.ema", {"period": 20}, "value", "above",
                              "builtin.ema", {"period": 60}, "value"),
            ],
            "long_exit_conditions": [
                _cond_compare("1D", "builtin.ema", {"period": 1}, "value", "cross_below",
                              "builtin.donchian", {"period": 20}, "middle"),
            ],
            "short_conditions": [],
            "short_exit_conditions": [],
            "stop_mode": "atr",
            "stop_percent": "5",
            "atr_period": 14,
            "atr_stop_mult": "2.5",
            "trailing_atr_mult": "3.0",
            "target_mode": "none",
            "target_percent": "15",
            "target_rr": "3",
            "risk_percent": "1.5",
            "max_leverage": "1",
            "reverse_on_signal": False,
            "fee_rate": "0.0005",
            "slippage_bps": "2",
            "initial": "10000",
        },
    ),
)


def preset_by_id(preset_id: str) -> StrategyPreset | None:
    for preset in BUILTIN_STRATEGIES:
        if preset.id == preset_id:
            return preset
    return None


def preset_strategy(preset: StrategyPreset, instrument: str) -> dict[str, object]:
    record = deepcopy(preset.strategy)
    record["name"] = preset.name
    record["instrument"] = instrument
    return record

"""与回测引擎严格同口径的增量式实盘策略评估器与契约模型（零 Qt 依赖）。

设计要点：
1. 直接复用 research/backtest.py 的策略规范化、信号检查、ATR 与大周期 EMA 趋势聚合逻辑。
2. 仅接受已收盘 K 线（confirm == 1），拒绝重复/倒退时间戳与 K 线缺口（CandleGapError）。
3. 第 i 根 K 线收盘瞬间推进指标与趋势过滤并生成 OrderIntent，对应回测中第 i+1 根开盘价成交时点。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR
import hashlib
import json
from typing import Literal

from coinpilot_ai.indicators.catalog import BUILTIN_CATALOG, IndicatorCatalog
from coinpilot_ai.indicators.models import IndicatorCacheKey
from coinpilot_ai.indicators.validation import runtime_instance
from coinpilot_ai.market.buffer import CandleRow, candle
from coinpilot_ai.market.indicators import IndicatorStream
from coinpilot_ai.market.intervals import contiguous
from coinpilot_ai.trading.models import instrument_id, number

from .backtest import (
    _HigherTimeframeTrend,
    _NormalizedStrategy,
    _SignalEntry,
    _check_signals,
    _latest_atr,
    _normalize_strategy,
    validate_strategy,
)

Environment = Literal["demo", "live"]
Direction = Literal["long", "short"]
PositionMode = Literal["net_mode", "long_short_mode"]
AiPermissionMode = Literal["plan", "copilot", "autonomous"]
IntentAction = Literal[
    "open_long",
    "open_short",
    "close_long",
    "close_short",
    "reverse_to_long",
    "reverse_to_short",
    "update_trailing_stop",
]


def canonical_strategy_json(config: Mapping[str, object]) -> str:
    """生成用于计算不可变版本哈希的规范 JSON 字符串。"""
    return json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def strategy_hash(config: Mapping[str, object]) -> str:
    return hashlib.sha256(canonical_strategy_json(config).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class StrategyVersion:
    """不可变策略版本快照，发布到云端/后台执行引擎后不再原地修改。"""

    version_id: str
    name: str
    config: dict[str, object]
    version_hash: str

    @classmethod
    def create(
        cls,
        *,
        version_id: str,
        name: str,
        config: Mapping[str, object],
        catalog: IndicatorCatalog = BUILTIN_CATALOG,
    ) -> StrategyVersion:
        clean_id = version_id.strip()
        clean_name = name.strip()
        if not clean_id or not clean_name:
            raise ValueError("策略版本标识与名称不能为空")
        validate_strategy(config, catalog=catalog)
        copied = deepcopy(dict(config))
        return cls(
            version_id=clean_id,
            name=clean_name,
            config=copied,
            version_hash=strategy_hash(copied),
        )


@dataclass(frozen=True)
class LivePosition:
    """执行引擎当前跟踪的合约活动持仓快照。"""

    instrument: str
    direction: Direction
    entry_price: Decimal
    size: Decimal
    stop_price: Decimal
    target_price: Decimal | None
    extreme_price: Decimal
    opened_at: int

    def __post_init__(self) -> None:
        instrument_id(self.instrument)
        number(self.entry_price, "入场价", positive=True)
        number(self.size, "持仓张数", positive=True)
        number(self.stop_price, "止损价", positive=True)
        number(self.extreme_price, "持仓极值价", positive=True)
        if self.target_price is not None:
            number(self.target_price, "止盈价", positive=True)


@dataclass(frozen=True)
class OrderIntent:
    """策略评估器发往风控闸门的标准化交易意图。"""

    idempotency_key: str
    instance_id: str
    strategy_hash: str
    instrument: str
    bar: str
    candle_time: int
    action: IntentAction
    reason: str
    reference_price: Decimal
    stop_price: Decimal | None = None
    target_price: Decimal | None = None
    atr_value: Decimal | None = None
    suggested_size: Decimal | None = None


@dataclass(frozen=True)
class EvaluationSnapshot:
    """单根已收盘 K 线评估后的确定性结果快照。"""

    candle_time: int
    long_signal: bool
    short_signal: bool
    long_exit_signal: bool
    short_exit_signal: bool
    trend_allows_long: bool | None
    trend_allows_short: bool | None
    atr_value: Decimal | None
    intents: tuple[OrderIntent, ...]
    updated_extreme: Decimal | None
    updated_stop: Decimal | None = None


class CandleGapError(ValueError):
    """收到不连续 K 线时抛出，提示执行引擎先回补历史缺口再恢复策略。"""

    def __init__(self, previous_time: int, received_time: int, bar: str) -> None:
        super().__init__(f"K 线存在缺口：bar={bar}，上一根={previous_time}，当前={received_time}")
        self.previous_time = previous_time
        self.received_time = received_time
        self.bar = bar


@dataclass(frozen=True)
class EntryPlan:
    """按回测同口径计算的开仓数量与保护单价格。"""

    direction: Direction
    entry_price: Decimal
    stop_price: Decimal
    target_price: Decimal | None
    size: Decimal


def compute_entry_plan(
    cfg: _NormalizedStrategy,
    direction: Direction,
    entry_price: Decimal,
    equity: Decimal,
    spec: Mapping[str, object],
    *,
    atr_value: Decimal | None = None,
) -> EntryPlan | None:
    """与 run_backtest.try_open 完全一致的止损、止盈与合约张数计算。"""
    if equity <= 0 or entry_price <= 0:
        return None
    if spec.get("ctType") != "linear" or spec.get("settleCcy") != "USDT":
        raise ValueError("仅支持 USDT 本位线性永续")

    unit = number(spec["ctVal"], positive=True) * number(spec.get("ctMult") or "1", positive=True)
    lot = number(spec["lotSz"], positive=True)
    minimum = number(spec["minSz"], positive=True)
    sign = Decimal(1) if direction == "long" else Decimal(-1)

    if cfg["stop_mode"] == "percent":
        stop_pct = cfg["stop_percent"]
        if stop_pct is None:
            return None
        stop_distance = entry_price * stop_pct / Decimal(100)
    else:
        atr_mult = cfg["atr_stop_mult"]
        if atr_value is None or atr_value <= 0 or atr_mult is None:
            return None
        stop_distance = atr_value * atr_mult

    if stop_distance <= 0:
        return None
    stop_price = entry_price - sign * stop_distance
    if stop_price <= 0:
        return None

    risk_amount = equity * cfg["risk_percent"] / Decimal(100)
    size = (risk_amount / (stop_distance * unit) / lot).to_integral_value(rounding=ROUND_FLOOR) * lot
    max_leverage = cfg["max_leverage"]
    if max_leverage is not None:
        max_notional = equity * max_leverage
        max_size = (max_notional / (entry_price * unit) / lot).to_integral_value(rounding=ROUND_FLOOR) * lot
        size = min(size, max_size)
    if size < minimum:
        return None

    target_price: Decimal | None = None
    if cfg["target_mode"] == "percent":
        target_pct = cfg["target_percent"]
        if target_pct is not None:
            target_price = entry_price + sign * entry_price * target_pct / Decimal(100)
    elif cfg["target_mode"] == "rr":
        target_rr = cfg["target_rr"]
        if target_rr is not None:
            target_price = entry_price + sign * stop_distance * target_rr
    if target_price is not None and target_price <= 0:
        target_price = None

    return EntryPlan(
        direction=direction,
        entry_price=entry_price,
        stop_price=stop_price,
        target_price=target_price,
        size=size,
    )


class LiveStrategyEvaluator:
    """增量式收盘 K 线策略评估器（与 run_backtest 100% 同源）。"""

    def __init__(
        self,
        *,
        instance_id: str,
        instrument: str,
        strategy: Mapping[str, object],
        catalog: IndicatorCatalog = BUILTIN_CATALOG,
    ) -> None:
        clean_instance = instance_id.strip()
        if not clean_instance:
            raise ValueError("instance_id 不能为空")
        self.instance_id = clean_instance
        self.instrument = instrument_id(instrument)
        self.catalog = catalog
        self.config: _NormalizedStrategy = _normalize_strategy(strategy, catalog=catalog)
        self.version_hash = strategy_hash(strategy)
        self.bar = self.config["bar"]

        self._streams: dict[IndicatorCacheKey, IndicatorStream] = {}
        self._long_entries = self._build_signals(self.config["long_conditions"])
        self._short_entries = self._build_signals(self.config["short_conditions"])
        self._long_exits = self._build_signals(self.config["long_exit_conditions"])
        self._short_exits = self._build_signals(self.config["short_exit_conditions"])

        self._atr_stream: IndicatorStream | None = None
        if self.config["stop_mode"] == "atr" or self.config["trailing_atr_mult"] is not None:
            self._atr_stream = self._get_stream({"kind": "ATR", "params": {"period": self.config["atr_period"]}})

        self._trend_filter: _HigherTimeframeTrend | None = None
        trend_bar = self.config["trend_bar"]
        if trend_bar is not None:
            self._trend_filter = _HigherTimeframeTrend(
                self.bar,
                trend_bar,
                self.config["trend_ema_period"],
                catalog=catalog,
            )

        self._last_time: int | None = None
        self._bars_seen = 0

    @property
    def last_candle_time(self) -> int | None:
        return self._last_time

    @property
    def bars_seen(self) -> int:
        return self._bars_seen

    def _get_stream(self, indicator_spec: object) -> IndicatorStream:
        instance = runtime_instance(indicator_spec, self.catalog)
        key = IndicatorCacheKey.of(instance, self.bar)
        if key not in self._streams:
            self._streams[key] = IndicatorStream(instance, self.bar, catalog=self.catalog)
        return self._streams[key]

    def _build_signals(self, conditions: list[Mapping[str, object]]) -> list[_SignalEntry]:
        built: list[_SignalEntry] = []
        for condition in conditions:
            compare_obj = condition.get("compare")
            right_stream = (
                self._get_stream(compare_obj.get("indicator"))
                if isinstance(compare_obj, Mapping)
                else None
            )
            built.append({
                "condition": condition,
                "left": self._get_stream(condition.get("indicator")),
                "right": right_stream,
            })
        return built

    def _validate_closed_row(self, raw: object) -> CandleRow:
        row = candle(raw)
        if row[8] != 1:
            raise ValueError("实盘策略评估仅接受已收盘 K 线（confirm == 1）")
        ts = int(row[0])
        if self._last_time is not None:
            if ts <= self._last_time:
                raise ValueError(f"收到重复或倒退的 K 线时间戳：{ts} <= {self._last_time}")
            if not contiguous(self._last_time, ts, self.bar):
                raise CandleGapError(self._last_time, ts, self.bar)
        return row

    def _advance(self, row: CandleRow) -> None:
        for stream in self._streams.values():
            stream.push(row)
        if self._trend_filter is not None:
            self._trend_filter.push(row)
        self._last_time = int(row[0])
        self._bars_seen += 1

    def warmup(self, rows: Sequence[object]) -> None:
        """使用连续的历史已收盘 K 线预热指标与大周期 EMA，不产生交易意图。"""
        for raw in rows:
            row = self._validate_closed_row(raw)
            self._advance(row)

    def plan_entry(
        self,
        direction: Direction,
        entry_price: Decimal,
        equity: Decimal,
        spec: Mapping[str, object],
    ) -> EntryPlan | None:
        """按当前已收盘 ATR 与策略风控参数计算入场计划。"""
        return compute_entry_plan(
            self.config,
            direction,
            entry_price,
            equity,
            spec,
            atr_value=_latest_atr(self._atr_stream),
        )

    def _intent_key(self, candle_time: int, suffix: str) -> str:
        return f"{self.instance_id}:{self.bar}:{candle_time}:{suffix}"

    def on_closed_candle(
        self,
        raw: object,
        position: LivePosition | None = None,
        *,
        equity: Decimal | None = None,
        spec: Mapping[str, object] | None = None,
    ) -> EvaluationSnapshot:
        """处理一根新收盘的 K 线，输出确定性的信号与交易意图。"""
        row = self._validate_closed_row(raw)
        self._advance(row)

        candle_time = int(row[0])
        high = number(row[2])
        low = number(row[3])
        closed = number(row[4])
        atr_value = _latest_atr(self._atr_stream)

        trend_allows_long = self._trend_filter.allows("long") if self._trend_filter is not None else None
        trend_allows_short = self._trend_filter.allows("short") if self._trend_filter is not None else None

        long_signal = _check_signals(self._long_entries) and (trend_allows_long is not False)
        short_signal = _check_signals(self._short_entries) and (trend_allows_short is not False)
        long_exit_signal = _check_signals(self._long_exits)
        short_exit_signal = _check_signals(self._short_exits)

        intents: list[OrderIntent] = []
        updated_extreme: Decimal | None = None
        updated_stop: Decimal | None = None

        if position is not None:
            if position.direction == "long":
                updated_extreme = max(position.extreme_price, high)
                signal_exit = long_exit_signal
                reverse_exit = self.config["reverse_on_signal"] and short_signal and not long_signal
            else:
                updated_extreme = min(position.extreme_price, low)
                signal_exit = short_exit_signal
                reverse_exit = self.config["reverse_on_signal"] and long_signal and not short_signal

            updated_stop = position.stop_price
            trailing_mult = self.config["trailing_atr_mult"]
            trailing_improved = False
            if trailing_mult is not None and atr_value is not None:
                trail_distance = atr_value * trailing_mult
                if position.direction == "long":
                    candidate = updated_extreme - trail_distance
                    if candidate > position.stop_price and candidate > 0:
                        updated_stop = candidate
                        trailing_improved = True
                else:
                    candidate = updated_extreme + trail_distance
                    if candidate < position.stop_price and candidate > 0:
                        updated_stop = candidate
                        trailing_improved = True

            if signal_exit or reverse_exit:
                if reverse_exit and not signal_exit:
                    target_dir: Literal["long", "short"] = "short" if position.direction == "long" else "long"
                    plan = (
                        self.plan_entry(target_dir, closed, equity, spec)
                        if equity is not None and spec is not None
                        else None
                    )
                    action = "reverse_to_short" if target_dir == "short" else "reverse_to_long"
                    intents.append(
                        OrderIntent(
                            idempotency_key=self._intent_key(candle_time, action),
                            instance_id=self.instance_id,
                            strategy_hash=self.version_hash,
                            instrument=self.instrument,
                            bar=self.bar,
                            candle_time=candle_time,
                            action=action,
                            reason="reverse_signal",
                            reference_price=closed,
                            stop_price=plan.stop_price if plan is not None else None,
                            target_price=plan.target_price if plan is not None else None,
                            atr_value=atr_value,
                            suggested_size=plan.size if plan is not None else None,
                        )
                    )
                else:
                    close_action = "close_long" if position.direction == "long" else "close_short"
                    intents.append(
                        OrderIntent(
                            idempotency_key=self._intent_key(candle_time, close_action),
                            instance_id=self.instance_id,
                            strategy_hash=self.version_hash,
                            instrument=self.instrument,
                            bar=self.bar,
                            candle_time=candle_time,
                            action=close_action,
                            reason="exit_signal",
                            reference_price=closed,
                            atr_value=atr_value,
                            suggested_size=position.size,
                        )
                    )
                    # 与 run_backtest 保持一致：平仓后若同根收盘存在互斥入场信号，则紧跟开新仓意图。
                    reenter_dir: Direction | None = (
                        "long" if long_signal and not short_signal else ("short" if short_signal and not long_signal else None)
                    )
                    if reenter_dir is not None:
                        reenter_plan = (
                            self.plan_entry(reenter_dir, closed, equity, spec)
                            if equity is not None and spec is not None
                            else None
                        )
                        open_action = "open_long" if reenter_dir == "long" else "open_short"
                        intents.append(
                            OrderIntent(
                                idempotency_key=self._intent_key(candle_time, open_action),
                                instance_id=self.instance_id,
                                strategy_hash=self.version_hash,
                                instrument=self.instrument,
                                bar=self.bar,
                                candle_time=candle_time,
                                action=open_action,
                                reason="entry_signal",
                                reference_price=closed,
                                stop_price=reenter_plan.stop_price if reenter_plan is not None else None,
                                target_price=reenter_plan.target_price if reenter_plan is not None else None,
                                atr_value=atr_value,
                                suggested_size=reenter_plan.size if reenter_plan is not None else None,
                            )
                        )
            elif trailing_improved:
                intents.append(
                    OrderIntent(
                        idempotency_key=self._intent_key(candle_time, "trail"),
                        instance_id=self.instance_id,
                        strategy_hash=self.version_hash,
                        instrument=self.instrument,
                        bar=self.bar,
                        candle_time=candle_time,
                        action="update_trailing_stop",
                        reason="atr_trailing_stop",
                        reference_price=closed,
                        stop_price=updated_stop,
                        atr_value=atr_value,
                    )
                )
        else:
            if long_signal and not short_signal:
                plan = (
                    self.plan_entry("long", closed, equity, spec)
                    if equity is not None and spec is not None
                    else None
                )
                intents.append(
                    OrderIntent(
                        idempotency_key=self._intent_key(candle_time, "open_long"),
                        instance_id=self.instance_id,
                        strategy_hash=self.version_hash,
                        instrument=self.instrument,
                        bar=self.bar,
                        candle_time=candle_time,
                        action="open_long",
                        reason="entry_signal",
                        reference_price=closed,
                        stop_price=plan.stop_price if plan is not None else None,
                        target_price=plan.target_price if plan is not None else None,
                        atr_value=atr_value,
                        suggested_size=plan.size if plan is not None else None,
                    )
                )
            elif short_signal and not long_signal:
                plan = (
                    self.plan_entry("short", closed, equity, spec)
                    if equity is not None and spec is not None
                    else None
                )
                intents.append(
                    OrderIntent(
                        idempotency_key=self._intent_key(candle_time, "open_short"),
                        instance_id=self.instance_id,
                        strategy_hash=self.version_hash,
                        instrument=self.instrument,
                        bar=self.bar,
                        candle_time=candle_time,
                        action="open_short",
                        reason="entry_signal",
                        reference_price=closed,
                        stop_price=plan.stop_price if plan is not None else None,
                        target_price=plan.target_price if plan is not None else None,
                        atr_value=atr_value,
                        suggested_size=plan.size if plan is not None else None,
                    )
                )

        return EvaluationSnapshot(
            candle_time=candle_time,
            long_signal=long_signal,
            short_signal=short_signal,
            long_exit_signal=long_exit_signal,
            short_exit_signal=short_exit_signal,
            trend_allows_long=trend_allows_long,
            trend_allows_short=trend_allows_short,
            atr_value=atr_value,
            intents=tuple(intents),
            updated_extreme=updated_extreme,
            updated_stop=updated_stop,
        )

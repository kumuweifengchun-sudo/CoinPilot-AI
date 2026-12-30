"""已收盘指标信号、下一根开盘成交的单持仓策略回测。

支持单向/多空双向、可选平仓信号、大周期 EMA 趋势过滤、固定/ATR 止损与移动止损、
固定/盈亏比/无固定止盈以及毛利/手续费/多空归因统计；所有信号与风控严格使用已收盘数据。
"""
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, ROUND_FLOOR
from typing import Literal, NotRequired, TypedDict

from coinpilot_ai.indicators.catalog import BUILTIN_CATALOG, IndicatorCatalog
from coinpilot_ai.indicators.conditions import compare_values, validate_condition
from coinpilot_ai.indicators.models import IndicatorCacheKey
from coinpilot_ai.indicators.validation import runtime_instance
from coinpilot_ai.market.buffer import CandleRow, candle
from coinpilot_ai.market.indicators import IndicatorStream
from coinpilot_ai.market.intervals import BARS, can_aggregate, contiguous, floor_time, shift
from coinpilot_ai.trading.matching import execution_fee, execution_price, protective_exit
from coinpilot_ai.trading.models import number

DirectionMode = Literal["long", "short", "both"]
StopMode = Literal["percent", "atr"]
TargetMode = Literal["percent", "rr", "none"]


class EquityPoint(TypedDict):
    time: int
    equity: Decimal


class PositionState(TypedDict):
    entry_time: int
    entry: Decimal
    size: Decimal
    stop: Decimal
    target: Decimal | None
    direction: Literal["long", "short"]
    extreme: Decimal
    funding: Decimal


class TradeRecord(TypedDict):
    entry_time: int
    entry: Decimal
    size: Decimal
    notional: NotRequired[Decimal]
    stop: Decimal
    target: Decimal | None
    direction: Literal["long", "short"]
    exit_time: int
    exit: Decimal
    gross: Decimal
    fees: Decimal
    funding: Decimal
    net: Decimal
    cause: str
    ambiguous: bool


class BacktestSummary(TypedDict):
    trade_count: int
    gross_pnl: Decimal
    total_fees: Decimal
    total_funding: Decimal
    funding_events: int
    net_pnl: Decimal
    return_pct: Decimal
    max_drawdown_pct: Decimal
    fee_drag_pct: Decimal
    avg_trade_gross: Decimal | None
    avg_trade_net: Decimal | None
    avg_win: Decimal | None
    avg_loss: Decimal | None
    payoff_ratio: Decimal | None
    long_trades: int
    long_net: Decimal
    short_trades: int
    short_net: Decimal


class BacktestResult(TypedDict):
    trades: list[TradeRecord]
    equity_curve: list[EquityPoint]
    open_position: PositionState | None
    final_realized_equity: Decimal
    max_drawdown: Decimal
    win_rate: float | None
    profit_factor: Decimal | None
    summary: BacktestSummary
    coverage: dict[str, object]
    assumptions: dict[str, str]


class _NormalizedStrategy(TypedDict):
    bar: str
    direction: DirectionMode
    long_conditions: list[Mapping[str, object]]
    short_conditions: list[Mapping[str, object]]
    long_exit_conditions: list[Mapping[str, object]]
    short_exit_conditions: list[Mapping[str, object]]
    stop_mode: StopMode
    stop_percent: Decimal | None
    atr_period: int
    atr_stop_mult: Decimal | None
    trailing_atr_mult: Decimal | None
    target_mode: TargetMode
    target_percent: Decimal | None
    target_rr: Decimal | None
    risk_percent: Decimal
    max_leverage: Decimal | None
    trend_bar: str | None
    trend_ema_period: int
    reverse_on_signal: bool


class _SignalEntry(TypedDict):
    condition: Mapping[str, object]
    left: IndicatorStream
    right: IndicatorStream | None


def _positive_int(value: object, label: str, *, minimum: int = 1, maximum: int = 1000) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数")
    return parsed


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _condition_list(value: object, label: str, catalog: IndicatorCatalog) -> list[Mapping[str, object]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{label} 格式无效")
    result: list[Mapping[str, object]] = []
    for condition in value:
        if not isinstance(condition, Mapping):
            raise ValueError(f"{label} 格式无效")
        if condition.get("metric") != "indicator":
            raise ValueError("策略仅支持指标条件")
        validate_condition(condition, catalog)
        result.append(condition)
    return result


def _normalize_strategy(strategy: Mapping[str, object], *,
                        catalog: IndicatorCatalog = BUILTIN_CATALOG) -> _NormalizedStrategy:
    bar = strategy.get("bar")
    direction = strategy.get("direction")
    if not isinstance(bar, str) or bar not in BARS or direction not in ("long", "short", "both"):
        raise ValueError("策略周期或方向无效")
    typed_direction: DirectionMode = direction

    base_conditions = _condition_list(strategy.get("conditions"), "入场条件", catalog)
    raw_long = strategy.get("long_conditions")
    raw_short = strategy.get("short_conditions")
    long_conditions = _condition_list(raw_long, "做多入场条件", catalog) if raw_long is not None else (
        base_conditions if typed_direction == "long" else []
    )
    short_conditions = _condition_list(raw_short, "做空入场条件", catalog) if raw_short is not None else (
        base_conditions if typed_direction == "short" else []
    )
    long_exit = _condition_list(strategy.get("long_exit_conditions"), "做多平仓条件", catalog)
    short_exit = _condition_list(strategy.get("short_exit_conditions"), "做空平仓条件", catalog)
    if typed_direction == "long":
        short_conditions, short_exit = [], []
    elif typed_direction == "short":
        long_conditions, long_exit = [], []

    if typed_direction == "long" and not long_conditions:
        raise ValueError("至少设置一个入场条件")
    if typed_direction == "short" and not short_conditions:
        raise ValueError("至少设置一个入场条件")
    if typed_direction == "both" and not (long_conditions or short_conditions):
        raise ValueError("多空双向策略至少设置一个做多或做空入场条件")

    raw_stop_mode = strategy.get("stop_mode", "percent")
    if raw_stop_mode not in ("percent", "atr"):
        raise ValueError("止损模式无效")
    stop_mode: StopMode = raw_stop_mode

    atr_period = _positive_int(strategy.get("atr_period", 14), "ATR 周期")
    stop_percent: Decimal | None = None
    atr_stop_mult: Decimal | None = None
    if stop_mode == "percent":
        stop_percent = number(strategy.get("stop_percent"), "stop_percent", positive=True)
        if not Decimal(0) < stop_percent <= Decimal(100):
            raise ValueError("stop_percent 须在 0—100% 之间")
    else:
        atr_stop_mult = number(strategy.get("atr_stop_mult"), "atr_stop_mult", positive=True)
        if not Decimal(0) < atr_stop_mult <= Decimal(50):
            raise ValueError("ATR 止损倍数须在 0—50 之间")

    trailing_text = _optional_text(strategy.get("trailing_atr_mult"))
    trailing_atr_mult: Decimal | None = None
    if trailing_text is not None:
        parsed_trailing = number(trailing_text, "trailing_atr_mult")
        if parsed_trailing > 0:
            if parsed_trailing > Decimal(50):
                raise ValueError("ATR 追踪止损倍数须在 0—50 之间")
            trailing_atr_mult = parsed_trailing

    raw_target_mode = strategy.get("target_mode", "percent")
    if raw_target_mode not in ("percent", "rr", "none"):
        raise ValueError("止盈模式无效")
    target_mode: TargetMode = raw_target_mode

    target_percent: Decimal | None = None
    target_rr: Decimal | None = None
    if target_mode == "percent":
        target_percent = number(strategy.get("target_percent"), "target_percent", positive=True)
        if not Decimal(0) < target_percent <= Decimal(100):
            raise ValueError("target_percent 须在 0—100% 之间")
    elif target_mode == "rr":
        target_rr = number(strategy.get("target_rr"), "target_rr", positive=True)
        if not Decimal(0) < target_rr <= Decimal(100):
            raise ValueError("止盈盈亏比须在 0—100 之间")

    risk_percent = number(strategy.get("risk_percent"), "risk_percent", positive=True)
    if not Decimal(0) < risk_percent <= Decimal(100):
        raise ValueError("risk_percent 须在 0—100% 之间")

    leverage_text = _optional_text(strategy.get("max_leverage"))
    max_leverage: Decimal | None = None
    if leverage_text is not None:
        max_leverage = number(leverage_text, "max_leverage", positive=True)
        if not Decimal(0) < max_leverage <= Decimal(100):
            raise ValueError("最大杠杆上限须在 0—100 之间")

    trend_bar = _optional_text(strategy.get("trend_bar"))
    trend_ema_period = _positive_int(strategy.get("trend_ema_period", 60), "大周期 EMA 周期")
    if trend_bar is not None:
        if trend_bar not in BARS or not can_aggregate(bar, trend_bar):
            raise ValueError(f"大周期过滤 {trend_bar} 无法由执行周期 {bar} 完整聚合")

    reverse_on_signal = bool(strategy.get("reverse_on_signal", False)) if typed_direction == "both" else False

    return {
        "bar": bar,
        "direction": typed_direction,
        "long_conditions": long_conditions,
        "short_conditions": short_conditions,
        "long_exit_conditions": long_exit,
        "short_exit_conditions": short_exit,
        "stop_mode": stop_mode,
        "stop_percent": stop_percent,
        "atr_period": atr_period,
        "atr_stop_mult": atr_stop_mult,
        "trailing_atr_mult": trailing_atr_mult,
        "target_mode": target_mode,
        "target_percent": target_percent,
        "target_rr": target_rr,
        "risk_percent": risk_percent,
        "max_leverage": max_leverage,
        "trend_bar": trend_bar,
        "trend_ema_period": trend_ema_period,
        "reverse_on_signal": reverse_on_signal,
    }


def validate_strategy(strategy: Mapping[str, object], *,
                      catalog: IndicatorCatalog = BUILTIN_CATALOG) -> Mapping[str, object]:
    _normalize_strategy(strategy, catalog=catalog)
    return strategy


class CurveWindow:
    """按相邻时间桶压缩，保留首尾及桶内权益极值。"""

    def __init__(self, limit: int = 4096) -> None:
        self.limit = limit
        self.width = 1
        self.buckets: list[tuple[int, list[EquityPoint]]] = []

    def append(self, index: int, point: EquityPoint) -> None:
        bucket = index // self.width
        if self.buckets and self.buckets[-1][0] == bucket:
            points = self.buckets[-1][1] + [point]
            self.buckets[-1] = (bucket, self.compact(points))
        else:
            self.buckets.append((bucket, [point]))
        if len(self.buckets) * 4 > self.limit:
            self.width *= 2
            merged: list[tuple[int, list[EquityPoint]]] = []
            for key, points in self.buckets:
                key //= 2
                if merged and merged[-1][0] == key:
                    merged[-1] = (key, self.compact(merged[-1][1] + points))
                else:
                    merged.append((key, points))
            self.buckets = merged

    @staticmethod
    def compact(points: list[EquityPoint]) -> list[EquityPoint]:
        choices = (
            points[0],
            min(points, key=lambda p: p["equity"]),
            max(points, key=lambda p: p["equity"]),
            points[-1],
        )
        return sorted({p["time"]: p for p in choices}.values(), key=lambda p: p["time"])

    def points(self) -> list[EquityPoint]:
        return [point for _, points in self.buckets for point in points]


class _HigherTimeframeTrend:
    """在线将已收盘子周期 K 线聚合成大周期 K 线并计算 EMA，杜绝未来函数。"""

    def __init__(self, base_bar: str, trend_bar: str, ema_period: int, *,
                 catalog: IndicatorCatalog = BUILTIN_CATALOG) -> None:
        self.base_bar = base_bar
        self.trend_bar = trend_bar
        instance = runtime_instance({"kind": "EMA", "params": {"period": ema_period}}, catalog)
        self.stream = IndicatorStream(instance, trend_bar, catalog=catalog)
        self._bucket_start: int | None = None
        self._bucket_end: int | None = None
        self._open = 0.0
        self._high = 0.0
        self._low = 0.0
        self._close = 0.0
        self._vol = 0.0
        self._vol_ccy = 0.0
        self._vol_quote = 0.0
        self.last_close: float | None = None
        self.last_ema: float | None = None

    def push(self, row: CandleRow) -> None:
        ts = int(row[0])
        bucket_start = floor_time(ts, self.trend_bar)
        bucket_end = shift(bucket_start, self.trend_bar)
        if self._bucket_start is None:
            # 丢弃开头残缺的大周期桶，从第一个完整大周期起点开始聚合。
            if ts != bucket_start:
                return
            self._start_bucket(bucket_start, bucket_end, row)
        elif bucket_start == self._bucket_start:
            self._high = max(self._high, float(row[2]))
            self._low = min(self._low, float(row[3]))
            self._close = float(row[4])
            self._vol += float(row[5])
            self._vol_ccy += float(row[6])
            self._vol_quote += float(row[7])
        else:
            self._start_bucket(bucket_start, bucket_end, row)

        current_start = self._bucket_start
        if current_start is not None and self._bucket_end is not None and shift(ts, self.base_bar) == self._bucket_end:
            completed: CandleRow = (
                current_start,
                self._open,
                self._high,
                self._low,
                self._close,
                self._vol,
                self._vol_ccy,
                self._vol_quote,
                1,
            )
            self.stream.push(completed)
            self.last_close = self._close
            values = self.stream.state.result.lines.get("value")
            ema_val = values[-1] if values else None
            self.last_ema = float(ema_val) if isinstance(ema_val, (int, float)) and not isinstance(ema_val, bool) else None
            self._bucket_start = None
            self._bucket_end = None

    def _start_bucket(self, bucket_start: int, bucket_end: int, row: CandleRow) -> None:
        self._bucket_start = bucket_start
        self._bucket_end = bucket_end
        self._open = float(row[1])
        self._high = float(row[2])
        self._low = float(row[3])
        self._close = float(row[4])
        self._vol = float(row[5])
        self._vol_ccy = float(row[6])
        self._vol_quote = float(row[7])

    def allows(self, direction: Literal["long", "short"]) -> bool:
        if self.last_close is None or self.last_ema is None:
            return False
        if direction == "long":
            return self.last_close > self.last_ema
        return self.last_close < self.last_ema


def _pair_values(state: IndicatorStream, name: object) -> tuple[float | bool | None, float | bool | None]:
    lines = state.state.result.lines
    key = name if isinstance(name, str) and name else next(iter(lines), "")
    values = lines.get(key)
    if values is None:
        raise ValueError("指标数值线不存在")
    return (values[-2] if len(values) >= 2 else None), values[-1]


def _check_signals(entries: list[_SignalEntry]) -> bool:
    if not entries:
        return False
    for entry in entries:
        condition = entry["condition"]
        previous, current = _pair_values(entry["left"], condition.get("line"))
        right = entry["right"]
        op = str(condition["op"])
        if right is not None:
            compare_obj = condition.get("compare")
            compare_line = compare_obj.get("line") if isinstance(compare_obj, Mapping) else None
            rhs_previous, rhs_current = _pair_values(right, compare_line)
        elif op in ("is_true", "is_false"):
            rhs_previous, rhs_current = None, None
        else:
            threshold = float(number(condition.get("threshold")))
            rhs_previous, rhs_current = threshold, threshold
        if current is None:
            return False
        if compare_values(op, previous, current, rhs_previous, rhs_current) is not True:
            return False
    return True


def _latest_atr(stream: IndicatorStream | None) -> Decimal | None:
    if stream is None:
        return None
    values = stream.state.result.lines.get("value")
    if not values:
        return None
    last = values[-1]
    if last is None or isinstance(last, bool) or last <= 0:
        return None
    return Decimal(str(last))


def _summarize(trades: list[TradeRecord], initial_equity: Decimal, final_equity: Decimal,
               max_drawdown: Decimal, total_funding: Decimal, funding_events: int) -> BacktestSummary:
    gross_pnl = sum((trade["gross"] for trade in trades), Decimal(0))
    total_fees = sum((trade["fees"] for trade in trades), Decimal(0))
    net_pnl = final_equity - initial_equity
    return_pct = (net_pnl / initial_equity * Decimal(100)) if initial_equity else Decimal(0)
    max_drawdown_pct = (max_drawdown / initial_equity * Decimal(100)) if initial_equity else Decimal(0)
    fee_drag_pct = (total_fees / initial_equity * Decimal(100)) if initial_equity else Decimal(0)
    count = len(trades)
    wins = [trade["net"] for trade in trades if trade["net"] > 0]
    losses = [-trade["net"] for trade in trades if trade["net"] < 0]
    avg_win = (sum(wins, Decimal(0)) / Decimal(len(wins))) if wins else None
    avg_loss = (sum(losses, Decimal(0)) / Decimal(len(losses))) if losses else None
    payoff_ratio = (avg_win / avg_loss) if (avg_win is not None and avg_loss is not None and avg_loss > 0) else None
    long_trades = [trade for trade in trades if trade["direction"] == "long"]
    short_trades = [trade for trade in trades if trade["direction"] == "short"]
    return {
        "trade_count": count,
        "gross_pnl": gross_pnl,
        "total_fees": total_fees,
        "total_funding": total_funding,
        "funding_events": funding_events,
        "net_pnl": net_pnl,
        "return_pct": return_pct,
        "max_drawdown_pct": max_drawdown_pct,
        "fee_drag_pct": fee_drag_pct,
        "avg_trade_gross": (gross_pnl / Decimal(count)) if count else None,
        "avg_trade_net": (net_pnl / Decimal(count)) if count else None,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "payoff_ratio": payoff_ratio,
        "long_trades": len(long_trades),
        "long_net": sum((trade["net"] for trade in long_trades), Decimal(0)),
        "short_trades": len(short_trades),
        "short_net": sum((trade["net"] for trade in short_trades), Decimal(0)),
    }


def _normalize_funding(funding_rates: Sequence[tuple[int, Decimal]] | None) -> list[tuple[int, Decimal]]:
    if not funding_rates:
        return []
    by_time: dict[int, Decimal] = {}
    for stamp, rate in funding_rates:
        ts = int(stamp)
        val = number(rate, "funding_rate")
        if ts <= 0 or not val.is_finite():
            raise ValueError("历史资金费率记录无效")
        by_time[ts] = val
    return sorted(by_time.items(), key=lambda item: item[0])


def run_backtest(rows: Sequence[object], strategy: Mapping[str, object], spec: Mapping[str, object], *,
                 initial: object = "10000", fee_rate: object = "0.0005", slippage_bps: object = "0",
                 funding_rates: Sequence[tuple[int, Decimal]] | None = None,
                 cancelled: Callable[[], bool] = lambda: False,
                 catalog: IndicatorCatalog = BUILTIN_CATALOG) -> BacktestResult:
    cfg = _normalize_strategy(strategy, catalog=catalog)
    if len(rows) < 2:
        raise ValueError("回测需要已收盘 K 线")

    def checked(row: object, previous: CandleRow | None = None) -> CandleRow:
        value = candle(row)
        if value[8] != 1:
            raise ValueError("回测需要已收盘 K 线")
        if previous is not None and not contiguous(previous[0], value[0], cfg["bar"]):
            raise ValueError("历史 K 线存在缺口，不能回测")
        return value

    first = checked(rows[0])
    if spec.get("ctType") != "linear" or spec.get("settleCcy") != "USDT":
        raise ValueError("仅支持 USDT 本位线性永续")
    unit = number(spec["ctVal"], positive=True) * number(spec.get("ctMult") or "1", positive=True)
    lot = number(spec["lotSz"], positive=True)
    minimum = number(spec["minSz"], positive=True)
    initial_equity = number(initial, positive=True)
    equity = initial_equity
    fee = number(fee_rate)
    slip = number(slippage_bps)
    if not Decimal(0) <= fee <= Decimal(1) or not Decimal(0) <= slip < Decimal(10000):
        raise ValueError("手续费率须在 0—1，滑点须低于 10000 基点")

    streams: dict[IndicatorCacheKey, IndicatorStream] = {}

    def get_stream(indicator_spec: object) -> IndicatorStream:
        instance = runtime_instance(indicator_spec, catalog)
        key = IndicatorCacheKey.of(instance, cfg["bar"])
        if key not in streams:
            streams[key] = IndicatorStream(instance, cfg["bar"], catalog=catalog)
            streams[key].push(first)
        return streams[key]

    def build_signals(conditions: list[Mapping[str, object]]) -> list[_SignalEntry]:
        built: list[_SignalEntry] = []
        for condition in conditions:
            compare_obj = condition.get("compare")
            right_stream = get_stream(compare_obj.get("indicator")) if isinstance(compare_obj, Mapping) else None
            built.append({
                "condition": condition,
                "left": get_stream(condition.get("indicator")),
                "right": right_stream,
            })
        return built

    long_entries = build_signals(cfg["long_conditions"])
    short_entries = build_signals(cfg["short_conditions"])
    long_exits = build_signals(cfg["long_exit_conditions"])
    short_exits = build_signals(cfg["short_exit_conditions"])

    atr_stream: IndicatorStream | None = None
    if cfg["stop_mode"] == "atr" or cfg["trailing_atr_mult"] is not None:
        atr_stream = get_stream({"kind": "ATR", "params": {"period": cfg["atr_period"]}})

    trend_filter: _HigherTimeframeTrend | None = None
    if cfg["trend_bar"] is not None:
        trend_filter = _HigherTimeframeTrend(cfg["bar"], cfg["trend_bar"], cfg["trend_ema_period"], catalog=catalog)
        trend_filter.push(first)

    trades: list[TradeRecord] = []
    curve = CurveWindow()
    position: PositionState | None = None
    peak = equity
    drawdown = Decimal(0)
    previous_row = first
    funding_series = _normalize_funding(funding_rates)
    funding_idx = 0
    funding_events = 0
    total_funding = Decimal(0)

    def close_position(pos: PositionState, exit_time: int, raw_exit: Decimal,
                       order_kind: str, cause: str, ambiguous: bool) -> Decimal:
        sign = Decimal(1) if pos["direction"] == "long" else Decimal(-1)
        exit_side = "sell" if pos["direction"] == "long" else "buy"
        exit_price = execution_price(raw_exit, exit_side, order_kind, slip)
        gross = (exit_price - pos["entry"]) * sign * pos["size"] * unit
        costs = (
            execution_fee(pos["entry"], pos["size"], unit, fee)
            + execution_fee(exit_price, pos["size"], unit, fee)
        )
        # 持仓期间产生的资金费率已在结算时点实时计入 equity，平仓仅追加价格毛利减手续费。
        realized_delta = gross - costs
        trade_net = realized_delta + pos["funding"]
        trades.append({
            "entry_time": pos["entry_time"],
            "entry": pos["entry"],
            "size": pos["size"],
            "notional": pos["entry"] * pos["size"] * unit,
            "stop": pos["stop"],
            "target": pos["target"],
            "direction": pos["direction"],
            "exit_time": exit_time,
            "exit": exit_price,
            "gross": gross,
            "fees": costs,
            "funding": pos["funding"],
            "net": trade_net,
            "cause": cause,
            "ambiguous": ambiguous,
        })
        return realized_delta

    def apply_funding(pos: PositionState, settlement_price: Decimal, rate: Decimal) -> Decimal:
        nonlocal funding_events, total_funding
        sign = Decimal(1) if pos["direction"] == "long" else Decimal(-1)
        # 正费率多头付、空头收；负费率多头收、空头付。
        cashflow = -sign * pos["size"] * unit * settlement_price * rate
        pos["funding"] += cashflow
        total_funding += cashflow
        funding_events += 1
        return cashflow

    def try_open(direction_name: Literal["long", "short"], opened: Decimal, ts: int) -> PositionState | None:
        if equity <= 0:
            return None
        sign = Decimal(1) if direction_name == "long" else Decimal(-1)
        entry_side = "buy" if direction_name == "long" else "sell"
        entry = execution_price(opened, entry_side, "market", slip)
        if cfg["stop_mode"] == "percent":
            assert cfg["stop_percent"] is not None
            stop_distance = entry * cfg["stop_percent"] / Decimal(100)
        else:
            atr_value = _latest_atr(atr_stream)
            if atr_value is None:
                return None
            assert cfg["atr_stop_mult"] is not None
            stop_distance = atr_value * cfg["atr_stop_mult"]
        if stop_distance <= 0:
            return None
        stop_price = entry - sign * stop_distance
        if stop_price <= 0:
            return None

        risk_amount = equity * cfg["risk_percent"] / Decimal(100)
        size = (risk_amount / (stop_distance * unit) / lot).to_integral_value(rounding=ROUND_FLOOR) * lot
        if cfg["max_leverage"] is not None:
            max_notional = equity * cfg["max_leverage"]
            max_size = (max_notional / (entry * unit) / lot).to_integral_value(rounding=ROUND_FLOOR) * lot
            size = min(size, max_size)
        if size < minimum:
            return None

        target_price: Decimal | None = None
        if cfg["target_mode"] == "percent":
            assert cfg["target_percent"] is not None
            target_price = entry + sign * entry * cfg["target_percent"] / Decimal(100)
        elif cfg["target_mode"] == "rr":
            assert cfg["target_rr"] is not None
            target_price = entry + sign * stop_distance * cfg["target_rr"]
        if target_price is not None and target_price <= 0:
            target_price = None

        return {
            "entry_time": ts,
            "entry": entry,
            "size": size,
            "stop": stop_price,
            "target": target_price,
            "direction": direction_name,
            "extreme": entry,
            "funding": Decimal(0),
        }

    for index in range(1, len(rows)):
        if cancelled():
            raise ValueError("回测已取消")
        row = checked(rows[index], previous_row)
        previous_row = row
        bar_time = int(row[0])
        bar_end = shift(bar_time, cfg["bar"])
        opened, high, low, closed = (number(row[j]) for j in (1, 2, 3, 4))

        while funding_idx < len(funding_series) and funding_series[funding_idx][0] < bar_time:
            funding_idx += 1

        # 0. 开盘整点资金费率结算（仅对上一根收盘时已在手的持仓生效，按整点开盘价计价）。
        if funding_idx < len(funding_series) and funding_series[funding_idx][0] == bar_time:
            if position is not None:
                equity += apply_funding(position, opened, funding_series[funding_idx][1])
            funding_idx += 1

        long_signal = _check_signals(long_entries) and (trend_filter is None or trend_filter.allows("long"))
        short_signal = _check_signals(short_entries) and (trend_filter is None or trend_filter.allows("short"))

        # 1. 上一根已收盘触发主动平仓或反向信号时，在当前 K 线开盘价以市价平仓。
        if position is not None:
            if position["direction"] == "long":
                signal_exit = _check_signals(long_exits)
                reverse_exit = cfg["reverse_on_signal"] and short_signal and not long_signal
            else:
                signal_exit = _check_signals(short_exits)
                reverse_exit = cfg["reverse_on_signal"] and long_signal and not short_signal
            if signal_exit or reverse_exit:
                cause = "reverse" if (reverse_exit and not signal_exit) else "signal"
                equity += close_position(position, bar_time, opened, "market", cause, False)
                position = None

        # 2. 空仓时检查上一根已收盘的入场信号，在当前 K 线开盘价成交。
        if position is None:
            if long_signal and not short_signal:
                position = try_open("long", opened, bar_time)
            elif short_signal and not long_signal:
                position = try_open("short", opened, bar_time)

        # 3. 本根 K 线内检查止损/止盈保护单（同根同时触及按先止损）。
        if position is not None:
            is_long = position["direction"] == "long"
            exit_plan = protective_exit(opened, high, low, position["stop"], position["target"], long=is_long)
            if exit_plan is not None:
                raw_exit, cause, ambiguous = exit_plan
                order_kind = "market" if cause == "stop" else "limit"
                equity += close_position(position, bar_time, number(raw_exit), order_kind, cause, ambiguous)
                position = None

        # 3b. K 线内部资金费率结算（如 1D K 线内含 08:00/16:00 结算）：对跨过本根的在手仓位按收盘价计价。
        while funding_idx < len(funding_series) and funding_series[funding_idx][0] < bar_end:
            if position is not None:
                equity += apply_funding(position, closed, funding_series[funding_idx][1])
            funding_idx += 1

        curve.append(index, {"time": bar_time, "equity": equity})
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)

        # 4. 收盘后推进指标与大周期聚合器；仅在收盘后为下一根 K 线更新 ATR 移动止损。
        for state in streams.values():
            state.push(row)
        if trend_filter is not None:
            trend_filter.push(row)
        if position is not None and cfg["trailing_atr_mult"] is not None:
            atr_after = _latest_atr(atr_stream)
            if atr_after is not None:
                trail_distance = atr_after * cfg["trailing_atr_mult"]
                if position["direction"] == "long":
                    position["extreme"] = max(position["extreme"], high)
                    candidate = position["extreme"] - trail_distance
                    if candidate > position["stop"]:
                        position["stop"] = candidate
                else:
                    position["extreme"] = min(position["extreme"], low)
                    candidate = position["extreme"] + trail_distance
                    if candidate < position["stop"]:
                        position["stop"] = candidate

    gains = sum((max(trade["net"], Decimal(0)) for trade in trades), Decimal(0))
    losses = sum((max(-trade["net"], Decimal(0)) for trade in trades), Decimal(0))
    summary = _summarize(trades, initial_equity, equity, drawdown, total_funding, funding_events)
    assumptions: dict[str, str] = {
        "fee_rate": str(fee),
        "slippage_bps": str(slip),
        "same_bar_exit": "stop_first",
        "entry": "next_open",
        "direction": cfg["direction"],
        "stop_mode": cfg["stop_mode"],
        "target_mode": cfg["target_mode"],
        "funding": "historical" if funding_series else "none",
    }
    if cfg["trend_bar"] is not None:
        assumptions["trend_filter"] = f"{cfg['trend_bar']} EMA({cfg['trend_ema_period']})"
    if cfg["trailing_atr_mult"] is not None:
        assumptions["trailing_stop"] = f"{cfg['trailing_atr_mult']}x ATR({cfg['atr_period']})"
    if cfg["max_leverage"] is not None:
        assumptions["max_leverage"] = f"{cfg['max_leverage']}x"

    end_window = shift(int(previous_row[0]), cfg["bar"])
    in_range_funding = [item for item in funding_series if int(first[0]) <= item[0] < end_window]
    coverage: dict[str, object] = {
        "begin": int(first[0]),
        "end": int(previous_row[0]),
        "bars": len(rows),
        "funding": {
            "points": len(in_range_funding),
            "begin": in_range_funding[0][0] if in_range_funding else None,
            "end": in_range_funding[-1][0] if in_range_funding else None,
            "events": funding_events,
        },
    }

    return {
        "trades": trades,
        "equity_curve": curve.points(),
        "open_position": position,
        "final_realized_equity": equity,
        "max_drawdown": drawdown,
        "win_rate": sum(trade["net"] > 0 for trade in trades) / len(trades) if trades else None,
        "profit_factor": gains / losses if losses else None,
        "summary": summary,
        "coverage": coverage,
        "assumptions": assumptions,
    }

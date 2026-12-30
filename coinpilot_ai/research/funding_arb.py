"""期现资金费率套利回测（现货做多 + 1x 永续做空，Delta 中性）。

严格遵循零未来函数：第 i 期结算后，仅利用截至第 i 期的已结算历史滚动均值与负费率连击数
决定开仓或平仓，建仓后的收益从第 i+1 期开始计入。
"""
from collections.abc import Mapping, Sequence
from decimal import Decimal
from statistics import median
from typing import TypedDict

from coinpilot_ai.trading.models import number
from .backtest import EquityPoint


class FundingArbCycle(TypedDict):
    entry_time: int
    exit_time: int | None
    notional: Decimal
    periods: int
    gross_funding: Decimal
    costs: Decimal
    net: Decimal
    cause: str


class FundingArbSummary(TypedDict):
    periods_total: int
    periods_held: int
    utilization_pct: Decimal
    positive_rate_pct: Decimal
    avg_period_rate_pct: Decimal
    market_apr_pct: Decimal
    cycles_closed: int
    has_open_cycle: bool
    gross_funding: Decimal
    total_costs: Decimal
    net_pnl: Decimal
    return_pct: Decimal
    annualized_return_pct: Decimal
    max_drawdown: Decimal
    max_drawdown_pct: Decimal


class FundingArbResult(TypedDict):
    cycles: list[FundingArbCycle]
    open_cycle: FundingArbCycle | None
    equity_curve: list[EquityPoint]
    final_equity: Decimal
    summary: FundingArbSummary
    coverage: dict[str, object]
    assumptions: dict[str, str]


class _NormalizedArbConfig(TypedDict):
    lookback_periods: int
    entry_annualized_pct: Decimal
    exit_annualized_pct: Decimal
    exit_neg_streak: int
    allocation_pct: Decimal
    spot_fee_rate: Decimal
    swap_fee_rate: Decimal
    slippage_bps: Decimal


def _positive_int(value: object, label: str, *, minimum: int = 1, maximum: int = 500) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{label} 须为 {minimum}—{maximum} 的整数")
    return parsed


def _normalize_config(config: Mapping[str, object]) -> _NormalizedArbConfig:
    lookback = _positive_int(config.get("lookback_periods", 9), "滚动窗口期数", minimum=1, maximum=300)
    entry_apr = number(config.get("entry_annualized_pct", "10"), "开仓年化阈值")
    exit_apr = number(config.get("exit_annualized_pct", "2"), "平仓年化阈值")
    if entry_apr < exit_apr:
        raise ValueError("开仓年化阈值不能低于平仓年化阈值")
    neg_streak = _positive_int(config.get("exit_neg_streak", 2), "连续负费率离场期数", minimum=1, maximum=100)
    allocation = number(config.get("allocation_pct", "50"), "仓位利用率 %", positive=True)
    if not Decimal(0) < allocation <= Decimal(100):
        raise ValueError("仓位利用率须在 0—100% 之间（现货多+1x永续空标准为 50%）")
    spot_fee = number(config.get("spot_fee_rate", "0.001"), "现货手续费率")
    swap_fee = number(config.get("swap_fee_rate", "0.0005"), "合约手续费率")
    slippage = number(config.get("slippage_bps", "2"), "滑点 bps")
    if not Decimal(0) <= spot_fee <= Decimal(1) or not Decimal(0) <= swap_fee <= Decimal(1):
        raise ValueError("手续费率须在 0—1 之间")
    if not Decimal(0) <= slippage < Decimal(10000):
        raise ValueError("滑点须在 0—10000 基点之间")
    return {
        "lookback_periods": lookback,
        "entry_annualized_pct": entry_apr,
        "exit_annualized_pct": exit_apr,
        "exit_neg_streak": neg_streak,
        "allocation_pct": allocation,
        "spot_fee_rate": spot_fee,
        "swap_fee_rate": swap_fee,
        "slippage_bps": slippage,
    }


def _periods_per_year(stamps: list[int]) -> Decimal:
    if len(stamps) < 2:
        return Decimal(1095)
    diffs = [b - a for a, b in zip(stamps, stamps[1:]) if b > a]
    if not diffs:
        return Decimal(1095)
    step_ms = Decimal(str(median(diffs)))
    year_ms = Decimal(365 * 24 * 3600 * 1000)
    return year_ms / step_ms


def run_funding_arb_backtest(
    funding_rates: Sequence[tuple[int, Decimal]],
    config: Mapping[str, object] | None = None,
    *,
    initial: object = "10000",
) -> FundingArbResult:
    cfg = _normalize_config(config or {})
    initial_equity = number(initial, "初始资金", positive=True)
    if len(funding_rates) < 2:
        raise ValueError("至少需要 2 条历史资金费率记录才能运行套利回测")

    by_time: dict[int, Decimal] = {}
    for stamp, rate in funding_rates:
        ts = int(stamp)
        val = number(rate, "funding_rate")
        if ts <= 0 or not val.is_finite():
            raise ValueError("历史资金费率记录无效")
        by_time[ts] = val
    series = sorted(by_time.items(), key=lambda item: item[0])
    stamps = [item[0] for item in series]
    rates = [item[1] for item in series]
    periods_year = _periods_per_year(stamps)

    # 单次建仓或平仓同时涉及现货与永续两条腿。
    one_side_cost = cfg["spot_fee_rate"] + cfg["swap_fee_rate"] + Decimal(2) * cfg["slippage_bps"] / Decimal(10000)
    alloc_ratio = cfg["allocation_pct"] / Decimal(100)

    equity = initial_equity
    peak = equity
    max_drawdown = Decimal(0)
    curve: list[EquityPoint] = []
    cycles: list[FundingArbCycle] = []
    active: FundingArbCycle | None = None

    window: list[Decimal] = []
    neg_streak = 0
    periods_held = 0
    total_gross = Decimal(0)
    total_costs = Decimal(0)

    for stamp, rate in series:
        # 1. 若本期开始前已在手，按永续做空方向收取本期资金费率（正费率收钱，负费率付钱）。
        if active is not None:
            cashflow = active["notional"] * rate
            equity += cashflow
            total_gross += cashflow
            active["gross_funding"] += cashflow
            active["net"] += cashflow
            active["periods"] += 1
            periods_held += 1

        # 2. 更新截至本期的已结算滚动窗口与负费率连击数。
        window.append(rate)
        if len(window) > cfg["lookback_periods"]:
            window.pop(0)
        neg_streak = neg_streak + 1 if rate < 0 else 0

        # 3. 滚动窗口预热完成后，根据已结算均值决定平仓或建仓（仅对下一期生效）。
        if len(window) == cfg["lookback_periods"]:
            avg_rate = sum(window, Decimal(0)) / Decimal(len(window))
            rolling_apr = avg_rate * periods_year * Decimal(100)
            if active is not None:
                exit_cause: str | None = None
                if neg_streak >= cfg["exit_neg_streak"]:
                    exit_cause = "neg_streak"
                elif rolling_apr <= cfg["exit_annualized_pct"]:
                    exit_cause = "low_apr"
                if exit_cause is not None:
                    exit_cost = active["notional"] * one_side_cost
                    equity -= exit_cost
                    total_costs += exit_cost
                    active["costs"] += exit_cost
                    active["net"] -= exit_cost
                    active["exit_time"] = stamp
                    active["cause"] = exit_cause
                    cycles.append(active)
                    active = None
            elif equity > 0 and rolling_apr >= cfg["entry_annualized_pct"] and rate > 0:
                notional = equity * alloc_ratio
                entry_cost = notional * one_side_cost
                if equity > entry_cost:
                    equity -= entry_cost
                    total_costs += entry_cost
                    active = {
                        "entry_time": stamp,
                        "exit_time": None,
                        "notional": notional,
                        "periods": 0,
                        "gross_funding": Decimal(0),
                        "costs": entry_cost,
                        "net": -entry_cost,
                        "cause": "open",
                    }

        curve.append({"time": stamp, "equity": equity})
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)

    periods_total = len(series)
    net_pnl = equity - initial_equity
    return_pct = (net_pnl / initial_equity * Decimal(100)) if initial_equity else Decimal(0)
    span_days = Decimal(max(1, stamps[-1] - stamps[0])) / Decimal(86400 * 1000)
    annualized_return_pct = (return_pct * Decimal(365) / span_days) if span_days > 0 else Decimal(0)
    max_dd_pct = (max_drawdown / initial_equity * Decimal(100)) if initial_equity else Decimal(0)
    avg_period_rate = sum(rates, Decimal(0)) / Decimal(periods_total)
    market_apr_pct = avg_period_rate * periods_year * Decimal(100)
    positive_pct = Decimal(sum(1 for r in rates if r > 0)) / Decimal(periods_total) * Decimal(100)
    utilization_pct = Decimal(periods_held) / Decimal(periods_total) * Decimal(100)

    summary: FundingArbSummary = {
        "periods_total": periods_total,
        "periods_held": periods_held,
        "utilization_pct": utilization_pct,
        "positive_rate_pct": positive_pct,
        "avg_period_rate_pct": avg_period_rate * Decimal(100),
        "market_apr_pct": market_apr_pct,
        "cycles_closed": len(cycles),
        "has_open_cycle": active is not None,
        "gross_funding": total_gross,
        "total_costs": total_costs,
        "net_pnl": net_pnl,
        "return_pct": return_pct,
        "annualized_return_pct": annualized_return_pct,
        "max_drawdown": max_drawdown,
        "max_drawdown_pct": max_dd_pct,
    }
    assumptions = {
        "model": "delta_neutral_spot_long_swap_short",
        "allocation_pct": str(cfg["allocation_pct"]),
        "one_side_cost_pct": f"{one_side_cost * Decimal(100):.4f}%",
        "lookback_periods": str(cfg["lookback_periods"]),
        "entry_apr_pct": str(cfg["entry_annualized_pct"]),
        "exit_apr_pct": str(cfg["exit_annualized_pct"]),
        "exit_neg_streak": str(cfg["exit_neg_streak"]),
        "basis_risk": "ignored_in_v1",
    }
    coverage: dict[str, object] = {
        "begin": stamps[0],
        "end": stamps[-1],
        "periods": periods_total,
        "span_days": float(span_days),
    }
    return {
        "cycles": cycles,
        "open_cycle": active,
        "equity_curve": curve,
        "final_equity": equity,
        "summary": summary,
        "coverage": coverage,
        "assumptions": assumptions,
    }

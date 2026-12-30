"""多币种等权组合回测引擎：复用法定单币引擎，按时间轴精确对齐合并组合权益与回撤。"""
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import TypedDict

from coinpilot_ai.indicators.catalog import BUILTIN_CATALOG, IndicatorCatalog
from coinpilot_ai.trading.models import number
from .backtest import BacktestResult, CurveWindow, EquityPoint, run_backtest, validate_strategy

DEFAULT_PORTFOLIO_SYMBOLS: tuple[str, ...] = (
    "BTC-USDT-SWAP",
    "ETH-USDT-SWAP",
    "SOL-USDT-SWAP",
    "BNB-USDT-SWAP",
    "XRP-USDT-SWAP",
    "DOGE-USDT-SWAP",
    "AVAX-USDT-SWAP",
    "LINK-USDT-SWAP",
)


class AssetBacktestRow(TypedDict):
    instrument: str
    bars: int
    trade_count: int
    initial_equity: Decimal
    final_equity: Decimal
    return_pct: Decimal
    max_drawdown: Decimal
    max_drawdown_pct: Decimal
    win_rate: float | None
    profit_factor: Decimal | None
    payoff_ratio: Decimal | None
    gross_pnl: Decimal
    total_fees: Decimal
    total_funding: Decimal
    funding_events: int
    net_pnl: Decimal
    long_trades: int
    long_net: Decimal
    short_trades: int
    short_net: Decimal


class PortfolioSummary(TypedDict):
    symbol_count: int
    profitable_symbols: int
    trade_count: int
    gross_pnl: Decimal
    total_fees: Decimal
    total_funding: Decimal
    funding_events: int
    net_pnl: Decimal
    return_pct: Decimal
    max_drawdown_pct: Decimal
    avg_single_drawdown_pct: Decimal
    drawdown_reduction_pct: Decimal
    fee_drag_pct: Decimal
    long_trades: int
    long_net: Decimal
    short_trades: int
    short_net: Decimal


class PortfolioBacktestResult(TypedDict):
    assets: list[AssetBacktestRow]
    equity_curve: list[EquityPoint]
    initial_equity: Decimal
    final_equity: Decimal
    max_drawdown: Decimal
    win_rate: float | None
    profit_factor: Decimal | None
    summary: PortfolioSummary
    coverage: dict[str, object]
    assumptions: dict[str, str]


def run_portfolio_backtest(
    datasets: Mapping[str, Sequence[object]],
    strategy: Mapping[str, object],
    specs: Mapping[str, Mapping[str, object]],
    *,
    initial: object = "10000",
    fee_rate: object = "0.0005",
    slippage_bps: object = "0",
    funding_rates_by_symbol: Mapping[str, Sequence[tuple[int, Decimal]]] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
    catalog: IndicatorCatalog = BUILTIN_CATALOG,
) -> PortfolioBacktestResult:
    validate_strategy(strategy, catalog=catalog)
    symbols = list(datasets.keys())
    if not symbols:
        raise ValueError("组合回测至少需要选择一个合约")
    initial_equity = number(initial, "初始资金", positive=True)
    per_symbol_initial = initial_equity / Decimal(len(symbols))

    per_results: dict[str, BacktestResult] = {}
    for sym in symbols:
        if cancelled():
            raise ValueError("组合回测已取消")
        if sym not in specs:
            raise ValueError(f"缺少合约规格：{sym}")
        rows = datasets[sym]
        funding_rates = funding_rates_by_symbol.get(sym) if funding_rates_by_symbol is not None else None
        per_results[sym] = run_backtest(
            rows,
            strategy,
            specs[sym],
            initial=per_symbol_initial,
            fee_rate=fee_rate,
            slippage_bps=slippage_bps,
            funding_rates=funding_rates,
            cancelled=cancelled,
            catalog=catalog,
        )

    # 沿所有标的的联合时间轴采用前值填充（LOCF）对齐组合权益，避免除不尽漂移。
    all_times = sorted({point["time"] for res in per_results.values() for point in res["equity_curve"]})
    cursors: dict[str, int] = {sym: 0 for sym in symbols}
    latest_deltas: dict[str, Decimal] = {sym: Decimal(0) for sym in symbols}

    curve = CurveWindow()
    peak = initial_equity
    max_drawdown = Decimal(0)
    for idx, ts in enumerate(all_times):
        for sym in symbols:
            points = per_results[sym]["equity_curve"]
            pos = cursors[sym]
            while pos < len(points) and points[pos]["time"] <= ts:
                latest_deltas[sym] = points[pos]["equity"] - per_symbol_initial
                pos += 1
            cursors[sym] = pos
        total_equity = initial_equity + sum(latest_deltas.values(), Decimal(0))
        curve.append(idx, {"time": ts, "equity": total_equity})
        peak = max(peak, total_equity)
        max_drawdown = max(max_drawdown, peak - total_equity)

    assets: list[AssetBacktestRow] = []
    total_gross = Decimal(0)
    total_fees = Decimal(0)
    total_funding = Decimal(0)
    total_funding_events = 0
    total_net = Decimal(0)
    total_trades = 0
    total_wins = 0
    total_gains = Decimal(0)
    total_losses = Decimal(0)
    long_trades = 0
    long_net = Decimal(0)
    short_trades = 0
    short_net = Decimal(0)
    profitable_symbols = 0
    single_dd_sum = Decimal(0)

    for sym in symbols:
        res = per_results[sym]
        s = res["summary"]
        bars_val = res["coverage"].get("bars", 0)
        bars_count = bars_val if isinstance(bars_val, int) else 0
        assets.append({
            "instrument": sym,
            "bars": bars_count,
            "trade_count": s["trade_count"],
            "initial_equity": per_symbol_initial,
            "final_equity": res["final_realized_equity"],
            "return_pct": s["return_pct"],
            "max_drawdown": res["max_drawdown"],
            "max_drawdown_pct": s["max_drawdown_pct"],
            "win_rate": res["win_rate"],
            "profit_factor": res["profit_factor"],
            "payoff_ratio": s["payoff_ratio"],
            "gross_pnl": s["gross_pnl"],
            "total_fees": s["total_fees"],
            "total_funding": s["total_funding"],
            "funding_events": s["funding_events"],
            "net_pnl": s["net_pnl"],
            "long_trades": s["long_trades"],
            "long_net": s["long_net"],
            "short_trades": s["short_trades"],
            "short_net": s["short_net"],
        })
        total_gross += s["gross_pnl"]
        total_fees += s["total_fees"]
        total_funding += s["total_funding"]
        total_funding_events += s["funding_events"]
        total_net += s["net_pnl"]
        total_trades += s["trade_count"]
        long_trades += s["long_trades"]
        long_net += s["long_net"]
        short_trades += s["short_trades"]
        short_net += s["short_net"]
        single_dd_sum += s["max_drawdown_pct"]
        if s["net_pnl"] > 0:
            profitable_symbols += 1
        for trade in res["trades"]:
            if trade["net"] > 0:
                total_wins += 1
                total_gains += trade["net"]
            elif trade["net"] < 0:
                total_losses += -trade["net"]

    assets.sort(key=lambda row: row["net_pnl"], reverse=True)
    final_equity = initial_equity + total_net
    return_pct = (total_net / initial_equity * Decimal(100)) if initial_equity else Decimal(0)
    max_drawdown_pct = (max_drawdown / initial_equity * Decimal(100)) if initial_equity else Decimal(0)
    avg_single_dd_pct = single_dd_sum / Decimal(len(symbols))
    dd_reduction_pct = avg_single_dd_pct - max_drawdown_pct
    fee_drag_pct = (total_fees / initial_equity * Decimal(100)) if initial_equity else Decimal(0)

    summary: PortfolioSummary = {
        "symbol_count": len(symbols),
        "profitable_symbols": profitable_symbols,
        "trade_count": total_trades,
        "gross_pnl": total_gross,
        "total_fees": total_fees,
        "total_funding": total_funding,
        "funding_events": total_funding_events,
        "net_pnl": total_net,
        "return_pct": return_pct,
        "max_drawdown_pct": max_drawdown_pct,
        "avg_single_drawdown_pct": avg_single_dd_pct,
        "drawdown_reduction_pct": dd_reduction_pct,
        "fee_drag_pct": fee_drag_pct,
        "long_trades": long_trades,
        "long_net": long_net,
        "short_trades": short_trades,
        "short_net": short_net,
    }

    first_res = per_results[symbols[0]]
    assumptions = dict(first_res["assumptions"])
    assumptions["allocation"] = f"equal_weight_{len(symbols)}"

    coverage: dict[str, object] = {
        "symbols": symbols,
        "begin": all_times[0] if all_times else None,
        "end": all_times[-1] if all_times else None,
        "points": len(all_times),
    }

    return {
        "assets": assets,
        "equity_curve": curve.points(),
        "initial_equity": initial_equity,
        "final_equity": final_equity,
        "max_drawdown": max_drawdown,
        "win_rate": (total_wins / total_trades) if total_trades else None,
        "profit_factor": (total_gains / total_losses) if total_losses else None,
        "summary": summary,
        "coverage": coverage,
        "assumptions": assumptions,
    }

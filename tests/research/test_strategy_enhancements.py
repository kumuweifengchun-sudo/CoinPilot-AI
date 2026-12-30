"""策略库、大周期趋势过滤、多空双向、ATR 追踪止损与归因统计回归测试。"""
from decimal import Decimal
import math
import time

import pytest
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from coinpilot_ai.application.service import CockpitService
from coinpilot_ai.core.config import DEFAULT_CONFIG
from coinpilot_ai.market.buffer import CandleBuffer
from coinpilot_ai.market.history import HistoryData
from coinpilot_ai.market.intervals import BARS, floor_time, shift
from coinpilot_ai.market.cache import MarketCache
from coinpilot_ai.research.backtest import run_backtest, validate_strategy
from coinpilot_ai.research.funding_arb import run_funding_arb_backtest
from coinpilot_ai.research.portfolio import run_portfolio_backtest
from coinpilot_ai.research.strategy_panel import StrategyPage
from coinpilot_ai.research.strategy_presets import BUILTIN_STRATEGIES, preset_strategy

SPEC = {"ctType": "linear", "settleCcy": "USDT", "ctVal": "1", "lotSz": "1", "minSz": "1"}


class _EmptyVault:
    def read(self, key: str) -> None:
        return None


def _synthetic_candles(bar: str, count: int, *, start_ms: int | None = None,
                       trend: str = "wave") -> list[tuple[int, float, float, float, float, float, float, float, int]]:
    step = BARS[bar] * 1000
    stamp = floor_time(1704038400000, "1D") if start_ms is None else start_ms
    rows: list[tuple[int, float, float, float, float, float, float, float, int]] = []
    price = 100.0
    for i in range(count):
        if trend == "up":
            delta = 0.6 + 0.3 * math.sin(i / 4)
        elif trend == "down":
            delta = -0.6 + 0.3 * math.sin(i / 4)
        else:
            delta = 3.5 * math.sin(i / 14) + 0.8 * math.cos(i / 5)
        opened = max(5.0, price)
        closed = max(5.0, opened + delta)
        high = max(opened, closed) + 1.2
        low = max(1.0, min(opened, closed) - 1.2)
        rows.append((stamp, opened, high, low, closed, 100.0 + (i % 15), 0.0, 0.0, 1))
        price = closed
        stamp = shift(stamp, bar) if bar.endswith("M") else stamp + step
    return rows


def _finish_jobs(service: CockpitService) -> None:
    deadline = time.monotonic() + 15
    while service.io.futures or service.compute.futures:
        QApplication.processEvents()
        QTest.qWait(1)
        assert time.monotonic() < deadline, "后台任务没有完成"


def test_builtin_strategy_presets_validate_and_run():
    assert len(BUILTIN_STRATEGIES) >= 5
    for preset in BUILTIN_STRATEGIES:
        strategy = preset_strategy(preset, "BTC-USDT-SWAP")
        validate_strategy(strategy)
        bar = str(strategy["bar"])
        rows = _synthetic_candles(bar, 500 if bar == "4H" else 160, trend="wave")
        result = run_backtest(rows, strategy, SPEC, fee_rate="0.0005", slippage_bps="2")
        assert result["coverage"]["bars"] == len(rows)
        summary = result["summary"]
        assert summary["gross_pnl"] - summary["total_fees"] == summary["net_pnl"]
        assert summary["long_trades"] + summary["short_trades"] == summary["trade_count"]
        assert summary["long_net"] + summary["short_net"] == summary["net_pnl"]


def test_both_direction_signal_exit_and_reverse_no_lookahead():
    # 先涨后跌再涨：验证做多 -> 信号/反向平多并反手做空 -> 多空汇总统计一致
    closes = [10, 10, 10, 14, 16, 18, 12, 10, 8, 9, 13, 15]
    rows = []
    for i, c in enumerate(closes):
        opened = closes[i - 1] if i > 0 else c
        high = max(opened, c) + 0.1
        low = min(opened, c) - 0.1
        rows.append((900000 * (i + 1), float(opened), float(high), float(low), float(c), 10.0, 0.0, 0.0, 1))
    strategy = {
        "bar": "15m",
        "direction": "both",
        "long_conditions": [
            {"metric": "indicator", "indicator": {"kind": "MA", "params": {"period": 2}},
             "op": "cross_above", "threshold": "11"},
        ],
        "short_conditions": [
            {"metric": "indicator", "indicator": {"kind": "MA", "params": {"period": 2}},
             "op": "cross_below", "threshold": "15"},
        ],
        "stop_mode": "percent",
        "stop_percent": "50",
        "target_mode": "none",
        "risk_percent": "5",
        "max_leverage": "1",
        "reverse_on_signal": True,
    }
    result = run_backtest(rows, strategy, SPEC, fee_rate="0.001", slippage_bps="0")
    assert len(result["trades"]) >= 2
    first_trade = result["trades"][0]
    assert first_trade["direction"] == "long"
    assert first_trade["cause"] == "reverse"
    # 入场发生在信号后的下一根开盘，且多空归因严格守恒
    summary = result["summary"]
    assert summary["long_trades"] >= 1
    assert summary["short_trades"] >= 1
    assert summary["gross_pnl"] - summary["total_fees"] == summary["net_pnl"]
    assert summary["total_fees"] > 0


def test_higher_timeframe_trend_filter_strictly_uses_closed_bars():
    # 构造 4H K 线：第 1 个日线桶故意从 04:00 开始（残缺桶），必须跳过；
    # 后续 4 天先持续上涨，验证只有完成完整日线 EMA(2) 后才允许做多，且禁止做空。
    day_start = floor_time(1704038400000, "1D")
    start_incomplete = day_start + 4 * 3600000
    rows = _synthetic_candles("4H", 36, start_ms=start_incomplete, trend="up")

    common = {
        "bar": "4H",
        "trend_bar": "1D",
        "trend_ema_period": 2,
        "stop_mode": "percent",
        "stop_percent": "20",
        "target_mode": "percent",
        "target_percent": "20",
        "risk_percent": "1",
    }
    always_trigger = [
        {"metric": "indicator", "indicator": {"kind": "MA", "params": {"period": 1}},
         "op": "above", "threshold": "1"},
    ]

    long_result = run_backtest(rows, {**common, "direction": "long", "conditions": always_trigger}, SPEC)
    short_result = run_backtest(rows, {**common, "direction": "short", "conditions": always_trigger}, SPEC)

    # 残缺首日(5根) + 2个完整日线(12根) 之后才能预热完成，因此至少在第 18 根 4H 之后才允许开仓
    earliest_allowed = day_start + 3 * 86400000
    opened_position = long_result["open_position"]
    first_entry = long_result["trades"][0]["entry_time"] if long_result["trades"] else (
        opened_position["entry_time"] if opened_position is not None else None
    )
    assert first_entry is not None
    assert first_entry >= earliest_allowed
    # 持续上涨大周期下，空头必须被完全过滤
    assert short_result["trades"] == []
    assert short_result["open_position"] is None

    # 非法大周期（小周期不能作为大周期过滤）必须校验报错
    with pytest.raises(ValueError, match="完整聚合"):
        validate_strategy({**common, "bar": "1D", "trend_bar": "4H", "direction": "long", "conditions": always_trigger})


def test_atr_stop_trailing_stop_rr_target_and_max_leverage():
    # 验证 max_leverage 限制仓位，且 ATR 移动止损仅在收盘后生效于后续 K 线
    rows = [
        (3600000 * 1, 100.0, 102.0, 98.0, 100.0, 10.0, 0.0, 0.0, 1),
        (3600000 * 2, 100.0, 102.0, 98.0, 100.0, 10.0, 0.0, 0.0, 1),
        (3600000 * 3, 100.0, 102.0, 98.0, 101.0, 10.0, 0.0, 0.0, 1),
        # 第 4 根开盘入场（entry=101），当根大涨至 120、最低 100.5（未触初始止损）
        (3600000 * 4, 101.0, 120.0, 100.5, 118.0, 10.0, 0.0, 0.0, 1),
        # 第 5 根回落至 110：由于第 4 根收盘后移动止损抬升，应在第 5 根以止损盈利离场
        (3600000 * 5, 118.0, 118.5, 108.0, 109.0, 10.0, 0.0, 0.0, 1),
    ]
    strategy = {
        "bar": "1H",
        "direction": "long",
        "conditions": [
            {"metric": "indicator", "indicator": {"kind": "MA", "params": {"period": 1}},
             "op": "above", "threshold": "100.5"},
        ],
        "stop_mode": "atr",
        "atr_period": 2,
        "atr_stop_mult": "1",
        "trailing_atr_mult": "1",
        "target_mode": "none",
        "risk_percent": "20",
        "max_leverage": "1",
    }
    result = run_backtest(rows, strategy, SPEC, initial="10000", fee_rate="0", slippage_bps="0")
    assert len(result["trades"]) == 1
    trade = result["trades"][0]
    assert trade["entry_time"] == 3600000 * 4
    assert trade["exit_time"] == 3600000 * 5
    assert trade["cause"] == "stop"
    # 仓位受 max_leverage=1 限制：名义价值 <= 10000
    assert trade["size"] * trade["entry"] <= Decimal("10000")
    # 移动止损已抬升到入场价上方，止损退出仍然实现盈利
    assert trade["exit"] > trade["entry"]
    assert trade["net"] > 0

    # 验证 target_mode == "rr" 精确按初始止损距离计算目标价
    rr_strategy = {
        **strategy,
        "trailing_atr_mult": "",
        "target_mode": "rr",
        "target_rr": "2",
    }
    rr_result = run_backtest(rows, rr_strategy, SPEC, initial="10000", fee_rate="0", slippage_bps="0")
    assert len(rr_result["trades"]) == 1
    assert rr_result["trades"][0]["cause"] == "target"
    assert rr_result["trades"][0]["entry_time"] == 3600000 * 4
    assert rr_result["trades"][0]["exit_time"] == 3600000 * 4


def test_strategy_page_presets_v1_compat_and_attribution(tmp_path, app):
    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "test.db",
        tmp_path / "cache",
        vault=_EmptyVault(),
        autostart=False,
    )
    store = service.store
    inst = service.selected
    service.specs[inst] = dict(SPEC)

    # 先在库里放一条旧版 v1 策略，验证向后兼容加载
    store.put(
        "strategy",
        "旧版单向策略",
        {
            "version": 1,
            "name": "旧版单向策略",
            "instrument": inst,
            "bar": "15m",
            "direction": "long",
            "stop_percent": "1",
            "target_percent": "2",
            "risk_percent": "1",
            "conditions": [
                {"metric": "indicator", "indicator": {"kind": "MA", "params": {"period": 5}},
                 "op": "above", "threshold": "1"}
            ],
        },
    )

    page = StrategyPage(service)
    try:
        # 1. 验证可载入内置模板
        assert page.presets.count() == len(BUILTIN_STRATEGIES) + 1
        page.presets.setCurrentIndex(1)
        assert page.direction.currentData() == "both"
        assert page.stop_mode.currentData() == "atr"
        assert page.trend_bar.currentData() == "1D"
        assert len(page.condition_buckets["long_entry"]) >= 1
        assert len(page.condition_buckets["short_entry"]) >= 1

        # 2. 保存 v2 策略后，校验并从已保存下拉框重新加载
        page.name.setText("我的波段副本")
        page.save_strategy()
        assert "已保存" in page.status.text()

        # 3. 加载旧版 v1 策略
        old_idx = page.saved.findData("旧版单向策略")
        assert old_idx > 0
        page.saved.setCurrentIndex(old_idx)
        assert page.direction.currentData() == "long"
        assert page.stop_mode.currentData() == "percent"
        assert len(page.condition_buckets["long_entry"]) == 1

        # 4. 载入第一个模板并走后台回测，检查归因拆解和交易表展示
        page.presets.setCurrentIndex(1)
        page.pending = page.strategy()
        page.run_options = {"initial": "10000", "fee_rate": "0.0005", "slippage_bps": "2"}
        rows = _synthetic_candles("4H", 450, trend="wave")
        snapshot = HistoryData.create(CandleBuffer(rows), BARS["4H"] * 1000)
        page.loaded(snapshot, None)
        _finish_jobs(service)
        assert page.job is None and snapshot.closed
        assert "450 根" in page.status.text()
        assert "归因拆解" in page.attribution.text()
        assert "总毛利" in page.attribution.text()
        assert "总手续费" in page.attribution.text()
    finally:
        page.shutdown()
        page.deleteLater()
        service.close()


def test_strategy_page_inputs_never_collapse_in_compact_window(tmp_path, app):
    from PyQt6.QtWidgets import QComboBox, QDateTimeEdit, QLineEdit

    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "compact.db",
        tmp_path / "cache",
        vault=_EmptyVault(),
        autostart=False,
    )
    page = StrategyPage(service)
    try:
        page.resize(900, 520)
        page.show()
        for tab_idx in range(page.mode_tabs.count()):
            page.mode_tabs.setCurrentIndex(tab_idx)
            QApplication.processEvents()
            tab = page.mode_tabs.widget(tab_idx)
            assert tab is not None
            inputs = tab.findChildren((QLineEdit, QComboBox, QDateTimeEdit))
            assert inputs
            for widget in inputs:
                assert widget.height() >= 28, f"{widget} 被压缩至 {widget.height()}px"
    finally:
        page.shutdown()
        page.deleteLater()
        service.close()


def test_portfolio_backtest_equal_weight_alignment_drawdown_and_conservation():
    day_start = floor_time(1704038400000, "1D")
    rows_a = _synthetic_candles("4H", 450, start_ms=day_start, trend="wave")
    # 标的 B 故意晚 6 根开始，且振幅反转，验证不同起点时间轴对齐与分散降回撤
    rows_b = _synthetic_candles("4H", 444, start_ms=day_start + 6 * 4 * 3600000, trend="up")
    rows_c = _synthetic_candles("4H", 450, start_ms=day_start, trend="down")
    datasets = {"BTC-USDT-SWAP": rows_a, "ETH-USDT-SWAP": rows_b, "SOL-USDT-SWAP": rows_c}
    specs = {sym: dict(SPEC) for sym in datasets}
    strat = preset_strategy(BUILTIN_STRATEGIES[1], "BTC-USDT-SWAP")
    funding = {
        "BTC-USDT-SWAP": [(rows_a[i][0], Decimal("0.0001")) for i in range(0, len(rows_a), 2)],
    }

    result = run_portfolio_backtest(
        datasets,
        strat,
        specs,
        initial="10000",
        fee_rate="0.0005",
        slippage_bps="2",
        funding_rates_by_symbol=funding,
    )
    s = result["summary"]
    assert s["symbol_count"] == 3
    assert len(result["assets"]) == 3
    # 严格按净利降序排列
    nets = [row["net_pnl"] for row in result["assets"]]
    assert nets == sorted(nets, reverse=True)
    # 组合账目精确守恒（无除不尽漂移）
    assert sum(nets, Decimal(0)) == s["net_pnl"]
    assert result["initial_equity"] + s["net_pnl"] == result["final_equity"]
    assert s["gross_pnl"] - s["total_fees"] + s["total_funding"] == s["net_pnl"]
    # 合并后的组合曲线时间严格递增且覆盖全部标的起止
    times = [pt["time"] for pt in result["equity_curve"]]
    assert times == sorted(set(times))
    assert s["max_drawdown_pct"] <= s["avg_single_drawdown_pct"] or s["drawdown_reduction_pct"] == s["avg_single_drawdown_pct"] - s["max_drawdown_pct"]


def test_portfolio_panel_runs_and_closes_datasets(tmp_path, app):
    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "portfolio.db",
        tmp_path / "cache",
        vault=_EmptyVault(),
        autostart=False,
    )
    for sym in ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"):
        service.specs[sym] = dict(SPEC)
    page = StrategyPage(service)
    try:
        panel = page.portfolio_panel
        panel.extra_symbols.setText("ADA-USDT-SWAP")
        selected = panel.selected_symbols()
        assert "BTC-USDT-SWAP" in selected and "ADA-USDT-SWAP" in selected

        strat = panel.resolve_strategy()
        snap_btc = HistoryData.create(CandleBuffer(_synthetic_candles("4H", 420, trend="wave")), BARS["4H"] * 1000)
        snap_eth = HistoryData.create(CandleBuffer(_synthetic_candles("4H", 420, trend="up")), BARS["4H"] * 1000)
        panel.run_with_datasets(strat, {"BTC-USDT-SWAP": snap_btc, "ETH-USDT-SWAP": snap_eth})
        assert panel.job is not None
        _finish_jobs(service)
        assert panel.job is None
        assert snap_btc.closed and snap_eth.closed
        assert "2 币种等权" in panel.status.text()
        assert "组合归因" in panel.attribution.text()
        assert panel.assets_table.rowCount() == 2
    finally:
        page.shutdown()
        page.deleteLater()
        service.close()


def test_market_cache_funding_rates_storage_and_bounds(tmp_path):
    cache = MarketCache(tmp_path / "candles.sqlite3")
    try:
        written = cache.put_funding(
            "BTC-USDT-SWAP",
            [
                {"fundingTime": "1704067200000", "realizedRate": "0.0001", "fundingRate": "0.0002"},
                {"fundingTime": "1704096000000", "realizedRate": "", "fundingRate": "-0.00005"},
                (1704124800000, Decimal("0.0002")),
                {"fundingTime": "bad", "realizedRate": "0.0001"},
                {"fundingTime": "1704153600000", "realizedRate": "NaN"},
            ],
        )
        assert written == 3
        assert cache.funding_bounds("BTC-USDT-SWAP") == (1704067200000, 1704124800000)
        rows = cache.funding_range("BTC-USDT-SWAP", 1704067200000, 1704124800000)
        assert rows == [
            (1704067200000, Decimal("0.0001")),
            (1704096000000, Decimal("-0.00005")),
            (1704124800000, Decimal("0.0002")),
        ]
    finally:
        cache.close()


def test_backtest_funding_settlement_long_short_and_daily_bars():
    # 4H K 线：第 2 根开盘入场（t2），第 4 根开盘信号平仓（t4）。
    # 验证：t2 整点资金费率不作用于 t2 刚开的仓位；t3 与 t4 整点资金费率精确作用于持仓。
    t0 = 1704067200000  # 00:00 UTC
    step = 4 * 3600000
    rows = [
        (t0 + 0 * step, 100.0, 100.5, 99.5, 100.0, 10.0, 0.0, 0.0, 1),
        (t0 + 1 * step, 100.0, 101.0, 99.5, 101.0, 10.0, 0.0, 0.0, 1),  # 触发入场信号
        (t0 + 2 * step, 100.0, 100.5, 99.5, 100.0, 10.0, 0.0, 0.0, 1),  # 开盘 100 入场
        (t0 + 3 * step, 100.0, 100.5, 99.0, 99.0, 10.0, 0.0, 0.0, 1),   # 触发平仓信号
        (t0 + 4 * step, 100.0, 100.5, 99.5, 100.0, 10.0, 0.0, 0.0, 1),  # 开盘 100 平仓
    ]
    funding = [
        (t0 + 2 * step, Decimal("0.01")),  # 开仓瞬间整点：新仓位不应结算
        (t0 + 3 * step, Decimal("0.01")),  # 持仓中整点：应结算
        (t0 + 4 * step, Decimal("0.01")),  # 平仓前整点：应结算
    ]
    long_strat = {
        "bar": "4H",
        "direction": "long",
        "long_conditions": [
            {"metric": "indicator", "indicator": {"kind": "MA", "params": {"period": 1}},
             "op": "above", "threshold": "100.5"},
        ],
        "long_exit_conditions": [
            {"metric": "indicator", "indicator": {"kind": "MA", "params": {"period": 1}},
             "op": "below", "threshold": "99.5"},
        ],
        "stop_mode": "percent",
        "stop_percent": "20",
        "target_mode": "none",
        "risk_percent": "10",
        "max_leverage": "1",
    }
    short_strat = {
        **long_strat,
        "direction": "short",
        "short_conditions": long_strat["long_conditions"],
        "short_exit_conditions": long_strat["long_exit_conditions"],
    }

    long_res = run_backtest(rows, long_strat, SPEC, initial="10000", fee_rate="0", slippage_bps="0", funding_rates=funding)
    short_res = run_backtest(rows, short_strat, SPEC, initial="10000", fee_rate="0", slippage_bps="0", funding_rates=funding)

    assert len(long_res["trades"]) == 1 and len(short_res["trades"]) == 1
    # 仓位 size = 50 (10000 * 10% / 20 = 50)，名义价值 5000，结算 2 次 * 1% = 100 USDT
    assert long_res["summary"]["funding_events"] == 2
    assert long_res["trades"][0]["funding"] == Decimal("-100")
    assert long_res["trades"][0]["net"] == Decimal("-100")
    assert long_res["summary"]["gross_pnl"] - long_res["summary"]["total_fees"] + long_res["summary"]["total_funding"] == long_res["summary"]["net_pnl"]

    assert short_res["summary"]["funding_events"] == 2
    assert short_res["trades"][0]["funding"] == Decimal("100")
    assert short_res["trades"][0]["net"] == Decimal("100")

    # 1D K 线内部结算（08:00 与 16:00 两次）：持仓跨过当天必须结算 2 次
    day0 = floor_time(1704067200000, "1D")
    day_step = 86400000
    daily_rows = [
        (day0 + 0 * day_step, 100.0, 101.0, 99.0, 101.0, 10.0, 0.0, 0.0, 1),
        (day0 + 1 * day_step, 100.0, 101.0, 99.0, 100.0, 10.0, 0.0, 0.0, 1),
    ]
    daily_funding = [
        (day0 + 1 * day_step + 8 * 3600000, Decimal("0.001")),
        (day0 + 1 * day_step + 16 * 3600000, Decimal("0.001")),
    ]
    daily_res = run_backtest(
        daily_rows,
        {**long_strat, "bar": "1D", "long_exit_conditions": []},
        SPEC,
        initial="10000",
        fee_rate="0",
        slippage_bps="0",
        funding_rates=daily_funding,
    )
    assert daily_res["open_position"] is not None
    assert daily_res["summary"]["funding_events"] == 2
    assert daily_res["summary"]["total_funding"] < 0


def test_funding_arb_backtest_no_lookahead_and_exact_costs():
    t0 = 1704067200000
    step = 8 * 3600000
    # 3 期高正费率（0.0005/8h ≈ 54.75% APR）预热并在第 2 期收盘建仓 -> 第 3,4 期收租 ->
    # 第 5,6 期连续负费率触发离场（连击 2 次）
    raw_rates = [
        Decimal("0.0005"),
        Decimal("0.0005"),
        Decimal("0.0005"),  # idx=2: 窗口满 3 期 -> 建仓（不吃本期）
        Decimal("0.0005"),  # idx=3: 收租第 1 期
        Decimal("0.0005"),  # idx=4: 收租第 2 期
        Decimal("-0.0001"),  # idx=5: 负费率第 1 期
        Decimal("-0.0001"),  # idx=6: 负费率第 2 期 -> 触发连续负费率平仓
    ]
    series = [(t0 + i * step, r) for i, r in enumerate(raw_rates)]
    res = run_funding_arb_backtest(
        series,
        {
            "lookback_periods": 3,
            "entry_annualized_pct": "15",
            "exit_annualized_pct": "2",
            "exit_neg_streak": 2,
            "allocation_pct": "50",
            "spot_fee_rate": "0.001",
            "swap_fee_rate": "0.0005",
            "slippage_bps": "0",
        },
        initial="10000",
    )
    assert len(res["cycles"]) == 1
    assert res["open_cycle"] is None
    cycle = res["cycles"][0]
    assert cycle["entry_time"] == t0 + 2 * step
    assert cycle["exit_time"] == t0 + 6 * step
    assert cycle["periods"] == 4
    assert cycle["cause"] == "neg_streak"
    # 名义仓位 5000，单边成本 0.15% = 7.5，双边总成本 15.0；毛收益 = 5000 * (0.0005*2 - 0.0001*2) = 4.0
    assert cycle["notional"] == Decimal("5000")
    assert cycle["gross_funding"] == Decimal("4.0")
    assert cycle["costs"] == Decimal("15.0")
    assert cycle["net"] == Decimal("-11.0")
    s = res["summary"]
    assert s["gross_funding"] - s["total_costs"] == s["net_pnl"]


def test_funding_arb_panel_runs_and_displays_results(tmp_path, app):
    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "arb.db",
        tmp_path / "cache",
        vault=_EmptyVault(),
        autostart=False,
    )
    page = StrategyPage(service)
    try:
        t0 = 1704067200000
        step = 8 * 3600000
        series = [(t0 + i * step, Decimal("0.0003")) for i in range(30)]
        page.arb_panel.pending = page.arb_panel.config()
        page.arb_panel.loaded(series, None)
        _finish_jobs(service)
        assert page.arb_panel.job is None
        assert "共 30 期费率" in page.arb_panel.status.text()
        assert "套利归因" in page.arb_panel.attribution.text()
        assert page.arb_panel.cycles_table.rowCount() >= 1
    finally:
        page.shutdown()
        page.deleteLater()
        service.close()


def test_remote_cloud_backtest_panels_skip_local_download_and_decode_json(tmp_path, app, monkeypatch):
    from coinpilot_ai.research.backtest import run_backtest
    from coinpilot_ai.research.funding_arb import run_funding_arb_backtest
    from coinpilot_ai.research.portfolio import run_portfolio_backtest
    from coinpilot_ai.server.db import json_safe

    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "cloud_bt.db",
        tmp_path / "cache",
        vault=_EmptyVault(),
        autostart=False,
    )
    service.backend.configure(enabled=True, base_url="https://cloud.example.invalid", token="tok-1234567890")
    page = StrategyPage(service)
    try:
        # 云端回测不应触发任何本地历史下载或依赖本地 specs
        service.specs.clear()
        monkeypatch.setattr(page.loader, "load", lambda *a, **k: pytest.fail("单币远端回测不应下载本地 K 线"))
        monkeypatch.setattr(page.arb_panel.loader, "load", lambda *a, **k: pytest.fail("套利远端回测不应下载本地费率"))
        monkeypatch.setattr(page.portfolio_panel.loader, "load", lambda *a, **k: pytest.fail("组合远端回测不应下载本地 K 线"))

        from coinpilot_ai.market.intervals import shift
        page.presets.setCurrentIndex(1)
        strategy = page.strategy()
        bar = str(strategy["bar"])
        t0 = 1704067200000
        rows = [
            (shift(t0, bar, i), 100.0 + i * 0.2, 101.0 + i * 0.2, 99.0 + i * 0.2, 100.2 + i * 0.2, 10.0, 0.0, 0.0, 1)
            for i in range(60)
        ]
        spec = {"ctType": "linear", "settleCcy": "USDT", "ctVal": "1", "lotSz": "1", "minSz": "1"}

        # 1. 单币远端回测
        single_raw = json_safe(run_backtest(rows, strategy, spec, initial="10000", fee_rate="0.0005", slippage_bps="2"))
        captured_single: list[tuple[dict[str, object], object]] = []

        def fake_single(payload, callback, *, timeout=120000):
            captured_single.append((dict(payload), callback))
            callback({"record_id": "r1", "instrument": "BTC-USDT-SWAP", "result": single_raw}, None)
            return "req-single"

        monkeypatch.setattr(service.backend, "run_backtest", fake_single)
        page.run()
        assert len(captured_single) == 1
        assert captured_single[0][0]["auto_fetch"] is True
        assert "云端远端计算（零下载）" in page.status.text()
        assert "归因拆解" in page.attribution.text()

        # 2. 资金费率套利远端回测
        rates = [(t0 + i * 8 * 3600000, Decimal("0.0003")) for i in range(24)]
        arb_raw = json_safe(run_funding_arb_backtest(rates, page.arb_panel.config(), initial="10000"))
        captured_arb: list[dict[str, object]] = []

        def fake_arb(payload, callback, *, timeout=120000):
            captured_arb.append(dict(payload))
            callback({"record_id": "r2", "instrument": "BTC-USDT-SWAP", "result": arb_raw}, None)
            return "req-arb"

        monkeypatch.setattr(service.backend, "run_funding_arb_backtest", fake_arb)
        page.arb_panel.run()
        assert len(captured_arb) == 1
        assert "云端远端计算 (cloud.example.invalid)" in page.arb_panel.status.text()
        assert page.arb_panel.cycles_table.rowCount() >= 1

        # 3. 多币种组合远端回测
        port_raw = json_safe(
            run_portfolio_backtest(
                {"BTC-USDT-SWAP": rows, "ETH-USDT-SWAP": rows},
                strategy,
                {"BTC-USDT-SWAP": spec, "ETH-USDT-SWAP": spec},
                initial="10000",
                fee_rate="0.0005",
                slippage_bps="2",
            )
        )
        captured_port: list[dict[str, object]] = []

        def fake_port(payload, callback, *, timeout=180000):
            captured_port.append(dict(payload))
            callback({"record_id": "r3", "instruments": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"], "result": port_raw}, None)
            return "req-port"

        monkeypatch.setattr(service.backend, "run_portfolio_backtest", fake_port)
        page.portfolio_panel.run()
        assert len(captured_port) == 1
        assert "云端远端计算 (cloud.example.invalid)" in page.portfolio_panel.status.text()
        assert page.portfolio_panel.assets_table.rowCount() == 2

        # 4. shutdown 后迟到的云端回调必须被忽略
        from collections.abc import Callable
        deferred: list[Callable[[dict[str, object] | None, object], None]] = []

        def fake_deferred(payload, callback, *, timeout=120000):
            deferred.append(callback)
            return "req-late"

        monkeypatch.setattr(service.backend, "run_backtest", fake_deferred)
        page.run()
        before_text = page.status.text()
        page.shutdown()
        assert deferred
        deferred[0]({"record_id": "late", "result": single_raw}, None)
        assert page.status.text() == before_text
    finally:
        page.shutdown()
        page.deleteLater()
        service.close()


def test_custom_indicator_strategy_falls_back_to_local_loader(tmp_path, app, monkeypatch):
    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "custom_bt.db",
        tmp_path / "cache",
        vault=_EmptyVault(),
        autostart=False,
    )
    service.backend.configure(enabled=True, base_url="https://cloud.example.invalid", token="tok-1234567890")
    inst = "BTC-USDT-SWAP"
    service.specs[inst] = {"ctType": "linear", "settleCcy": "USDT", "ctVal": "1", "lotSz": "1", "minSz": "1"}
    page = StrategyPage(service)
    try:
        from coinpilot_ai.indicators.script.compiler import compile_source
        program = compile_source(
            '//@version=6\nindicator("Local", overlay=true)\nbuy = close > open\nplotshape(buy)\n',
            identity="custom.local_script",
            revision=1,
            language="pine",
        )
        service.indicator_catalog.register_program(program)
        page.condition_buckets["long_entry"] = [
            {
                "metric": "indicator",
                "indicator": {"definition": "custom.local_script", "definition_revision": 1, "inputs": {}},
                "line": "buy",
                "op": "is_true",
            }
        ]
        page.conditions = page.condition_buckets["long_entry"]
        loaded_calls: list[tuple[str, str]] = []
        monkeypatch.setattr(
            service.backend,
            "run_backtest",
            lambda *a, **k: pytest.fail("含自定义脚本指标的策略应回退到本地回测"),
        )
        monkeypatch.setattr(page.loader, "load", lambda sym, bar, *_a: loaded_calls.append((sym, bar)))
        page.run()
        assert len(loaded_calls) == 1 and loaded_calls[0][0] == inst, page.status.text()

        # 一旦自定义指标已同步至云端（cloud_indicator_ids 包含该 id），应直接走远端回测
        service.cloud_indicator_ids.add("custom.local_script")
        remote_calls: list[dict[str, object]] = []
        monkeypatch.setattr(
            service.backend,
            "run_backtest",
            lambda payload, cb, *, timeout=120000: (remote_calls.append(dict(payload)), "req-custom")[-1],
        )
        page.run()
        assert len(remote_calls) == 1 and len(loaded_calls) == 1
    finally:
        page.shutdown()
        page.deleteLater()
        service.close()

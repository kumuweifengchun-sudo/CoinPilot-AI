"""可视化指标策略编辑、内置策略库与确定性回测。"""
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from threading import Event
from typing import Literal

from PyQt6.QtCore import QDateTime, Qt, pyqtSignal
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox, QFormLayout, QGridLayout,
                             QHBoxLayout, QLabel, QLineEdit, QListWidget, QScrollArea, QSizePolicy, QSplitter,
                             QTabWidget, QVBoxLayout, QWidget)

from coinpilot_ai.indicators.conditions import spec_title
from coinpilot_ai.indicators.validation import runtime_instance
from coinpilot_ai.market.cache import FundingHistoryLoader, HistoryLoader
from coinpilot_ai.market.intervals import BARS, can_aggregate, shift
from coinpilot_ai.review.equity_curve import EquityCurve
from coinpilot_ai.trading.dialogs import IndicatorConditionDialog
from coinpilot_ai.trading.models import instrument_id
from coinpilot_ai.ui.common import button, fill_table, select_data, table
from .backtest import (
    BacktestResult,
    BacktestSummary,
    EquityPoint,
    PositionState,
    TradeRecord,
    run_backtest,
    validate_strategy,
)
from .funding_arb import FundingArbCycle, FundingArbResult, FundingArbSummary, run_funding_arb_backtest
from .portfolio import (
    AssetBacktestRow,
    DEFAULT_PORTFOLIO_SYMBOLS,
    PortfolioBacktestResult,
    PortfolioSummary,
    run_portfolio_backtest,
)
from .strategy_presets import BUILTIN_STRATEGIES, preset_by_id, preset_strategy

ConditionBucket = Literal["long_entry", "long_exit", "short_entry", "short_exit"]

_OP_LABELS = {
    "above": "≥",
    "below": "≤",
    "cross_above": "上穿",
    "cross_below": "下穿",
    "is_true": "为真",
    "is_false": "为假",
}

_CAUSE_LABELS = {
    "stop": "止损",
    "target": "止盈",
    "signal": "信号平仓",
    "reverse": "反向平仓",
}

_ARB_CAUSE_LABELS = {
    "low_apr": "年化低于阈值",
    "neg_streak": "连续负费率离场",
    "open": "仍持仓（未计未来平仓费）",
}


def _fmt_time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _fmt_decimal(value: Decimal, digits: int = 2) -> str:
    return f"{value:,.{digits}f}"


def _fmt_signed(value: Decimal, digits: int = 2) -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value:,.{digits}f}"


def _fmt_price(value: Decimal) -> str:
    return f"{float(value):.7g}"


def _format_sources(coverage: dict[str, object]) -> str:
    raw = coverage.get("sources")
    if not isinstance(raw, list) or not raw:
        return ""
    kinds = {str(seg.get("source")) for seg in raw if isinstance(seg, dict) and seg.get("source")}
    if "cloud_engine" in kinds:
        return " · 云端远端计算（零下载）"
    if kinds == {"cloud"}:
        return " · 数据源：云端 TimescaleDB"
    if "cloud" in kinds:
        return " · 数据源：云端 + OKX"
    return " · 数据源：OKX / 本地缓存"


def _dec(value: object, default: Decimal = Decimal(0)) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value in (None, "") or isinstance(value, bool):
        return default
    try:
        parsed = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"云端回测数值无效：{value}") from exc
    if not parsed.is_finite():
        raise ValueError(f"云端回测数值非有限：{value}")
    return parsed


def _opt_dec(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    return _dec(value)


def _opt_float(value: object) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return float(str(value))
    except ValueError as exc:
        raise ValueError(f"云端回测浮点值无效：{value}") from exc


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if value in (None, ""):
        return default
    try:
        return int(str(value))
    except ValueError as exc:
        raise ValueError(f"云端回测整数无效：{value}") from exc


def _as_mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"云端回测缺少有效字段：{label}")
    return value


def _as_direction(value: object) -> Literal["long", "short"]:
    return "short" if value == "short" else "long"


def _as_str_dict(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): str(v) for k, v in value.items()}


def _decode_equity_curve(raw: object) -> list[EquityPoint]:
    if not isinstance(raw, list):
        return []
    points: list[EquityPoint] = []
    for item in raw:
        if isinstance(item, Mapping):
            points.append({"time": _as_int(item.get("time")), "equity": _dec(item.get("equity"))})
    return points


def _decode_single_result(raw: object) -> BacktestResult:
    data = _as_mapping(raw, "result")
    raw_trades = data.get("trades")
    trades: list[TradeRecord] = []
    if isinstance(raw_trades, list):
        for item in raw_trades:
            row = _as_mapping(item, "trade")
            entry_val = _dec(row.get("entry"))
            size_val = _dec(row.get("size"))
            notional_val = _dec(row.get("notional")) if row.get("notional") is not None else entry_val * size_val
            trades.append({
                "entry_time": _as_int(row.get("entry_time")),
                "entry": entry_val,
                "size": size_val,
                "notional": notional_val,
                "stop": _dec(row.get("stop")),
                "target": _opt_dec(row.get("target")),
                "direction": _as_direction(row.get("direction")),
                "exit_time": _as_int(row.get("exit_time")),
                "exit": _dec(row.get("exit")),
                "gross": _dec(row.get("gross")),
                "fees": _dec(row.get("fees")),
                "funding": _dec(row.get("funding")),
                "net": _dec(row.get("net")),
                "cause": str(row.get("cause") or ""),
                "ambiguous": bool(row.get("ambiguous", False)),
            })
    raw_open = data.get("open_position")
    open_pos: PositionState | None = None
    if isinstance(raw_open, Mapping):
        open_pos = {
            "entry_time": _as_int(raw_open.get("entry_time")),
            "entry": _dec(raw_open.get("entry")),
            "size": _dec(raw_open.get("size")),
            "stop": _dec(raw_open.get("stop")),
            "target": _opt_dec(raw_open.get("target")),
            "direction": _as_direction(raw_open.get("direction")),
            "extreme": _dec(raw_open.get("extreme")),
            "funding": _dec(raw_open.get("funding")),
        }
    raw_summary = _as_mapping(data.get("summary"), "summary")
    summary: BacktestSummary = {
        "trade_count": _as_int(raw_summary.get("trade_count")),
        "gross_pnl": _dec(raw_summary.get("gross_pnl")),
        "total_fees": _dec(raw_summary.get("total_fees")),
        "total_funding": _dec(raw_summary.get("total_funding")),
        "funding_events": _as_int(raw_summary.get("funding_events")),
        "net_pnl": _dec(raw_summary.get("net_pnl")),
        "return_pct": _dec(raw_summary.get("return_pct")),
        "max_drawdown_pct": _dec(raw_summary.get("max_drawdown_pct")),
        "fee_drag_pct": _dec(raw_summary.get("fee_drag_pct")),
        "avg_trade_gross": _opt_dec(raw_summary.get("avg_trade_gross")),
        "avg_trade_net": _opt_dec(raw_summary.get("avg_trade_net")),
        "avg_win": _opt_dec(raw_summary.get("avg_win")),
        "avg_loss": _opt_dec(raw_summary.get("avg_loss")),
        "payoff_ratio": _opt_dec(raw_summary.get("payoff_ratio")),
        "long_trades": _as_int(raw_summary.get("long_trades")),
        "long_net": _dec(raw_summary.get("long_net")),
        "short_trades": _as_int(raw_summary.get("short_trades")),
        "short_net": _dec(raw_summary.get("short_net")),
    }
    raw_cov = data.get("coverage")
    coverage: dict[str, object] = dict(raw_cov) if isinstance(raw_cov, Mapping) else {}
    coverage["sources"] = [{"source": "cloud_engine"}]
    return {
        "trades": trades,
        "equity_curve": _decode_equity_curve(data.get("equity_curve")),
        "open_position": open_pos,
        "final_realized_equity": _dec(data.get("final_realized_equity")),
        "max_drawdown": _dec(data.get("max_drawdown")),
        "win_rate": _opt_float(data.get("win_rate")),
        "profit_factor": _opt_dec(data.get("profit_factor")),
        "summary": summary,
        "coverage": coverage,
        "assumptions": _as_str_dict(data.get("assumptions")),
    }


def _decode_arb_cycle(raw: Mapping[str, object]) -> FundingArbCycle:
    raw_exit = raw.get("exit_time")
    return {
        "entry_time": _as_int(raw.get("entry_time")),
        "exit_time": None if raw_exit in (None, "") else _as_int(raw_exit),
        "notional": _dec(raw.get("notional")),
        "periods": _as_int(raw.get("periods")),
        "gross_funding": _dec(raw.get("gross_funding")),
        "costs": _dec(raw.get("costs")),
        "net": _dec(raw.get("net")),
        "cause": str(raw.get("cause") or ""),
    }


def _decode_funding_arb_result(raw: object) -> FundingArbResult:
    data = _as_mapping(raw, "result")
    raw_cycles = data.get("cycles")
    cycles: list[FundingArbCycle] = []
    if isinstance(raw_cycles, list):
        for item in raw_cycles:
            cycles.append(_decode_arb_cycle(_as_mapping(item, "cycle")))
    raw_open = data.get("open_cycle")
    open_cycle = _decode_arb_cycle(raw_open) if isinstance(raw_open, Mapping) else None
    raw_summary = _as_mapping(data.get("summary"), "summary")
    summary: FundingArbSummary = {
        "periods_total": _as_int(raw_summary.get("periods_total")),
        "periods_held": _as_int(raw_summary.get("periods_held")),
        "utilization_pct": _dec(raw_summary.get("utilization_pct")),
        "positive_rate_pct": _dec(raw_summary.get("positive_rate_pct")),
        "avg_period_rate_pct": _dec(raw_summary.get("avg_period_rate_pct")),
        "market_apr_pct": _dec(raw_summary.get("market_apr_pct")),
        "cycles_closed": _as_int(raw_summary.get("cycles_closed")),
        "has_open_cycle": bool(raw_summary.get("has_open_cycle", False)),
        "gross_funding": _dec(raw_summary.get("gross_funding")),
        "total_costs": _dec(raw_summary.get("total_costs")),
        "net_pnl": _dec(raw_summary.get("net_pnl")),
        "return_pct": _dec(raw_summary.get("return_pct")),
        "annualized_return_pct": _dec(raw_summary.get("annualized_return_pct")),
        "max_drawdown": _dec(raw_summary.get("max_drawdown")),
        "max_drawdown_pct": _dec(raw_summary.get("max_drawdown_pct")),
    }
    raw_cov = data.get("coverage")
    return {
        "cycles": cycles,
        "open_cycle": open_cycle,
        "equity_curve": _decode_equity_curve(data.get("equity_curve")),
        "final_equity": _dec(data.get("final_equity")),
        "summary": summary,
        "coverage": dict(raw_cov) if isinstance(raw_cov, Mapping) else {},
        "assumptions": _as_str_dict(data.get("assumptions")),
    }


def _decode_portfolio_result(raw: object) -> PortfolioBacktestResult:
    data = _as_mapping(raw, "result")
    raw_assets = data.get("assets")
    assets: list[AssetBacktestRow] = []
    if isinstance(raw_assets, list):
        for item in raw_assets:
            row = _as_mapping(item, "asset")
            assets.append({
                "instrument": str(row.get("instrument") or ""),
                "bars": _as_int(row.get("bars")),
                "trade_count": _as_int(row.get("trade_count")),
                "initial_equity": _dec(row.get("initial_equity")),
                "final_equity": _dec(row.get("final_equity")),
                "return_pct": _dec(row.get("return_pct")),
                "max_drawdown": _dec(row.get("max_drawdown")),
                "max_drawdown_pct": _dec(row.get("max_drawdown_pct")),
                "win_rate": _opt_float(row.get("win_rate")),
                "profit_factor": _opt_dec(row.get("profit_factor")),
                "payoff_ratio": _opt_dec(row.get("payoff_ratio")),
                "gross_pnl": _dec(row.get("gross_pnl")),
                "total_fees": _dec(row.get("total_fees")),
                "total_funding": _dec(row.get("total_funding")),
                "funding_events": _as_int(row.get("funding_events")),
                "net_pnl": _dec(row.get("net_pnl")),
                "long_trades": _as_int(row.get("long_trades")),
                "long_net": _dec(row.get("long_net")),
                "short_trades": _as_int(row.get("short_trades")),
                "short_net": _dec(row.get("short_net")),
            })
    raw_summary = _as_mapping(data.get("summary"), "summary")
    summary: PortfolioSummary = {
        "symbol_count": _as_int(raw_summary.get("symbol_count")),
        "profitable_symbols": _as_int(raw_summary.get("profitable_symbols")),
        "trade_count": _as_int(raw_summary.get("trade_count")),
        "gross_pnl": _dec(raw_summary.get("gross_pnl")),
        "total_fees": _dec(raw_summary.get("total_fees")),
        "total_funding": _dec(raw_summary.get("total_funding")),
        "funding_events": _as_int(raw_summary.get("funding_events")),
        "net_pnl": _dec(raw_summary.get("net_pnl")),
        "return_pct": _dec(raw_summary.get("return_pct")),
        "max_drawdown_pct": _dec(raw_summary.get("max_drawdown_pct")),
        "avg_single_drawdown_pct": _dec(raw_summary.get("avg_single_drawdown_pct")),
        "drawdown_reduction_pct": _dec(raw_summary.get("drawdown_reduction_pct")),
        "fee_drag_pct": _dec(raw_summary.get("fee_drag_pct")),
        "long_trades": _as_int(raw_summary.get("long_trades")),
        "long_net": _dec(raw_summary.get("long_net")),
        "short_trades": _as_int(raw_summary.get("short_trades")),
        "short_net": _dec(raw_summary.get("short_net")),
    }
    raw_cov = data.get("coverage")
    return {
        "assets": assets,
        "equity_curve": _decode_equity_curve(data.get("equity_curve")),
        "initial_equity": _dec(data.get("initial_equity")),
        "final_equity": _dec(data.get("final_equity")),
        "max_drawdown": _dec(data.get("max_drawdown")),
        "win_rate": _opt_float(data.get("win_rate")),
        "profit_factor": _opt_dec(data.get("profit_factor")),
        "summary": summary,
        "coverage": dict(raw_cov) if isinstance(raw_cov, Mapping) else {},
        "assumptions": _as_str_dict(data.get("assumptions")),
    }


def _custom_indicator_ids(strategy: Mapping[str, object]) -> set[str]:
    found: set[str] = set()
    for bucket in ("conditions", "long_conditions", "long_exit_conditions", "short_conditions", "short_exit_conditions"):
        rows = strategy.get(bucket)
        if not isinstance(rows, list):
            continue
        for cond in rows:
            if not isinstance(cond, Mapping):
                continue
            for holder in (cond.get("indicator"),):
                if isinstance(holder, Mapping):
                    defn = holder.get("definition")
                    if isinstance(defn, str) and defn.startswith("custom."):
                        found.add(defn)
            compare = cond.get("compare")
            if isinstance(compare, Mapping):
                comp_ind = compare.get("indicator")
                if isinstance(comp_ind, Mapping):
                    defn = comp_ind.get("definition")
                    if isinstance(defn, str) and defn.startswith("custom."):
                        found.add(defn)
    return found


def _has_unsynced_custom_indicator(strategy: Mapping[str, object], service: object) -> bool:
    custom_ids = _custom_indicator_ids(strategy)
    if not custom_ids:
        return False
    synced = getattr(service, "cloud_indicator_ids", None)
    if not isinstance(synced, set):
        return True
    return not custom_ids.issubset(synced)


def _close_dataset(rows: object) -> None:
    close = getattr(rows, "close", None)
    if callable(close):
        close()


def _pin_input_heights(container: QWidget, min_height: int = 28) -> None:
    for widget in container.findChildren((QLineEdit, QComboBox, QDateTimeEdit)):
        widget.setMinimumHeight(min_height)
        policy = widget.sizePolicy()
        widget.setSizePolicy(policy.horizontalPolicy(), QSizePolicy.Policy.Fixed)


class StrategyPage(QWidget):
    deployed = pyqtSignal()

    def __init__(self, service, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.cache = service.market_cache
        self.loader = HistoryLoader(service, self.cache, self)
        self.loader.finished.connect(self.loaded)
        self.funding_loader = FundingHistoryLoader(service, self.cache, self)
        self.funding_loader.finished.connect(self._funding_loaded)

        self.condition_buckets: dict[ConditionBucket, list[dict[str, object]]] = {
            "long_entry": [],
            "long_exit": [],
            "short_entry": [],
            "short_exit": [],
        }
        self.conditions = self.condition_buckets["long_entry"]
        self.pending: dict[str, object] | None = None
        self._pending_strategy: dict[str, object] | None = None
        self._pending_rows: object = None
        self._need_funding_fetch = False
        self.run_options: dict[str, object] = {}
        self.job = None
        self._remote_req_id: str | None = None
        self.cancelled = Event()
        self.generation = 0

        root = QVBoxLayout(self)
        self.mode_tabs = QTabWidget()
        root.addWidget(self.mode_tabs, 1)

        swing_page = QWidget()
        swing_layout = QVBoxLayout(swing_page)
        swing_layout.setContentsMargins(0, 0, 0, 0)
        splitter = QSplitter(Qt.Orientation.Vertical)
        swing_layout.addWidget(splitter, 1)
        self.mode_tabs.addTab(swing_page, "指标波段回测")

        # 上半区：可滚动策略库与参数配置
        top_host = QWidget()
        top_layout = QVBoxLayout(top_host)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(6)

        config_host = QWidget()
        config_layout = QVBoxLayout(config_host)
        config_layout.setContentsMargins(0, 0, 0, 0)
        config_layout.setSpacing(6)

        library_row = QHBoxLayout()
        self.presets = QComboBox()
        self.presets.addItem("选择内置经典策略模板…", None)
        for preset in BUILTIN_STRATEGIES:
            self.presets.addItem(f"[{preset.category}] {preset.name}", preset.id)
        self.presets.currentIndexChanged.connect(self.load_preset)

        self.saved = QComboBox()
        self.saved.currentIndexChanged.connect(self.load_strategy)
        self.reload_strategies()

        library_row.addWidget(QLabel("内置策略库"))
        library_row.addWidget(self.presets, 2)
        library_row.addWidget(QLabel("已保存策略"))
        library_row.addWidget(self.saved, 1)
        config_layout.addLayout(library_row)

        self.preset_desc = QLabel("可从上方“内置策略库”一键载入中低频波段模板，或自定义指标条件后保存。")
        self.preset_desc.setWordWrap(True)
        config_layout.addWidget(self.preset_desc)

        columns = QHBoxLayout()
        left_form = QFormLayout()
        right_form = QFormLayout()
        columns.addLayout(left_form, 1)
        columns.addLayout(right_form, 1)
        config_layout.addLayout(columns)

        self.name = QLineEdit("新策略")
        self.instrument = QLineEdit(service.selected)
        self.bar = QComboBox()
        for bar_name in BARS:
            self.bar.addItem(bar_name, bar_name)
        select_data(self.bar, "4H")
        self.bar.currentIndexChanged.connect(self.sync_trend_bars)

        self.direction = QComboBox()
        self.direction.addItem("做多", "long")
        self.direction.addItem("做空", "short")
        self.direction.addItem("多空双向", "both")
        self.direction.currentIndexChanged.connect(self.sync_direction)

        self.trend_bar = QComboBox()
        self.trend_bar.currentIndexChanged.connect(self.sync_trend_controls)
        self.trend_ema = QLineEdit("60")
        self.reverse_on_signal = QCheckBox("反向入场信号触发时先平仓再反手")

        for title, widget in (
            ("名称", self.name),
            ("合约", self.instrument),
            ("执行周期", self.bar),
            ("方向", self.direction),
            ("大周期过滤", self.trend_bar),
            ("大周期 EMA", self.trend_ema),
            ("反向处理", self.reverse_on_signal),
        ):
            left_form.addRow(title, widget)

        self.stop_mode = QComboBox()
        self.stop_mode.addItem("固定百分比 %", "percent")
        self.stop_mode.addItem("ATR 倍数（波动率仓位）", "atr")
        self.stop_mode.currentIndexChanged.connect(self.sync_risk_controls)

        self.stop = QLineEdit("2")
        self.atr_period = QLineEdit("14")
        self.atr_stop_mult = QLineEdit("2.5")
        self.trailing_atr = QLineEdit("")
        self.trailing_atr.setPlaceholderText("留空或 0 关闭")

        self.target_mode = QComboBox()
        self.target_mode.addItem("固定百分比 %", "percent")
        self.target_mode.addItem("盈亏比 R 倍数", "rr")
        self.target_mode.addItem("无固定止盈（靠信号/追踪止损）", "none")
        self.target_mode.currentIndexChanged.connect(self.sync_risk_controls)

        self.target = QLineEdit("4")
        self.target_rr = QLineEdit("3")
        self.risk = QLineEdit("1")
        self.max_leverage = QLineEdit("1.5")
        self.max_leverage.setPlaceholderText("留空不限")
        self.fee = QLineEdit("0.0005")
        self.slippage = QLineEdit("2")
        self.initial = QLineEdit("10000")

        stop_row = QHBoxLayout()
        stop_row.setContentsMargins(0, 0, 0, 0)
        stop_row.addWidget(self.stop)
        stop_row.addWidget(QLabel("ATR 周期"))
        stop_row.addWidget(self.atr_period)
        stop_row.addWidget(QLabel("×"))
        stop_row.addWidget(self.atr_stop_mult)
        stop_host = QWidget()
        stop_host.setLayout(stop_row)

        target_row = QHBoxLayout()
        target_row.setContentsMargins(0, 0, 0, 0)
        target_row.addWidget(self.target)
        target_row.addWidget(QLabel("盈亏比 R"))
        target_row.addWidget(self.target_rr)
        target_host = QWidget()
        target_host.setLayout(target_row)

        risk_row = QHBoxLayout()
        risk_row.setContentsMargins(0, 0, 0, 0)
        risk_row.addWidget(self.risk)
        risk_row.addWidget(QLabel("最大杠杆"))
        risk_row.addWidget(self.max_leverage)
        risk_host = QWidget()
        risk_host.setLayout(risk_row)

        cost_row = QHBoxLayout()
        cost_row.setContentsMargins(0, 0, 0, 0)
        cost_row.addWidget(self.fee)
        cost_row.addWidget(QLabel("滑点 bps"))
        cost_row.addWidget(self.slippage)
        cost_row.addWidget(QLabel("初始资金"))
        cost_row.addWidget(self.initial)
        cost_host = QWidget()
        cost_host.setLayout(cost_row)

        for title, widget in (
            ("止损模式", self.stop_mode),
            ("止损参数", stop_host),
            ("ATR 追踪止损", self.trailing_atr),
            ("止盈模式", self.target_mode),
            ("止盈参数", target_host),
            ("单笔风险 %", risk_host),
            ("费率 / 资金", cost_host),
        ):
            right_form.addRow(title, widget)

        self.condition_tabs = QTabWidget()
        self.condition_lists: dict[ConditionBucket, QListWidget] = {}
        self._tab_order: tuple[tuple[ConditionBucket, str], ...] = (
            ("long_entry", "做多入场"),
            ("long_exit", "做多平仓（可选）"),
            ("short_entry", "做空入场"),
            ("short_exit", "做空平仓（可选）"),
        )
        for bucket, label in self._tab_order:
            listing = QListWidget()
            listing.setMaximumHeight(72)
            self.condition_lists[bucket] = listing
            self.condition_tabs.addTab(listing, label)
        self.condition_list = self.condition_lists["long_entry"]
        config_layout.addWidget(self.condition_tabs)

        config_scroll = QScrollArea()
        config_scroll.setWidgetResizable(True)
        config_scroll.setWidget(config_host)
        top_layout.addWidget(config_scroll, 1)

        actions = QHBoxLayout()
        for title, callback in (
            ("添加指标条件", self.add_condition),
            ("删除所选", self.remove_condition),
            ("保存策略", self.save_strategy),
            ("同步云端策略", self.sync_cloud_strategies),
            ("部署到云端自动执行", self.deploy_to_cloud),
        ):
            actions.addWidget(button(title, callback))
        self.include_funding = QCheckBox("计入历史资金费率")
        self.include_funding.setChecked(True)
        actions.addWidget(self.include_funding)
        actions.addStretch(1)
        self.begin = QDateTimeEdit(QDateTime.currentDateTime().addDays(-180))
        self.end = QDateTimeEdit(QDateTime.currentDateTime().addDays(-1))
        self.begin.setCalendarPopup(True)
        self.end.setCalendarPopup(True)
        actions.addWidget(QLabel("回测区间"))
        actions.addWidget(self.begin)
        actions.addWidget(QLabel("至"))
        actions.addWidget(self.end)
        actions.addWidget(button("运行回测", self.run, primary=True))
        top_layout.addLayout(actions)

        splitter.addWidget(top_host)

        # 下半区：回测摘要、归因、权益曲线与交易明细
        result_host = QWidget()
        result_layout = QVBoxLayout(result_host)
        result_layout.setContentsMargins(0, 0, 0, 0)

        self.status = QLabel("先选择内置模板或设置指标入场条件，再选择历史范围运行回测。")
        self.status.setWordWrap(True)
        result_layout.addWidget(self.status)

        self.attribution = QLabel("")
        self.attribution.setWordWrap(True)
        self.attribution.hide()
        result_layout.addWidget(self.attribution)

        self.equity_curve = EquityCurve(service.store, "backtest:preview")
        result_layout.addWidget(self.equity_curve, 1)

        self.trades = table(
            ["入场时间", "出场时间", "方向", "名义仓位 (U)", "入场价", "出场价", "毛利", "手续费", "资金费率", "净额", "原因"],
            readable=True,
        )
        self.trades.setColumnWidth(0, 140)
        self.trades.setColumnWidth(1, 140)
        result_layout.addWidget(self.trades, 1)
        splitter.addWidget(result_host)
        splitter.setSizes([430, 390])

        self.arb_panel = FundingArbPanel(service, self)
        self.mode_tabs.addTab(self.arb_panel, "资金费率套利回测")
        self.portfolio_panel = PortfolioBacktestPanel(service, self, self)
        self.mode_tabs.addTab(self.portfolio_panel, "多币种组合回测")

        _pin_input_heights(top_host)
        self.sync_trend_bars()
        self.sync_direction()
        self.sync_risk_controls()

    def _current_bucket(self) -> ConditionBucket:
        index = self.condition_tabs.currentIndex()
        if 0 <= index < len(self._tab_order):
            return self._tab_order[index][0]
        return "long_entry"

    def _format_indicator(self, spec: object) -> str:
        title = spec_title(spec, self.service.indicator_catalog)
        try:
            instance = runtime_instance(spec, self.service.indicator_catalog)
            if instance.inputs:
                params = ",".join(str(value) for value in instance.inputs.values())
                return f"{title}({params})"
        except ValueError:
            pass
        return title

    def _format_condition(self, condition: dict[str, object]) -> str:
        left = self._format_indicator(condition.get("indicator"))
        line = str(condition.get("line") or "value")
        left_label = left if line == "value" else f"{left}.{line}"
        op_code = str(condition.get("op", ""))
        op_label = _OP_LABELS.get(op_code, op_code)
        compare_obj = condition.get("compare")
        if isinstance(compare_obj, dict):
            right = self._format_indicator(compare_obj.get("indicator"))
            right_line = str(compare_obj.get("line") or "value")
            rhs = right if right_line == "value" else f"{right}.{right_line}"
            return f"{left_label} {op_label} {rhs}"
        if op_code in ("is_true", "is_false"):
            return f"{left_label} {op_label}"
        return f"{left_label} {op_label} {condition.get('threshold', '')}"

    def sync_trend_bars(self, *_: object) -> None:
        base_bar = str(self.bar.currentData() or "4H")
        current = self.trend_bar.currentData()
        self.trend_bar.blockSignals(True)
        self.trend_bar.clear()
        self.trend_bar.addItem("关闭大周期过滤", "")
        candidates = sorted(
            (bar for bar in BARS if can_aggregate(base_bar, bar) and not bar.endswith("utc")),
            key=BARS.__getitem__,
        )
        for candidate in candidates:
            self.trend_bar.addItem(f"{candidate} EMA 顺势过滤", candidate)
        index = self.trend_bar.findData(current)
        self.trend_bar.setCurrentIndex(index if index >= 0 else 0)
        self.trend_bar.blockSignals(False)
        self.sync_trend_controls()

    def sync_trend_controls(self, *_: object) -> None:
        self.trend_ema.setEnabled(bool(self.trend_bar.currentData()))

    def sync_direction(self, *_: object) -> None:
        direction = str(self.direction.currentData() or "long")
        allow_long = direction in ("long", "both")
        allow_short = direction in ("short", "both")
        self.condition_tabs.setTabEnabled(0, allow_long)
        self.condition_tabs.setTabEnabled(1, allow_long)
        self.condition_tabs.setTabEnabled(2, allow_short)
        self.condition_tabs.setTabEnabled(3, allow_short)
        self.reverse_on_signal.setEnabled(direction == "both")
        if direction != "both":
            self.reverse_on_signal.setChecked(False)
        self.conditions = self.condition_buckets["short_entry" if direction == "short" else "long_entry"]
        current_index = self.condition_tabs.currentIndex()
        if not self.condition_tabs.isTabEnabled(current_index):
            self.condition_tabs.setCurrentIndex(0 if allow_long else 2)

    def sync_risk_controls(self, *_: object) -> None:
        is_atr = self.stop_mode.currentData() == "atr"
        self.stop.setEnabled(not is_atr)
        self.atr_stop_mult.setEnabled(is_atr)
        trailing_active = bool(self.trailing_atr.text().strip()) and self.trailing_atr.text().strip() != "0"
        self.atr_period.setEnabled(is_atr or trailing_active or True)

        target_mode = str(self.target_mode.currentData() or "percent")
        self.target.setEnabled(target_mode == "percent")
        self.target_rr.setEnabled(target_mode == "rr")

    def reload_strategies(self) -> None:
        self.saved.blockSignals(True)
        self.saved.clear()
        self.saved.addItem("新策略", None)
        for key, row in self.service.store.list("strategy"):
            if isinstance(row, dict) and row.get("version") in (1, 2):
                self.saved.addItem(key, key)
        self.saved.blockSignals(False)

    def load_preset(self, *_: object) -> None:
        preset_id = self.presets.currentData()
        if not isinstance(preset_id, str):
            return
        preset = preset_by_id(preset_id)
        if preset is None:
            return
        inst = self.instrument.text().strip() or self.service.selected
        record = preset_strategy(preset, inst)
        self.saved.blockSignals(True)
        self.saved.setCurrentIndex(0)
        self.saved.blockSignals(False)
        self._apply_record(preset.name, record)
        self.preset_desc.setText(f"模板说明（{preset.category}）：{preset.description}")
        self.status.setText(f"已载入内置模板「{preset.name}」，点击“运行回测”即可检验效果。")

    def load_strategy(self, *_: object) -> None:
        key = self.saved.currentData()
        if not isinstance(key, str) or not key:
            return
        record = self.service.store.get("strategy", key)
        if not isinstance(record, dict):
            return
        self.presets.blockSignals(True)
        self.presets.setCurrentIndex(0)
        self.presets.blockSignals(False)
        self._apply_record(key, record)
        self.preset_desc.setText(f"已载入自定义策略「{key}」。")

    def _apply_record(self, name: str, record: dict[str, object]) -> None:
        self.name.setText(name)
        self.instrument.setText(str(record.get("instrument", self.service.selected)))
        select_data(self.bar, record.get("bar", "4H"))
        self.sync_trend_bars()
        direction = str(record.get("direction", "long"))
        select_data(self.direction, direction)
        select_data(self.trend_bar, str(record.get("trend_bar") or ""))
        self.trend_ema.setText(str(record.get("trend_ema_period", 60)))
        self.reverse_on_signal.setChecked(bool(record.get("reverse_on_signal", False)))

        select_data(self.stop_mode, str(record.get("stop_mode", "percent")))
        self.stop.setText(str(record.get("stop_percent", "2")))
        self.atr_period.setText(str(record.get("atr_period", "14")))
        self.atr_stop_mult.setText(str(record.get("atr_stop_mult", "2.5")))
        self.trailing_atr.setText(str(record.get("trailing_atr_mult", "") or ""))

        select_data(self.target_mode, str(record.get("target_mode", "percent")))
        self.target.setText(str(record.get("target_percent", "4")))
        self.target_rr.setText(str(record.get("target_rr", "3")))

        self.risk.setText(str(record.get("risk_percent", "1")))
        self.max_leverage.setText(str(record.get("max_leverage", "") or ""))
        self.fee.setText(str(record.get("fee_rate", self.fee.text())))
        self.slippage.setText(str(record.get("slippage_bps", self.slippage.text())))
        self.initial.setText(str(record.get("initial", self.initial.text())))

        base_conditions = record.get("conditions")
        fallback_list = list(base_conditions) if isinstance(base_conditions, list) else []
        raw_long = record.get("long_conditions")
        raw_short = record.get("short_conditions")
        raw_long_exit = record.get("long_exit_conditions")
        raw_short_exit = record.get("short_exit_conditions")

        self.condition_buckets["long_entry"] = (
            list(raw_long) if isinstance(raw_long, list) else (list(fallback_list) if direction == "long" else [])
        )
        self.condition_buckets["short_entry"] = (
            list(raw_short) if isinstance(raw_short, list) else (list(fallback_list) if direction == "short" else [])
        )
        self.condition_buckets["long_exit"] = list(raw_long_exit) if isinstance(raw_long_exit, list) else []
        self.condition_buckets["short_exit"] = list(raw_short_exit) if isinstance(raw_short_exit, list) else []

        self.sync_direction()
        self.sync_trend_controls()
        self.sync_risk_controls()
        self.refresh_conditions()

    def refresh_conditions(self) -> None:
        for bucket, listing in self.condition_lists.items():
            listing.clear()
            for condition in self.condition_buckets[bucket]:
                listing.addItem(self._format_condition(condition))

    def add_condition(self) -> None:
        bucket = self._current_bucket()
        dialog = IndicatorConditionDialog(parent=self, catalog=self.service.indicator_catalog)
        select_data(dialog.bar, self.bar.currentData())
        dialog.bar.setEnabled(False)
        if dialog.exec() and dialog.condition is not None:
            self.condition_buckets[bucket].append(dialog.condition)
            self.refresh_conditions()

    def remove_condition(self) -> None:
        bucket = self._current_bucket()
        listing = self.condition_lists[bucket]
        index = listing.currentRow()
        if index >= 0:
            self.condition_buckets[bucket].pop(index)
            self.refresh_conditions()

    def strategy(self) -> dict[str, object]:
        direction = str(self.direction.currentData() or "long")
        long_entry = list(self.condition_buckets["long_entry"])
        short_entry = list(self.condition_buckets["short_entry"])
        primary_conditions = short_entry if direction == "short" else long_entry
        payload: dict[str, object] = {
            "version": 2,
            "name": self.name.text().strip(),
            "instrument": instrument_id(self.instrument.text()),
            "bar": self.bar.currentData(),
            "direction": direction,
            "trend_bar": self.trend_bar.currentData() or "",
            "trend_ema_period": self.trend_ema.text().strip() or "60",
            "reverse_on_signal": self.reverse_on_signal.isChecked(),
            "stop_mode": self.stop_mode.currentData(),
            "stop_percent": self.stop.text().strip(),
            "atr_period": self.atr_period.text().strip() or "14",
            "atr_stop_mult": self.atr_stop_mult.text().strip(),
            "trailing_atr_mult": self.trailing_atr.text().strip(),
            "target_mode": self.target_mode.currentData(),
            "target_percent": self.target.text().strip(),
            "target_rr": self.target_rr.text().strip(),
            "risk_percent": self.risk.text().strip(),
            "max_leverage": self.max_leverage.text().strip(),
            "conditions": primary_conditions,
            "long_conditions": long_entry,
            "short_conditions": short_entry,
            "long_exit_conditions": list(self.condition_buckets["long_exit"]),
            "short_exit_conditions": list(self.condition_buckets["short_exit"]),
        }
        validate_strategy(payload, catalog=self.service.indicator_catalog)
        return payload

    def save_strategy(self) -> None:
        try:
            strategy = self.strategy()
            name = str(strategy.get("name", ""))
            if not name:
                raise ValueError("请填写策略名称")
            strategy.update(
                fee_rate=self.fee.text().strip(),
                slippage_bps=self.slippage.text().strip(),
                initial=self.initial.text().strip(),
            )
            self.service.store.put("strategy", name, strategy)
            self.reload_strategies()
            self.portfolio_panel.reload_sources()
            self.saved.setCurrentIndex(max(0, self.saved.findData(name)))
            if self.service.backend.configured:
                self.service.backend.save_strategy(
                    name,
                    strategy,
                    lambda _res, err: self.status.setText(
                        f"策略「{name}」已保存并同步至云端" if not err else f"策略「{name}」已本地保存（云端同步失败：{err}）"
                    ),
                )
            else:
                self.status.setText(f"策略「{name}」已保存")
        except (ValueError, KeyError) as exc:
            self.status.setText(str(exc))

    def deploy_to_cloud(self) -> None:
        if not self.service.backend.configured:
            self.status.setText("请先在“设置 → 云端后端”配置服务地址与 API Token 后再部署自动策略。")
            return
        try:
            strategy = self.strategy()
            name = str(strategy.get("name") or "").strip()
            if not name:
                raise ValueError("请先填写策略名称")
            inst = str(strategy["instrument"])
        except (ValueError, KeyError) as exc:
            self.status.setText(str(exc))
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("部署策略到云端自动执行")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        env_combo = QComboBox()
        env_combo.addItem("OKX 模拟盘 (demo)", "demo")
        env_combo.addItem("OKX 实盘 (live)", "live")
        if self.service.environment == "live":
            env_combo.setCurrentIndex(1)
        margin_combo = QComboBox()
        margin_combo.addItem("全仓 (cross)", "cross")
        margin_combo.addItem("逐仓 (isolated)", "isolated")
        leverage_edit = QLineEdit()
        leverage_edit.setPlaceholderText("可选，例如 3")
        sizing_combo = QComboBox()
        sizing_combo.addItem("动态总权益复利 (account_equity)", "account_equity")
        sizing_combo.addItem("固定本金预算·不复利 (fixed_budget)", "fixed_budget")
        budget_edit = QLineEdit()
        budget_edit.setPlaceholderText("按本金/保证金填写，如 200（留空用全账户复利）")
        warmup_edit = QLineEdit("300")
        form.addRow("目标策略", QLabel(f"{name} · {inst} · {strategy.get('bar')}"))
        form.addRow("目标环境", env_combo)
        form.addRow("保证金模式", margin_combo)
        form.addRow("杠杆倍数", leverage_edit)
        form.addRow("计仓模式", sizing_combo)
        form.addRow("本金预算 (USDT)", budget_edit)
        form.addRow("预热 K 线数", warmup_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        try:
            warmup_bars = int(warmup_edit.text().strip() or "300")
            if not 50 <= warmup_bars <= 2000:
                raise ValueError("预热 K 线数须在 50—2000 之间")
        except ValueError as exc:
            self.status.setText(str(exc))
            return

        sizing_mode: Literal["account_equity", "fixed_budget"] = (
            "fixed_budget" if sizing_combo.currentData() == "fixed_budget" else "account_equity"
        )
        budget_text = budget_edit.text().strip() or None
        if sizing_mode == "fixed_budget" and budget_text is None:
            self.status.setText("固定本金预算模式必须填写大于 0 的本金预算（USDT）")
            return

        env: Literal["demo", "live"] = "live" if env_combo.currentData() == "live" else "demo"
        margin_mode = "isolated" if margin_combo.currentData() == "isolated" else "cross"
        body: dict[str, object] = {
            "name": name,
            "instrument": inst,
            "strategy": strategy,
            "margin_mode": margin_mode,
            "leverage": leverage_edit.text().strip() or None,
            "warmup_bars": warmup_bars,
            "sizing_mode": sizing_mode,
            "budget_usdt": budget_text,
        }
        self.status.setText(f"正在部署策略「{name}」到云端 {env} 环境…")

        def done(result: dict[str, object] | None, err: object) -> None:
            if err or result is None:
                self.status.setText(f"部署到云端失败：{err}")
                return
            self.status.setText(f"策略「{name}」已成功部署至云端 {env} 环境，可前往「量化」页启动运行。")
            self.deployed.emit()

        self.service.backend.create_execution_instance(env, body, done)

    def sync_cloud_strategies(self) -> None:
        if not self.service.backend.configured:
            self.status.setText("请先在“设置 → 云端后端”启用并配置 API Token。")
            return
        self.status.setText("正在从云端同步策略库…")

        def done(items, err) -> None:
            if err or items is None:
                self.status.setText(f"同步云端策略失败：{err}")
                return
            imported = 0
            for name, body in items:
                try:
                    validate_strategy(body, catalog=self.service.indicator_catalog)
                    self.service.store.put("strategy", name, body)
                    imported += 1
                except ValueError:
                    continue
            self.reload_strategies()
            self.portfolio_panel.reload_sources()
            self.status.setText(f"已从云端同步 {imported} 个策略至本地。")

        self.service.backend.list_strategies(done)

    def _cancel_remote(self) -> None:
        if self._remote_req_id is not None:
            req_id, self._remote_req_id = self._remote_req_id, None
            transport = getattr(self.service, "transport", None)
            cancel = getattr(transport, "cancel", None)
            if callable(cancel):
                cancel(req_id)

    def run(self) -> None:
        try:
            strategy = self.strategy()
            inst = str(strategy["instrument"])
            bar = str(strategy["bar"])
            begin = self.begin.dateTime().toMSecsSinceEpoch()
            end = self.end.dateTime().toMSecsSinceEpoch()
            if begin >= end:
                raise ValueError("结束时间必须晚于起始时间")
            options: dict[str, object] = {
                "initial": self.initial.text().strip(),
                "fee_rate": self.fee.text().strip(),
                "slippage_bps": self.slippage.text().strip(),
            }
            backend = getattr(self.service, "backend", None)
            use_cloud = bool(
                backend is not None
                and getattr(backend, "configured", False)
                and not _has_unsynced_custom_indicator(strategy, self.service)
            )
            if not use_cloud and inst not in self.service.specs:
                raise ValueError("尚未获取合约规格")
            self.loader.cancel()
            self.funding_loader.cancel()
            self._cancel_remote()
            self.cancelled.set()
            self.cancelled = Event()
            self.generation += 1
            generation = self.generation
            self._close_pending_rows()
            self.pending = None
            self._need_funding_fetch = False
            self.run_options = options
            if use_cloud and backend is not None:
                self.status.setText("正在云端服务器运行回测（无需下载历史数据）…")
                payload: dict[str, object] = {
                    "instrument": inst,
                    "strategy": strategy,
                    "begin_ms": int(begin),
                    "end_ms": int(end),
                    "initial": str(options["initial"]),
                    "fee_rate": str(options["fee_rate"]),
                    "slippage_bps": str(options["slippage_bps"]),
                    "include_funding": self.include_funding.isChecked(),
                    "auto_fetch": True,
                    "save_history": True,
                }

                def done(resp: dict[str, object] | None, err: object) -> None:
                    if generation != self.generation or self.service.closed:
                        return
                    self._remote_req_id = None
                    if err or resp is None:
                        self.status.setText(f"云端回测失败：{err or '无响应'}")
                        return
                    try:
                        decoded = _decode_single_result(resp.get("result"))
                    except ValueError as exc:
                        self.status.setText(str(exc))
                        return
                    self.show_result(strategy, decoded)

                self._remote_req_id = backend.run_backtest(payload, done)
                return
            self.pending = strategy
            self._need_funding_fetch = self.include_funding.isChecked()
            self.status.setText("正在读取历史数据…")
            self.loader.load(inst, bar, begin, end)
        except (ValueError, KeyError) as exc:
            self.status.setText(str(exc))

    def _close_pending_rows(self) -> None:
        _close_dataset(self._pending_rows)
        self._pending_rows = None
        self._pending_strategy = None

    def loaded(self, rows, error) -> None:
        if self.pending is None:
            if hasattr(rows, "close"):
                rows.close()
            return
        strategy, self.pending = self.pending, None
        need_fetch, self._need_funding_fetch = self._need_funding_fetch, False
        if error:
            if hasattr(rows, "close"):
                rows.close()
            self.status.setText(str(error))
            return
        if need_fetch and len(rows) >= 2:
            inst = str(strategy["instrument"])
            bar = str(strategy["bar"])
            begin_ms = int(rows[0][0])
            end_ms = shift(int(rows[-1][0]), bar)
            self._pending_strategy = strategy
            self._pending_rows = rows
            self.status.setText("正在同步历史资金费率…")
            self.funding_loader.load(inst, begin_ms, end_ms)
            return
        self._start_backtest(strategy, rows, None)

    def _funding_loaded(self, funding_rows, error) -> None:
        strategy, self._pending_strategy = self._pending_strategy, None
        rows, self._pending_rows = self._pending_rows, None
        if strategy is None or rows is None:
            _close_dataset(rows)
            return
        rates = funding_rows if (not error and isinstance(funding_rows, list)) else None
        self._start_backtest(strategy, rows, rates)

    def _start_backtest(self, strategy: dict[str, object], rows,
                        funding_rates: list[tuple[int, Decimal]] | None) -> None:
        generation, cancelled = self.generation, self.cancelled
        inst = str(strategy["instrument"])
        bar = str(strategy["bar"])
        spec = dict(self.service.specs[inst])
        options = self.run_options.copy()
        use_funding = self.include_funding.isChecked()
        self.status.setText("正在后台逐根回测…")

        def work() -> BacktestResult:
            try:
                effective_rates = funding_rates
                if effective_rates is None and use_funding and len(rows) >= 2:
                    effective_rates = self.cache.funding_range(
                        inst, int(rows[0][0]), shift(int(rows[-1][0]), bar)
                    )
                result = run_backtest(
                    rows,
                    strategy,
                    spec,
                    funding_rates=effective_rates if use_funding else None,
                    cancelled=lambda: cancelled.is_set() or self.service.closed,
                    catalog=self.service.indicator_catalog,
                    **options,
                )
                result["coverage"]["sources"] = self.cache.coverage(
                    inst, bar, int(rows[0][0]), int(rows[-1][0])
                )["segments"]
                return result
            finally:
                if hasattr(rows, "close"):
                    rows.close()

        def done(result, error) -> None:
            if generation != self.generation:
                return
            self.job = None
            if error:
                self.status.setText(str(error))
                return
            self.show_result(strategy, result)

        self.job = self.service.compute.submit(work, done)

    def show_result(self, strategy: dict[str, object], result: BacktestResult) -> None:
        try:
            self.service.store.append(
                "backtest",
                {
                    "version": 2,
                    "strategy": strategy,
                    "result": result,
                    "coverage": result["coverage"],
                    "assumptions": result["assumptions"],
                },
            )
            self.equity_curve.set_points(result["equity_curve"])
            summary = result["summary"]
            headline = (
                f"{result['coverage']['bars']} 根 K 线 · {summary['trade_count']} 笔交易 · "
                f"期末权益 {_fmt_decimal(result['final_realized_equity'])} "
                f"({_fmt_signed(summary['return_pct'])}%) · "
                f"最大回撤 {_fmt_decimal(result['max_drawdown'])} ({_fmt_decimal(summary['max_drawdown_pct'])}%)"
            )
            if result["win_rate"] is not None:
                headline += f" · 胜率 {result['win_rate']:.1%}"
                headline += (
                    f" · PF {result['profit_factor']:.2f}"
                    if result["profit_factor"] is not None
                    else " · PF 无亏损"
                )
                if summary["payoff_ratio"] is not None:
                    headline += f" · 盈亏比 {summary['payoff_ratio']:.2f}"
            else:
                headline += " · 无已平仓交易"
            headline += _format_sources(result["coverage"])
            self.status.setText(headline)

            funding_cov = result["coverage"].get("funding")
            funding_points = int(funding_cov["points"]) if isinstance(funding_cov, dict) and isinstance(funding_cov.get("points"), int) else 0
            funding_note = (
                f"资金费率 {_fmt_signed(summary['total_funding'])}（结算 {summary['funding_events']} 次 / 覆盖 {funding_points} 期）"
                if funding_points > 0
                else "资金费率 未计入（无历史费率覆盖）"
            )
            self.attribution.setText(
                f"归因拆解：总毛利 {_fmt_signed(summary['gross_pnl'])} · "
                f"总手续费 -{_fmt_decimal(summary['total_fees'])}（拖累 {_fmt_decimal(summary['fee_drag_pct'])}%）· "
                f"{funding_note} · "
                f"总净利 {_fmt_signed(summary['net_pnl'])} ｜ "
                f"做多 {summary['long_trades']} 笔（{_fmt_signed(summary['long_net'])}）· "
                f"做空 {summary['short_trades']} 笔（{_fmt_signed(summary['short_net'])}）"
            )
            self.attribution.show()

            fill_table(
                self.trades,
                [
                    (
                        str(i),
                        [
                            _fmt_time(row["entry_time"]),
                            _fmt_time(row["exit_time"]),
                            "做多" if row["direction"] == "long" else "做空",
                            f"{_fmt_decimal(row.get('notional', row['entry'] * row['size']))} U",
                            _fmt_price(row["entry"]),
                            _fmt_price(row["exit"]),
                            _fmt_signed(row["gross"]),
                            _fmt_decimal(row["fees"]),
                            _fmt_signed(row["funding"]),
                            _fmt_signed(row["net"]),
                            _CAUSE_LABELS.get(row["cause"], row["cause"]),
                        ],
                    )
                    for i, row in enumerate(result["trades"])
                ],
            )
        except (ValueError, KeyError, TypeError) as exc:
            self.status.setText(str(exc))

    def shutdown(self) -> None:
        self.loader.cancel()
        self.funding_loader.cancel()
        self._cancel_remote()
        self._close_pending_rows()
        self.pending = None
        self._need_funding_fetch = False
        self.generation += 1
        self.cancelled.set()
        self.arb_panel.shutdown()
        self.portfolio_panel.shutdown()


class FundingArbPanel(QWidget):
    """期现资金费率套利回测（现货做多 + 1x 永续做空，Delta 中性）。"""

    def __init__(self, service, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.cache = service.market_cache
        self.loader = FundingHistoryLoader(service, self.cache, self)
        self.loader.finished.connect(self.loaded)
        self.pending: dict[str, object] | None = None
        self.job = None
        self._remote_req_id: str | None = None
        self.generation = 0

        root = QVBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Vertical)
        root.addWidget(splitter, 1)

        top_host = QWidget()
        top_layout = QVBoxLayout(top_host)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(6)

        form_host = QWidget()
        form_layout = QVBoxLayout(form_host)
        form_layout.setContentsMargins(0, 0, 0, 0)
        form_layout.setSpacing(6)

        note = QLabel(
            "模型说明：现货做多 + 1x 永续合约做空（Delta 中性，收正资金费率）。"
            "仅使用截至当期已结算的历史滚动均值决策，下一期开始收租；OKX 公开历史默认保留近 3 个月，本地缓存会自动持续累积。"
        )
        note.setWordWrap(True)
        form_layout.addWidget(note)

        columns = QHBoxLayout()
        left_form = QFormLayout()
        right_form = QFormLayout()
        columns.addLayout(left_form, 1)
        columns.addLayout(right_form, 1)
        form_layout.addLayout(columns)

        self.instrument = QLineEdit(service.selected)
        self.lookback = QLineEdit("9")
        self.entry_apr = QLineEdit("10")
        self.exit_apr = QLineEdit("2")
        self.neg_streak = QLineEdit("2")

        for title, widget in (
            ("永续合约", self.instrument),
            ("滚动窗口（期）", self.lookback),
            ("开仓年化阈值 %", self.entry_apr),
            ("平仓年化阈值 %", self.exit_apr),
            ("连续负费率离场", self.neg_streak),
        ):
            left_form.addRow(title, widget)

        self.allocation = QLineEdit("50")
        self.spot_fee = QLineEdit("0.001")
        self.swap_fee = QLineEdit("0.0005")
        self.slippage = QLineEdit("2")
        self.initial = QLineEdit("10000")

        for title, widget in (
            ("仓位利用率 %", self.allocation),
            ("现货手续费率", self.spot_fee),
            ("合约手续费率", self.swap_fee),
            ("单腿滑点 bps", self.slippage),
            ("初始资金 USDT", self.initial),
        ):
            right_form.addRow(title, widget)

        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_scroll.setWidget(form_host)
        top_layout.addWidget(form_scroll, 1)

        actions = QHBoxLayout()
        self.begin = QDateTimeEdit(QDateTime.currentDateTime().addDays(-95))
        self.end = QDateTimeEdit(QDateTime.currentDateTime())
        self.begin.setCalendarPopup(True)
        self.end.setCalendarPopup(True)
        actions.addWidget(QLabel("费率区间"))
        actions.addWidget(self.begin)
        actions.addWidget(QLabel("至"))
        actions.addWidget(self.end)
        actions.addStretch(1)
        actions.addWidget(button("运行套利回测", self.run, primary=True))
        top_layout.addLayout(actions)
        _pin_input_heights(top_host)
        splitter.addWidget(top_host)

        result_host = QWidget()
        result_layout = QVBoxLayout(result_host)
        result_layout.setContentsMargins(0, 0, 0, 0)

        self.status = QLabel("设置阈值与双边费率成本后，点击“运行套利回测”（已配置云端时直接远端计算）。")
        self.status.setWordWrap(True)
        result_layout.addWidget(self.status)

        self.attribution = QLabel("")
        self.attribution.setWordWrap(True)
        self.attribution.hide()
        result_layout.addWidget(self.attribution)

        self.equity_curve = EquityCurve(service.store, "funding_arb:preview")
        result_layout.addWidget(self.equity_curve, 1)

        self.cycles_table = table(
            ["建仓时间", "平仓时间", "名义仓位", "持有期数", "毛费率收益", "交易成本", "净收益", "状态/原因"],
            readable=True,
        )
        self.cycles_table.setColumnWidth(0, 140)
        self.cycles_table.setColumnWidth(1, 140)
        result_layout.addWidget(self.cycles_table, 1)
        splitter.addWidget(result_host)
        splitter.setSizes([250, 520])

    def config(self) -> dict[str, object]:
        return {
            "instrument": instrument_id(self.instrument.text()),
            "lookback_periods": self.lookback.text().strip(),
            "entry_annualized_pct": self.entry_apr.text().strip(),
            "exit_annualized_pct": self.exit_apr.text().strip(),
            "exit_neg_streak": self.neg_streak.text().strip(),
            "allocation_pct": self.allocation.text().strip(),
            "spot_fee_rate": self.spot_fee.text().strip(),
            "swap_fee_rate": self.swap_fee.text().strip(),
            "slippage_bps": self.slippage.text().strip(),
            "initial": self.initial.text().strip(),
        }

    def _cancel_remote(self) -> None:
        if self._remote_req_id is not None:
            req_id, self._remote_req_id = self._remote_req_id, None
            transport = getattr(self.service, "transport", None)
            cancel = getattr(transport, "cancel", None)
            if callable(cancel):
                cancel(req_id)

    def run(self) -> None:
        try:
            cfg = self.config()
            begin = self.begin.dateTime().toMSecsSinceEpoch()
            end = self.end.dateTime().toMSecsSinceEpoch()
            if begin >= end:
                raise ValueError("结束时间必须晚于起始时间")
            self.loader.cancel()
            self._cancel_remote()
            self.generation += 1
            generation = self.generation
            self.pending = None
            backend = getattr(self.service, "backend", None)
            if backend is not None and getattr(backend, "configured", False):
                lookback_val = int(str(cfg["lookback_periods"]))
                streak_val = int(str(cfg["exit_neg_streak"]))
                payload: dict[str, object] = {
                    "instrument": str(cfg["instrument"]),
                    "begin_ms": int(begin),
                    "end_ms": int(end),
                    "initial": str(cfg["initial"]),
                    "lookback_periods": lookback_val,
                    "entry_annualized_pct": str(cfg["entry_annualized_pct"]),
                    "exit_annualized_pct": str(cfg["exit_annualized_pct"]),
                    "exit_neg_streak": streak_val,
                    "allocation_pct": str(cfg["allocation_pct"]),
                    "spot_fee_rate": str(cfg["spot_fee_rate"]),
                    "swap_fee_rate": str(cfg["swap_fee_rate"]),
                    "slippage_bps": str(cfg["slippage_bps"]),
                    "auto_fetch": True,
                    "save_history": True,
                }
                self.status.setText("正在云端服务器运行资金费率套利回测（无需下载历史费率）…")

                def done(resp: dict[str, object] | None, err: object) -> None:
                    if generation != self.generation or self.service.closed:
                        return
                    self._remote_req_id = None
                    if err or resp is None:
                        self.status.setText(f"云端套利回测失败：{err or '无响应'}")
                        return
                    try:
                        decoded = _decode_funding_arb_result(resp.get("result"))
                    except ValueError as exc:
                        self.status.setText(str(exc))
                        return
                    self.show_result(decoded, remote=True)

                self._remote_req_id = backend.run_funding_arb_backtest(payload, done)
                return
            self.pending = cfg
            self.status.setText("正在下载历史资金费率…")
            self.loader.load(str(cfg["instrument"]), begin, end)
        except (ValueError, KeyError) as exc:
            self.status.setText(str(exc))

    def loaded(self, rows, error) -> None:
        cfg, self.pending = self.pending, None
        if cfg is None:
            return
        if error:
            self.status.setText(str(error))
            return
        if not isinstance(rows, list) or len(rows) < 2:
            self.status.setText("该区间内历史资金费率不足（至少需要 2 期），请检查合约名称或缩短时间区间。")
            return
        generation = self.generation
        self.status.setText("正在计算资金费率套利回测…")

        def work() -> FundingArbResult:
            return run_funding_arb_backtest(rows, cfg, initial=cfg["initial"])

        def done(result, err) -> None:
            if generation != self.generation:
                return
            self.job = None
            if err:
                self.status.setText(str(err))
                return
            self.show_result(result)

        self.job = self.service.compute.submit(work, done)

    def show_result(self, result: FundingArbResult, *, remote: bool = False) -> None:
        self.equity_curve.set_points(result["equity_curve"])
        s = result["summary"]
        backend = getattr(self.service, "backend", None)
        if remote and backend is not None and getattr(backend, "configured", False):
            source_note = f" · 云端远端计算 ({backend.host_label})"
        elif backend is not None and getattr(backend, "configured", False):
            source_note = f" · 数据源：云端 ({backend.host_label})"
        else:
            source_note = " · 数据源：OKX / 本地缓存"
        self.status.setText(
            f"共 {s['periods_total']} 期费率 · 期末权益 {_fmt_decimal(result['final_equity'])} "
            f"({_fmt_signed(s['return_pct'])}% / 折算年化 {_fmt_signed(s['annualized_return_pct'])}%) · "
            f"最大回撤 {_fmt_decimal(s['max_drawdown'])} ({_fmt_decimal(s['max_drawdown_pct'])}%) · "
            f"在场占比 {_fmt_decimal(s['utilization_pct'], 1)}%{source_note}"
        )
        open_note = "（含 1 笔在手持仓）" if s["has_open_cycle"] else ""
        self.attribution.setText(
            f"套利归因：毛费率收益 {_fmt_signed(s['gross_funding'])} · "
            f"双边建平仓成本 -{_fmt_decimal(s['total_costs'])} · "
            f"净收益 {_fmt_signed(s['net_pnl'])} · 已完结 {s['cycles_closed']} 轮{open_note} ｜ "
            f"同期市场正费率占比 {_fmt_decimal(s['positive_rate_pct'], 1)}% · 市场裸年化 {_fmt_signed(s['market_apr_pct'])}%"
        )
        self.attribution.show()
        all_cycles = list(result["cycles"])
        if result["open_cycle"] is not None:
            all_cycles.append(result["open_cycle"])
        fill_table(
            self.cycles_table,
            [
                (
                    str(i),
                    [
                        _fmt_time(row["entry_time"]),
                        _fmt_time(row["exit_time"]) if row["exit_time"] is not None else "持仓中",
                        _fmt_decimal(row["notional"]),
                        str(row["periods"]),
                        _fmt_signed(row["gross_funding"]),
                        _fmt_decimal(row["costs"]),
                        _fmt_signed(row["net"]),
                        _ARB_CAUSE_LABELS.get(row["cause"], row["cause"]),
                    ],
                )
                for i, row in enumerate(all_cycles)
            ],
        )

    def shutdown(self) -> None:
        self.loader.cancel()
        self._cancel_remote()
        self.pending = None
        self.generation += 1


class PortfolioBacktestPanel(QWidget):
    """多币种等权组合回测：支持主流币篮子一键勾选、组合回撤分散度对比与分币种归因排行。"""

    def __init__(self, service, strategy_page: StrategyPage, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.strategy_page = strategy_page
        self.cache = service.market_cache
        self.loader = HistoryLoader(service, self.cache, self)
        self.loader.finished.connect(self._candle_loaded)
        self.funding_loader = FundingHistoryLoader(service, self.cache, self)
        self.funding_loader.finished.connect(self._funding_loaded)

        self.cancelled = Event()
        self.generation = 0
        self.job = None
        self._remote_req_id: str | None = None
        self._queue: list[str] = []
        self._active_symbol: str | None = None
        self._active_strategy: dict[str, object] | None = None
        self._active_range: tuple[int, int] = (0, 0)
        self._active_options: dict[str, object] = {}
        self._total_symbols = 1
        self._datasets: dict[str, Sequence[object]] = {}
        self._funding: dict[str, list[tuple[int, Decimal]]] = {}

        root = QVBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Vertical)
        root.addWidget(splitter, 1)

        top_host = QWidget()
        top_layout = QVBoxLayout(top_host)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(6)

        form_host = QWidget()
        form_layout = QVBoxLayout(form_host)
        form_layout.setContentsMargins(0, 0, 0, 0)
        form_layout.setSpacing(6)

        source_row = QHBoxLayout()
        self.source = QComboBox()
        source_row.addWidget(QLabel("组合策略来源"))
        source_row.addWidget(self.source, 1)
        source_row.addWidget(button("刷新策略列表", self.reload_sources))
        form_layout.addLayout(source_row)

        basket_grid = QGridLayout()
        basket_grid.setContentsMargins(0, 0, 0, 0)
        basket_grid.setHorizontalSpacing(14)
        basket_grid.setVerticalSpacing(4)
        self.symbol_checks: dict[str, QCheckBox] = {}
        for index, sym in enumerate(DEFAULT_PORTFOLIO_SYMBOLS):
            box = QCheckBox(sym.replace("-USDT-SWAP", ""))
            box.setChecked(index < 5)
            box.setToolTip(sym)
            self.symbol_checks[sym] = box
            basket_grid.addWidget(box, index // 4, index % 4)
        form_layout.addLayout(basket_grid)

        param_row = QHBoxLayout()
        self.extra_symbols = QLineEdit("")
        self.extra_symbols.setPlaceholderText("补充合约（逗号分隔，如 SUI-USDT-SWAP, ADA-USDT-SWAP）")
        self.initial = QLineEdit("10000")
        self.fee = QLineEdit("0.0005")
        self.slippage = QLineEdit("2")
        self.include_funding = QCheckBox("计入历史资金费率")
        self.include_funding.setChecked(True)
        param_row.addWidget(QLabel("补充合约"))
        param_row.addWidget(self.extra_symbols, 2)
        param_row.addWidget(QLabel("总初始资金"))
        param_row.addWidget(self.initial, 1)
        param_row.addWidget(QLabel("费率"))
        param_row.addWidget(self.fee)
        param_row.addWidget(QLabel("滑点 bps"))
        param_row.addWidget(self.slippage)
        param_row.addWidget(self.include_funding)
        form_layout.addLayout(param_row)

        form_scroll = QScrollArea()
        form_scroll.setWidgetResizable(True)
        form_scroll.setWidget(form_host)
        top_layout.addWidget(form_scroll, 1)

        actions = QHBoxLayout()
        self.begin = QDateTimeEdit(QDateTime.currentDateTime().addDays(-180))
        self.end = QDateTimeEdit(QDateTime.currentDateTime().addDays(-1))
        self.begin.setCalendarPopup(True)
        self.end.setCalendarPopup(True)
        actions.addWidget(QLabel("回测区间"))
        actions.addWidget(self.begin)
        actions.addWidget(QLabel("至"))
        actions.addWidget(self.end)
        actions.addStretch(1)
        actions.addWidget(button("运行组合回测", self.run, primary=True))
        top_layout.addLayout(actions)
        _pin_input_heights(top_host)
        splitter.addWidget(top_host)

        result_host = QWidget()
        result_layout = QVBoxLayout(result_host)
        result_layout.setContentsMargins(0, 0, 0, 0)

        self.status = QLabel("勾选主流币篮子并选择策略，总资金将按币种等权分配并合成组合资金曲线。")
        self.status.setWordWrap(True)
        result_layout.addWidget(self.status)

        self.attribution = QLabel("")
        self.attribution.setWordWrap(True)
        self.attribution.hide()
        result_layout.addWidget(self.attribution)

        self.equity_curve = EquityCurve(service.store, "portfolio_backtest:preview")
        result_layout.addWidget(self.equity_curve, 1)

        self.assets_table = table(
            ["合约", "K线数", "笔数", "收益率", "最大回撤", "胜率", "PF", "盈亏比", "毛利", "手续费", "资金费率", "净利", "多单净利", "空单净利"],
            readable=True,
        )
        self.assets_table.setColumnWidth(0, 140)
        result_layout.addWidget(self.assets_table, 1)
        splitter.addWidget(result_host)
        splitter.setSizes([210, 560])

        self.reload_sources()

    def reload_sources(self) -> None:
        current = self.source.currentData()
        self.source.blockSignals(True)
        self.source.clear()
        for preset in BUILTIN_STRATEGIES:
            self.source.addItem(f"[内置模板] {preset.name}", ("preset", preset.id))
        self.source.addItem("使用「指标波段回测」页当前编辑策略", ("current", None))
        for key, row in self.service.store.list("strategy"):
            if isinstance(row, dict) and row.get("version") in (1, 2):
                self.source.addItem(f"[已保存] {key}", ("saved", key))
        idx = self.source.findData(current)
        self.source.setCurrentIndex(idx if idx >= 0 else 0)
        self.source.blockSignals(False)

    def selected_symbols(self) -> list[str]:
        chosen: list[str] = [sym for sym, box in self.symbol_checks.items() if box.isChecked()]
        extra_text = self.extra_symbols.text().strip()
        if extra_text:
            for part in extra_text.replace("，", ",").split(","):
                cleaned = part.strip()
                if cleaned:
                    sym = instrument_id(cleaned)
                    if sym not in chosen:
                        chosen.append(sym)
        return chosen

    def resolve_strategy(self) -> dict[str, object]:
        item = self.source.currentData()
        if isinstance(item, tuple) and len(item) == 2:
            kind, key = item
            if kind == "preset" and isinstance(key, str):
                preset = preset_by_id(key)
                if preset is None:
                    raise ValueError("内置策略模板不存在")
                return preset_strategy(preset, "BTC-USDT-SWAP")
            if kind == "saved" and isinstance(key, str):
                record = self.service.store.get("strategy", key)
                if not isinstance(record, dict):
                    raise ValueError("已保存策略不存在")
                validate_strategy(record, catalog=self.service.indicator_catalog)
                return dict(record)
        return self.strategy_page.strategy()

    def _close_datasets(self) -> None:
        for rows in self._datasets.values():
            _close_dataset(rows)
        self._datasets.clear()
        self._funding.clear()

    def _cancel_remote(self) -> None:
        if self._remote_req_id is not None:
            req_id, self._remote_req_id = self._remote_req_id, None
            transport = getattr(self.service, "transport", None)
            cancel = getattr(transport, "cancel", None)
            if callable(cancel):
                cancel(req_id)

    def run(self) -> None:
        try:
            strategy = self.resolve_strategy()
            symbols = self.selected_symbols()
            if not symbols:
                raise ValueError("请至少勾选或填写 1 个合约")
            begin = self.begin.dateTime().toMSecsSinceEpoch()
            end = self.end.dateTime().toMSecsSinceEpoch()
            if begin >= end:
                raise ValueError("结束时间必须晚于起始时间")
            options: dict[str, object] = {
                "initial": self.initial.text().strip(),
                "fee_rate": self.fee.text().strip(),
                "slippage_bps": self.slippage.text().strip(),
                "use_funding": self.include_funding.isChecked(),
            }
            backend = getattr(self.service, "backend", None)
            use_cloud = bool(
                backend is not None
                and getattr(backend, "configured", False)
                and not _has_unsynced_custom_indicator(strategy, self.service)
            )
            if not use_cloud:
                missing = [sym for sym in symbols if sym not in self.service.specs]
                if missing:
                    raise ValueError("尚未获取以下合约规格：" + ", ".join(missing))
            self.loader.cancel()
            self.funding_loader.cancel()
            self._cancel_remote()
            self.cancelled.set()
            self.cancelled = Event()
            self.generation += 1
            generation = self.generation
            self._close_datasets()
            self._queue.clear()
            self._active_symbol = None
            self._active_strategy = None
            self._active_options = options
            if use_cloud and backend is not None:
                self.status.setText(f"正在云端服务器运行 {len(symbols)} 币种等权组合回测（无需下载历史数据）…")
                payload: dict[str, object] = {
                    "instruments": list(symbols),
                    "strategy": strategy,
                    "begin_ms": int(begin),
                    "end_ms": int(end),
                    "initial": str(options["initial"]),
                    "fee_rate": str(options["fee_rate"]),
                    "slippage_bps": str(options["slippage_bps"]),
                    "include_funding": bool(options["use_funding"]),
                    "auto_fetch": True,
                    "save_history": True,
                }

                def done(resp: dict[str, object] | None, err: object) -> None:
                    if generation != self.generation or self.service.closed:
                        return
                    self._remote_req_id = None
                    if err or resp is None:
                        self.status.setText(f"云端组合回测失败：{err or '无响应'}")
                        return
                    try:
                        decoded = _decode_portfolio_result(resp.get("result"))
                    except ValueError as exc:
                        self.status.setText(str(exc))
                        return
                    self.show_result(decoded, remote=True)

                self._remote_req_id = backend.run_portfolio_backtest(payload, done)
                return
            self._queue = list(symbols)
            self._active_strategy = strategy
            self._active_range = (begin, end)
            self._total_symbols = len(symbols)
            self._load_next_symbol()
        except (ValueError, KeyError) as exc:
            self.status.setText(str(exc))

    def _load_next_symbol(self) -> None:
        if self._active_strategy is None:
            return
        if not self._queue:
            self.run_with_datasets(
                self._active_strategy,
                dict(self._datasets),
                dict(self._funding) if self._active_options.get("use_funding") else None,
            )
            self._datasets.clear()
            self._funding.clear()
            self._active_symbol = None
            return
        sym = self._queue.pop(0)
        self._active_symbol = sym
        done_count = len(self._datasets) + 1
        self.status.setText(f"正在加载历史 K 线 ({done_count}/{self._total_symbols})：{sym}…")
        begin, end = self._active_range
        self.loader.load(sym, str(self._active_strategy["bar"]), begin, end)

    def _candle_loaded(self, rows, error) -> None:
        sym = self._active_symbol
        if sym is None or self._active_strategy is None:
            _close_dataset(rows)
            return
        if error:
            _close_dataset(rows)
            self._close_datasets()
            self._queue.clear()
            self._active_symbol = None
            self._active_strategy = None
            self.status.setText(f"{sym} 历史加载失败：{error}")
            return
        self._datasets[sym] = rows
        if self._active_options.get("use_funding") and len(rows) >= 2:
            bar = str(self._active_strategy["bar"])
            self.status.setText(f"正在同步资金费率 ({len(self._datasets)}/{self._total_symbols})：{sym}…")
            self.funding_loader.load(sym, int(rows[0][0]), shift(int(rows[-1][0]), bar))
            return
        self._load_next_symbol()

    def _funding_loaded(self, funding_rows, error) -> None:
        sym = self._active_symbol
        if sym is None or self._active_strategy is None:
            return
        if not error and isinstance(funding_rows, list):
            self._funding[sym] = funding_rows
        self._load_next_symbol()

    def run_with_datasets(
        self,
        strategy: dict[str, object],
        datasets: dict[str, Sequence[object]],
        funding_by_symbol: dict[str, list[tuple[int, Decimal]]] | None = None,
    ) -> None:
        generation, cancelled = self.generation, self.cancelled
        specs = {sym: dict(self.service.specs[sym]) for sym in datasets if sym in self.service.specs}
        initial = self._active_options.get("initial", self.initial.text().strip())
        fee_rate = self._active_options.get("fee_rate", self.fee.text().strip())
        slippage_bps = self._active_options.get("slippage_bps", self.slippage.text().strip())
        self.status.setText(f"正在后台计算 {len(datasets)} 币种等权组合回测…")

        def work() -> PortfolioBacktestResult:
            try:
                return run_portfolio_backtest(
                    datasets,
                    strategy,
                    specs,
                    initial=initial,
                    fee_rate=fee_rate,
                    slippage_bps=slippage_bps,
                    funding_rates_by_symbol=funding_by_symbol,
                    cancelled=lambda: cancelled.is_set() or self.service.closed,
                    catalog=self.service.indicator_catalog,
                )
            finally:
                for rows in datasets.values():
                    _close_dataset(rows)

        def done(result, err) -> None:
            if generation != self.generation:
                return
            self.job = None
            if err:
                self.status.setText(str(err))
                return
            self.show_result(result)

        self.job = self.service.compute.submit(work, done)

    def show_result(self, result: PortfolioBacktestResult, *, remote: bool = False) -> None:
        self.equity_curve.set_points(result["equity_curve"])
        s = result["summary"]
        headline = (
            f"{s['symbol_count']} 币种等权（{s['profitable_symbols']}/{s['symbol_count']} 盈利）· "
            f"共 {s['trade_count']} 笔 · 期末权益 {_fmt_decimal(result['final_equity'])} "
            f"({_fmt_signed(s['return_pct'])}%) · "
            f"组合最大回撤 {_fmt_decimal(s['max_drawdown_pct'])}% "
            f"（单币均回撤 {_fmt_decimal(s['avg_single_drawdown_pct'])}%，分散降幅 {_fmt_signed(s['drawdown_reduction_pct'])}%）"
        )
        if result["win_rate"] is not None:
            headline += f" · 胜率 {result['win_rate']:.1%}"
            headline += f" · PF {result['profit_factor']:.2f}" if result["profit_factor"] is not None else " · PF 无亏损"
        backend = getattr(self.service, "backend", None)
        if remote and backend is not None and getattr(backend, "configured", False):
            headline += f" · 云端远端计算 ({backend.host_label})"
        elif backend is not None and getattr(backend, "configured", False):
            headline += f" · 数据源：云端 ({backend.host_label})"
        else:
            headline += " · 数据源：OKX / 本地缓存"
        self.status.setText(headline)

        self.attribution.setText(
            f"组合归因：总毛利 {_fmt_signed(s['gross_pnl'])} · "
            f"总手续费 -{_fmt_decimal(s['total_fees'])}（拖累 {_fmt_decimal(s['fee_drag_pct'])}%）· "
            f"总资金费率 {_fmt_signed(s['total_funding'])}（结算 {s['funding_events']} 次）· "
            f"总净利 {_fmt_signed(s['net_pnl'])} ｜ "
            f"做多 {s['long_trades']} 笔（{_fmt_signed(s['long_net'])}）· "
            f"做空 {s['short_trades']} 笔（{_fmt_signed(s['short_net'])}）"
        )
        self.attribution.show()

        fill_table(
            self.assets_table,
            [
                (
                    row["instrument"],
                    [
                        row["instrument"],
                        str(row["bars"]),
                        str(row["trade_count"]),
                        f"{_fmt_signed(row['return_pct'])}%",
                        f"{_fmt_decimal(row['max_drawdown_pct'])}%",
                        f"{row['win_rate']:.1%}" if row["win_rate"] is not None else "—",
                        f"{row['profit_factor']:.2f}" if row["profit_factor"] is not None else "—",
                        f"{row['payoff_ratio']:.2f}" if row["payoff_ratio"] is not None else "—",
                        _fmt_signed(row["gross_pnl"]),
                        _fmt_decimal(row["total_fees"]),
                        _fmt_signed(row["total_funding"]),
                        _fmt_signed(row["net_pnl"]),
                        f"{_fmt_signed(row['long_net'])} ({row['long_trades']})",
                        f"{_fmt_signed(row['short_net'])} ({row['short_trades']})",
                    ],
                )
                for row in result["assets"]
            ],
        )

    def shutdown(self) -> None:
        self.loader.cancel()
        self.funding_loader.cancel()
        self._cancel_remote()
        self._close_datasets()
        self._queue.clear()
        self._active_symbol = None
        self._active_strategy = None
        self.generation += 1
        self.cancelled.set()

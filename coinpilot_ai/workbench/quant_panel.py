"""桌面量化总控台：云端策略实例监控、可配置风控策略、一键急停（Kill Switch）与审计日志。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Literal, override

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from coinpilot_ai.application.service import CockpitService
from coinpilot_ai.integrations.transport import ApiError
from coinpilot_ai.trading.models import account_balance_metrics, contract_unit, contracts_to_notional, format_notional_u
from coinpilot_ai.trading.risk_policy import RiskPolicy
from coinpilot_ai.ui.common import (
    button,
    divider,
    empty_state,
    fill_table,
    repolish,
    selected_id,
    set_badge_tone,
    status_badge,
    surface_card,
    table,
)
from coinpilot_ai.ui.icons import icon
from coinpilot_ai.ui.theme import SPACING_MD, SPACING_SM, SPACING_XS, _rgba, color
from coinpilot_ai.ui.typography import font
from coinpilot_ai.workbench.balance_history_dialog import BalanceHistoryDialog
from coinpilot_ai.workbench.position_sync_dialog import PositionBindingDialog
from coinpilot_ai.workbench.signal_dialog import SignalChannelDialog


def _to_decimal(raw: object) -> Decimal | None:
    if raw in (None, "", "—"):
        return None
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return val if val.is_finite() else None


def _fmt_price(val: Decimal | None) -> str:
    if val is None or val <= 0:
        return "—"
    text = f"{val.normalize():f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _tint_signed_column(widget: QTableWidget, col: int) -> None:
    bold_font = QFont(widget.font())
    bold_font.setWeight(QFont.Weight.DemiBold)
    for row in range(widget.rowCount()):
        item = widget.item(row, col)
        if item is None:
            continue
        text = item.text().strip()
        if text.startswith("+"):
            item.setForeground(QColor(color("positive")))
            item.setFont(bold_font)
        elif text.startswith("-"):
            item.setForeground(QColor(color("negative")))
            item.setFont(bold_font)


class _RecentMessagesDialog(QDialog):
    """弹窗展示 Telegram 频道最近原始消息列表（最新置顶，支持复制与手动刷新）。"""

    def __init__(
        self,
        channel_title: str,
        channel_id: str,
        on_refresh: Callable[[Callable[[dict[str, object] | None, ApiError | None], None]], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_refresh = on_refresh
        self.setWindowTitle(f"最近消息 · {channel_title}")
        self.setMinimumSize(640, 460)
        self.resize(740, 560)

        root = QVBoxLayout(self)
        root.setContentsMargins(SPACING_MD, SPACING_MD, SPACING_MD, SPACING_MD)
        root.setSpacing(SPACING_SM)

        top = QHBoxLayout()
        top.setSpacing(SPACING_SM)
        heading = QLabel(f"{channel_title}（{channel_id}）")
        heading.setObjectName("sectionTitle")
        top.addWidget(heading)
        self.count_badge = status_badge("加载中…", "info")
        top.addWidget(self.count_badge)
        top.addStretch(1)
        self.refresh_btn = button("刷新消息", self.reload)
        top.addWidget(self.refresh_btn)
        root.addLayout(top)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.list_host = QWidget()
        self.list_layout = QVBoxLayout(self.list_host)
        self.list_layout.setContentsMargins(0, 0, 4, 0)
        self.list_layout.setSpacing(SPACING_SM)
        self.scroll_area.setWidget(self.scroll_body())
        root.addWidget(self.scroll_area, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def scroll_body(self) -> QWidget:
        return self.list_host

    def _clear_cards(self) -> None:
        while self.list_layout.count():
            child = self.list_layout.takeAt(0)
            if child is not None:
                widget = child.widget()
                if widget is not None:
                    widget.deleteLater()

    def reload(self) -> None:
        self.refresh_btn.setEnabled(False)
        set_badge_tone(self.count_badge, "拉取中…", "info")
        self._on_refresh(self.populate)

    def populate(self, result: dict[str, object] | None, error: ApiError | None) -> None:
        self.refresh_btn.setEnabled(True)
        self._clear_cards()
        if error or result is None:
            set_badge_tone(self.count_badge, "拉取失败", "danger")
            self.list_layout.addWidget(
                empty_state("获取最近消息失败", str(error or "服务器未返回数据"), icon_name="signal")
            )
            self.list_layout.addStretch(1)
            return

        raw_msgs = result.get("recent_messages")
        entries: list[tuple[str, str, str, str]] = []
        if isinstance(raw_msgs, list) and raw_msgs:
            for item in raw_msgs:
                if not isinstance(item, Mapping):
                    continue
                mid = item.get("message_id")
                ts = _fmt_ts(item.get("sent_at"))
                flags: list[str] = []
                if item.get("forwarded"):
                    flags.append("转发")
                if item.get("edited"):
                    flags.append("已编辑")
                tag = " · ".join(flags)
                body = str(item.get("text") or "").strip() or "（无文本内容）"
                entries.append((f"#{mid}", ts, tag, body))
        else:
            # 兼容尚未更新的旧版服务端：从 signals 字段回退整理最近消息摘要
            sigs = result.get("signals")
            if isinstance(sigs, list):
                for s in reversed(sigs):
                    if not isinstance(s, Mapping):
                        continue
                    mid = s.get("message_id")
                    ts = _fmt_ts(s.get("sent_at"))
                    side = "做多" if s.get("side") == "long" else "做空" if s.get("side") == "short" else str(s.get("side") or "")
                    lev = f"{s.get('leverage')}x" if s.get("leverage") else ""
                    px = f"价格 {s.get('current_price') or s.get('entry_price')}" if (s.get("current_price") or s.get("entry_price")) else ""
                    body = " · ".join(
                        part for part in (
                            str(s.get("account") or ""),
                            str(s.get("event") or ""),
                            str(s.get("raw_symbol") or ""),
                            f"{side} {lev}".strip(),
                            px,
                        ) if part
                    )
                    tag = "命中过滤" if s.get("matched_filters") else "已过滤"
                    entries.append((f"#{mid}", ts, tag, body or "—"))

        total_count = result.get("messages_count")
        badge_text = f"展示 {len(entries)} 条" + (f" / 抓取 {total_count} 条" if total_count else "")
        set_badge_tone(self.count_badge, badge_text, "positive" if entries else "neutral")

        if not entries:
            self.list_layout.addWidget(
                empty_state("暂无最近消息", "该频道最近未抓取到可展示的公开消息。", icon_name="signal")
            )
            self.list_layout.addStretch(1)
            return

        for msg_id, ts, tag, body in entries:
            card = QFrame()
            card.setObjectName("surfaceCard")
            box = QVBoxLayout(card)
            box.setContentsMargins(12, 10, 12, 10)
            box.setSpacing(6)

            head = QHBoxLayout()
            head.setSpacing(SPACING_SM)
            id_lbl = QLabel(msg_id)
            id_lbl.setObjectName("cardTitle")
            head.addWidget(id_lbl)
            if ts != "—":
                ts_lbl = QLabel(ts)
                ts_lbl.setObjectName("muted")
                head.addWidget(ts_lbl)
            head.addStretch(1)
            if tag:
                tone = "positive" if tag == "命中过滤" else "warning" if "转发" in tag else "neutral"
                head.addWidget(status_badge(tag, tone))
            box.addLayout(head)

            text_view = QPlainTextEdit(body)
            text_view.setReadOnly(True)
            line_count = min(10, max(2, body.count("\n") + max(1, len(body) // 58)))
            text_view.setFixedHeight(line_count * 21 + 16)
            box.addWidget(text_view)
            self.list_layout.addWidget(card)
        self.list_layout.addStretch(1)


class _NoticeLabel(QLabel):
    """空文本时自动收起，避免顶部出现无意义空白行。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("statusBadge")
        self.setProperty("tone", "info")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.hide()

    @override
    def setText(self, a0: str | None) -> None:
        text = (a0 or "").strip()
        super().setText(text)
        self.setVisible(bool(text))


def _tint_table_cells(widget: QTableWidget, col_rules: Mapping[int, Mapping[str, str]]) -> None:
    """按语义状态为关键表格列着色，提升扫视效率。"""
    bold_font = QFont(widget.font())
    bold_font.setWeight(QFont.Weight.DemiBold)
    for row in range(widget.rowCount()):
        for col, mapping in col_rules.items():
            item = widget.item(row, col)
            if item is None:
                continue
            key = item.text().strip().lower()
            token = mapping.get(key)
            if token:
                item.setForeground(QColor(color(token)))
                item.setFont(bold_font)

_STATUS_LABELS: dict[str, str] = {
    "idle": "待机",
    "warming_up": "预热中",
    "running": "运行中",
    "reduce_only": "仅平仓",
    "paused": "已暂停",
    "stopped": "已停止",
    "error_halted": "异常停机",
}


def _fmt_ts(raw: object) -> str:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        try:
            return datetime.fromtimestamp(raw).strftime("%m-%d %H:%M:%S")
        except (ValueError, OverflowError, OSError):
            return "—"
    return "—"


class QuantConsolePage(QWidget):
    """桌面端量化总控台页面，统一管理本地风控与云端 7×24 执行引擎。"""

    def __init__(self, service: CockpitService, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self._cloud_audits: list[dict[str, object]] = []
        self._cloud_status_text = ""
        self._instances_cache: dict[str, dict[str, object]] = {}
        self._signal_channels: dict[str, dict[str, object]] = {}
        self._signal_positions: dict[str, dict[str, object]] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(SPACING_XS, SPACING_XS, SPACING_XS, SPACING_XS)
        root.setSpacing(SPACING_SM)

        # 顶部 Chronograph Telemetry Header 遥测总控卡片
        telemetry = QFrame()
        telemetry.setObjectName("telemetryBar")
        bar = QHBoxLayout(telemetry)
        bar.setContentsMargins(SPACING_MD, 10, SPACING_MD, 10)
        bar.setSpacing(SPACING_SM)

        title = QLabel("量化总控台")
        title.setObjectName("sectionTitle")
        bar.addWidget(title)

        self.env_badge = status_badge("模拟盘", "demo")
        bar.addWidget(self.env_badge)

        self.env_combo = QComboBox()
        self.env_combo.setMinimumWidth(140)
        self.env_combo.addItem("OKX 模拟盘", "demo")
        self.env_combo.addItem("OKX 实盘", "live")
        if self.service.environment == "live":
            self.env_combo.setCurrentIndex(1)
        self.env_combo.currentIndexChanged.connect(self._on_env_changed)
        bar.addWidget(self.env_combo)

        sep_left = divider(Qt.Orientation.Vertical)
        sep_left.setFixedHeight(22)
        bar.addWidget(sep_left)

        self.connection_label = status_badge("未连接服务器", "neutral")
        bar.addWidget(self.connection_label)

        self.account_balance_badge = QToolButton()
        self.account_balance_badge.setObjectName("quantBalanceBadge")
        self.account_balance_badge.setText("总余额 —")
        self.account_balance_badge.setFont(font(12, bold=True, latin=True))
        self.account_balance_badge.setFixedHeight(26)
        self.account_balance_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.account_balance_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.account_balance_badge.setToolTip("当前所选环境的交易账户总余额\n点击查看资金历史变化")
        self.account_balance_badge.clicked.connect(self.open_balance_history)
        bar.addWidget(self.account_balance_badge)
        bar.addStretch(1)

        bar.addWidget(button("刷新状态", self.refresh_all))
        bar.addWidget(button("立即对账", self.reconcile_now))

        # 独立红色危险操作区（与常规操作明确隔离）
        danger_box = QFrame()
        danger_box.setObjectName("dangerCluster")
        danger_row = QHBoxLayout(danger_box)
        danger_row.setContentsMargins(4, 3, 4, 3)
        danger_row.setSpacing(SPACING_XS)

        self.kill_button = QPushButton("一键急停")
        self.kill_button.setCheckable(True)
        self.kill_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.kill_button.setToolTip("阻断所有本地与云端新开仓、暂停云端策略并撤销活动挂单")
        self.kill_button.clicked.connect(self.toggle_kill_switch)
        danger_row.addWidget(self.kill_button)

        self.emergency_close_button = QPushButton("急停并全平")
        self.emergency_close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.emergency_close_button.setProperty("variant", "danger")
        self.emergency_close_button.setToolTip("激活急停并在云端市价全平当前环境持仓（需二次确认）")
        self.emergency_close_button.clicked.connect(self.emergency_close_all)
        danger_row.addWidget(self.emergency_close_button)
        bar.addWidget(danger_box)
        root.addWidget(telemetry)

        self.feedback = _NoticeLabel()
        root.addWidget(self.feedback)

        self.main_tabs = QTabWidget()
        self.main_tabs.addTab(self._build_cloud_strategies_tab(), "策略实例")
        self.main_tabs.addTab(self._build_signals_tab(), "TG 信号跟单")
        self.main_tabs.addTab(self._build_risk_tab(), "可配置风控策略")
        self.main_tabs.addTab(self._build_audit_tab(), "执行与 AI 审计日志")
        root.addWidget(self.main_tabs, 1)

        self.service.updated.connect(self._on_service_updated)
        self._sync_env_badge()
        self._sync_balance_from_service()
        self.apply_theme()
        self.load_local_risk()
        self.refresh_audit_table()
        self.sync_kill_button()

    def _sync_env_badge(self) -> None:
        env = self.current_env()
        if env == "live":
            set_badge_tone(self.env_badge, "实盘", "live")
        else:
            set_badge_tone(self.env_badge, "模拟盘", "demo")

    def open_balance_history(self) -> None:
        dlg = BalanceHistoryDialog(self.service, env=self.current_env(), parent=self)
        dlg.reload()
        dlg.exec()

    def _style_balance_badge(self, active: bool) -> None:
        if active:
            bg = _rgba(color("accent"), 0.14)
            bd = _rgba(color("accent"), 0.42)
            hover_bg = _rgba(color("accent"), 0.24)
            fg = color("focus")
        else:
            bg = color("surface_raised")
            bd = color("border")
            hover_bg = color("surface_hover")
            fg = color("text_secondary")
        self.account_balance_badge.setStyleSheet(
            f"QToolButton#quantBalanceBadge {{background:{bg}; border:1px solid {bd}; border-radius:10px; padding:0 10px; color:{fg}; font-size:12px; font-weight:600;}}"
            f"QToolButton#quantBalanceBadge:hover {{background:{hover_bg};}}"
        )

    def _set_account_balance_badge(self, raw_balance: Mapping[str, object] | None, *, error_text: str = "") -> None:
        if not isinstance(raw_balance, Mapping):
            self.account_balance_badge.setText("总余额 —")
            self._style_balance_badge(False)
            self.account_balance_badge.setToolTip((error_text or "等待同步交易账户余额…") + "\n点击查看资金历史变化")
            return
        total_eq, avail_eq, upl = account_balance_metrics(raw_balance)
        if total_eq is None:
            self.account_balance_badge.setText("总余额 —")
            self._style_balance_badge(False)
            self.account_balance_badge.setToolTip((error_text or "等待同步交易账户余额…") + "\n点击查看资金历史变化")
            return
        env_label = "实盘" if self.current_env() == "live" else "模拟盘"
        self.account_balance_badge.setText(f"总余额 {total_eq:,.2f} U")
        self._style_balance_badge(True)
        lines = [f"{env_label} · 交易账户总余额：{total_eq:,.2f} U"]
        if avail_eq is not None:
            lines.append(f"可用余额：{avail_eq:,.2f} U")
        if upl is not None:
            sign = "+" if upl > 0 else ""
            lines.append(f"未实现盈亏：{sign}{upl:,.2f} U")
        open_pos = raw_balance.get("open_positions")
        if isinstance(open_pos, list):
            lines.append(f"当前持仓：{len(open_pos)} 项")
        lines.append("点击查看资金历史变化")
        self.account_balance_badge.setToolTip("\n".join(lines))

    def _sync_balance_from_service(self) -> None:
        if self.current_env() != self.service.environment:
            return
        self._set_account_balance_badge(self.service.balance, error_text=self.service.account_error)

    def _build_cloud_strategies_tab(self) -> QWidget:
        host = QWidget()
        inst_layout = QVBoxLayout(host)
        inst_layout.setContentsMargins(0, SPACING_SM, 0, 0)
        inst_layout.setSpacing(SPACING_SM)

        strip = QFrame()
        strip.setObjectName("toolbarStrip")
        inst_header = QHBoxLayout(strip)
        inst_header.setContentsMargins(12, 8, 12, 8)
        inst_header.setSpacing(SPACING_XS)
        inst_title = QLabel("策略实例列表")
        inst_title.setObjectName("cardTitle")
        inst_header.addWidget(inst_title)
        self.instances_count_badge = status_badge("0 个实例", "neutral")
        inst_header.addWidget(self.instances_count_badge)
        inst_header.addStretch(1)
        inst_actions: tuple[tuple[str, Literal["start", "pause", "resume", "stop", "reduce_only", "reset", "step"]], ...] = (
            ("启动", "start"),
            ("暂停", "pause"),
            ("仅平仓", "reduce_only"),
            ("停止", "stop"),
            ("推进一次", "step"),
            ("重置", "reset"),
        )
        for text, action in inst_actions:
            inst_header.addWidget(button(text, self._make_instance_action_cb(action)))
        sep = divider(Qt.Orientation.Vertical)
        sep.setFixedHeight(20)
        inst_header.addWidget(sep)
        inst_header.addWidget(button("调整预算", self.edit_selected_instance_budget))
        inst_header.addWidget(button("同步持仓", self.sync_signal_positions))
        inst_header.addWidget(button("删除", self.delete_selected_instance, variant="danger-outline"))
        inst_layout.addWidget(strip)

        self.instances_table = table(
            ["策略名", "合约", "周期", "本金预算", "状态", "持仓", "最近信号", "最近异常"],
            readable=True,
        )
        inst_layout.addWidget(self.instances_table, 1)
        return host

    def _build_risk_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, SPACING_SM, 0, SPACING_SM)
        layout.setSpacing(12)

        # 上排等宽双列卡片：左侧核心保护，右侧杠杆与白名单（铺满视口、一屏可读）
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(12)

        guard_card, guard_box = surface_card(
            "核心保护与降级",
            "全局基础止损保护与仅平仓降级控制，对所有自动策略、AI 及手工订单生效。",
        )
        self.require_sl_check = QCheckBox("新开仓默认要求附带止损保护")
        self.reduce_only_check = QCheckBox("仅平仓模式（禁止新开仓与反手加仓）")
        guard_box.addWidget(self.require_sl_check)
        guard_box.addWidget(self.reduce_only_check)
        guard_box.addStretch(1)
        top_row.addWidget(guard_card, 1)

        limit_card, limit_box = surface_card(
            "杠杆、AI 限额与合约白名单",
            "留空表示不设硬上限；合约白名单支持直接输入币种名，逗号分隔（如 BTC, ETH）。",
        )
        limit_form = QFormLayout()
        limit_form.setSpacing(SPACING_SM)
        self.max_leverage = QLineEdit()
        self.max_leverage.setPlaceholderText("例如 5（留空不限制）")
        self.ai_budget = QLineEdit()
        self.ai_budget.setPlaceholderText("例如 300（留空不限制）")
        self.allowed_instruments = QLineEdit()
        self.allowed_instruments.setPlaceholderText("例如 BTC, ETH（默认 USDT 永续，留空不限制）")
        limit_form.addRow("最大杠杆上限", self.max_leverage)
        limit_form.addRow("AI 自主单笔上限 USDT", self.ai_budget)
        limit_form.addRow("合约白名单", self.allowed_instruments)
        limit_box.addLayout(limit_form)
        top_row.addWidget(limit_card, 1)
        layout.addLayout(top_row)

        # 下排全宽卡片：可选风控熔断
        breaker_card, breaker_box = surface_card(
            "可选风控熔断",
            "触发任意已开启的熔断条件后将自动阻断新开仓，支持按需启用并自定义阈值。",
        )
        breaker_form = QFormLayout()
        breaker_form.setSpacing(SPACING_SM)

        daily_row = QHBoxLayout()
        daily_row.setContentsMargins(0, 0, 0, 0)
        daily_row.setSpacing(SPACING_SM)
        self.daily_enabled = QCheckBox("启用日亏熔断")
        self.daily_usdt = QLineEdit()
        self.daily_usdt.setPlaceholderText("USDT 上限（可选）")
        self.daily_pct = QLineEdit()
        self.daily_pct.setPlaceholderText("权益 % 上限（可选）")
        daily_row.addWidget(self.daily_enabled)
        daily_row.addWidget(self.daily_usdt, 1)
        daily_row.addWidget(self.daily_pct, 1)
        daily_host = QWidget()
        daily_host.setLayout(daily_row)
        breaker_form.addRow("单日亏损熔断", daily_host)

        exp_row = QHBoxLayout()
        exp_row.setContentsMargins(0, 0, 0, 0)
        exp_row.setSpacing(SPACING_SM)
        self.exposure_enabled = QCheckBox("启用敞口上限")
        self.max_total_notional = QLineEdit()
        self.max_total_notional.setPlaceholderText("总敞口 USDT")
        self.max_single_notional = QLineEdit()
        self.max_single_notional.setPlaceholderText("单笔名义 USDT")
        exp_row.addWidget(self.exposure_enabled)
        exp_row.addWidget(self.max_total_notional, 1)
        exp_row.addWidget(self.max_single_notional, 1)
        exp_host = QWidget()
        exp_host.setLayout(exp_row)
        breaker_form.addRow("仓位与敞口", exp_host)

        streak_row = QHBoxLayout()
        streak_row.setContentsMargins(0, 0, 0, 0)
        streak_row.setSpacing(SPACING_SM)
        self.streak_enabled = QCheckBox("启用连亏熔断")
        self.max_streak = QLineEdit("5")
        self.max_streak.setPlaceholderText("连续亏损笔数")
        streak_row.addWidget(self.streak_enabled)
        streak_row.addWidget(self.max_streak, 1)
        streak_host = QWidget()
        streak_host.setLayout(streak_row)
        breaker_form.addRow("连续亏损停机", streak_host)
        breaker_box.addLayout(breaker_form)
        layout.addWidget(breaker_card)

        actions = QHBoxLayout()
        actions.addStretch(1)
        actions.addWidget(button("恢复本地配置", self.load_local_risk))
        actions.addWidget(button("保存风控配置", self.save_risk_policy, primary=True))
        layout.addLayout(actions)
        layout.addStretch(1)
        scroll.setWidget(host)
        return scroll

    def _build_signals_tab(self) -> QWidget:
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, SPACING_SM, 0, 0)
        layout.setSpacing(SPACING_SM)

        toolbar_card = QFrame()
        toolbar_card.setObjectName("toolbarStrip")
        toolbar = QHBoxLayout(toolbar_card)
        toolbar.setContentsMargins(12, 8, 12, 8)
        toolbar.setSpacing(SPACING_XS)
        self.signal_status_label = status_badge("未连接服务器", "neutral")
        toolbar.addWidget(self.signal_status_label)
        toolbar.addStretch(1)
        toolbar.addWidget(button("新增频道", self.add_signal_channel, primary=True))
        toolbar.addWidget(button("编辑配置", self.edit_signal_channel))
        toolbar.addWidget(button("启用/暂停", self.toggle_selected_signal_channel))
        toolbar.addWidget(button("立即拉取", self.poll_selected_signal_channel))
        toolbar.addWidget(button("最近消息", self.show_recent_signal_messages, icon_name="audit"))
        sep = divider(Qt.Orientation.Vertical)
        sep.setFixedHeight(20)
        toolbar.addWidget(sep)
        toolbar.addWidget(button("删除频道", self.delete_selected_signal_channel, variant="danger-outline"))
        layout.addWidget(toolbar_card)

        sig_splitter = QSplitter(Qt.Orientation.Vertical)
        self.signal_channels_table = table(
            ["频道ID", "名称", "环境", "状态", "监控币种", "本金预算 / 比例", "杠杆策略", "游标/最近动态"],
            readable=True,
        )
        sig_splitter.addWidget(self.signal_channels_table)

        lower_card = QFrame()
        lower_card.setObjectName("surfaceCard")
        lower_layout = QVBoxLayout(lower_card)
        lower_layout.setContentsMargins(12, 8, 12, 12)
        lower_layout.setSpacing(SPACING_SM)

        sub_tabs = QTabWidget()
        pos_host = QWidget()
        pos_layout = QVBoxLayout(pos_host)
        pos_layout.setContentsMargins(0, SPACING_SM, 0, 0)
        pos_layout.setSpacing(SPACING_SM)
        pos_bar = QHBoxLayout()
        pos_bar.setSpacing(SPACING_SM)
        pos_hint = QLabel("展示 TG 跟单追踪仓位；如已手动开仓，点击「同步交易所持仓」可拉取仓位并逐条选择跟随策略或指定跟单频道。")
        pos_hint.setObjectName("muted")
        pos_hint.setTextFormat(Qt.TextFormat.PlainText)
        pos_bar.addWidget(pos_hint, 1)
        pos_bar.addWidget(button("同步交易所持仓", self.sync_signal_positions, primary=True))
        pos_bar.addWidget(button("平掉选中跟单仓", self.close_selected_signal_position, variant="danger-outline"))
        pos_layout.addLayout(pos_bar)

        self._positions_stack = QStackedWidget()
        self.signal_positions_table = table(
            ["频道", "合约", "方向", "杠杆", "仓位 (U)", "开仓均价", "当前价", "未实现盈亏", "止损单", "更新时间"],
            readable=True,
        )
        for col_idx, col_width in (
            (0, 115),
            (1, 155),
            (2, 84),
            (3, 84),
            (4, 128),
            (5, 112),
            (6, 112),
            (7, 190),
            (8, 96),
        ):
            self.signal_positions_table.setColumnWidth(col_idx, col_width)
        self._positions_empty = empty_state(
            "当前暂无跟单追踪持仓",
            "新触发的 TG 跟单持仓会在此实时展示；如已在交易所手动开仓，可点击右上角「同步交易所持仓」纳管归属。",
            icon_name="signal",
        )
        self._positions_stack.addWidget(self._positions_empty)
        self._positions_stack.addWidget(self.signal_positions_table)
        pos_layout.addWidget(self._positions_stack, 1)
        sub_tabs.addTab(pos_host, "跟单追踪持仓")

        ev_host = QWidget()
        ev_layout = QVBoxLayout(ev_host)
        ev_layout.setContentsMargins(0, SPACING_SM, 0, 0)
        ev_layout.setSpacing(SPACING_SM)
        self.signal_events_table = table(
            ["时间", "频道", "环境", "合约", "状态", "详情"],
            readable=True,
        )
        ev_layout.addWidget(self.signal_events_table, 1)
        sub_tabs.addTab(ev_host, "跟单事件流水")

        lower_layout.addWidget(sub_tabs, 1)
        sig_splitter.addWidget(lower_card)
        sig_splitter.setStretchFactor(0, 2)
        sig_splitter.setStretchFactor(1, 3)
        sig_splitter.setSizes([230, 390])
        layout.addWidget(sig_splitter, 1)
        return host

    def _build_audit_tab(self) -> QWidget:
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, SPACING_SM, 0, 0)
        layout.setSpacing(SPACING_SM)
        self.audit_table = table(["时间", "环境", "类型", "标题", "详情"], readable=True)
        layout.addWidget(self.audit_table, 1)
        return host

    def current_env(self) -> Literal["demo", "live"]:
        return "live" if self.env_combo.currentData() == "live" else "demo"

    def _on_env_changed(self) -> None:
        self._sync_env_badge()
        if self.current_env() == self.service.environment:
            self._sync_balance_from_service()
        else:
            self._set_account_balance_badge(None, error_text="正在拉取所选环境账户余额…")
        self.load_local_risk()
        self.refresh_all()

    def _on_service_updated(self, kind: str) -> None:
        if kind in ("environment", "risk"):
            self._sync_env_badge()
            self.sync_kill_button()
        if kind in ("account", "environment"):
            self._sync_balance_from_service()
        if kind == "audit":
            self.refresh_audit_table()
        if kind in ("price", "account", "market") and self._signal_positions:
            self._render_signal_positions()

    def apply_theme(self) -> None:
        self._sync_env_badge()
        self._style_balance_badge("—" not in self.account_balance_badge.text())
        self.sync_kill_button()
        self._recolor_tables()

    def _recolor_tables(self) -> None:
        _tint_table_cells(
            self.instances_table,
            {4: {"运行中": "positive", "仅平仓": "warning", "已暂停": "warning", "异常停机": "negative"}},
        )
        _tint_table_cells(
            self.signal_channels_table,
            {
                2: {"实盘": "negative", "模拟盘": "warning", "live": "negative", "demo": "warning"},
                3: {"启用": "positive", "暂停": "text_muted"},
            },
        )
        _tint_table_cells(
            self.signal_positions_table,
            {2: {"做多": "positive", "做空": "negative", "long": "positive", "short": "negative"}},
        )
        _tint_signed_column(self.signal_positions_table, 7)

    def _find_exchange_position(self, inst: str, side: str) -> Mapping[str, object] | None:
        for row in self.service.positions:
            if not isinstance(row, Mapping):
                continue
            if str(row.get("instId") or "").strip().upper() != inst:
                continue
            pos_side = str(row.get("posSide") or "net").strip().lower()
            raw_pos = _to_decimal(row.get("pos")) or Decimal("0")
            effective_side = ("long" if raw_pos >= 0 else "short") if pos_side == "net" else pos_side
            if effective_side == side:
                return row
        return None

    def _position_live_metrics(self, item: Mapping[str, object]) -> tuple[str, str, str, str]:
        """返回 (仓位 U 文本, 开仓均价文本, 当前价文本, 未实现盈亏文本)。"""
        inst = str(item.get("instrument") or "").strip().upper()
        side = str(item.get("side") or "").strip().lower()
        size = _to_decimal(item.get("local_size"))
        avg_px = _to_decimal(item.get("local_avg_px"))
        lev = _to_decimal(item.get("leverage"))
        spec = self.service.specs.get(inst)
        ex_pos = self._find_exchange_position(inst, side)

        quote = self.service.quotes.get(inst)
        cur_px = _to_decimal(quote.get("price") if isinstance(quote, Mapping) else None)
        if cur_px is None and ex_pos is not None:
            cur_px = _to_decimal(ex_pos.get("markPx") or ex_pos.get("last"))
        if avg_px is None and ex_pos is not None:
            avg_px = _to_decimal(ex_pos.get("avgPx"))

        # 名义仓位 (U)
        notional_val: Decimal | None = None
        qty_coin: Decimal | None = None
        if spec is not None and size is not None and size > 0:
            try:
                qty_coin = abs(size) * contract_unit(spec)
            except (ValueError, KeyError):
                qty_coin = None
        ref_px = cur_px or avg_px
        if qty_coin is not None and ref_px is not None and ref_px > 0:
            notional_val = qty_coin * ref_px
        elif ex_pos is not None:
            notional_val = _to_decimal(ex_pos.get("notionalUsd"))
            if notional_val is not None:
                notional_val = abs(notional_val)

        notional_text = format_notional_u(notional_val) if notional_val is not None else "—"

        # 实时未实现盈亏 (U & 保证金收益率 %)
        pnl_val: Decimal | None = None
        roe_pct: Decimal | None = None
        if qty_coin is not None and cur_px is not None and avg_px is not None and avg_px > 0:
            diff = (cur_px - avg_px) if side == "long" else (avg_px - cur_px)
            pnl_val = diff * qty_coin
            entry_notional = avg_px * qty_coin
            margin = (entry_notional / lev) if (lev is not None and lev > 0) else entry_notional
            if margin > 0:
                roe_pct = (pnl_val / margin) * Decimal("100")
        elif ex_pos is not None:
            pnl_val = _to_decimal(ex_pos.get("upl"))
            raw_ratio = _to_decimal(ex_pos.get("uplRatio"))
            if raw_ratio is not None:
                roe_pct = raw_ratio * Decimal("100")

        if pnl_val is not None:
            sign = "+" if pnl_val > 0 else ""
            if roe_pct is not None:
                r_sign = "+" if roe_pct > 0 else ""
                pnl_text = f"{sign}{pnl_val:,.2f} U ({r_sign}{roe_pct:.1f}%)"
            else:
                pnl_text = f"{sign}{pnl_val:,.2f} U"
        else:
            pnl_text = "—"

        return notional_text, _fmt_price(avg_px), _fmt_price(cur_px), pnl_text

    def _render_signal_positions(self) -> None:
        rows: list[tuple[str, list[str]]] = []
        for key, item in self._signal_positions.items():
            algo = str(item.get("protection_algo_id") or "")
            side_raw = str(item.get("side") or "").strip().lower()
            side_label = "做多" if side_raw == "long" else "做空" if side_raw == "short" else (side_raw or "—")
            notional_text, avg_text, cur_text, pnl_text = self._position_live_metrics(item)
            rows.append((
                key,
                [
                    str(item.get("channel_id") or "—"),
                    str(item.get("instrument") or "—"),
                    side_label,
                    f"{item.get('leverage') or '—'}x",
                    notional_text,
                    avg_text,
                    cur_text,
                    pnl_text,
                    algo[:12] if algo else "未挂",
                    _fmt_ts(item.get("updated_at")),
                ],
            ))
        fill_table(self.signal_positions_table, rows)
        self._positions_stack.setCurrentWidget(self.signal_positions_table if rows else self._positions_empty)
        self._recolor_tables()

    def sync_kill_button(self) -> None:
        active = self.service.kill_switch_active
        self.kill_button.blockSignals(True)
        self.kill_button.setChecked(active)
        self.kill_button.setText("已急停 · 点击解除" if active else "一键急停")
        self.kill_button.blockSignals(False)
        self.kill_button.setStyleSheet("")
        self.emergency_close_button.setStyleSheet("")
        self.kill_button.setProperty("variant", "danger" if active else "danger-outline")
        self.kill_button.setIcon(icon("stop", "#FFFFFF" if active else "@negative"))
        self.emergency_close_button.setIcon(icon("stop", "#FFFFFF"))
        repolish(self.kill_button)
        repolish(self.emergency_close_button)

    def load_local_risk(self) -> None:
        policy = self.service.risk_policy(self.current_env())
        self._apply_policy_to_form(policy)

    def _apply_policy_to_form(self, policy: RiskPolicy) -> None:
        self.require_sl_check.setChecked(policy.require_stop_loss)
        self.reduce_only_check.setChecked(policy.reduce_only)
        self.daily_enabled.setChecked(policy.daily_loss_limit_enabled)
        self.daily_usdt.setText(str(policy.daily_loss_limit_usdt) if policy.daily_loss_limit_usdt is not None else "")
        self.daily_pct.setText(str(policy.daily_loss_limit_pct) if policy.daily_loss_limit_pct is not None else "")
        self.exposure_enabled.setChecked(policy.max_exposure_enabled)
        self.max_total_notional.setText(str(policy.max_total_notional_usdt) if policy.max_total_notional_usdt is not None else "")
        self.max_single_notional.setText(
            str(policy.max_single_order_notional_usdt) if policy.max_single_order_notional_usdt is not None else ""
        )
        self.streak_enabled.setChecked(policy.max_consecutive_losses_enabled)
        self.max_streak.setText(str(policy.max_consecutive_losses))
        self.max_leverage.setText(str(policy.max_leverage) if policy.max_leverage is not None else "")
        self.ai_budget.setText(str(policy.ai_autonomous_max_order_usdt) if policy.ai_autonomous_max_order_usdt is not None else "")
        self.allowed_instruments.setText(", ".join(policy.allowed_instruments))

    def _collect_policy_dict(self) -> dict[str, object]:
        allowed = [
            item.strip()
            for item in self.allowed_instruments.text().replace("，", ",").split(",")
            if item.strip()
        ]
        return {
            "kill_switch": self.service.kill_switch_active,
            "kill_switch_reason": str(self.service.settings.get("kill_switch_reason") or ""),
            "require_stop_loss": self.require_sl_check.isChecked(),
            "reduce_only": self.reduce_only_check.isChecked(),
            "daily_loss_limit_enabled": self.daily_enabled.isChecked(),
            "daily_loss_limit_usdt": self.daily_usdt.text().strip() or None,
            "daily_loss_limit_pct": self.daily_pct.text().strip() or None,
            "max_exposure_enabled": self.exposure_enabled.isChecked(),
            "max_total_notional_usdt": self.max_total_notional.text().strip() or None,
            "max_single_order_notional_usdt": self.max_single_notional.text().strip() or None,
            "max_consecutive_losses_enabled": self.streak_enabled.isChecked(),
            "max_consecutive_losses": self.max_streak.text().strip() or "5",
            "max_leverage": self.max_leverage.text().strip() or None,
            "ai_autonomous_max_order_usdt": self.ai_budget.text().strip() or None,
            "allowed_instruments": allowed,
        }

    def save_risk_policy(self) -> None:
        env = self.current_env()
        try:
            raw = self._collect_policy_dict()
            policy = self.service.save_risk_policy(raw, env=env, sync_cloud=False)
        except ValueError as exc:
            self.feedback.setText(f"风控参数校验失败：{exc}")
            return
        self.feedback.setText(f"已保存 {env} 环境本地风控配置。")
        if self.service.backend.configured:
            def done(result: dict[str, object] | None, error: ApiError | None) -> None:
                if error:
                    self.feedback.setText(f"本地已保存；同步云端风控失败：{error}")
                elif result is not None:
                    self.feedback.setText(f"本地与云端 {env} 风控配置均已更新。")
            self.service.backend.update_execution_risk(env, policy.to_dict(), done)

    def toggle_kill_switch(self) -> None:
        active = self.kill_button.isChecked()
        env = self.current_env()
        reason = "控制台手动一键急停" if active else ""
        self.service.set_kill_switch(active, reason, sync_cloud=False)
        self.sync_kill_button()
        self.feedback.setText("已激活全局一键急停（本地立即生效）。" if active else "已解除全局急停。")
        if self.service.backend.configured:
            def done(result: dict[str, object] | None, error: ApiError | None) -> None:
                if error:
                    self.feedback.setText(f"本地急停已切换；云端指令失败：{error}")
                elif result is not None:
                    self.feedback.setText(
                        f"本地与云端 {env} 急停已{'激活' if active else '解除'}。"
                    )
                    self.refresh_all()
            self.service.backend.trigger_kill_switch(env, active, reason, False, done)

    def emergency_close_all(self) -> None:
        env = self.current_env()
        reply = QMessageBox.warning(
            self,
            "确认急停并市价全平",
            f"此操作将立即在 {env} 环境激活全局急停、暂停所有策略、撤销活动挂单并尝试市价全平云端持仓。\n确定继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.service.set_kill_switch(True, "控制台急停并全平", sync_cloud=False)
        self.sync_kill_button()
        if not self.service.backend.configured:
            self.feedback.setText("已激活本地急停；未配置云端后端，无法自动全平云端持仓。")
            return

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error:
                self.feedback.setText(f"急停全平指令返回异常：{error}")
                return
            self.feedback.setText(f"云端 {env} 急停并全平指令已执行完成。")
            self.refresh_all()
        self.service.backend.trigger_kill_switch(env, True, "控制台急停并全平", True, done)

    def refresh_all(self) -> None:
        self.sync_kill_button()
        self.refresh_audit_table()
        if not self.service.backend.configured:
            set_badge_tone(self.connection_label, "未配置服务器", "neutral")
            self._set_account_balance_badge(None, error_text="未配置服务器")
            set_badge_tone(self.signal_status_label, "未连接服务器", "neutral")
            set_badge_tone(self.instances_count_badge, "0 个实例", "neutral")
            fill_table(self.instances_table, [])
            fill_table(self.signal_channels_table, [])
            fill_table(self.signal_positions_table, [])
            self._positions_stack.setCurrentWidget(self._positions_empty)
            fill_table(self.signal_events_table, [])
            self._signal_channels = {}
            self._signal_positions = {}
            self.feedback.setText("请前往「设置 → 服务器配置」填写服务地址与 Token。")
            return

        env = self.current_env()
        set_badge_tone(self.connection_label, f"已连接：{self.service.backend.host_label}", "info")

        def status_done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if env != self.current_env():
                return
            if error or result is None:
                set_badge_tone(self.connection_label, "服务器连接异常", "danger")
                self._set_account_balance_badge(None, error_text=str(error or "获取服务器状态失败"))
                self.feedback.setText(str(error) if error else "获取服务器状态失败")
                return
            counts = result.get("instance_counts")
            err_count = 0
            if isinstance(counts, Mapping):
                err_count = int(counts.get("error_halted", 0) or 0)
                self._cloud_status_text = (
                    f"运行 {counts.get('running', 0)} · 仅平仓 {counts.get('reduce_only', 0)} · "
                    f"异常 {err_count}"
                )
            cfg_ok = bool(result.get("configured"))
            cfg_state = "已配 OKX 密钥" if cfg_ok else "未配 OKX 密钥"
            tg_state = "TG 已连" if result.get("telegram_enabled") else "TG 未配"
            tone = "danger" if err_count > 0 else ("positive" if cfg_ok else "warning")
            set_badge_tone(self.connection_label, f"{cfg_state} · {tg_state} · {self._cloud_status_text}", tone)
            acct = result.get("account")
            if isinstance(acct, Mapping):
                acct_err = str(acct.get("error") or "")
                self._set_account_balance_badge(None if acct_err else acct, error_text=acct_err)
            elif not cfg_ok:
                self._set_account_balance_badge(None, error_text=f"尚未配置 {env} 环境 OKX 密钥")

        def instances_done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(str(error) if error else "拉取云端策略实例失败")
                return
            raw_items = result.get("items")
            rows: list[tuple[str, list[str]]] = []
            inst_cache: dict[str, dict[str, object]] = {}
            if isinstance(raw_items, list):
                for item in raw_items:
                    if not isinstance(item, Mapping):
                        continue
                    inst_id = str(item.get("instance_id") or "")
                    if inst_id:
                        inst_cache[inst_id] = dict(item)
                    status_code = str(item.get("status") or "idle")
                    b_val = item.get("budget_usdt")
                    b_mode = str(item.get("sizing_mode") or "account_equity")
                    if b_mode == "fixed_budget" and b_val:
                        budget_text = f"固定{b_val}U"
                    elif b_val:
                        budget_text = f"复利≤{b_val}U"
                    else:
                        budget_text = "全账户复利"
                    pos = item.get("position")
                    if isinstance(pos, Mapping):
                        inst_name = str(item.get("instrument") or "").strip().upper()
                        p_dir = "做多" if str(pos.get("direction") or "").lower() == "long" else "做空"
                        p_entry = pos.get("entry_price")
                        spec = self.service.specs.get(inst_name)
                        p_notional = None
                        if spec is not None and pos.get("size") not in (None, "") and p_entry not in (None, ""):
                            try:
                                p_notional = format_notional_u(contracts_to_notional(pos["size"], p_entry, spec))
                            except (ValueError, KeyError):
                                p_notional = None
                        pos_text = f"{p_dir} {p_notional or '—'} @ {p_entry}"
                    else:
                        pos_text = "空仓"
                    sig = item.get("last_signal")
                    sig_text = (
                        f"L={int(bool(sig.get('long_signal')))} S={int(bool(sig.get('short_signal')))}"
                        if isinstance(sig, Mapping)
                        else "—"
                    )
                    rows.append((
                        inst_id,
                        [
                            str(item.get("name") or inst_id),
                            str(item.get("instrument") or "—"),
                            str(item.get("bar") or "—"),
                            budget_text,
                            _STATUS_LABELS.get(status_code, status_code),
                            pos_text,
                            sig_text,
                            str(item.get("last_error") or "—"),
                        ],
                    ))
            self._instances_cache = inst_cache
            fill_table(self.instances_table, rows)
            set_badge_tone(self.instances_count_badge, f"{len(rows)} 个实例", "info" if rows else "neutral")
            self._recolor_tables()

        def audit_done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                return
            raw_items = result.get("items")
            if isinstance(raw_items, list):
                self._cloud_audits = [dict(x) for x in raw_items if isinstance(x, Mapping)]
                self.refresh_audit_table()

        self.service.backend.execution_status(env, status_done)
        self.service.backend.list_execution_instances(env, instances_done)
        self.service.backend.list_execution_audit(env, audit_done, limit=100)
        self.refresh_signals(env)

    def refresh_signals(self, env: Literal["demo", "live"] | None = None) -> None:
        if not self.service.backend.configured:
            return
        target_env: Literal["demo", "live"] = env if env is not None else self.current_env()

        def channels_done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                set_badge_tone(self.signal_status_label, "信号频道拉取失败", "danger")
                return
            st = result.get("status")
            if isinstance(st, Mapping):
                running = bool(st.get("running"))
                run_txt = "运行中" if running else "已停止"
                set_badge_tone(
                    self.signal_status_label,
                    f"监听{run_txt} · 启用 {st.get('channels_enabled', 0)}/{st.get('channels_total', 0)} 频道",
                    "positive" if running else "warning",
                )
            raw_items = result.get("items")
            rows: list[tuple[str, list[str]]] = []
            cache: dict[str, dict[str, object]] = {}
            if isinstance(raw_items, list):
                for item in raw_items:
                    if not isinstance(item, Mapping):
                        continue
                    cid = str(item.get("channel_id") or "")
                    if not cid:
                        continue
                    cache[cid] = dict(item)
                    syms = item.get("allowed_symbols")
                    sym_text = (
                        ",".join(str(s).replace("-USDT-SWAP", "") for s in syms)
                        if isinstance(syms, list) and syms
                        else "全部"
                    )
                    lev_parts: list[str] = []
                    if item.get("follow_leverage", True):
                        lev_parts.append(
                            f"≤{item['max_leverage_cap']}x" if item.get("max_leverage_cap") else "跟随原杠杆"
                        )
                    else:
                        lev_parts.append(f"固定{item.get('fallback_leverage') or '10'}x")
                    if item.get("skip_leverage_above"):
                        lev_parts.append(f">{item['skip_leverage_above']}x跳过")
                    state = item.get("state")
                    last_mid = state.get("last_message_id", 0) if isinstance(state, Mapping) else 0
                    last_err = str(state.get("last_error") or "") if isinstance(state, Mapping) else ""
                    summary = str(state.get("last_signal_summary") or "") if isinstance(state, Mapping) else ""
                    cursor_text = f"#{last_mid} {last_err[:28] if last_err else summary[:32]}".strip()
                    b_val = item.get("budget_usdt")
                    b_mode = str(item.get("sizing_mode") or "account_equity")
                    if b_mode == "fixed_budget" and b_val:
                        budget_prefix = f"固定{b_val}U · "
                    elif b_val:
                        budget_prefix = f"复利≤{b_val}U · "
                    else:
                        budget_prefix = "复利 · "
                    rows.append((
                        cid,
                        [
                            cid,
                            str(item.get("name") or cid),
                            "实盘" if str(item.get("env") or "demo").lower() == "live" else "模拟盘",
                            "启用" if item.get("enabled") else "暂停",
                            sym_text,
                            f"{budget_prefix}{item.get('initial_margin_pct', '50')}%/{item.get('max_margin_pct', '90')}%",
                            " / ".join(lev_parts),
                            cursor_text or "—",
                        ],
                    ))
            self._signal_channels = cache
            fill_table(self.signal_channels_table, rows)
            self._recolor_tables()

        def positions_done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                return
            raw_items = result.get("items")
            cache: dict[str, dict[str, object]] = {}
            if isinstance(raw_items, list):
                for item in raw_items:
                    if not isinstance(item, Mapping):
                        continue
                    key = str(item.get("key") or f"{item.get('channel_id')}:{item.get('instrument')}:{item.get('side')}")
                    cache[key] = dict(item)
            self._signal_positions = cache
            self._render_signal_positions()

        def events_done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                return
            raw_items = result.get("items")
            rows: list[tuple[str, list[str]]] = []
            if isinstance(raw_items, list):
                for idx, item in enumerate(raw_items[:80]):
                    if not isinstance(item, Mapping):
                        continue
                    rows.append((
                        str(item.get("id") or idx),
                        [
                            _fmt_ts(item.get("time")),
                            str(item.get("channel_id") or "—"),
                            str(item.get("env") or "—").upper(),
                            str(item.get("instrument") or "—"),
                            str(item.get("status") or "—"),
                            str(item.get("reason") or "—"),
                        ],
                    ))
            fill_table(self.signal_events_table, rows)

        self.service.backend.list_signal_channels(channels_done)
        self.service.backend.list_signal_positions(target_env, positions_done)
        self.service.backend.list_signal_events(events_done, limit=60)

    def add_signal_channel(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("请先在设置中配置云端后端后再添加信号频道。")
            return
        dialog = SignalChannelDialog(self, default_env=self.current_env())
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        payload = dialog.payload()

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"添加信号频道失败：{error}")
                return
            self.feedback.setText(f"已添加信号频道 {payload.get('channel')}。")
            self.refresh_signals()

        self.service.backend.upsert_signal_channel(payload, done)

    def edit_signal_channel(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        cid = selected_id(self.signal_channels_table)
        existing = self._signal_channels.get(cid) if cid else None
        if not cid or existing is None:
            self.feedback.setText("请先在列表中选中一个信号频道。")
            return
        dialog = SignalChannelDialog(self, existing=existing, default_env=self.current_env())
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        patch = dialog.payload()
        patch.pop("channel_id", None)

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"更新信号频道失败：{error}")
                return
            self.feedback.setText(f"已更新信号频道 {cid}。")
            self.refresh_signals()

        self.service.backend.update_signal_channel(cid, patch, done)

    def toggle_selected_signal_channel(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        cid = selected_id(self.signal_channels_table)
        existing = self._signal_channels.get(cid) if cid else None
        if not cid or existing is None:
            self.feedback.setText("请先选中一个信号频道。")
            return
        new_enabled = not bool(existing.get("enabled"))

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"切换频道状态失败：{error}")
                return
            self.feedback.setText(f"信号频道 {cid} 已{'启用' if new_enabled else '暂停'}。")
            self.refresh_signals()

        self.service.backend.update_signal_channel(cid, {"enabled": new_enabled}, done)

    def poll_selected_signal_channel(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        cid = selected_id(self.signal_channels_table)
        if not cid:
            self.feedback.setText("请先选中一个信号频道。")
            return

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"拉取频道 {cid} 失败：{error}")
                return
            self.feedback.setText(f"频道 {cid} 拉取完成：新消息 {result.get('new_messages', 0)} 条。")
            self.refresh_signals()

        self.service.backend.poll_signal_channel(cid, done, dry_run=False)

    def show_recent_signal_messages(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置服务器后端。")
            return
        cid = selected_id(self.signal_channels_table)
        if not cid:
            self.feedback.setText("请先选中一个信号频道。")
            return
        existing = self._signal_channels.get(cid)
        title = str(existing.get("name") or cid) if isinstance(existing, Mapping) else cid

        def fetch(cb: Callable[[dict[str, object] | None, ApiError | None], None]) -> None:
            self.service.backend.poll_signal_channel(cid, cb, dry_run=True)

        dialog = _RecentMessagesDialog(title, cid, fetch, self)
        dialog.reload()
        dialog.exec()

    def preview_selected_signal_channel(self) -> None:
        self.show_recent_signal_messages()

    def delete_selected_signal_channel(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        cid = selected_id(self.signal_channels_table)
        if not cid:
            self.feedback.setText("请先选中一个信号频道。")
            return
        reply = QMessageBox.question(
            self,
            "确认删除频道",
            f"确定移除信号频道 {cid} 吗？（不影响交易所已有持仓）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"删除频道失败：{error}")
                return
            self.feedback.setText(f"已删除信号频道 {cid}。")
            self.refresh_signals()

        self.service.backend.delete_signal_channel(cid, done)

    def sync_signal_positions(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        env = self.current_env()
        self.feedback.setText(f"正在获取 {env.upper()} 交易所当前持仓…")

        def loaded(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"获取交易所持仓失败：{error}")
                return
            raw_positions = result.get("items")
            raw_channels = result.get("channels")
            raw_strategies = result.get("strategies")
            positions = [x for x in raw_positions if isinstance(x, Mapping)] if isinstance(raw_positions, list) else []
            channels = [x for x in raw_channels if isinstance(x, Mapping)] if isinstance(raw_channels, list) else []
            strategies = [x for x in raw_strategies if isinstance(x, Mapping)] if isinstance(raw_strategies, list) else []

            dialog = PositionBindingDialog(
                env=env,
                positions=positions,
                channels=channels,
                strategies=strategies,
                specs=self.service.specs,
                quotes=self.service.quotes,
                parent=self,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                self.feedback.setText("已取消持仓归属同步。")
                return
            bindings = dialog.bindings()
            if not bindings:
                return

            def applied(res: dict[str, object] | None, err: ApiError | None) -> None:
                if err or res is None:
                    self.feedback.setText(f"保存持仓归属失败：{err}")
                    return
                self.feedback.setText(
                    f"已同步 {env.upper()} 持仓归属：绑定跟单 {res.get('bound_signal', 0)} 个，"
                    f"绑定策略 {res.get('bound_strategy', 0)} 个，解除跟随 {res.get('unbound', 0)} 个。"
                )
                self.refresh_all()

            self.service.backend.apply_position_bindings(env, bindings, applied)

        self.service.backend.list_live_positions_for_binding(env, loaded)

    def close_selected_signal_position(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        pkey = selected_id(self.signal_positions_table)
        pos = self._signal_positions.get(pkey) if pkey else None
        if not pkey or pos is None:
            self.feedback.setText("请先在「跟单追踪持仓」列表中选中一笔持仓。")
            return
        env = self.current_env()
        cid = str(pos.get("channel_id") or "")
        inst = str(pos.get("instrument") or "")
        side_raw = str(pos.get("side") or "")
        if not cid or not inst or side_raw not in ("long", "short"):
            self.feedback.setText("选中持仓数据不完整。")
            return
        side: Literal["long", "short"] = "long" if side_raw == "long" else "short"
        side_label = "做多" if side == "long" else "做空"
        env_label = "实盘" if env == "live" else "模拟盘"
        notional_text, _, _, _ = self._position_live_metrics(pos)
        reply = QMessageBox.warning(
            self,
            "确认平掉跟单仓位",
            f"确定市价平掉 {env_label} 跟单仓位：{cid} / {inst} / {side_label}（约 {notional_text}）吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"平掉跟单仓位失败：{error}")
                return
            self.feedback.setText(f"已发送平仓指令：{cid} {inst} {side}。")
            self.refresh_signals(env)

        self.service.backend.close_signal_position(env, cid, inst, side, done)

    def refresh_audit_table(self) -> None:
        merged: list[dict[str, object]] = list(self.service.audit_logs(limit=100)) + list(self._cloud_audits)
        merged.sort(key=lambda item: float(str(item.get("time") or 0)), reverse=True)
        rows: list[tuple[str, list[str]]] = []
        for idx, item in enumerate(merged[:150]):
            rows.append((
                str(item.get("id") or idx),
                [
                    _fmt_ts(item.get("time")),
                    str(item.get("env") or "—"),
                    str(item.get("type") or "—"),
                    str(item.get("title") or "—"),
                    str(item.get("message") or "—"),
                ],
            ))
        fill_table(self.audit_table, rows)

    def reconcile_now(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端，无法执行云端对账。")
            return
        env = self.current_env()

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"对账失败：{error}")
                return
            anomalies = result.get("anomalies")
            count_anomalies = len(anomalies) if isinstance(anomalies, list) else 0
            self.feedback.setText(
                f"对账完成：核对订单 {result.get('orders_checked', 0)} 笔，策略 {result.get('instances_checked', 0)} 个，异常 {count_anomalies} 条。"
            )
            self.refresh_all()
        self.service.backend.reconcile_execution(env, done)

    def _make_instance_action_cb(
        self,
        action: Literal["start", "pause", "resume", "stop", "reduce_only", "reset", "step"],
    ):
        return lambda: self.run_instance_action(action)

    def run_instance_action(self, action: Literal["start", "pause", "resume", "stop", "reduce_only", "reset", "step"]) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        instance_id = selected_id(self.instances_table)
        if not instance_id:
            self.feedback.setText("请先选中一个策略实例。")
            return
        env = self.current_env()

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error:
                self.feedback.setText(f"操作 {action} 失败：{error}")
                return
            self.feedback.setText(f"策略实例 {instance_id} 已执行：{action}")
            self.refresh_all()
        self.service.backend.execution_instance_action(env, instance_id, action, done)

    def edit_selected_instance_budget(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        instance_id = selected_id(self.instances_table)
        existing = self._instances_cache.get(instance_id) if instance_id else None
        if not instance_id or existing is None:
            self.feedback.setText("请先选中一个策略实例。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"调整本金预算：{existing.get('name') or instance_id}")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        mode_combo = QComboBox()
        mode_combo.addItem("动态总权益复利 (account_equity)", "account_equity")
        mode_combo.addItem("固定本金预算·不复利 (fixed_budget)", "fixed_budget")
        cur_mode = str(existing.get("sizing_mode") or "account_equity")
        if cur_mode == "fixed_budget":
            mode_combo.setCurrentIndex(1)
        budget_edit = QLineEdit(
            str(existing.get("budget_usdt")) if existing.get("budget_usdt") is not None else ""
        )
        budget_edit.setPlaceholderText("按本金/保证金填写，如 200（留空用全账户复利）")
        form.addRow("计仓模式", mode_combo)
        form.addRow("本金预算 (USDT)", budget_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        sizing_mode: Literal["account_equity", "fixed_budget"] = (
            "fixed_budget" if mode_combo.currentData() == "fixed_budget" else "account_equity"
        )
        budget_text = budget_edit.text().strip() or None
        if sizing_mode == "fixed_budget" and budget_text is None:
            self.feedback.setText("固定本金预算模式必须填写大于 0 的本金预算（USDT）。")
            return
        env = self.current_env()

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error or result is None:
                self.feedback.setText(f"更新策略预算失败：{error}")
                return
            self.feedback.setText(f"已更新策略实例 {instance_id} 本金预算。")
            self.refresh_all()

        self.service.backend.update_execution_instance_budget(env, instance_id, sizing_mode, budget_text, done)

    def delete_selected_instance(self) -> None:
        if not self.service.backend.configured:
            self.feedback.setText("未配置云端后端。")
            return
        instance_id = selected_id(self.instances_table)
        if not instance_id:
            self.feedback.setText("请先选中一个策略实例。")
            return
        env = self.current_env()

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if error:
                self.feedback.setText(f"删除失败：{error}")
                return
            self.feedback.setText(f"已删除策略实例 {instance_id}。")
            self.refresh_all()
        self.service.backend.delete_execution_instance(env, instance_id, done)

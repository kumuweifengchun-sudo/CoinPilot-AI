"""云端统一交易面板：所有下单、撤单、调杠杆、止盈止损与持仓查询均通过云端服务器执行（免代理）。"""
from __future__ import annotations

import time
from typing import Literal
import uuid

from PyQt6.QtCore import QObject, QPoint, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from coinpilot_ai.review.equity_curve import EquityCurve
from coinpilot_ai.ui.common import AccountTabs, button, combo, confirm, fill_table, select_data, selected_id, table, timestamp
from coinpilot_ai.ui.theme import SPACING_SM, SPACING_XS
from decimal import Decimal
from .models import (
    OrderDraft,
    aligned,
    contract_unit,
    contracts_to_notional,
    format_notional_u,
    instrument_id,
    min_notional_usdt,
    notional_to_contracts,
    number,
)
from .risk import position_plan

STATES: dict[str, str] = {
    "submitting": "提交中",
    "unknown": "待对账",
    "live": "挂单中",
    "partially_filled": "部分成交",
    "filled": "已成交",
    "canceled": "已撤销",
    "failed": "失败",
    "rejected_by_risk": "风控拦截",
}


class RiskDialog(QDialog):
    """线性合约仓位测算；计算结果可直接填入云端下单草稿。"""

    def __init__(self, service, instrument: str, apply_draft, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.instrument = instrument
        self.apply_draft = apply_draft
        self.setWindowTitle("风险与仓位计算器")
        self.resize(410, 340)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.direction = combo([("long", "做多"), ("short", "做空")])
        quote = service.quotes.get(instrument, {})
        self.fields: dict[str, QLineEdit] = {}
        defaults = {
            "equity": str(service.balance.get("totalEq", "")),
            "risk_percent": "1",
            "entry": str(quote.get("price", "")),
            "stop": "",
            "target": "",
        }
        for key, label in (
            ("equity", "账户资产 USDT"),
            ("risk_percent", "风险比例 %"),
            ("entry", "入场价"),
            ("stop", "止损价"),
            ("target", "止盈价（可选）"),
        ):
            field = QLineEdit(defaults[key])
            self.fields[key] = field
            form.addRow(label, field)
        form.addRow("方向", self.direction)
        layout.addLayout(form)
        self.result_label = QLabel("填写计划价格后计算。手续费与滑点未包含在风险预算内。")
        self.result_label.setWordWrap(True)
        layout.addWidget(self.result_label)
        self.plan: dict[str, object] | None = None
        layout.addWidget(button("计算仓位", self.calculate))
        self.use_button = button("填入订单草稿", self.use_plan)
        self.use_button.setEnabled(False)
        layout.addWidget(self.use_button)

    def calculate(self) -> None:
        try:
            values = {key: field.text().strip() for key, field in self.fields.items()}
            self.plan = position_plan(
                **values,
                direction=self.direction.currentData(),
                spec=self.service.specs[self.instrument],
            )
            plan = self.plan
            reward_text = f" · 盈亏比 1:{plan['risk_reward']:.2f}" if plan["risk_reward"] is not None else ""
            min_text = "\n风险预算不足最小下单张数。" if plan["below_minimum"] else ""
            self.result_label.setText(
                f"最大风险 {plan['risk_budget']:,.4f} USDT · 止损距离 {plan['stop_percent']:.2f}%\n"
                f"建议 {plan['contracts']} 张 · 名义仓位 {plan['notional']:,.4f} USDT\n"
                f"按计划价格亏损 {plan['planned_loss']:,.4f} USDT{reward_text}{min_text}"
            )
            self.use_button.setEnabled(not plan["below_minimum"])
        except (ValueError, KeyError) as exc:
            self.plan = None
            self.use_button.setEnabled(False)
            self.result_label.setText(str(exc))

    def use_plan(self) -> None:
        if self.plan is not None:
            self.apply_draft(
                self.plan,
                dict({key: field.text().strip() for key, field in self.fields.items()}, instrument=self.instrument),
            )
            self.accept()


class TradeController(QObject):
    """共享云端交易控制面；所有下单与账户查询均经由云端服务器执行。"""

    form_requested = pyqtSignal()

    def __init__(self, service, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.source: str = "manual"
        self.leverage_pending: set[tuple[str, str]] = set()
        self.action_busy = False
        self._exact_size_anchor: tuple[str, str, str] | None = None
        self.bottom = QWidget()
        bottom_layout = QVBoxLayout(self.bottom)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(SPACING_SM)

        self.tabs = AccountTabs()
        bottom_layout.addWidget(self.tabs.selector)
        self.position_table = table(["合约", "方向 / 模式", "名义仓位 (U)", "开仓均价", "未实现盈亏", "杠杆"], readable=True)
        self.position_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.position_table.customContextMenuRequested.connect(self.position_menu)
        self.position_table.setToolTip("右键持仓行可载入平仓草稿或设置止盈止损")
        self.order_table = table(["合约", "买卖 / 类型", "名义仓位 (U)", "价格", "状态"], readable=True)
        self.algo_table = table(["合约", "买卖", "名义仓位 (U)", "止损", "止盈", "状态"], readable=True)
        self.local_table = table(["时间", "合约", "来源 / 方向", "状态", "止盈止损 / 结果"], readable=True)
        self.fill_table = table(["时间", "合约", "买卖", "名义仓位 (U)", "成交价", "费用"], readable=True)
        for title, widget in (
            ("持仓", self.position_table),
            ("挂单", self.order_table),
            ("止盈止损", self.algo_table),
            ("执行订单", self.local_table),
            ("成交", self.fill_table),
        ):
            self.tabs.addTab(widget, title)

        self.equity_curve = EquityCurve(service.store, service.scope)
        bottom_layout.addWidget(self.tabs, 1)

        self.action_buttons = [
            button("撤销订单", self.cancel_order, variant="danger-outline"),
            button("刷新对账", self.reconcile_cloud),
        ]
        self.account_actions = QWidget()
        actions = QHBoxLayout(self.account_actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(SPACING_XS)
        for btn in self.action_buttons:
            actions.addWidget(btn)
        actions.addStretch()
        bottom_layout.addWidget(self.account_actions)

        self.operation_feedback = QLabel()
        self.operation_feedback.setWordWrap(True)
        self.operation_feedback.setMaximumHeight(36)
        self.operation_feedback.hide()
        bottom_layout.addWidget(self.operation_feedback)
        self.tabs.currentChanged.connect(self.update_actions)
        self.update_actions()

        sidebar = QWidget()
        sidebar.setObjectName("sidePanel")
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(SPACING_SM, SPACING_SM, SPACING_SM, SPACING_SM)
        side_layout.setSpacing(SPACING_SM)
        heading = QLabel("委托下单")
        heading.setObjectName("sectionTitle")
        side_layout.addWidget(heading)

        form_widget = QWidget()
        form_widget.setObjectName("tradeFormContent")
        form_layout = QVBoxLayout(form_widget)
        form_layout.setContentsMargins(0, 0, 0, 0)
        form_layout.setSpacing(SPACING_SM)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setVerticalSpacing(SPACING_SM)
        form.setHorizontalSpacing(SPACING_XS)

        self.inst = QLineEdit(service.selected)
        self.inst.editingFinished.connect(self.select_instrument)
        self.action = combo([("open:long", "开多"), ("open:short", "开空"), ("close:long", "平多"), ("close:short", "平空")])
        self.order_type = combo([("market", "市价"), ("limit", "限价")])
        self.margin = combo([("cross", "全仓"), ("isolated", "逐仓")])
        self.size = QLineEdit()
        self.size.setPlaceholderText("名义仓位，单位 U（如 500）")
        self.price, self.sl, self.tp = QLineEdit(), QLineEdit(), QLineEdit()
        self.reason, self.tags = QLineEdit(), QLineEdit()
        self.reason.setPlaceholderText("可选，记录至审计日志")
        self.leverage = QLabel("待查询")
        self.size_preview = QLabel("")
        self.size_preview.setWordWrap(True)
        for title, widget in (
            ("合约", self.inst),
            ("操作", self.action),
            ("保证金", self.margin),
            ("订单类型", self.order_type),
            ("名义仓位(U)", self.size),
            ("换算参考", self.size_preview),
            ("限价", self.price),
            ("止损触发价", self.sl),
            ("止盈触发价", self.tp),
            ("当前杠杆", self.leverage),
            ("交易理由", self.reason),
            ("标签", self.tags),
        ):
            form.addRow(title, widget)

        self.order_type.currentIndexChanged.connect(self.sync_order_type)
        self.price.setEnabled(False)
        self.sync_order_type()
        self.margin.currentIndexChanged.connect(self.refresh_leverage)
        self.action.currentIndexChanged.connect(self.refresh_leverage)
        self.size.textChanged.connect(self._update_size_preview)
        self.price.textChanged.connect(self._update_size_preview)
        self.order_type.currentIndexChanged.connect(self._update_size_preview)
        form_layout.addLayout(form)
        form_layout.addWidget(button("风险与仓位计算器", self.open_risk))
        form_layout.addWidget(button("查询／调整杠杆", self.change_leverage))
        self.spec_label = QLabel("等待合约规格")
        self.spec_label.setObjectName("muted")
        self.spec_label.setWordWrap(True)
        form_layout.addWidget(self.spec_label)
        self.submit_button = button("提交下单", self.submit, True)
        self.feedback = QLabel("订单直连 OKX 执行，本地免代理。")
        self.feedback.setObjectName("muted")
        self.feedback.setWordWrap(True)
        form_layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(form_widget)
        side_layout.addWidget(scroll, 1)
        side_layout.addWidget(self.submit_button)
        side_layout.addWidget(self.feedback)
        sidebar.setMinimumWidth(300)
        self.sidebar = sidebar
        self.bottom.setMinimumSize(300, 190)

    def set_feedback(self, text: str) -> None:
        self.feedback.setText(text)
        self.operation_feedback.setText(text)
        self.operation_feedback.setToolTip(text)
        self.operation_feedback.setVisible(bool(text))

    def update_actions(self, *_) -> None:
        index = self.tabs.currentIndex()
        for btn, visible in zip(self.action_buttons, (index in (1, 2), index == 3)):
            btn.setVisible(visible)
        self.account_actions.setVisible(index in (1, 2, 3))

    def reconcile_cloud(self) -> None:
        if not self.service.backend.configured:
            self.set_feedback("请先在「设置 → 云端后端」配置服务地址与 Token。")
            return
        self.service.backend.reconcile_execution(
            self.service.environment,
            lambda res, err: self.set_feedback(
                f"对账失败：{err}" if err else f"云端对账完成（核对订单 {res.get('orders_checked', 0) if res else 0} 笔）"
            ),
        )

    def position_menu(self, point: QPoint) -> None:
        row = self.position_table.rowAt(point.y())
        item = self.position_table.item(row, 0) if row >= 0 else None
        if item is None:
            return
        identity = item.data(Qt.ItemDataRole.UserRole)
        if not identity or self.service.closed:
            return
        self.position_table.selectRow(row)
        generation, scope = self.service.generation, self.service.scope
        menu = QMenu(self.position_table)
        close_action = menu.addAction("载入平仓草稿…")
        protect_action = menu.addAction("设置止盈止损…")
        viewport = self.position_table.viewport()
        if viewport is None:
            menu.deleteLater()
            return
        chosen = menu.exec(viewport.mapToGlobal(point))
        menu.deleteLater()
        if chosen is None or self.service.closed:
            return
        if generation != self.service.generation or scope != self.service.scope:
            self.set_feedback("环境已切换，请重新选择持仓。")
            return
        for index in range(self.position_table.rowCount()):
            current = self.position_table.item(index, 0)
            if current is not None and current.data(Qt.ItemDataRole.UserRole) == identity:
                self.position_table.selectRow(index)
                if chosen == close_action:
                    self.load_position()
                elif chosen == protect_action:
                    self.protect_position()
                return
        self.set_feedback("该持仓已更新或移除，请重新选择持仓。")

    def _reference_price(self, inst: str) -> Decimal | None:
        if self.order_type.currentData() == "limit" and self.price.text().strip():
            try:
                return number(self.price.text().strip(), "限价", positive=True)
            except ValueError:
                pass
        quote = self.service.quotes.get(inst)
        if isinstance(quote, dict) and quote.get("price"):
            try:
                return number(quote["price"], "行情价", positive=True)
            except ValueError:
                pass
        return None

    def _resolve_contracts(self, inst: str, raw_input: str) -> tuple[str, Decimal | None]:
        """将输入的名义仓位（U）换算为底层 OKX 合约张数；若未修改载入的精确草稿则保留精确张数防残渣。"""
        text = raw_input.strip()
        if not text:
            raise ValueError("请输入名义仓位（U）")
        anchor = self._exact_size_anchor
        if anchor is not None and anchor[0] == inst and anchor[1] == text:
            exact_contracts = anchor[2]
            spec = self.service.specs.get(inst)
            ref_px = self._reference_price(inst)
            est_u = contracts_to_notional(exact_contracts, ref_px, spec) if (spec and ref_px) else None
            return exact_contracts, est_u
        spec = self.service.specs.get(inst)
        if not spec:
            raise ValueError("尚未获取到该合约规格，无法将 U 换算为合约数量")
        ref_px = self._reference_price(inst)
        if ref_px is None:
            raise ValueError("暂无实时行情价（限价单可先填限价），无法换算名义仓位")
        contracts = notional_to_contracts(text, ref_px, spec)
        actual_u = contracts_to_notional(contracts, ref_px, spec)
        return str(contracts), actual_u

    def _update_size_preview(self) -> None:
        raw = self.size.text().strip()
        if not raw:
            self.size_preview.setText("输入 U 金额后自动按合约精度换算")
            return
        try:
            inst = instrument_id(self.inst.text())
            contracts_text, actual_u = self._resolve_contracts(inst, raw)
            spec = self.service.specs.get(inst)
            if spec and actual_u is not None:
                coin_qty = number(contracts_text) * contract_unit(spec)
                ccy = str(spec.get("ctValCcy") or inst.split("-")[0])
                self.size_preview.setText(f"实际约 {actual_u:,.2f} U（{coin_qty:g} {ccy} · {contracts_text} 张）")
            else:
                self.size_preview.setText(f"底层 {contracts_text} 张")
        except ValueError as exc:
            self.size_preview.setText(str(exc))

    def _format_row_notional(self, inst: str, contracts_raw: object, price_raw: object = None,
                             notional_raw: object = None) -> str:
        if notional_raw not in (None, "", "0"):
            formatted = format_notional_u(notional_raw)
            if formatted != "—":
                return formatted
        spec = self.service.specs.get(inst)
        px = price_raw
        if px in (None, "", "0"):
            quote = self.service.quotes.get(inst)
            px = quote.get("price") if isinstance(quote, dict) else None
        if spec and contracts_raw not in (None, "") and px not in (None, "", "0"):
            try:
                return format_notional_u(contracts_to_notional(contracts_raw, px, spec))
            except ValueError:
                pass
        return f"{contracts_raw} 张" if contracts_raw not in (None, "") else "—"

    def draft(self) -> OrderDraft:
        action, direction = self.action.currentData().split(":")
        inst = instrument_id(self.inst.text())
        contracts_str, _ = self._resolve_contracts(inst, self.size.text())
        return OrderDraft(
            inst,
            action,
            direction,
            self.order_type.currentData(),
            contracts_str,
            self.price.text().strip(),
            self.margin.currentData(),
            self.sl.text().strip(),
            self.tp.text().strip(),
            self.reason.text().strip(),
            self.tags.text().strip(),
            self.source,
        )

    def sync_order_type(self) -> None:
        self.price.setEnabled(self.order_type.currentData() == "limit")

    def open_risk(self) -> None:
        try:
            instrument = instrument_id(self.inst.text())
        except ValueError as exc:
            self.set_feedback(str(exc))
            return
        RiskDialog(self.service, instrument, self.apply_risk_plan, self.sidebar).exec()

    def apply_risk_plan(self, plan: dict[str, object], fields: dict[str, str]) -> None:
        self.inst.setText(fields["instrument"])
        self.select_instrument()
        select_data(self.action, "open:" + str(plan["direction"]))
        notional = plan.get("notional")
        contracts_str = str(plan["contracts"])
        display_u = f"{number(notional):.2f}" if notional is not None else contracts_str
        self._exact_size_anchor = (instrument_id(fields["instrument"]), display_u, contracts_str)
        self.size.setText(display_u)
        self.price.setText(fields["entry"])
        self.sl.setText(fields["stop"])
        self.tp.setText(fields["target"])
        select_data(self.order_type, "limit")
        self.set_feedback("已填入计算后的仓位草稿，请核对后提交云端下单。")

    def select_instrument(self) -> None:
        try:
            self.service.select(self.inst.text())
            self.inst.setText(self.service.selected)
            self.refresh_leverage()
        except ValueError as exc:
            self.set_feedback(str(exc))

    def load_draft(self, draft: OrderDraft) -> None:
        self.form_requested.emit()
        self.source = draft.source
        self.inst.setText(draft.instrument)
        select_data(self.action, draft.action + ":" + draft.direction)
        select_data(self.order_type, draft.order_type if draft.order_type in ("market", "limit") else "market")
        select_data(self.margin, draft.margin)
        display_size = draft.size
        self._exact_size_anchor = None
        if draft.size.strip():
            spec = self.service.specs.get(draft.instrument)
            ref_px = draft.price.strip() or (self.service.quotes.get(draft.instrument) or {}).get("price")
            if spec and ref_px:
                try:
                    est_u = contracts_to_notional(draft.size, ref_px, spec)
                    display_size = f"{est_u:.2f}"
                except ValueError:
                    pass
            self._exact_size_anchor = (draft.instrument, display_size, draft.size.strip())
        for widget, value in (
            (self.size, display_size),
            (self.price, draft.price),
            (self.sl, draft.stop_loss),
            (self.tp, draft.take_profit),
            (self.reason, draft.reason),
            (self.tags, draft.tags),
        ):
            widget.setText(value)
        self.select_instrument()
        self._update_size_preview()
        self.set_feedback("草稿已载入，请检查名义仓位(U)、价格与方向后提交。")

    def submit(self) -> None:
        try:
            draft = self.draft()
            number(draft.size, "合约张数", positive=True)
            if draft.order_type == "limit":
                number(draft.price, "限价", positive=True)
            env = self.service.environment_label
            notional_text = self._format_row_notional(draft.instrument, draft.size, draft.price or None)
            summary = (
                f"{env} · {draft.instrument}\n"
                f"{self.action.currentText()} / {self.margin.currentText()} / {self.order_type.currentText()}\n"
                f"名义仓位：≈ {notional_text}（底层 {draft.size} 张）\n"
                f"价格：{draft.price if draft.order_type == 'limit' else '市价'}\n"
                f"止损：{draft.stop_loss or '未设置'}  止盈：{draft.take_profit or '未设置'}"
            )
            if not confirm(self.sidebar, "确认提交云端订单", summary):
                return
            self.set_feedback("正在提交至云端服务器执行…")

            def done(result: dict[str, object] | None, error) -> None:
                if error or result is None:
                    self.set_feedback(f"云端下单失败：{error}" if error else "云端下单返回空响应")
                    return
                order = result.get("order")
                if isinstance(order, dict):
                    status = str(order.get("status") or "unknown")
                    detail = order.get("reason") or order.get("error") or order.get("order_id") or order.get("client_id") or ""
                    self.set_feedback(f"云端订单状态：{STATES.get(status, status)} · {detail}")
                else:
                    self.set_feedback("云端下单请求已发送。")
                self.refresh("orders")

            self.service.submit_order(draft, source="manual", reason=draft.reason, callback=done)
            self.source = "manual"
        except (ValueError, OSError) as exc:
            self.set_feedback(str(exc))

    def selected_position(self) -> dict[str, object]:
        key = selected_id(self.position_table)
        row = next((p for p in self.service.positions if p.get("posId") == key), None)
        if not row:
            raise ValueError("请先选择一个持仓")
        return row

    def load_position(self) -> None:
        try:
            p = self.selected_position()
            side = str(p["posSide"]) if p["posSide"] != "net" else ("long" if number(p["pos"]) > 0 else "short")
            self.load_draft(
                OrderDraft(
                    str(p["instId"]),
                    action="close",
                    direction=side,
                    size=str(abs(number(p.get("availPos") or p["pos"]))),
                    margin=str(p["mgnMode"]),
                )
            )
            self.set_feedback("已填入全部可平名义仓位(U)；可直接提交全平，或改小金额进行部分平仓。")
        except ValueError as exc:
            self.set_feedback(str(exc))

    def current_leverage(self) -> str | None:
        key = (self.inst.text(), str(self.margin.currentData()))
        cached = self.service.leverages.get(key)
        if not cached or time.time() - float(str(cached.get("time") or 0)) > 30:
            return None
        side = str(self.action.currentData()).split(":")[1]
        rows = cached.get("rows")
        if not isinstance(rows, list):
            return None
        return next(
            (str(r.get("lever")) for r in rows if isinstance(r, dict) and r.get("posSide") in (None, "", "net", side)),
            None,
        )

    def refresh_leverage(self) -> None:
        try:
            inst = instrument_id(self.inst.text())
        except ValueError:
            return
        if not self.service.backend.configured:
            self.leverage.setText("未连接云端")
            return
        margin_mode: Literal["cross", "isolated"] = "isolated" if self.margin.currentData() == "isolated" else "cross"
        key = (inst, margin_mode)
        current = self.current_leverage()
        self.leverage.setText((current + " 倍") if current else "查询中…")
        if current or key in self.leverage_pending:
            return
        self.leverage_pending.add(key)
        generation = self.service.generation

        def done(result: dict[str, object] | None, error) -> None:
            self.leverage_pending.discard(key)
            if self.service.closed or generation != self.service.generation:
                return
            if error or result is None:
                self.leverage.setText(str(error) if error else "查询失败")
                return
            self.service.leverages[key] = {"rows": result.get("items") or [], "time": time.time()}
            val = self.current_leverage()
            self.leverage.setText((val + " 倍") if val else "未获取")

        self.service.backend.get_execution_leverage(self.service.environment, inst, margin_mode, done)

    def change_leverage(self) -> None:
        self.refresh_leverage()
        value, accepted = QInputDialog.getInt(
            self.sidebar,
            "调整云端杠杆",
            "新的杠杆倍数",
            int(number(self.current_leverage() or "1")),
            1,
            125,
        )
        if not accepted:
            return
        try:
            inst = instrument_id(self.inst.text())
            margin_mode: Literal["cross", "isolated"] = "isolated" if self.margin.currentData() == "isolated" else "cross"
            if confirm(
                self.sidebar,
                "确认修改杠杆",
                f"{self.service.environment_label} · {inst} / {self.margin.currentText()}\n将杠杆修改为 {value} 倍。",
            ):
                self.service.set_leverage(
                    inst,
                    str(value),
                    margin_mode,
                    source="manual",
                    callback=lambda res, err: self.set_feedback(f"调杠杆失败：{err}" if err else f"云端杠杆已更新为 {value} 倍"),
                )
        except ValueError as exc:
            self.set_feedback(str(exc))

    def cancel_order(self) -> None:
        try:
            is_algo = self.tabs.currentWidget() == self.algo_table
            widget = self.algo_table if is_algo else self.order_table
            identity = selected_id(widget)
            rows = self.service.algos if is_algo else self.service.pending_orders
            key = "algoId" if is_algo else "ordId"
            row = next((r for r in rows if r.get(key) == identity), None)
            if not row:
                raise ValueError("请在挂单或止盈止损页选择要撤销的订单")
            inst = str(row["instId"])
            if confirm(self.sidebar, "确认撤销云端订单", f"{self.service.environment_label} · {inst}\n订单 {identity}"):
                if is_algo:
                    self.service.cancel_algo_orders(
                        [{"instId": inst, "algoId": str(identity)}],
                        callback=lambda _res, err: self.set_feedback(f"撤保护单失败：{err}" if err else "云端保护单已撤销"),
                    )
                else:
                    self.service.cancel_order(
                        inst,
                        str(identity),
                        callback=lambda _res, err: self.set_feedback(f"撤单失败：{err}" if err else "云端挂单已撤销"),
                    )
        except ValueError as exc:
            self.set_feedback(str(exc))

    def protect_position(self) -> None:
        try:
            position = self.selected_position()
            dialog = QDialog(self.bottom)
            dialog.setWindowTitle(self.service.environment_label + " · 设置止盈止损")
            layout = QVBoxLayout(dialog)
            form = QFormLayout()
            size = QLineEdit(str(abs(number(position.get("availPos") or position["pos"]))))
            sl, tp = QLineEdit(), QLineEdit()
            form.addRow("数量(张)", size)
            form.addRow("止损触发价", sl)
            form.addRow("止盈触发价", tp)
            layout.addLayout(form)
            layout.addWidget(QLabel("使用最新成交价触发，市价退出；由云端直连交易所提交。"))
            buttons = QDialogButtonBox()
            buttons.addButton("提交保护单", QDialogButtonBox.ButtonRole.AcceptRole)
            buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            inst = str(position["instId"])
            direction = str(position["posSide"]) if position["posSide"] != "net" else ("long" if number(position["pos"]) > 0 else "short")
            sl_text, tp_text = sl.text().strip(), tp.text().strip()
            if not sl_text and not tp_text:
                raise ValueError("至少填写一个止盈或止损价格")
            payload: dict[str, object] = {
                "instId": inst,
                "tdMode": str(position["mgnMode"]),
                "side": "sell" if direction == "long" else "buy",
                "sz": str(number(size.text(), "数量", positive=True)),
                "algoClOrdId": "cwa" + uuid.uuid4().hex[:25],
                "ordType": "oco" if sl_text and tp_text else "conditional",
            }
            if self.service.account.get("posMode") == "long_short_mode":
                payload["posSide"] = direction
            else:
                payload["reduceOnly"] = True
            current = number(self.service.quotes[inst]["price"])
            for prefix, raw in (("sl", sl_text), ("tp", tp_text)):
                if raw:
                    level = aligned(raw, self.service.specs[inst]["tickSz"], "触发价格")
                    above = (direction == "long") == (prefix == "tp")
                    if (above and level <= current) or (not above and level >= current):
                        raise ValueError("止盈止损触发方向与当前价格不匹配")
                    payload.update({prefix + "TriggerPx": str(level), prefix + "OrdPx": "-1", prefix + "TriggerPxType": "last"})
            self.service.place_algo_order(
                payload,
                callback=lambda _res, err: self.set_feedback(f"设置止盈止损失败：{err}" if err else "云端止盈止损已提交"),
            )
        except (ValueError, KeyError) as exc:
            self.set_feedback(str(exc))

    def refresh(self, kind: str) -> None:
        s = self.service
        if kind in ("account", "history", "orders", "environment"):
            self.equity_curve.scope = s.scope
            self.equity_curve.update()
        if kind == "environment":
            self.action_busy = False
            self.leverage_pending.clear()
            self.source = "manual"
            self._exact_size_anchor = None
            self.feedback.setText("订单直连 OKX 执行，本地免代理。")
            for edit in (self.size, self.price, self.sl, self.tp, self.reason, self.tags):
                edit.clear()
        if kind == "selection":
            self.inst.setText(s.selected)
            self.refresh_leverage()
        if kind in ("selection", "market"):
            spec = s.specs.get(s.selected, {})
            ref_px = self._reference_price(s.selected)
            min_u_text = "—"
            if spec and ref_px is not None:
                try:
                    min_u_text = f"≈ {min_notional_usdt(ref_px, spec):,.2f} U"
                except (KeyError, ValueError):
                    pass
            self.spec_label.setText(
                f"最小下单额：{min_u_text}\n"
                f"价格步长 {spec.get('tickSz', '—')} · 每张 {spec.get('ctVal', '—')} {spec.get('ctValCcy', '')}"
            )
            self._update_size_preview()
        if kind in ("account", "environment"):
            self.refresh_leverage()
        if kind in ("account", "orders", "environment") and self.bottom.isVisible():
            fill_table(
                self.position_table,
                [
                    (
                        p.get("posId"),
                        [
                            p["instId"],
                            ("多" if p["posSide"] == "long" or (p["posSide"] == "net" and number(p["pos"]) > 0) else "空")
                            + " / "
                            + ({"cross": "全仓", "isolated": "逐仓"}.get(str(p["mgnMode"]), str(p["mgnMode"])) or ""),
                            self._format_row_notional(p["instId"], p.get("pos"), p.get("avgPx"), p.get("notionalUsd")),
                            p.get("avgPx"),
                            p.get("upl"),
                            p.get("lever"),
                        ],
                    )
                    for p in s.positions
                ],
            )
            fill_table(
                self.order_table,
                [
                    (
                        o["ordId"],
                        [
                            o["instId"],
                            {"buy": "买", "sell": "卖"}.get(str(o.get("side")), "")
                            + " / "
                            + {"market": "市价", "limit": "限价"}.get(str(o.get("ordType")), str(o.get("ordType", ""))),
                            self._format_row_notional(o["instId"], o.get("sz"), o.get("px")),
                            o.get("px"),
                            STATES.get(str(o.get("state")), str(o.get("state"))),
                        ],
                    )
                    for o in s.pending_orders
                ],
            )
            fill_table(
                self.algo_table,
                [
                    (
                        o["algoId"],
                        [
                            o["instId"],
                            o.get("side"),
                            self._format_row_notional(o["instId"], o.get("sz"), o.get("slTriggerPx") or o.get("tpTriggerPx")),
                            o.get("slTriggerPx"),
                            o.get("tpTriggerPx"),
                            o.get("state"),
                        ],
                    )
                    for o in s.algos
                ],
            )
        if kind in ("orders", "history", "environment", "account") and self.bottom.isVisible():
            fill_table(
                self.local_table,
                [
                    (
                        key,
                        [
                            timestamp(item.get("time")),
                            item.get("env", ""),
                            item.get("type", ""),
                            item.get("title", ""),
                            item.get("message", ""),
                        ],
                    )
                    for key, item in ((str(x.get("id") or i), x) for i, x in enumerate(s.audit_logs(limit=50)))
                ],
            )
            fill_table(
                self.fill_table,
                [
                    (
                        key,
                        [
                            timestamp(int(o.get("fillTime") or o["ts"]) / 1000),
                            o["instId"],
                            o["side"],
                            self._format_row_notional(o["instId"], o.get("fillSz"), o.get("fillPx")),
                            o["fillPx"],
                            str(o.get("fee") or "0") + " " + str(o.get("feeCcy") or ""),
                        ],
                    )
                    for key, o in s.store.list("fills", s.scope, limit=100)
                ],
            )

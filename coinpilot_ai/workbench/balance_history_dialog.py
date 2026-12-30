"""账户资金历史变化弹窗：展示余额走势曲线、区间汇总指标与 OKX 资金变动明细。"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QStackedWidget,
    QTableWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from coinpilot_ai.application.service import CockpitService
from coinpilot_ai.integrations.transport import ApiError
from coinpilot_ai.review.equity_curve import EquityCurve
from coinpilot_ai.trading.models import account_balance_metrics
from coinpilot_ai.ui.common import button, empty_state, fill_table, set_badge_tone, status_badge, table
from coinpilot_ai.ui.theme import SPACING_MD, SPACING_SM, SPACING_XS, _rgba, color
from coinpilot_ai.ui.typography import font


def _to_dec(raw: object) -> Decimal | None:
    if raw in (None, "", "—"):
        return None
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return val if val.is_finite() else None


def _fmt_signed_u(val: Decimal | None) -> str:
    if val is None:
        return "—"
    if val == 0:
        return "0.00 U"
    sign = "+" if val > 0 else ""
    return f"{sign}{val:,.2f} U"


def _fmt_u(val: Decimal | None) -> str:
    if val is None:
        return "—"
    return f"{val:,.2f} U"


def _fmt_ms(raw: object) -> str:
    try:
        ts_ms = float(str(raw))
    except (ValueError, TypeError):
        return "—"
    if ts_ms <= 0:
        return "—"
    if ts_ms > 1e11:
        ts_ms /= 1000.0
    try:
        return datetime.fromtimestamp(ts_ms).strftime("%m-%d %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        return "—"


def _tint_signed_cols(widget: QTableWidget, cols: tuple[int, ...]) -> None:
    bold_font = QFont(widget.font())
    bold_font.setWeight(QFont.Weight.DemiBold)
    for row in range(widget.rowCount()):
        for col in cols:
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


class BalanceHistoryDialog(QDialog):
    """交易账户资金历史变化弹窗（支持 24H / 7天 / 30天 / 90天切换与离/旧服务端本地回退）。"""

    def __init__(
        self,
        service: CockpitService,
        env: Literal["demo", "live"] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.env: Literal["demo", "live"] = env if env is not None else service.environment
        self.days = 30
        self._load_gen = 0

        env_label = "实盘" if self.env == "live" else "模拟盘"
        self.setWindowTitle(f"资金历史变化 · {env_label}")
        self.setMinimumSize(820, 560)
        self.resize(920, 640)

        root = QVBoxLayout(self)
        root.setContentsMargins(SPACING_MD, SPACING_MD, SPACING_MD, SPACING_MD)
        root.setSpacing(SPACING_SM)

        # 顶栏：标题 + 环境胶囊 + 周期分段按钮 + 刷新
        top = QHBoxLayout()
        top.setSpacing(SPACING_SM)
        heading = QLabel("交易账户资金历史")
        heading.setObjectName("sectionTitle")
        top.addWidget(heading)
        self.env_badge = status_badge(env_label, "live" if self.env == "live" else "demo")
        top.addWidget(self.env_badge)
        self.status_badge = status_badge("加载中…", "info")
        top.addWidget(self.status_badge)
        top.addStretch(1)

        seg_box = QFrame()
        seg_box.setObjectName("balanceRangeCluster")
        seg_row = QHBoxLayout(seg_box)
        seg_row.setContentsMargins(2, 2, 2, 2)
        seg_row.setSpacing(2)
        self.range_group = QButtonGroup(self)
        self.range_buttons: dict[int, QToolButton] = {}
        for day_opt, label in ((1, "24H"), (7, "7天"), (30, "30天"), (90, "90天")):
            btn = QToolButton()
            btn.setText(label)
            btn.setCheckable(True)
            btn.setFixedHeight(26)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setProperty("rangeBtn", True)
            if day_opt == self.days:
                btn.setChecked(True)
            self.range_group.addButton(btn, day_opt)
            seg_row.addWidget(btn)
            self.range_buttons[day_opt] = btn
        self.range_group.idClicked.connect(self._on_range_selected)
        top.addWidget(seg_box)

        self.refresh_btn = button("刷新", self.reload)
        top.addWidget(self.refresh_btn)
        root.addLayout(top)

        # 4 个关键 KPI 卡片
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(SPACING_SM)
        self.kpi_values: dict[str, QLabel] = {}
        self.kpi_subs: dict[str, QLabel] = {}
        for key, label in (
            ("current", "当前总余额"),
            ("change", "区间涨跌"),
            ("range", "区间最高 / 最低"),
            ("flow", "净划转 / 最大回撤"),
        ):
            card = QFrame()
            card.setObjectName("surfaceCard")
            c_lay = QVBoxLayout(card)
            c_lay.setContentsMargins(12, 10, 12, 10)
            c_lay.setSpacing(4)
            cap = QLabel(label)
            cap.setObjectName("muted")
            val = QLabel("—")
            val.setFont(font(16, bold=True, latin=True))
            val.setTextFormat(Qt.TextFormat.PlainText)
            sub = QLabel("")
            sub.setObjectName("muted")
            sub.setFont(font(11, latin=True))
            sub.setTextFormat(Qt.TextFormat.PlainText)
            c_lay.addWidget(cap)
            c_lay.addWidget(val)
            c_lay.addWidget(sub)
            kpi_row.addWidget(card, 1)
            self.kpi_values[key] = val
            self.kpi_subs[key] = sub
        root.addLayout(kpi_row)

        # 资产曲线卡片
        self.curve = EquityCurve(service.store, f"{self.env}:cloud")
        self.curve.caption = f"{env_label}总余额走势 · U（悬停查看明细）"
        self.curve.empty_text = "所选区间暂无余额记录"
        self.curve.setMinimumHeight(210)
        root.addWidget(self.curve)

        # 资金变动明细表
        detail_bar = QHBoxLayout()
        detail_bar.setSpacing(SPACING_SM)
        detail_title = QLabel("资金变动明细")
        detail_title.setObjectName("cardTitle")
        detail_bar.addWidget(detail_title)
        self.detail_hint = QLabel("含划转、开平仓盈亏、手续费与资金费率")
        self.detail_hint.setObjectName("muted")
        detail_bar.addWidget(self.detail_hint)
        detail_bar.addStretch(1)
        root.addLayout(detail_bar)

        self.bills_stack = QStackedWidget()
        self.bills_table = table(
            ["时间", "类型", "合约", "变动金额 (U)", "已实现盈亏 (U)", "手续费 (U)", "变动后余额 (U)"],
            readable=True,
        )
        for col_idx, width in ((0, 125), (1, 90), (2, 150), (3, 125), (4, 125), (5, 105)):
            self.bills_table.setColumnWidth(col_idx, width)
        self.bills_empty = empty_state(
            "所选区间暂无账单变动记录",
            "发生划转、开平仓成交或资金费率结算后，明细会在此自动呈现。",
            icon_name="audit",
        )
        self.bills_stack.addWidget(self.bills_empty)
        self.bills_stack.addWidget(self.bills_table)
        root.addWidget(self.bills_stack, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_btn = buttons.button(QDialogButtonBox.StandardButton.Close)
        if close_btn is not None:
            close_btn.setText("关闭")
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._apply_local_style()

    def _apply_local_style(self) -> None:
        accent_subtle = _rgba(color("accent"), 0.18)
        accent_border = _rgba(color("accent"), 0.45)
        self.setStyleSheet(
            f'QFrame#balanceRangeCluster {{background:{color("background")}; border:1px solid {color("border")}; border-radius:8px;}}'
            f'QToolButton[rangeBtn="true"] {{border:1px solid transparent; border-radius:6px; padding:0 10px; background:transparent; color:{color("text_muted")}; font-size:12px; font-weight:500;}}'
            f'QToolButton[rangeBtn="true"]:hover {{background:{color("surface_hover")}; color:{color("text")};}}'
            f'QToolButton[rangeBtn="true"]:checked {{background:{accent_subtle}; border-color:{accent_border}; color:{color("text")}; font-weight:600;}}'
        )

    def _on_range_selected(self, day_opt: int) -> None:
        if day_opt in (1, 7, 30, 90) and day_opt != self.days:
            self.days = day_opt
            self.reload()

    def _fallback_local_payload(self, notice: str) -> dict[str, object]:
        points = self.service.local_equity_points(self.env, days=self.days)
        live_total: Decimal | None = None
        live_avail: Decimal | None = None
        live_upl: Decimal | None = None
        if self.env == self.service.environment and self.service.balance:
            live_total, live_avail, live_upl = account_balance_metrics(self.service.balance)
            if live_total is not None:
                now_ms = int(datetime.now().timestamp() * 1000)
                if not points or int(str(points[-1]["time"])) < now_ms - 5000:
                    points.append({"time": now_ms, "equity": str(live_total), "source": "live"})
        vals = [v for item in points if (v := _to_dec(item.get("equity"))) is not None]
        start_eq = vals[0] if vals else live_total
        curr_eq = live_total if live_total is not None else (vals[-1] if vals else None)
        chg = (curr_eq - start_eq) if (curr_eq is not None and start_eq is not None) else None
        chg_pct = ((chg / start_eq) * Decimal("100")) if (chg is not None and start_eq is not None and start_eq > 0) else None
        max_dd = Decimal(0)
        peak: Decimal | None = None
        for v in vals:
            if peak is None or v > peak:
                peak = v
            elif peak > 0:
                dd = ((peak - v) / peak) * Decimal("100")
                if dd > max_dd:
                    max_dd = dd
        return {
            "env": self.env,
            "days": self.days,
            "curve": points,
            "bills": [],
            "summary": {
                "current_equity": str(curr_eq) if curr_eq is not None else None,
                "avail_equity": str(live_avail) if live_avail is not None else None,
                "upl": str(live_upl) if live_upl is not None else None,
                "start_equity": str(start_eq) if start_eq is not None else None,
                "change_usdt": str(chg) if chg is not None else None,
                "change_pct": str(chg_pct) if chg_pct is not None else None,
                "high_equity": str(max(vals)) if vals else None,
                "low_equity": str(min(vals)) if vals else None,
                "max_drawdown_pct": str(max_dd) if vals else None,
                "net_transfer": "0",
                "bill_count": 0,
                "snapshot_count": len(points),
            },
            "warnings": [notice] if notice else [],
        }

    def reload(self) -> None:
        self._load_gen += 1
        gen = self._load_gen
        self.refresh_btn.setEnabled(False)
        set_badge_tone(self.status_badge, "同步中…", "info")

        if not self.service.backend.configured:
            self.populate(self._fallback_local_payload("尚未连接服务器，当前仅展示本地已记录余额"), None)
            return

        def done(result: dict[str, object] | None, error: ApiError | None) -> None:
            if gen != self._load_gen:
                return
            if error or result is None:
                fallback = self._fallback_local_payload(
                    f"服务端暂不支持资金历史接口或拉取失败（{error or '空响应'}），已回退本地记录"
                )
                self.populate(fallback, error)
                return
            self.populate(result, None)

        self.service.backend.execution_equity_history(self.env, self.days, done)

    def populate(self, payload: Mapping[str, object], error: ApiError | None) -> None:
        self.refresh_btn.setEnabled(True)
        summary = payload.get("summary")
        s_map: Mapping[str, object] = summary if isinstance(summary, Mapping) else {}

        curr_eq = _to_dec(s_map.get("current_equity"))
        avail_eq = _to_dec(s_map.get("avail_equity"))
        upl = _to_dec(s_map.get("upl"))
        chg = _to_dec(s_map.get("change_usdt"))
        chg_pct = _to_dec(s_map.get("change_pct"))
        high_eq = _to_dec(s_map.get("high_equity"))
        low_eq = _to_dec(s_map.get("low_equity"))
        max_dd = _to_dec(s_map.get("max_drawdown_pct"))
        net_tr = _to_dec(s_map.get("net_transfer"))
        total_fee = _to_dec(s_map.get("total_fee"))
        total_funding = _to_dec(s_map.get("total_funding"))

        self.kpi_values["current"].setText(_fmt_u(curr_eq))
        sub_parts: list[str] = []
        if avail_eq is not None:
            sub_parts.append(f"可用 {avail_eq:,.2f} U")
        if upl is not None:
            sub_parts.append(f"浮盈 {_fmt_signed_u(upl)}")
        self.kpi_subs["current"].setText(" · ".join(sub_parts) or "交易账户总权益")

        if chg is not None:
            pct_str = f" ({'+' if chg_pct > 0 else ''}{chg_pct:.2f}%)" if chg_pct is not None else ""
            self.kpi_values["change"].setText(f"{_fmt_signed_u(chg)}{pct_str}")
            tone_c = color("positive") if chg > 0 else (color("negative") if chg < 0 else color("text"))
            self.kpi_values["change"].setStyleSheet(f"color:{tone_c};")
        else:
            self.kpi_values["change"].setText("—")
            self.kpi_values["change"].setStyleSheet("")
        start_eq = _to_dec(s_map.get("start_equity"))
        self.kpi_subs["change"].setText(f"期初 {_fmt_u(start_eq)}" if start_eq is not None else f"近 {self.days} 天变化")

        if high_eq is not None and low_eq is not None:
            self.kpi_values["range"].setText(f"{high_eq:,.2f} / {low_eq:,.2f}")
        else:
            self.kpi_values["range"].setText("—")
        extra_cost: list[str] = []
        if total_fee is not None and total_fee != 0:
            extra_cost.append(f"手续费 {_fmt_signed_u(total_fee)}")
        if total_funding is not None and total_funding != 0:
            extra_cost.append(f"资金费 {_fmt_signed_u(total_funding)}")
        self.kpi_subs["range"].setText(" · ".join(extra_cost) or "单位：U")

        dd_text = f"最大回撤 {max_dd:.2f}%" if max_dd is not None else "回撤 —"
        self.kpi_values["flow"].setText(_fmt_signed_u(net_tr) if net_tr is not None else "—")
        self.kpi_subs["flow"].setText(dd_text)

        raw_curve = payload.get("curve")
        pts = [item for item in raw_curve if isinstance(item, Mapping)] if isinstance(raw_curve, list) else []
        self.curve.set_points(pts)

        raw_bills = payload.get("bills")
        rows: list[tuple[str, list[str]]] = []
        if isinstance(raw_bills, list):
            for idx, item in enumerate(raw_bills):
                if not isinstance(item, Mapping):
                    continue
                bid = str(item.get("bill_id") or idx)
                inst = str(item.get("inst_id") or "")
                inst_disp = inst.replace("-USDT-SWAP", "") if inst.endswith("-USDT-SWAP") else (inst or "—")
                bal_chg = _to_dec(item.get("bal_chg"))
                pnl = _to_dec(item.get("pnl"))
                fee = _to_dec(item.get("fee"))
                bal = _to_dec(item.get("bal"))
                rows.append((
                    bid,
                    [
                        _fmt_ms(item.get("ts")),
                        str(item.get("type_label") or item.get("type") or "—"),
                        inst_disp,
                        _fmt_signed_u(bal_chg),
                        _fmt_signed_u(pnl) if (pnl is not None and pnl != 0) else "—",
                        _fmt_signed_u(fee) if (fee is not None and fee != 0) else "—",
                        _fmt_u(bal),
                    ],
                ))
        fill_table(self.bills_table, rows)
        _tint_signed_cols(self.bills_table, (3, 4))
        self.bills_stack.setCurrentWidget(self.bills_table if rows else self.bills_empty)

        raw_warnings = payload.get("warnings")
        warn_list = [str(w) for w in raw_warnings if str(w).strip()] if isinstance(raw_warnings, list) else []
        if error is not None:
            set_badge_tone(self.status_badge, "本地回退", "warning")
            self.detail_hint.setText(warn_list[0] if warn_list else str(error))
        elif warn_list:
            set_badge_tone(self.status_badge, f"{len(pts)} 点 · {len(rows)} 笔（部分提示）", "warning")
            self.detail_hint.setText("；".join(warn_list))
        else:
            set_badge_tone(self.status_badge, f"{len(pts)} 个数据点 · {len(rows)} 笔账单", "positive")
            self.detail_hint.setText("含划转、开平仓盈亏、手续费与资金费率")

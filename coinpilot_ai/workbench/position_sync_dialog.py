"""交易所持仓获取与归属绑定对话框：逐条选择不跟随、TG 跟单频道或同合约云端策略。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from coinpilot_ai.trading.models import contracts_to_notional, format_notional_u
from coinpilot_ai.ui.theme import SPACING_MD, SPACING_SM, SPACING_XS, TABLE_ROW_HEIGHT


def _position_notional_text(
    pos: Mapping[str, object],
    specs: Mapping[str, Mapping[str, object]] | None,
    quotes: Mapping[str, Mapping[str, object]] | None,
) -> str:
    raw_notional = pos.get("notional_usd") or pos.get("notionalUsd")
    if raw_notional not in (None, "", "0"):
        try:
            return format_notional_u(raw_notional)
        except ValueError:
            pass
    inst = str(pos.get("instrument") or "").strip().upper()
    spec = specs.get(inst) if specs else None
    quote = quotes.get(inst) if quotes else None
    ref_px = (quote.get("price") if isinstance(quote, Mapping) else None) or pos.get("mark_px") or pos.get("avg_px")
    size = pos.get("size")
    if spec and ref_px not in (None, "", "0") and size not in (None, "", "0"):
        try:
            return format_notional_u(contracts_to_notional(size, ref_px, spec))
        except (ValueError, KeyError):
            pass
    return "—"


class PositionBindingDialog(QDialog):
    """展示当前环境的交易所永续持仓，允许用户逐条选择是否跟随策略或指定 TG 跟单频道。"""

    def __init__(
        self,
        *,
        env: str,
        positions: Sequence[Mapping[str, object]],
        channels: Sequence[Mapping[str, object]],
        strategies: Sequence[Mapping[str, object]],
        specs: Mapping[str, Mapping[str, object]] | None = None,
        quotes: Mapping[str, Mapping[str, object]] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.env = env
        self._rows_meta: list[tuple[str, str, QComboBox]] = []

        env_label = "实盘" if env == "live" else "模拟盘"
        self.setWindowTitle(f"获取与同步交易所持仓（{env_label}）")
        self.setMinimumSize(820, 360)
        self.resize(940, 440)

        root = QVBoxLayout(self)
        root.setContentsMargins(SPACING_MD, SPACING_MD, SPACING_MD, SPACING_MD)
        root.setSpacing(SPACING_SM)

        hint = QLabel(
            "为交易所当前持仓逐条选择归属：可选择「不跟随（仅手动持有）」、纳管到指定 TG 跟单频道，"
            "或纳管到同合约云端策略（仅同步归属，不会触发下单或平仓）。"
        )
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        hint.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(hint)

        self.table = QTableWidget(len(positions), 7, self)
        self.table.setHorizontalHeaderLabels(["合约", "方向", "杠杆", "仓位 (U)", "均价", "当前归属", "选择跟随方式"])
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        v_header = self.table.verticalHeader()
        if v_header is not None:
            v_header.setVisible(False)
            v_header.setDefaultSectionSize(TABLE_ROW_HEIGHT)
        header = self.table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)

        for row_idx, pos in enumerate(positions):
            inst = str(pos.get("instrument") or "").strip().upper()
            side = str(pos.get("side") or "").strip().lower()
            side_label = "做多" if side == "long" else "做空"
            lev = str(pos.get("leverage") or "—")
            lev_label = f"{lev}x" if lev and lev != "—" and not lev.endswith("x") else (lev or "—")
            notional_text = _position_notional_text(pos, specs, quotes)
            avg_px = str(pos.get("avg_px") or "—")
            cur_label = str(pos.get("binding_label") or "未跟随（手动）")
            cur_kind = str(pos.get("binding_kind") or "none")
            cur_id = str(pos.get("binding_id") or "")

            for col_idx, text in enumerate((inst, side_label, lev_label, notional_text, avg_px, cur_label)):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row_idx, col_idx, item)

            combo = QComboBox(self.table)
            combo.addItem("不跟随（仅手动持有）", ("none", ""))
            for ch in channels:
                cid = str(ch.get("channel_id") or "").strip()
                if not cid:
                    continue
                cname = str(ch.get("name") or cid)
                state_tag = "" if ch.get("enabled", True) else " [已暂停]"
                combo.addItem(f"TG跟单 · {cname} ({cid}){state_tag}", ("signal", cid))
            for st in strategies:
                iid = str(st.get("instance_id") or "").strip()
                st_inst = str(st.get("instrument") or "").strip().upper()
                if not iid or st_inst != inst:
                    continue
                sname = str(st.get("name") or iid)
                sbar = str(st.get("bar") or "")
                bar_tag = f" {sbar}" if sbar else ""
                combo.addItem(f"策略 · {sname}{bar_tag}", ("strategy", iid))

            selected_index = 0
            for idx in range(combo.count()):
                data = combo.itemData(idx)
                if isinstance(data, tuple) and len(data) == 2 and data[0] == cur_kind and data[1] == cur_id:
                    selected_index = idx
                    break
            combo.setCurrentIndex(selected_index)
            self.table.setCellWidget(row_idx, 6, combo)
            self._rows_meta.append((inst, side, combo))

        if not positions:
            empty_label = QLabel(f"当前 {env.upper()} 环境在交易所暂无活跃永续合约持仓。")
            empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_label.setContentsMargins(0, SPACING_XS, 0, SPACING_XS)
            root.addWidget(empty_label)
        root.addWidget(self.table, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("确认同步归属")
            ok_btn.setEnabled(bool(positions))
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def bindings(self) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for inst, side, combo in self._rows_meta:
            data = combo.currentData()
            target_kind = "none"
            target_id = ""
            if isinstance(data, tuple) and len(data) == 2:
                target_kind = str(data[0])
                target_id = str(data[1])
            result.append({
                "instrument": inst,
                "side": side,
                "target_kind": target_kind,
                "target_id": target_id or None,
            })
        return result

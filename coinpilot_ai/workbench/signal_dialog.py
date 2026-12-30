"""Telegram 公开信号跟单频道的新建与编辑对话框。"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from coinpilot_ai.ui.theme import SPACING_MD, SPACING_SM, SPACING_XS


def _text_list(raw: object) -> str:
    if isinstance(raw, (list, tuple)):
        return ", ".join(str(x).strip() for x in raw if str(x).strip())
    return str(raw or "").strip()


def _parse_optional_pos_decimal(text: str, label: str, *, upper: Decimal | None = None) -> str | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"{label} 必须是有效数字") from exc
    if not val.is_finite() or val <= 0:
        raise ValueError(f"{label} 必须大于 0")
    if upper is not None and val > upper:
        raise ValueError(f"{label} 不能超过 {upper}")
    return str(val)


def _parse_int_range(text: str, label: str, minimum: int, maximum: int) -> int:
    try:
        val = int(text.strip())
    except ValueError as exc:
        raise ValueError(f"{label} 必须是 {minimum}—{maximum} 的整数") from exc
    if not minimum <= val <= maximum:
        raise ValueError(f"{label} 须在 {minimum}—{maximum} 之间")
    return val


class SignalChannelDialog(QDialog):
    """用于创建或编辑单个 TG 公开信号频道的跟单参数弹窗。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        existing: Mapping[str, object] | None = None,
        default_env: str = "demo",
    ) -> None:
        super().__init__(parent)
        self._editing = existing is not None
        self._result_payload: dict[str, object] | None = None
        self.setWindowTitle("编辑信号跟单频道" if self._editing else "新增信号跟单频道")
        self.setMinimumWidth(520)
        self.resize(560, 620)

        root = QVBoxLayout(self)
        root.setContentsMargins(SPACING_MD, SPACING_MD, SPACING_MD, SPACING_MD)
        root.setSpacing(SPACING_SM)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        host = QWidget()
        host.setObjectName("surfaceCard")
        form = QFormLayout(host)
        form.setContentsMargins(SPACING_MD, SPACING_MD, SPACING_MD, SPACING_MD)
        form.setSpacing(SPACING_SM)

        data: Mapping[str, object] = existing or {}

        self.channel_edit = QLineEdit(str(data.get("channel") or ""))
        self.channel_edit.setPlaceholderText("例如 https://t.me/heyue151 或 heyue151")
        form.addRow("公开频道地址 *", self.channel_edit)

        self.name_edit = QLineEdit(str(data.get("name") or ""))
        self.name_edit.setPlaceholderText("例如 熬鹰币安实盘（留空默认同频道名）")
        form.addRow("展示名称", self.name_edit)

        self.channel_id_edit = QLineEdit(str(data.get("channel_id") or ""))
        self.channel_id_edit.setPlaceholderText("留空自动使用频道用户名")
        if self._editing:
            self.channel_id_edit.setReadOnly(True)
        form.addRow("频道 ID", self.channel_id_edit)

        self.env_combo = QComboBox()
        self.env_combo.addItem("OKX 模拟盘", "demo")
        self.env_combo.addItem("OKX 实盘", "live")
        target_env = str(data.get("env") or default_env)
        if target_env == "live":
            self.env_combo.setCurrentIndex(1)
        form.addRow("目标交易环境", self.env_combo)

        self.enabled_check = QCheckBox("启用自动轮询与跟单")
        self.enabled_check.setChecked(bool(data.get("enabled", True)))
        form.addRow("运行状态", self.enabled_check)

        self.parser_combo = QComboBox()
        self.parser_combo.addItem("自动识别 (auto)", "auto")
        self.parser_combo.addItem("熬鹰模板 (aoying)", "aoying")
        self.parser_combo.addItem("鎏渊模板 (liuyuan)", "liuyuan")
        parser_val = str(data.get("parser") or "auto")
        p_idx = self.parser_combo.findData(parser_val)
        if p_idx >= 0:
            self.parser_combo.setCurrentIndex(p_idx)
        form.addRow("文案解析器", self.parser_combo)

        self.account_filters_edit = QLineEdit(_text_list(data.get("account_filters")))
        self.account_filters_edit.setPlaceholderText("逗号分隔，如 熬鹰币安实盘（留空不限账号）")
        form.addRow("实盘账号过滤", self.account_filters_edit)

        default_syms = data.get("allowed_symbols")
        syms_text = (
            _text_list(default_syms)
            if "allowed_symbols" in data
            else "BTC-USDT-SWAP, ETH-USDT-SWAP"
        )
        self.allowed_symbols_edit = QLineEdit(syms_text)
        self.allowed_symbols_edit.setPlaceholderText("留空不限品种，如 BTC-USDT-SWAP, ETH-USDT-SWAP")
        form.addRow("监控合约白名单", self.allowed_symbols_edit)

        self.sizing_mode_combo = QComboBox()
        self.sizing_mode_combo.addItem("动态总权益复利 (account_equity)", "account_equity")
        self.sizing_mode_combo.addItem("固定本金预算·不复利 (fixed_budget)", "fixed_budget")
        sm_idx = self.sizing_mode_combo.findData(str(data.get("sizing_mode") or "account_equity"))
        if sm_idx >= 0:
            self.sizing_mode_combo.setCurrentIndex(sm_idx)
        form.addRow("计仓模式", self.sizing_mode_combo)

        self.budget_usdt_edit = QLineEdit(
            str(data.get("budget_usdt")) if data.get("budget_usdt") is not None else ""
        )
        self.budget_usdt_edit.setPlaceholderText("填本金/保证金而非名义仓位，如 200；系统自动乘以杠杆")
        form.addRow("本金预算 (USDT)", self.budget_usdt_edit)

        margin_row = QHBoxLayout()
        margin_row.setSpacing(SPACING_XS)
        self.initial_margin_edit = QLineEdit(str(data.get("initial_margin_pct") or "50"))
        self.initial_margin_edit.setPlaceholderText("首单 %")
        self.max_margin_edit = QLineEdit(str(data.get("max_margin_pct") or "90"))
        self.max_margin_edit.setPlaceholderText("上限 %")
        margin_row.addWidget(QLabel("首单"))
        margin_row.addWidget(self.initial_margin_edit)
        margin_row.addWidget(QLabel("累计上限"))
        margin_row.addWidget(self.max_margin_edit)
        margin_host = QWidget()
        margin_host.setLayout(margin_row)
        form.addRow("保证金比例 (%)", margin_host)

        self.stop_loss_edit = QLineEdit(str(data.get("stop_loss_pct") or "5.0"))
        self.stop_loss_edit.setPlaceholderText("无杠杆价格距离 %，高倍杠杆会自动收紧")
        form.addRow("兜底硬止损 (%)", self.stop_loss_edit)

        self.follow_leverage_check = QCheckBox("跟随源信号杠杆倍数")
        self.follow_leverage_check.setChecked(bool(data.get("follow_leverage", True)))
        form.addRow("杠杆策略", self.follow_leverage_check)

        self.skip_leverage_edit = QLineEdit(
            str(data.get("skip_leverage_above")) if data.get("skip_leverage_above") is not None else ""
        )
        self.skip_leverage_edit.setPlaceholderText("例如 20（高于 20x 的开/加仓直接跳过，留空不跳过）")
        form.addRow("超过此杠杆不跟", self.skip_leverage_edit)

        self.max_leverage_cap_edit = QLineEdit(
            str(data.get("max_leverage_cap")) if data.get("max_leverage_cap") is not None else ""
        )
        self.max_leverage_cap_edit.setPlaceholderText("可选降杠杆上限，如 20（留空不降杠杆）")
        form.addRow("降杠杆上限 (x)", self.max_leverage_cap_edit)

        self.fallback_leverage_edit = QLineEdit(str(data.get("fallback_leverage") or "10"))
        self.fallback_leverage_edit.setPlaceholderText("信号未带杠杆时使用的默认倍数")
        form.addRow("默认杠杆 (x)", self.fallback_leverage_edit)

        poll_row = QHBoxLayout()
        poll_row.setSpacing(SPACING_XS)
        self.poll_interval_edit = QLineEdit(str(data.get("poll_interval_seconds") or "10"))
        self.signal_age_edit = QLineEdit(str(data.get("max_signal_age_seconds") or "300"))
        self.slippage_edit = QLineEdit(
            str(data.get("max_slippage_bps")) if data.get("max_slippage_bps") is not None else ""
        )
        self.slippage_edit.setPlaceholderText("留空不限")
        poll_row.addWidget(QLabel("轮询(s)"))
        poll_row.addWidget(self.poll_interval_edit)
        poll_row.addWidget(QLabel("过期(s)"))
        poll_row.addWidget(self.signal_age_edit)
        poll_row.addWidget(QLabel("滑点(bps)"))
        poll_row.addWidget(self.slippage_edit)
        poll_host = QWidget()
        poll_host.setLayout(poll_row)
        form.addRow("轮询与时效", poll_host)

        self.ignore_forwarded_check = QCheckBox("忽略转发消息（过滤广告/互推）")
        self.ignore_forwarded_check.setChecked(bool(data.get("ignore_forwarded", True)))
        form.addRow("安全与兜底", self.ignore_forwarded_check)

        self.enter_on_add_check = QCheckBox("本地空仓时遇到加仓信号也开首单追入")
        self.enter_on_add_check.setChecked(bool(data.get("enter_on_add_if_flat", False)))
        form.addRow("", self.enter_on_add_check)

        self.snapshot_fallback_check = QCheckBox("持仓快照缺失时兜底自动平仓（防文案变更漏平）")
        self.snapshot_fallback_check.setChecked(bool(data.get("snapshot_close_fallback", True)))
        form.addRow("", self.snapshot_fallback_check)

        scroll.setWidget(host)
        root.addWidget(scroll, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _build_payload(self) -> dict[str, object]:
        channel = self.channel_edit.text().strip()
        if not channel:
            raise ValueError("请填写 Telegram 公开频道地址或用户名")
        init_pct = _parse_optional_pos_decimal(
            self.initial_margin_edit.text(), "首单保证金比例", upper=Decimal("95")
        )
        if init_pct is None:
            raise ValueError("请填写首单保证金比例")
        max_pct = _parse_optional_pos_decimal(
            self.max_margin_edit.text(), "累计保证金上限", upper=Decimal("98")
        )
        if max_pct is None:
            raise ValueError("请填写累计保证金上限")
        if Decimal(max_pct) < Decimal(init_pct):
            raise ValueError("累计保证金上限不能小于首单保证金比例")
        sl_pct = _parse_optional_pos_decimal(
            self.stop_loss_edit.text(), "兜底硬止损", upper=Decimal("50")
        )
        if sl_pct is None:
            raise ValueError("请填写兜底硬止损百分比")
        fallback_lev = _parse_optional_pos_decimal(
            self.fallback_leverage_edit.text(), "默认杠杆", upper=Decimal("125")
        )
        if fallback_lev is None:
            raise ValueError("请填写默认杠杆倍数")

        skip_lev = _parse_optional_pos_decimal(
            self.skip_leverage_edit.text(), "超过此杠杆不跟", upper=Decimal("125")
        )
        cap_lev = _parse_optional_pos_decimal(
            self.max_leverage_cap_edit.text(), "降杠杆上限", upper=Decimal("125")
        )
        slip_bps = _parse_optional_pos_decimal(self.slippage_edit.text(), "滑点上限")
        poll_sec = _parse_int_range(self.poll_interval_edit.text(), "轮询间隔", 5, 300)
        age_sec = _parse_int_range(self.signal_age_edit.text(), "信号有效期", 10, 86400)

        account_filters = [
            x.strip()
            for x in self.account_filters_edit.text().replace("，", ",").split(",")
            if x.strip()
        ]
        allowed_symbols = [
            x.strip()
            for x in self.allowed_symbols_edit.text().replace("，", ",").split(",")
            if x.strip()
        ]
        budget_usdt = _parse_optional_pos_decimal(self.budget_usdt_edit.text(), "本金预算 (USDT)")
        sizing_mode = (
            "fixed_budget" if self.sizing_mode_combo.currentData() == "fixed_budget" else "account_equity"
        )
        if sizing_mode == "fixed_budget" and budget_usdt is None:
            raise ValueError("固定本金预算模式必须填写大于 0 的本金预算（USDT）")

        payload: dict[str, object] = {
            "channel": channel,
            "name": self.name_edit.text().strip() or None,
            "env": "live" if self.env_combo.currentData() == "live" else "demo",
            "enabled": self.enabled_check.isChecked(),
            "parser": str(self.parser_combo.currentData() or "auto"),
            "account_filters": account_filters,
            "allowed_symbols": allowed_symbols,
            "ignore_forwarded": self.ignore_forwarded_check.isChecked(),
            "poll_interval_seconds": poll_sec,
            "sizing_mode": sizing_mode,
            "budget_usdt": budget_usdt,
            "initial_margin_pct": init_pct,
            "max_margin_pct": max_pct,
            "follow_leverage": self.follow_leverage_check.isChecked(),
            "fallback_leverage": fallback_lev,
            "max_leverage_cap": cap_lev,
            "skip_leverage_above": skip_lev,
            "stop_loss_pct": sl_pct,
            "max_signal_age_seconds": age_sec,
            "max_slippage_bps": slip_bps,
            "enter_on_add_if_flat": self.enter_on_add_check.isChecked(),
            "snapshot_close_fallback": self.snapshot_fallback_check.isChecked(),
        }
        cid = self.channel_id_edit.text().strip()
        if cid:
            payload["channel_id"] = cid
        return payload

    def _on_accept(self) -> None:
        try:
            self._result_payload = self._build_payload()
        except ValueError as exc:
            QMessageBox.warning(self, "参数校验失败", str(exc))
            return
        self.accept()

    def payload(self) -> dict[str, object]:
        if self._result_payload is not None:
            return dict(self._result_payload)
        return self._build_payload()

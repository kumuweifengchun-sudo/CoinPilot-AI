"""精简版设置页：常规与网络、图表、工作区布局、云端执行环境、云端后端、AI 服务与软件更新。"""
from __future__ import annotations

import uuid

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from typing import Literal, override

from coinpilot_ai.ai.providers.base import ProviderConfig
from coinpilot_ai.integrations.backend import DEFAULT_BACKEND_URL, normalize_backend_url
from coinpilot_ai.trading.models import instrument_id
from coinpilot_ai.ui.common import (
    button,
    combo,
    divider,
    select_data,
    set_badge_tone,
    show_text,
    status_badge,
    surface_card,
)
from coinpilot_ai.ui.icons import icon
from coinpilot_ai.ui.theme import SPACING_MD, SPACING_SM, SPACING_XS


_SECTION_ICONS: dict[str, str] = {
    "常规与网络": "network",
    "图表": "monitoring",
    "工作区布局": "workspace",
    "交易环境": "security",
    "服务器配置": "cloud",
    "AI 服务": "sparkles",
    "软件更新": "update",
}


class _SettingsNotice(QLabel):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("statusBadge")
        self.setProperty("tone", "info")
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.hide()

    @override
    def setText(self, a0: str | None) -> None:
        text = (a0 or "").strip()
        super().setText(text)
        self.setVisible(bool(text))


def secret_edit(placeholder: str = "留空保留已保存的密钥") -> QLineEdit:
    edit = QLineEdit()
    edit.setEchoMode(QLineEdit.EchoMode.Password)
    edit.setPlaceholderText(placeholder)
    return edit


class SettingsPage(QWidget):
    def __init__(self, service, open_legacy=None, parent=None, *, owner=None, updater=None, workspace=None):
        super().__init__(parent)
        self.service = service
        self.provider_id: str | None = None
        root = QVBoxLayout(self)
        root.setContentsMargins(SPACING_XS, SPACING_XS, SPACING_XS, SPACING_XS)
        root.setSpacing(SPACING_SM)
        row = QHBoxLayout()
        row.setSpacing(12)

        sidebar = QFrame()
        sidebar.setObjectName("settingsSidebar")
        sidebar.setFixedWidth(204)
        sidebar_box = QVBoxLayout(sidebar)
        sidebar_box.setContentsMargins(0, 12, 0, 8)
        sidebar_box.setSpacing(SPACING_SM)

        nav_heading = QLabel("系统设置")
        nav_heading.setObjectName("cardTitle")
        nav_heading.setContentsMargins(16, 0, 16, 0)
        sidebar_box.addWidget(nav_heading)
        sidebar_box.addWidget(divider())

        self.navigation = QListWidget()
        self.navigation.setObjectName("settingsNavigation")
        self.navigation.setIconSize(QSize(16, 16))
        self.navigation.setSpacing(2)
        sidebar_box.addWidget(self.navigation, 1)

        self.tabs = QStackedWidget()
        self.section_indices: dict[str, int] = {}
        self._server_config_cache: dict[str, object] = {}
        self.navigation.currentRowChanged.connect(self._on_section_changed)
        row.addWidget(sidebar)
        row.addWidget(self.tabs, 1)
        root.addLayout(row, 1)
        self.feedback = _SettingsNotice()
        root.addWidget(self.feedback)

        if owner is not None:
            from coinpilot_ai.desktop.settings import SettingsDialog

            self.preferences = SettingsDialog(owner, self, embedded=True)
            self.add_section("常规与网络", self.preferences)
        self._chart()
        if workspace is not None:
            self._workspace(workspace)
        self._account()
        self._backend()
        self._providers()
        if updater is not None:
            from coinpilot_ai.updates.ui import UpdateDialog

            self.update_panel = UpdateDialog(updater, self, embedded=True)
            updater.dialog = self.update_panel
            self.update_panel.destroyed.connect(updater.dialog_destroyed)
            self.add_section("软件更新", self.update_panel)
        self.navigation.setCurrentRow(0)
        self.reload()

    def add_section(self, title: str, content: QWidget) -> None:
        self.section_indices[title] = self.tabs.addWidget(content)
        item = QListWidgetItem(icon(_SECTION_ICONS.get(title, "settings")), title)
        self.navigation.addItem(item)

    def select_section(self, title: str) -> None:
        self.navigation.setCurrentRow(self.section_indices.get(title, 0))

    def _on_section_changed(self, index: int) -> None:
        self.tabs.setCurrentIndex(index)
        if index in (self.section_indices.get("交易环境"), self.section_indices.get("服务器配置")):
            if self.service.backend.configured:
                self.refresh_server_config(silent=True)

    def page(self, title: str) -> QVBoxLayout:
        outer = QWidget()
        outer.setObjectName("workbenchRoot")
        layout = QVBoxLayout(outer)
        layout.setContentsMargins(20, 14, 24, 20)
        layout.setSpacing(12)

        heading = QLabel(title)
        heading.setObjectName("title")
        layout.addWidget(heading)
        descriptions = {
            "交易环境": "切换 OKX 模拟盘或实盘执行目标，并远程管理加密存储的交易所 API 密钥。",
            "AI 服务": "配置多轮 AI 对话服务、协议兼容参数与账户/复盘读取权限。",
            "服务器配置": "管理后端服务连接、Telegram 告警推送、采集开关与 7×24 监控币种。",
            "工作区布局": "管理命名工作区快照、停靠面板显隐与布局锁定状态。",
            "图表": "配置 K 线绘图磁吸行为与默认均线参数。",
        }
        desc_text = descriptions.get(title, "")
        if desc_text:
            desc = QLabel(desc_text)
            desc.setObjectName("pageSubtitle")
            desc.setWordWrap(True)
            layout.addWidget(desc)
        layout.addWidget(divider())

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(outer)
        self.add_section(title, scroll)
        return layout

    def run(self, action) -> None:
        try:
            action()
        except (ValueError, OSError, KeyError) as exc:
            self.feedback.setText(str(exc))

    def _chart(self) -> None:
        from coinpilot_ai.charts.dialogs import EmaDialog

        layout = self.page("图表")
        self.magnet = QCheckBox("K 线高低点磁吸（立即生效，按 Alt 临时关闭）")
        self.magnet.setChecked(self.service.chart_book.magnet_enabled)
        self.magnet.toggled.connect(self.service.chart_book.save_magnet)
        layout.addWidget(self.magnet)
        self.ema_editor = EmaDialog(self.service.chart_book, self, embedded=True)
        layout.addWidget(self.ema_editor, 1)
        self.service.chart_book.changed.connect(self.sync_chart)

    def sync_chart(self, kind: str, _key: object) -> None:
        if kind == "magnet":
            self.magnet.blockSignals(True)
            self.magnet.setChecked(self.service.chart_book.magnet_enabled)
            self.magnet.blockSignals(False)

    def _workspace(self, workspace) -> None:
        layout = self.page("工作区布局")
        profiles = workspace.profiles

        profile_card, profile_box = surface_card(
            "命名工作区",
            "保存不同场景的停靠布局与图表组合，随时一键切换。",
        )
        self.profile_choice = combo([(name, name) for name in profiles.names()])
        select_data(self.profile_choice, profiles.active)
        self.profile_choice.currentIndexChanged.connect(lambda: self.activate_profile(profiles))
        pform = QFormLayout()
        pform.setSpacing(SPACING_SM)
        pform.addRow("当前工作区", self.profile_choice)
        profile_box.addLayout(pform)

        profile_buttons = QHBoxLayout()
        profile_buttons.setSpacing(SPACING_SM)
        profile_buttons.addWidget(button("保存当前工作区", lambda: profiles.save(), primary=True))
        profile_buttons.addWidget(button("另存为…", lambda: self.create_profile(profiles)))
        profile_buttons.addWidget(button("删除其他工作区…", lambda: self.delete_profile(profiles), variant="danger-outline"))
        profile_buttons.addStretch(1)
        profile_box.addLayout(profile_buttons)
        layout.addWidget(profile_card)

        panel_card, panel_box = surface_card(
            "面板显示与布局锁定",
            "面板开关与布局调整立即生效并自动保存。",
        )
        for key, action in workspace.actions.items():
            check = QCheckBox(action.text())
            check.setChecked(action.isChecked())
            check.toggled.connect(lambda checked, k=key: workspace.set_visible(k, checked))
            action.toggled.connect(check.setChecked)
            panel_box.addWidget(check)
        panel_box.addWidget(divider())
        lock = QCheckBox("锁定面板停靠布局")
        lock.setChecked(workspace.locked)
        lock.toggled.connect(workspace.set_locked)
        workspace.lock_action.toggled.connect(lock.setChecked)
        panel_box.addWidget(lock)
        reset_row = QHBoxLayout()
        reset_row.addWidget(button("恢复默认布局", workspace.reset))
        reset_row.addStretch(1)
        panel_box.addLayout(reset_row)
        layout.addWidget(panel_card)
        layout.addStretch(1)

    def activate_profile(self, profiles) -> None:
        try:
            profiles.load(self.profile_choice.currentData())
        except ValueError as exc:
            show_text(self, "工作区切换失败", str(exc))

    def create_profile(self, profiles) -> None:
        name, accepted = QInputDialog.getText(self, "保存工作区", "工作区名称")
        if not accepted:
            return
        try:
            profiles.save(name)
            self.profile_choice.blockSignals(True)
            self.profile_choice.clear()
            for entry in profiles.names():
                self.profile_choice.addItem(entry, entry)
            select_data(self.profile_choice, profiles.active)
            self.profile_choice.blockSignals(False)
        except ValueError as exc:
            show_text(self, "无法保存工作区", str(exc))

    def delete_profile(self, profiles) -> None:
        names = [name for name in profiles.names() if name not in ("默认", profiles.active)]
        if not names:
            return
        name, accepted = QInputDialog.getItem(self, "删除工作区", "工作区", names, 0, False)
        if accepted:
            profiles.delete(name)
            index = self.profile_choice.findData(name)
            if index >= 0:
                self.profile_choice.removeItem(index)

    def _account(self) -> None:
        layout = self.page("交易环境")

        self.env_mode_badge = status_badge(
            "实盘" if self.service.environment == "live" else "模拟盘",
            "live" if self.service.environment == "live" else "demo",
        )
        env_card, env_box = surface_card(
            "当前运行环境",
            "切换 OKX 模拟盘或实盘执行目标；数据、仓位与策略实例保持严格隔离。",
            badge=self.env_mode_badge,
        )
        form = QFormLayout()
        form.setSpacing(SPACING_SM)
        self.environment = combo([("demo", "OKX 模拟盘"), ("live", "OKX 实盘")])
        select_data(self.environment, self.service.environment)
        form.addRow("当前环境", self.environment)
        self.account_status = QLabel()
        self.account_status.setObjectName("muted")
        self.account_status.setWordWrap(True)
        form.addRow("连接状态", self.account_status)
        self.service.updated.connect(
            lambda kind: self._sync_env_widgets() if kind == "environment" else None
        )
        env_box.addLayout(form)

        actions = QHBoxLayout()
        actions.setSpacing(SPACING_SM)
        actions.addWidget(button("刷新账户状态", self.service.refresh_account))
        actions.addStretch(1)
        actions.addWidget(button("切换环境并同步账户", lambda: self.run(self.save_account), True))
        env_box.addLayout(actions)
        layout.addWidget(env_card)

        # 远程配置 OKX 模拟盘 / 实盘密钥（加密存库并热重载）
        okx_badge = status_badge("加密存储 · 热生效", "positive")
        okx_card, okx_layout = surface_card(
            "OKX API 密钥配置",
            "密钥经 HTTPS 发送并在服务端加密保存，保存后立即热生效，无需 SSH 登录服务器或重启容器；留空字段保留原值。",
            badge=okx_badge,
        )

        okx_form = QFormLayout()
        okx_form.setSpacing(SPACING_SM)
        self.okx_cfg_env = combo([("demo", "OKX 模拟盘"), ("live", "OKX 实盘")])
        self.okx_cfg_env.currentIndexChanged.connect(lambda: self._render_okx_summary())
        self.okx_api_key = secret_edit("留空保留已保存的 API Key")
        self.okx_secret_key = secret_edit("留空保留已保存的 Secret Key")
        self.okx_passphrase = secret_edit("留空保留已保存的 Passphrase")
        self.okx_cfg_status = QLabel("尚未读取密钥状态")
        self.okx_cfg_status.setObjectName("muted")
        self.okx_cfg_status.setWordWrap(True)
        okx_form.addRow("目标环境", self.okx_cfg_env)
        okx_form.addRow("API Key", self.okx_api_key)
        okx_form.addRow("Secret Key", self.okx_secret_key)
        okx_form.addRow("Passphrase", self.okx_passphrase)
        okx_form.addRow("当前状态", self.okx_cfg_status)
        okx_layout.addLayout(okx_form)
        okx_layout.addWidget(divider())

        okx_actions = QHBoxLayout()
        okx_actions.setSpacing(SPACING_SM)
        okx_actions.addWidget(button("刷新状态", lambda: self.refresh_server_config(silent=False)))
        okx_actions.addWidget(button("测试 OKX 连通性", self.test_server_okx))
        okx_actions.addWidget(button("清除该环境密钥", self.clear_server_okx, variant="danger-outline"))
        okx_actions.addStretch(1)
        okx_actions.addWidget(button("保存密钥", self.save_server_okx, True))
        okx_layout.addLayout(okx_actions)
        layout.addWidget(okx_card)
        layout.addStretch(1)

    def _sync_env_widgets(self) -> None:
        select_data(self.environment, self.service.environment)
        is_live = self.service.environment == "live"
        set_badge_tone(self.env_mode_badge, "实盘" if is_live else "模拟盘", "live" if is_live else "demo")

    def save_account(self) -> None:
        self.service.change_account(self.environment.currentData())
        self.feedback.setText(f"已切换至 {self.service.environment_label}")

    def _selected_okx_env(self) -> Literal["demo", "live"]:
        return "live" if self.okx_cfg_env.currentData() == "live" else "demo"

    def _render_okx_summary(self) -> None:
        env = self._selected_okx_env()
        okx_map = self._server_config_cache.get("okx")
        info = okx_map.get(env) if isinstance(okx_map, dict) else None
        if not isinstance(info, dict):
            self.okx_cfg_status.setText("尚未读取云端密钥状态（请先启用云端后端并点击“刷新状态”）")
            return
        configured = bool(info.get("configured"))
        source_label = {"runtime": "云端远程配置", "env": "服务器 .env"}.get(str(info.get("source") or ""), "未配置")
        hint = str(info.get("api_key_hint") or "")
        if configured:
            self.okx_cfg_status.setText(
                f"已配置（来源：{source_label} · Key：{hint or '已设置'} · Secret/Passphrase 已保存）"
            )
        else:
            self.okx_cfg_status.setText(f"{env} 环境尚未配置完整三要素密钥")

    def save_server_okx(self) -> None:
        if not self.service.backend.configured:
            self.okx_cfg_status.setText("请先在“云端后端”启用并保存后端地址与 API Token")
            return
        env = self._selected_okx_env()
        self.okx_cfg_status.setText(f"正在加密保存 OKX {env} 密钥至云端…")

        def done(result, err):
            if err or not result:
                self.okx_cfg_status.setText(f"保存失败：{err}")
                return
            self.okx_api_key.clear()
            self.okx_secret_key.clear()
            self.okx_passphrase.clear()
            cfg = result.get("config")
            if isinstance(cfg, dict):
                self._apply_server_config(cfg)
            self.feedback.setText(f"云端 OKX {env} 密钥已保存并热生效")
            if env == self.service.environment:
                self.service.refresh_account()

        self.service.backend.update_server_okx(
            env,
            api_key=self.okx_api_key.text(),
            secret_key=self.okx_secret_key.text(),
            passphrase=self.okx_passphrase.text(),
            clear=False,
            callback=done,
        )

    def clear_server_okx(self) -> None:
        if not self.service.backend.configured:
            self.okx_cfg_status.setText("请先在“云端后端”启用并保存后端地址与 API Token")
            return
        env = self._selected_okx_env()
        self.okx_cfg_status.setText(f"正在清除云端 OKX {env} 密钥…")

        def done(result, err):
            if err or not result:
                self.okx_cfg_status.setText(f"清除失败：{err}")
                return
            self.okx_api_key.clear()
            self.okx_secret_key.clear()
            self.okx_passphrase.clear()
            cfg = result.get("config")
            if isinstance(cfg, dict):
                self._apply_server_config(cfg)
            self.feedback.setText(f"已清除云端 OKX {env} 密钥")
            if env == self.service.environment:
                self.service.refresh_account()

        self.service.backend.update_server_okx(env, clear=True, callback=done)

    def test_server_okx(self) -> None:
        if not self.service.backend.configured:
            self.okx_cfg_status.setText("请先在“云端后端”启用并保存后端地址与 API Token")
            return
        env = self._selected_okx_env()
        self.okx_cfg_status.setText(f"正在通过云端校验 OKX {env} 连通性…")

        def done(result, err):
            if err or not result:
                self.okx_cfg_status.setText(f"测试失败：{err}")
                return
            detail = str(result.get("detail") or ("连接成功" if result.get("ok") else "连接失败"))
            self.okx_cfg_status.setText(detail)
            self.feedback.setText(detail)

        self.service.backend.test_server_okx(env, done)

    def _backend(self) -> None:
        layout = self.page("服务器配置")
        cfg = self.service.backend_settings()

        conn_card, conn_layout = surface_card(
            "连接与认证",
            "配置自托管 FastAPI + TimescaleDB 后端服务地址与 API Token。",
        )
        form = QFormLayout()
        form.setSpacing(SPACING_SM)
        self.backend_enabled = QCheckBox("启用服务器后端")
        self.backend_enabled.setChecked(bool(cfg["enabled"]))
        self.backend_url = QLineEdit(str(cfg["url"] or DEFAULT_BACKEND_URL))
        self.backend_url.setPlaceholderText(DEFAULT_BACKEND_URL)
        self.backend_token = secret_edit("留空保留已保存的 API Token")
        self.backend_status = QLabel(
            "已启用后端服务" if self.service.backend.configured else "未启用（请在启用后填写地址与 Token）"
        )
        self.backend_status.setObjectName("muted")
        self.backend_status.setWordWrap(True)
        form.addRow("状态开关", self.backend_enabled)
        form.addRow("后端地址", self.backend_url)
        form.addRow("API Token", self.backend_token)
        form.addRow("连接状态", self.backend_status)
        conn_layout.addLayout(form)
        conn_layout.addWidget(divider())

        row = QHBoxLayout()
        row.setSpacing(SPACING_SM)
        row.addWidget(button("测试连接", self.test_backend))
        row.addWidget(button("刷新配置", lambda: self.refresh_server_config(silent=False)))
        row.addWidget(button("清除已保存 Token", self.clear_backend_token, variant="danger-outline"))
        row.addStretch(1)
        row.addWidget(button("保存配置", lambda: self.run(self.save_backend), True))
        conn_layout.addLayout(row)
        layout.addWidget(conn_card)

        # Telegram 远程告警配置
        tg_card, tg_layout = surface_card(
            "Telegram 实时告警推送",
            "成交回报与风控熔断事件通过 Telegram Bot 实时推送至手机端。",
            badge=status_badge("热生效", "info"),
        )
        tg_form = QFormLayout()
        tg_form.setSpacing(SPACING_SM)
        self.tg_enabled = QCheckBox("启用 Telegram 成交与风控告警推送")
        self.tg_bot_token = secret_edit("留空保留已保存的 Bot Token")
        self.tg_chat_id = QLineEdit()
        self.tg_chat_id.setPlaceholderText("留空保留已保存的 Chat ID")
        self.tg_status = QLabel("尚未读取 Telegram 状态")
        self.tg_status.setObjectName("muted")
        self.tg_status.setWordWrap(True)
        tg_form.addRow("告警开关", self.tg_enabled)
        tg_form.addRow("Bot Token", self.tg_bot_token)
        tg_form.addRow("Chat ID", self.tg_chat_id)
        tg_form.addRow("当前状态", self.tg_status)
        tg_layout.addLayout(tg_form)
        tg_layout.addWidget(divider())

        tg_actions = QHBoxLayout()
        tg_actions.setSpacing(SPACING_SM)
        tg_actions.addWidget(button("发送测试推送", self.test_server_telegram))
        tg_actions.addWidget(button("清除 Telegram 配置", self.clear_server_telegram, variant="danger-outline"))
        tg_actions.addStretch(1)
        tg_actions.addWidget(button("保存 Telegram 配置", self.save_server_telegram, True))
        tg_layout.addLayout(tg_actions)
        layout.addWidget(tg_card)

        # 采集与执行功能开关
        feat_card, feat_layout = surface_card(
            "采集与自动执行功能开关",
            "按需启用行情同步、衍生品情绪、盘口快照与策略自动执行引擎。",
            badge=status_badge("热生效", "info"),
        )
        feat_grid = QGridLayout()
        feat_grid.setSpacing(SPACING_SM)
        self.feat_sync = QCheckBox("7×24 K 线与资金费率采集")
        self.feat_deriv = QCheckBox("杠杆情绪与基差采集（OI / 多空比 / 主动买卖）")
        self.feat_spot = QCheckBox("对应现货 K 线采集")
        self.feat_orderbook = QCheckBox("每分钟盘口流动性快照采集")
        self.feat_execution = QCheckBox("自动策略执行引擎")
        for box in (self.feat_sync, self.feat_deriv, self.feat_spot, self.feat_orderbook, self.feat_execution):
            box.setChecked(True)
        feat_grid.addWidget(self.feat_sync, 0, 0)
        feat_grid.addWidget(self.feat_deriv, 0, 1)
        feat_grid.addWidget(self.feat_spot, 1, 0)
        feat_grid.addWidget(self.feat_orderbook, 1, 1)
        feat_grid.addWidget(self.feat_execution, 2, 0)
        feat_layout.addLayout(feat_grid)
        feat_layout.addWidget(divider())

        interval_row = QHBoxLayout()
        interval_row.setSpacing(SPACING_SM)
        self.feat_sync_interval = QSpinBox()
        self.feat_sync_interval.setRange(30, 3600)
        self.feat_sync_interval.setValue(300)
        self.feat_sync_interval.setSuffix(" 秒")
        self.feat_ob_interval = QSpinBox()
        self.feat_ob_interval.setRange(15, 600)
        self.feat_ob_interval.setValue(60)
        self.feat_ob_interval.setSuffix(" 秒")
        self.feat_exec_poll = QSpinBox()
        self.feat_exec_poll.setRange(5, 300)
        self.feat_exec_poll.setValue(15)
        self.feat_exec_poll.setSuffix(" 秒")
        interval_row.addWidget(QLabel("行情同步"))
        interval_row.addWidget(self.feat_sync_interval)
        interval_row.addWidget(QLabel("盘口快照"))
        interval_row.addWidget(self.feat_ob_interval)
        interval_row.addWidget(QLabel("执行轮询"))
        interval_row.addWidget(self.feat_exec_poll)
        interval_row.addStretch(1)
        interval_row.addWidget(button("保存功能开关", self.save_server_features, True))
        feat_layout.addLayout(interval_row)
        self.feat_status = QLabel("修改后点击“保存功能开关”，立即生效。")
        self.feat_status.setObjectName("muted")
        self.feat_status.setWordWrap(True)
        feat_layout.addWidget(self.feat_status)
        layout.addWidget(feat_card)

        # 服务器 7×24 采集币种管理
        watch_card, watch_layout = surface_card(
            "服务器 7×24 采集币种管理",
            "管理数据库持续同步 K 线与资金费率的永续合约列表。",
        )
        self.backend_watched_label = QLabel("当前监控列表：点击“刷新配置”查看")
        self.backend_watched_label.setObjectName("muted")
        self.backend_watched_label.setWordWrap(True)
        watch_layout.addWidget(self.backend_watched_label)
        watch_row = QHBoxLayout()
        watch_row.setSpacing(SPACING_SM)
        self.backend_symbol = QLineEdit()
        self.backend_symbol.setPlaceholderText("直接输入币种名称（如 PEPE、BTC），默认按 USDT 永续处理")
        watch_row.addWidget(QLabel("币种 / 合约"))
        watch_row.addWidget(self.backend_symbol, 1)
        watch_row.addWidget(button("添加到服务器", self.add_backend_symbol, primary=True))
        watch_row.addWidget(button("从服务器移除", self.remove_backend_symbol, variant="danger-outline"))
        watch_layout.addLayout(watch_row)
        layout.addWidget(watch_card)
        layout.addStretch(1)

    def save_backend(self) -> None:
        self.service.save_backend(
            enabled=self.backend_enabled.isChecked(),
            url=self.backend_url.text(),
            token=self.backend_token.text(),
        )
        self.backend_token.clear()
        self.backend_status.setText(
            "已保存云端配置 · 已启用" if self.service.backend.configured else "已保存云端配置 · 未启用"
        )
        self.feedback.setText("云端后端配置已保存")
        if self.service.backend.configured:
            self.refresh_server_config(silent=True)

    def clear_backend_token(self) -> None:
        self.service.save_backend(enabled=False, url=self.backend_url.text() or DEFAULT_BACKEND_URL, clear_token=True)
        self.backend_enabled.setChecked(False)
        self.backend_token.clear()
        self.backend_status.setText("已清除保存的 API Token 并停用云端后端")
        self.feedback.setText("已清除云端后端 API Token")

    def test_backend(self) -> None:
        try:
            url = normalize_backend_url(self.backend_url.text() or DEFAULT_BACKEND_URL)
        except ValueError as exc:
            self.backend_status.setText(str(exc))
            return
        token = self.backend_token.text().strip() or self.service.backend.token
        self.backend_status.setText("正在连接云端后端验证状态…")

        def health_done(info, err):
            if err or not info:
                self.backend_status.setText(f"无法连接后端：{err}")
                return
            db_info = info.get("database")
            ts_ver = db_info.get("timescaledb_version") if isinstance(db_info, dict) else None
            if not token:
                self.backend_status.setText(f"后端在线（TimescaleDB {ts_ver or 'OK'}），但尚未填写 API Token")
                return

            def status_done(detail, auth_err):
                if auth_err or not detail:
                    self.backend_status.setText(f"后端在线但 Token 校验失败：{auth_err}")
                    return
                sync_info = detail.get("sync")
                symbols = sync_info.get("watched_symbols", []) if isinstance(sync_info, dict) else []
                candles = detail.get("candle_coverage", [])
                self.backend_status.setText(
                    f"连接成功 · TimescaleDB {ts_ver or 'OK'} · 7×24 监控 {len(symbols)} 币种 · 已覆盖 {len(candles)} 组 K 线"
                )
                if self.service.backend.configured:
                    self.refresh_server_config(silent=True)

            self.service.backend.sync_status(status_done, url_override=url, token_override=token)

        self.service.backend.health(health_done, url_override=url)

    def _apply_server_config(self, cfg: dict[str, object]) -> None:
        self._server_config_cache = dict(cfg)
        self._render_okx_summary()

        tg = cfg.get("telegram")
        if isinstance(tg, dict):
            enabled = bool(tg.get("enabled"))
            configured = bool(tg.get("configured"))
            source_label = {"runtime": "云端远程配置", "env": "服务器 .env"}.get(str(tg.get("source") or ""), "未配置")
            chat_hint = str(tg.get("chat_id_hint") or "")
            self.tg_enabled.setChecked(enabled)
            if configured:
                state_text = "已开启推送" if enabled else "已配置但当前暂停推送"
                self.tg_status.setText(f"{state_text}（来源：{source_label} · Chat：{chat_hint or '已设置'}）")
            else:
                self.tg_status.setText("尚未配置 Telegram Bot Token 与 Chat ID")

        feats = cfg.get("features")
        if isinstance(feats, dict):
            self.feat_sync.setChecked(bool(feats.get("sync_enabled", True)))
            self.feat_deriv.setChecked(bool(feats.get("derivatives_enabled", True)))
            self.feat_spot.setChecked(bool(feats.get("spot_enabled", True)))
            self.feat_orderbook.setChecked(bool(feats.get("orderbook_enabled", True)))
            self.feat_execution.setChecked(bool(feats.get("execution_enabled", True)))
            for widget, key in (
                (self.feat_sync_interval, "sync_interval_seconds"),
                (self.feat_ob_interval, "orderbook_interval_seconds"),
                (self.feat_exec_poll, "execution_poll_seconds"),
            ):
                raw_val = feats.get(key)
                if isinstance(raw_val, int):
                    widget.setValue(raw_val)
            self.feat_status.setText("已与云端当前运行状态同步")

        watched = cfg.get("watched_symbols")
        if isinstance(watched, list):
            short = ", ".join(str(s).replace("-USDT-SWAP", "") for s in watched)
            self.backend_watched_label.setText(f"当前监控 {len(watched)} 个币种：{short or '无'}")

    def refresh_server_config(self, *, silent: bool = False) -> None:
        if not self.service.backend.configured:
            if not silent:
                self.feedback.setText("请先启用并保存云端后端地址与 API Token")
            return

        def done(result, err):
            if err or not result:
                if not silent:
                    self.feedback.setText(f"读取云端配置失败：{err}")
                return
            self._apply_server_config(result)
            if not silent:
                self.feedback.setText("已同步最新云端配置")

        self.service.backend.get_server_config(done)

    def save_server_telegram(self) -> None:
        if not self.service.backend.configured:
            self.tg_status.setText("请先启用并保存云端后端配置")
            return
        self.tg_status.setText("正在加密保存 Telegram 配置至云端…")

        def done(result, err):
            if err or not result:
                self.tg_status.setText(f"保存失败：{err}")
                return
            self.tg_bot_token.clear()
            self.tg_chat_id.clear()
            cfg = result.get("config")
            if isinstance(cfg, dict):
                self._apply_server_config(cfg)
            self.feedback.setText("云端 Telegram 配置已保存并热生效")

        self.service.backend.update_server_telegram(
            enabled=self.tg_enabled.isChecked(),
            bot_token=self.tg_bot_token.text(),
            chat_id=self.tg_chat_id.text(),
            clear=False,
            callback=done,
        )

    def clear_server_telegram(self) -> None:
        if not self.service.backend.configured:
            self.tg_status.setText("请先启用并保存云端后端配置")
            return
        self.tg_status.setText("正在清除云端 Telegram 配置…")

        def done(result, err):
            if err or not result:
                self.tg_status.setText(f"清除失败：{err}")
                return
            self.tg_bot_token.clear()
            self.tg_chat_id.clear()
            cfg = result.get("config")
            if isinstance(cfg, dict):
                self._apply_server_config(cfg)
            self.feedback.setText("已清除云端 Telegram 配置")

        self.service.backend.update_server_telegram(clear=True, callback=done)

    def test_server_telegram(self) -> None:
        if not self.service.backend.configured:
            self.tg_status.setText("请先启用并保存云端后端配置")
            return
        self.tg_status.setText("正在通过云端发送测试消息至 Telegram…")

        def done(result, err):
            if err or not result:
                self.tg_status.setText(f"发送失败：{err}")
                return
            detail = str(result.get("detail") or ("测试推送已发送" if result.get("ok") else "发送失败"))
            self.tg_status.setText(detail)
            self.feedback.setText(detail)

        self.service.backend.test_server_telegram(done)

    def save_server_features(self) -> None:
        if not self.service.backend.configured:
            self.feat_status.setText("请先启用并保存云端后端配置")
            return
        self.feat_status.setText("正在应用云端功能开关…")
        patch: dict[str, object] = {
            "sync_enabled": self.feat_sync.isChecked(),
            "derivatives_enabled": self.feat_deriv.isChecked(),
            "spot_enabled": self.feat_spot.isChecked(),
            "orderbook_enabled": self.feat_orderbook.isChecked(),
            "execution_enabled": self.feat_execution.isChecked(),
            "sync_interval_seconds": self.feat_sync_interval.value(),
            "orderbook_interval_seconds": self.feat_ob_interval.value(),
            "execution_poll_seconds": self.feat_exec_poll.value(),
        }

        def done(result, err):
            if err or not result:
                self.feat_status.setText(f"保存失败：{err}")
                return
            cfg = result.get("config")
            if isinstance(cfg, dict):
                self._apply_server_config(cfg)
            self.feat_status.setText("云端功能开关已保存并立即热生效")
            self.feedback.setText("云端功能开关已保存并热生效")

        self.service.backend.update_server_features(patch, done)

    def add_backend_symbol(self) -> None:
        if not self.service.backend.configured:
            self.backend_status.setText("请先启用并保存有效的云端后端配置后再添加币种")
            return
        try:
            inst = instrument_id(self.backend_symbol.text())
        except ValueError as exc:
            self.backend_status.setText(str(exc))
            return
        self.backend_status.setText(f"正在将 {inst} 添加到服务器 7×24 采集…")

        def done(symbols, err):
            if err or symbols is None:
                self.backend_status.setText(f"添加失败：{err}")
                return
            self.backend_symbol.clear()
            short = ", ".join(s.replace("-USDT-SWAP", "") for s in symbols)
            self.backend_watched_label.setText(f"当前监控 {len(symbols)} 个币种：{short or '无'}")
            self.backend_status.setText(f"已添加 {inst}，服务器已触发后台回补。")

        self.service.backend.add_watched_symbol(inst, done)

    def remove_backend_symbol(self) -> None:
        if not self.service.backend.configured:
            self.backend_status.setText("请先启用并保存有效的云端后端配置后再移除币种")
            return
        try:
            inst = instrument_id(self.backend_symbol.text())
        except ValueError as exc:
            self.backend_status.setText(str(exc))
            return
        self.backend_status.setText(f"正在从服务器移除 {inst}…")

        def done(symbols, err):
            if err or symbols is None:
                self.backend_status.setText(f"移除失败：{err}")
                return
            self.backend_symbol.clear()
            short = ", ".join(s.replace("-USDT-SWAP", "") for s in symbols)
            self.backend_watched_label.setText(f"当前监控 {len(symbols)} 个币种：{short or '无'}")
            self.backend_status.setText(f"已从服务器移除 {inst}。")

        self.service.backend.remove_watched_symbol(inst, done)

    def _providers(self) -> None:
        layout = self.page("AI 服务")

        provider_card, provider_box = surface_card(
            "模型服务配置",
            "API 密钥仅保存在本地 Windows 凭据管理器中，不写入配置文件或日志。",
        )
        select_row = QFormLayout()
        select_row.setSpacing(SPACING_SM)
        self.providers = combo([])
        self.providers.currentIndexChanged.connect(self.load_provider)
        select_row.addRow("已保存服务", self.providers)
        provider_box.addLayout(select_row)
        provider_box.addWidget(divider())

        form = QFormLayout()
        form.setSpacing(SPACING_SM)
        self.provider_name = QLineEdit()
        self.protocol = combo([("responses", "OpenAI Responses"), ("messages", "Anthropic Messages"), ("chat", "OpenAI Chat Completions")])
        self.base_url = QLineEdit()
        self.base_url.setPlaceholderText("https://服务地址/v1")
        self.model = QLineEdit()
        self.model.setPlaceholderText("填写服务实际支持的模型名称")
        self.chat_model = QLineEdit()
        self.chat_model.setPlaceholderText("留空使用上方模型")
        self.context_window = QSpinBox()
        self.context_window.setRange(4096, 2000000)
        self.context_window.setValue(32768)
        self.output_tokens = QSpinBox()
        self.output_tokens.setRange(256, 32767)
        self.output_tokens.setValue(4096)
        self.context_window.valueChanged.connect(lambda value: self.output_tokens.setMaximum(min(32767, value - 1)))
        self.stream_output = QCheckBox("流式输出")
        self.stream_output.setChecked(True)
        self.tool_calling = QCheckBox("允许工具调用")
        self.tool_calling.setChecked(True)
        self.allow_account = QCheckBox("允许读取账户与仓位（发送给此 AI 服务）")
        self.allow_history = QCheckBox("允许读取交易历史与复盘（发送给此 AI 服务）")
        self.ai_key = secret_edit()
        for title, widget in (
            ("名称", self.provider_name),
            ("协议", self.protocol),
            ("接口地址", self.base_url),
            ("模型", self.model),
            ("API Key", self.ai_key),
            ("默认聊天模型", self.chat_model),
            ("上下文窗口（token）", self.context_window),
            ("最大输出（token）", self.output_tokens),
            ("", self.stream_output),
            ("", self.tool_calling),
            ("", self.allow_account),
            ("", self.allow_history),
        ):
            form.addRow(title, widget)
        provider_box.addLayout(form)

        self.chat_advanced_button = button("Chat Completions 高级兼容设置", lambda: None)
        self.chat_advanced_button.setCheckable(True)
        self.chat_advanced = QWidget()
        advanced = QFormLayout(self.chat_advanced)
        advanced.setSpacing(SPACING_SM)
        self.chat_token_field = combo([
            ("max_tokens", "max_tokens（默认兼容模式）"),
            ("max_completion_tokens", "max_completion_tokens"),
            ("omit", "不发送 token 上限"),
        ])
        self.stream_usage = QCheckBox("请求流式 token 用量（stream_options）")
        self.stream_usage.setChecked(True)
        advanced.addRow("Token 上限参数", self.chat_token_field)
        advanced.addRow("", self.stream_usage)
        self.chat_advanced.hide()
        self.chat_advanced_button.toggled.connect(self.chat_advanced.setVisible)
        self.protocol.currentIndexChanged.connect(self.update_chat_options)
        provider_box.addWidget(self.chat_advanced_button)
        provider_box.addWidget(self.chat_advanced)
        self.update_chat_options()
        provider_box.addWidget(divider())

        buttons = QHBoxLayout()
        buttons.setSpacing(SPACING_SM)
        buttons.addWidget(button("新建服务", self.new_provider))
        buttons.addStretch(1)
        buttons.addWidget(button("保存服务", lambda: self.run(self.save_provider), True))
        provider_box.addLayout(buttons)
        layout.addWidget(provider_card)

        default_card, default_box = surface_card(
            "默认聊天服务",
            "新建 AI 对话会话时默认选用的模型服务。",
        )
        self.default_chat = combo([])
        mapping_form = QFormLayout()
        mapping_form.setSpacing(SPACING_SM)
        mapping_form.addRow("默认聊天服务", self.default_chat)
        default_box.addLayout(mapping_form)
        def_actions = QHBoxLayout()
        def_actions.addStretch(1)
        def_actions.addWidget(button("保存默认聊天服务", self.save_default_chat, True))
        default_box.addLayout(def_actions)
        layout.addWidget(default_card)
        layout.addStretch(1)

    def update_chat_options(self) -> None:
        is_chat = self.protocol.currentData() == "chat"
        self.chat_advanced_button.setEnabled(is_chat)
        self.chat_advanced_button.setVisible(is_chat)
        if not is_chat:
            self.chat_advanced.setVisible(False)
            self.chat_advanced_button.setChecked(False)

    def new_provider(self) -> None:
        self.provider_id = None
        for edit in (self.provider_name, self.base_url, self.model, self.chat_model, self.ai_key):
            edit.clear()
        self.context_window.setValue(32768)
        self.output_tokens.setValue(4096)
        self.stream_output.setChecked(True)
        self.tool_calling.setChecked(True)
        self.allow_account.setChecked(False)
        self.allow_history.setChecked(False)
        select_data(self.chat_token_field, "max_tokens")
        self.stream_usage.setChecked(True)
        self.chat_advanced_button.setChecked(False)

    def load_provider(self) -> None:
        if self.service.closed:
            return
        key = self.providers.currentData()
        row = self.service.store.get("ai_service", key) if key else None
        if not isinstance(row, dict):
            return
        self.provider_id = str(key)
        self.provider_name.setText(str(row.get("name") or ""))
        select_data(self.protocol, row.get("protocol", "chat"))
        self.base_url.setText(str(row.get("base_url") or ""))
        self.model.setText(str(row.get("model") or ""))
        self.chat_model.setText(str(row.get("chat_model") or ""))
        self.context_window.setValue(int(row.get("context_window") or 32768))
        self.output_tokens.setValue(int(row.get("max_output_tokens") or 4096))
        self.stream_output.setChecked(bool(row.get("stream", True)))
        self.tool_calling.setChecked(bool(row.get("tools", True)))
        self.allow_account.setChecked(bool(row.get("allow_account", False)))
        self.allow_history.setChecked(bool(row.get("allow_history", False)))
        select_data(self.chat_token_field, row.get("chat_token_field", "max_tokens"))
        self.stream_usage.setChecked(bool(row.get("stream_usage", True)))
        self.ai_key.clear()

    def save_provider(self) -> None:
        key = self.provider_id or ("ai_" + uuid.uuid4().hex[:8])
        raw: dict[str, object] = {
            "id": key,
            "name": self.provider_name.text().strip(),
            "protocol": self.protocol.currentData(),
            "base_url": self.base_url.text().strip(),
            "model": self.model.text().strip(),
            "chat_model": self.chat_model.text().strip(),
            "context_window": self.context_window.value(),
            "max_output_tokens": self.output_tokens.value(),
            "stream": self.stream_output.isChecked(),
            "tools": self.tool_calling.isChecked(),
            "allow_account": self.allow_account.isChecked(),
            "allow_history": self.allow_history.isChecked(),
            "chat_token_field": self.chat_token_field.currentData(),
            "stream_usage": self.stream_usage.isChecked(),
        }
        parsed = ProviderConfig.from_record(raw)
        api_key = self.ai_key.text().strip()
        if api_key:
            self.service.vault.write("ai/" + key, {"key": api_key})
        self.service.store.put("ai_service", key, raw)
        self.provider_id = parsed.id
        self.ai_key.clear()
        self.reload_providers()
        select_data(self.providers, key)
        self.service.updated.emit("ai_settings")
        self.feedback.setText(f"AI 服务「{parsed.name}」已保存")

    def save_default_chat(self) -> None:
        self.service.settings["chat_service"] = str(self.default_chat.currentData() or "")
        self.service.save_settings()
        self.service.updated.emit("ai_settings")
        self.feedback.setText("已保存默认聊天服务")

    def refresh_status(self) -> None:
        self.update_status()

    def reload_providers(self) -> None:
        old = self.provider_id
        self.providers.blockSignals(True)
        self.providers.clear()
        for key, row in self.service.store.list("ai_service"):
            self.providers.addItem(str(row.get("name") or key), key)
        select_data(self.providers, old)
        self.providers.blockSignals(False)
        self.load_provider()
        self.default_chat.clear()
        self.default_chat.addItem("自动选择最近配置的服务", "")
        for key, row in self.service.store.list("ai_service"):
            self.default_chat.addItem(str(row.get("name") or key), key)
        select_data(self.default_chat, self.service.settings.get("chat_service", ""))

    def update_status(self) -> None:
        if not self.service.backend.configured:
            self.account_status.setText("尚未启用服务器后端，请先前往「服务器配置」填写服务地址与 Token。")
            return
        self.account_status.setText(
            self.service.account_error or f"已连接 · 持仓模式：{self.service.account.get('posMode', '—')}"
        )

    def reload(self) -> None:
        self.reload_providers()
        self.update_status()

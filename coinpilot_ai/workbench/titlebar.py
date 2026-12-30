"""工作台标题栏：页面导航、窗口操作及 Windows 原生拖动／缩放。"""
from coinpilot_ai.ui.qt import require
import sys

from PyQt6.QtCore import QEvent, QPoint, QSize, Qt
from PyQt6.QtWidgets import (QAbstractButton, QApplication, QButtonGroup, QDockWidget, QFrame, QHBoxLayout,
                            QLabel, QMenu, QToolButton, QWidget)

from coinpilot_ai.trading.models import account_balance_metrics
from coinpilot_ai.ui.common import divider, set_badge_tone, status_badge
from coinpilot_ai.ui.icons import application_icon, icon
from coinpilot_ai.ui.theme import SPACING_XS, SPACING_SM, SPACING_MD, color, _rgba
from coinpilot_ai.ui.typography import font


class WorkbenchTitleBar(QWidget):
    HEIGHT = 50

    def __init__(self, owner, pages):
        super().__init__(owner)
        self.owner, self.pages = owner, pages
        self._native_handle = None
        self.setObjectName('workbenchTitleBar')
        self.setFixedHeight(self.HEIGHT)
        row = QHBoxLayout(self)
        row.setContentsMargins(SPACING_MD, 0, SPACING_SM, 0)
        row.setSpacing(SPACING_SM)

        self.logo = QLabel()
        self.logo.setFixedSize(24, 24)
        self.logo.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(self.logo)

        self.brand = QLabel('币航')
        self.brand.setFont(font(15, bold=True))
        self.brand.setObjectName('brandTitle')
        self.brand.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(self.brand)

        nav_sep = divider(Qt.Orientation.Vertical)
        nav_sep.setFixedHeight(20)
        row.addWidget(nav_sep)

        self.nav_cluster = QFrame()
        self.nav_cluster.setObjectName('titleNavCluster')
        self.nav_cluster.setFixedHeight(34)
        nav_row = QHBoxLayout(self.nav_cluster)
        nav_row.setContentsMargins(2, 2, 2, 2)
        nav_row.setSpacing(2)

        self.view_button = QToolButton()
        self.view_button.setText('视图')
        self.view_button.setAccessibleName('视图')
        self.view_button.setProperty('navItem', True)
        self.view_button.setFixedHeight(28)
        self.view_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.view_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.view_menu = QMenu(self)
        self.view_button.setMenu(self.view_menu)
        self.view_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)

        self.group = QButtonGroup(self)
        self.navigation = []
        for index, text in enumerate(('工作台', '量化', '复盘', '设置')):
            btn = QToolButton()
            btn.setText(text)
            btn.setAccessibleName(text)
            btn.setCheckable(True)
            btn.setProperty('navItem', True)
            btn.setFixedHeight(28)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.group.addButton(btn, index)
            nav_row.addWidget(btn)
            self.navigation.append(btn)
            if index == 2:
                nav_row.addWidget(self.view_button)
        row.addWidget(self.nav_cluster, 0, Qt.AlignmentFlag.AlignVCenter)

        self.group.idClicked.connect(pages.setCurrentIndex)
        pages.currentChanged.connect(self.sync_page)
        self.sync_page(pages.currentIndex())

        row.addStretch(1)
        self.balance_badge = QToolButton()
        self.balance_badge.setObjectName('titleBalanceBadge')
        self.balance_badge.setText('总余额 —')
        self.balance_badge.setAccessibleName('交易账户总余额（点击查看历史变化）')
        self.balance_badge.setFont(font(12, bold=True, latin=True))
        self.balance_badge.setFixedHeight(28)
        self.balance_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.balance_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.balance_badge.setToolTip('等待同步交易账户余额…\n点击查看资金历史变化')
        self.balance_badge.clicked.connect(self._open_balance_history)
        row.addWidget(self.balance_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.caption = status_badge(owner.windowTitle() or 'CoinPilot AI', 'neutral')
        self.caption.setFixedHeight(28)
        self.caption.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(self.caption, 0, Qt.AlignmentFlag.AlignVCenter)
        owner.windowTitleChanged.connect(self._sync_caption)

        self.kill_switch_button = QToolButton()
        self.kill_switch_button.setCheckable(True)
        self.kill_switch_button.setText('急停')
        self.kill_switch_button.setAccessibleName('全局一键急停')
        self.kill_switch_button.setToolTip('一键阻断所有自动策略、AI 执行与手工新开仓')
        self.kill_switch_button.setFixedHeight(28)
        self.kill_switch_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.kill_switch_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.kill_switch_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.kill_switch_button.setIconSize(QSize(14, 14))
        self.kill_switch_button.clicked.connect(self._toggle_kill_switch)
        row.addWidget(self.kill_switch_button, 0, Qt.AlignmentFlag.AlignVCenter)

        win_sep = divider(Qt.Orientation.Vertical)
        win_sep.setFixedHeight(18)
        row.addWidget(win_sep, 0, Qt.AlignmentFlag.AlignVCenter)

        win_row = QHBoxLayout()
        win_row.setContentsMargins(0, 0, 0, 0)
        win_row.setSpacing(2)
        self.minimize_button = self.window_button('最小化', owner.showMinimized)
        self.maximize_button = self.window_button('最大化', self.toggle_maximized)
        self.close_button = self.window_button('关闭（后台继续运行）', owner.close)
        self.close_button.setObjectName('windowClose')
        for btn in (self.minimize_button, self.maximize_button, self.close_button):
            win_row.addWidget(btn)
        row.addLayout(win_row)
        owner.installEventFilter(self)
        self.apply_theme()

    def _sync_caption(self, title: str) -> None:
        service = getattr(self.owner, 'service', None)
        env = getattr(service, 'environment', None)
        tone = 'live' if env == 'live' else 'demo' if env == 'demo' else 'neutral'
        set_badge_tone(self.caption, title or 'CoinPilot AI', tone)

    def _open_balance_history(self) -> None:
        opener = getattr(self.owner, 'open_balance_history', None)
        if callable(opener):
            opener()

    def sync_balance(self) -> None:
        service = getattr(self.owner, 'service', None)
        if service is None:
            self.balance_badge.setText('总余额 —')
            self.balance_badge.setToolTip('等待同步交易账户余额…\n点击查看资金历史变化')
            return
        balance = getattr(service, 'balance', None)
        total_eq, avail_eq, upl = account_balance_metrics(balance) if isinstance(balance, dict) else (None, None, None)
        if total_eq is None:
            self.balance_badge.setText('总余额 —')
            err = str(getattr(service, 'account_error', '') or '')
            self.balance_badge.setToolTip((err or '等待同步交易账户余额…') + '\n点击查看资金历史变化')
            return
        self.balance_badge.setText(f'总余额 {total_eq:,.2f} U')
        lines = [f'{getattr(service, "environment_label", "账户")} · 交易账户总余额：{total_eq:,.2f} U']
        if avail_eq is not None:
            lines.append(f'可用余额：{avail_eq:,.2f} U')
        if upl is not None:
            sign = '+' if upl > 0 else ''
            lines.append(f'未实现盈亏：{sign}{upl:,.2f} U')
        positions = getattr(service, 'positions', None)
        if isinstance(positions, list):
            lines.append(f'当前持仓：{len(positions)} 项')
        err = str(getattr(service, 'account_error', '') or '')
        if err:
            lines.append(f'提示：{err}')
        lines.append('点击查看资金历史变化')
        self.balance_badge.setToolTip('\n'.join(lines))

    def bind_workspace(self, workspace):
        self.view_menu.addActions(list(workspace.actions.values()))
        self.view_menu.addSeparator()
        self.view_menu.addAction('工作区设置…', lambda: self.owner.open_settings('工作区布局'))

    def window_button(self, text, callback):
        btn = QToolButton()
        btn.setFixedSize(34, 28)
        btn.setProperty('windowControl', True)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setIconSize(QSize(15, 15))
        btn.setAccessibleName(text)
        btn.setToolTip(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(callback)
        return btn

    def sync_page(self, index):
        if 0 <= index < len(self.navigation):
            self.navigation[index].setChecked(True)

    def sync_controls(self):
        maximized = self.owner.isMaximized()
        self.minimize_button.setIcon(icon('window-minimize'))
        self.maximize_button.setIcon(icon('window-restore' if maximized else 'window-maximize'))
        self.maximize_button.setToolTip('还原' if maximized else '最大化')
        self.maximize_button.setAccessibleName(self.maximize_button.toolTip())
        self.close_button.setIcon(icon('window-close'))

    def apply_theme(self):
        accent_subtle = _rgba(color("accent"), 0.18)
        accent_border = _rgba(color("accent"), 0.42)
        self.setStyleSheet(
            f'QWidget#workbenchTitleBar {{background:{color("surface")}; border-bottom:1px solid {color("border")};}}'
            f'QFrame#titleNavCluster {{background:{color("background")}; border:1px solid {color("border")}; border-radius:8px;}}'
            f'QToolButton[navItem="true"] {{border:1px solid transparent; border-radius:6px; padding:0 14px; background:transparent; color:{color("text_muted")}; font-size:13px; font-weight:500;}}'
            f'QToolButton[navItem="true"]:hover {{background:{color("surface_hover")}; color:{color("text")};}}'
            f'QToolButton[navItem="true"]:checked {{background:{accent_subtle}; border-color:{accent_border}; color:{color("text")}; font-weight:600;}}'
            'QToolButton::menu-indicator {width:0;}'
            f'QToolButton[windowControl="true"] {{padding:0; border:none; border-radius:6px; background:transparent;}}'
            f'QToolButton[windowControl="true"]:hover {{background:{color("surface_hover")};}}'
            f'QToolButton[windowControl="true"]:pressed {{background:{color("surface_selected")};}}'
            f'QLabel#brandTitle {{color:{color("text")}; font-size:15px; font-weight:600; letter-spacing:0.3px;}}'
            f'QToolButton#titleBalanceBadge {{background:{color("surface_raised")}; border:1px solid {color("border")}; border-radius:10px; padding:0 11px; color:{color("text")}; font-size:12px; font-weight:600;}}'
            f'QToolButton#titleBalanceBadge:hover {{background:{color("surface_hover")}; border-color:{accent_border};}}'
            f'QToolButton#titleBalanceBadge:pressed {{background:{accent_subtle};}}'
            f'QToolButton#windowClose:hover {{background:{color("negative")};}}'
            f'QToolButton#windowClose:pressed {{background:{color("warning")};}}'
        )
        self.logo.setPixmap(application_icon().pixmap(QSize(24, 24), self.devicePixelRatioF()))
        self._sync_caption(self.owner.windowTitle())
        self.sync_balance()
        self.sync_controls()
        self.sync_kill_switch()

    def _toggle_kill_switch(self):
        service = getattr(self.owner, 'service', None)
        if service is None:
            return
        active = self.kill_switch_button.isChecked()
        service.set_kill_switch(active, '标题栏一键急停' if active else '')
        self.sync_kill_switch()

    def sync_kill_switch(self):
        service = getattr(self.owner, 'service', None)
        active = bool(service is not None and getattr(service, 'kill_switch_active', False))
        self.kill_switch_button.blockSignals(True)
        self.kill_switch_button.setChecked(active)
        self.kill_switch_button.setText('已急停' if active else '急停')
        self.kill_switch_button.blockSignals(False)
        danger_subtle = _rgba(color("negative"), 0.14)
        danger_border = _rgba(color("negative"), 0.45)
        if active:
            self.kill_switch_button.setIcon(icon('stop', '#FFFFFF'))
            self.kill_switch_button.setStyleSheet(
                f'QToolButton {{background:{color("negative")}; color:#FFFFFF; border:1px solid {color("negative")}; border-radius:6px; padding:0 12px; font-weight:700;}}'
            )
        else:
            self.kill_switch_button.setIcon(icon('stop', '@negative'))
            self.kill_switch_button.setStyleSheet(
                f'QToolButton {{background:{danger_subtle}; border:1px solid {danger_border}; color:{color("negative")}; border-radius:6px; padding:0 12px; font-weight:600;}}'
                f'QToolButton:hover {{background:{color("negative")}; color:#FFFFFF; border-color:{color("negative")};}}'
            )

    def toggle_maximized(self):
        if self.owner.isMaximized():
            self.owner.showNormal()
        else:
            self.owner.showMaximized()

    def is_drag_region(self, point):
        if not self.rect().contains(point):
            return False
        child = self.childAt(point)
        while child is not None and child is not self:
            if isinstance(child, QAbstractButton):
                return False
            child = child.parentWidget()
        return True

    def mousePressEvent(self, a0):
        event = require(a0)
        if event.button() == Qt.MouseButton.LeftButton and self.is_drag_region(event.position().toPoint()):
            if self.owner.windowHandle():
                self.owner.windowHandle().startSystemMove()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, a0):
        event = require(a0)
        if event.button() == Qt.MouseButton.LeftButton and self.is_drag_region(event.position().toPoint()):
            self.toggle_maximized()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def eventFilter(self, a0, a1):
        watched = a0
        event = require(a1)
        if watched is self.owner:
            if event.type() == QEvent.Type.WindowStateChange:
                self.sync_controls()
            elif event.type() == QEvent.Type.DevicePixelRatioChange:
                self.apply_theme()
        return super().eventFilter(watched, event)

    def setup_native_frame(self):
        if sys.platform != 'win32' or QApplication.platformName() != 'windows':
            return
        import ctypes
        handle = int(self.owner.winId())
        if self._native_handle == handle:
            return
        self._native_handle = handle
        user32 = ctypes.windll.user32
        hwnd = ctypes.c_void_p(handle)
        # 保留系统调整大小、任务栏操作及边缘停靠能力；客户区绘制自己的标题栏。
        style = user32.GetWindowLongW(hwnd, -16)
        user32.SetWindowLongW(hwnd, -16, style | 0x00040000 | 0x00020000 | 0x00010000 | 0x00080000)
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0020 | 0x0001 | 0x0002 | 0x0004 | 0x0010)

    def native_event(self, message):
        if sys.platform != 'win32' or QApplication.platformName() != 'windows':
            return None
        import ctypes
        from ctypes import wintypes
        msg = wintypes.MSG.from_address(int(message))
        user32 = ctypes.windll.user32
        hwnd = ctypes.c_void_p(msg.hWnd)
        if msg.message == 0x0083 and msg.wParam:  # WM_NCCALCSIZE
            if user32.IsZoomed(hwnd):
                class MonitorInfo(ctypes.Structure):
                    _fields_ = [('size', wintypes.DWORD), ('monitor', wintypes.RECT),
                                ('work', wintypes.RECT), ('flags', wintypes.DWORD)]
                user32.MonitorFromWindow.restype = wintypes.HANDLE
                monitor = user32.MonitorFromWindow(hwnd, 2)
                info = MonitorInfo()
                info.size = ctypes.sizeof(info)
                if user32.GetMonitorInfoW(ctypes.c_void_p(monitor), ctypes.byref(info)):
                    rect = wintypes.RECT.from_address(msg.lParam)
                    rect.left, rect.top, rect.right, rect.bottom = (
                        info.work.left, info.work.top, info.work.right, info.work.bottom)
            return True, 0
        if msg.message == 0x0084:  # WM_NCHITTEST，坐标为屏幕物理像素（含负坐标）。
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None
            x = ctypes.c_short(msg.lParam & 0xffff).value - rect.left
            y = ctypes.c_short((msg.lParam >> 16) & 0xffff).value - rect.top
            dpr = self.owner.devicePixelRatioF()
            width, height = rect.right - rect.left, rect.bottom - rect.top
            if not self.owner.isMaximized() and not self.owner.isFullScreen():
                border = round(6 * dpr)
                left, right = x < border, x >= width - border
                top, bottom = y < border, y >= height - border
                edge = (13 if left else 14 if right else 12) if top else (
                    (16 if left else 17 if right else 15) if bottom else (10 if left else 11 if right else 0))
                if edge:
                    return True, edge
            point = self.mapFrom(self.owner, QPoint(round(x / dpr), round(y / dpr)))
            return True, 2 if self.is_drag_region(point) else 1  # HTCAPTION / HTCLIENT
        return None


class DockTitleBar(QWidget):
    """固定逻辑尺寸的面板操作区；空白处事件交回 Qt 处理拖动和双击。"""

    def __init__(self, dock):
        super().__init__(dock)
        self.setObjectName('dockTitleBar')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setFixedHeight(32)
        row = QHBoxLayout(self)
        # 固定高度标题栏中的按钮垂直居中，不额外堆叠上下内边距。
        row.setContentsMargins(10, 0, SPACING_XS, 0)
        row.setSpacing(SPACING_XS)
        label = QLabel(dock.windowTitle())
        label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        dock.windowTitleChanged.connect(label.setText)
        row.addWidget(label, 1)
        self.float_button = QToolButton(self)
        self.close_button = QToolButton(self)
        for button, name in ((self.float_button, 'window-restore'), (self.close_button, 'window-close')):
            button.setFixedSize(24, 24)
            button.setIconSize(QSize(16, 16))
            button.setIcon(icon(name))
            row.addWidget(button)
        self.close_button.setToolTip('关闭面板')
        self.close_button.setAccessibleName('关闭面板')
        self.close_button.clicked.connect(dock.close)
        self.float_button.clicked.connect(lambda: dock.setFloating(not dock.isFloating()))
        dock.topLevelChanged.connect(self.sync_controls)
        dock.featuresChanged.connect(self.sync_controls)
        self.sync_controls()

    def sync_controls(self, *_):
        dock = self.parentWidget()
        if not isinstance(dock, QDockWidget):
            return
        features = dock.features()
        self.close_button.setVisible(bool(features & QDockWidget.DockWidgetFeature.DockWidgetClosable))
        self.float_button.setVisible(bool(features & QDockWidget.DockWidgetFeature.DockWidgetFloatable))
        text = '停靠面板' if dock.isFloating() else '浮动面板'
        self.float_button.setToolTip(text)
        self.float_button.setAccessibleName(text)

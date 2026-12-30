"""桌面工作台主窗口。关闭仅隐藏，后台服务由应用持有。"""
import time

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QTabWidget, QVBoxLayout, QWidget

from coinpilot_ai.charts.multi import MultiChart
from coinpilot_ai.charts.panel import ChartPanel, SavedSplitter
from coinpilot_ai.review.page import ReviewPage
from coinpilot_ai.trading.models import OrderDraft, account_balance_metrics
from coinpilot_ai.trading.panel import RiskDialog, TradeController
from coinpilot_ai.ui.common import button
from coinpilot_ai.ui.icons import icon
from coinpilot_ai.ui.qt import require
from coinpilot_ai.ui.theme import SPACING_SM, SPACING_XS, events, style_sheet
from coinpilot_ai.workbench.settings import SettingsPage
from .ai_chat import AiChatPanel
from .ai_context import WorkbenchAiContext
from .balance_history_dialog import BalanceHistoryDialog
from .profiles import WorkspaceProfiles
from .quant_panel import QuantConsolePage
from .titlebar import WorkbenchTitleBar
from .watchlist import WatchlistDelegate
from .workspace import WorkspaceLayout


class Workbench(QMainWindow):
    events_seen = pyqtSignal()

    def __init__(self, service, open_legacy=None, parent=None, *, settings_owner=None, updater=None):
        super().__init__(parent)
        self.service = service
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)
        area = require(self.screen()).availableGeometry()
        self.resize(min(1440, area.width()), min(900, area.height()))
        self.setMinimumSize(min(1000, area.width()), min(650, area.height()))
        self.setStyleSheet(style_sheet())
        self.exiting = False

        root_widget = QWidget()
        root_widget.setObjectName("workbenchRoot")
        root = QVBoxLayout(root_widget)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.pages = QTabWidget()
        self.pages.setObjectName("navigation")
        self.pages.setIconSize(QSize(18, 18))
        require(self.pages.tabBar()).hide()
        self.pages.currentChanged.connect(self.page_changed)
        self.title_bar = WorkbenchTitleBar(self, self.pages)
        root.addWidget(self.title_bar)

        body = QVBoxLayout()
        body.setContentsMargins(SPACING_SM, SPACING_SM, SPACING_SM, SPACING_SM)
        body.setSpacing(SPACING_SM)
        body.addWidget(self.pages, 1)
        root.addLayout(body, 1)

        self.trade = TradeController(service, self)
        self.chart = ChartPanel(service, trading=True)
        market = self.make_market()
        self.ai_context = WorkbenchAiContext(service, self.multi_chart, self)
        self.ai_chat = AiChatPanel(service, self.ai_context.capture, chart_provider=self.ai_context.panel)
        self.ai_chat.draft_ready.connect(self.load_ai_draft)
        self.make_information()

        self.workspace = WorkspaceLayout(
            self,
            service,
            {
                "ai": ("AI", self.ai_chat),
                "market": ("盘面", market),
                "info": ("账户与交易信息", self.trade.bottom),
                "order": ("委托下单", self.trade.sidebar),
            },
        )
        self.workspace.profiles = WorkspaceProfiles(service, self.workspace, self.multi_chart)
        self.title_bar.bind_workspace(self.workspace)

        self.pages.addTab(self.workspace.host, icon("trade"), "工作台")
        self.quant_console = QuantConsolePage(self.service, self)
        self.pages.addTab(self.quant_console, icon("trade"), "量化")

        self.chart.maximize_requested.connect(self.workspace.maximize)
        self.chart.bottom_requested.connect(lambda: self.workspace.toggle("info"))
        self.chart.sidebar_requested.connect(lambda: self.monitor_sidebar.setVisible(self.monitor_sidebar.isHidden()))
        self.trade.form_requested.connect(self.show_order_form)
        self.chart.canvas.order_requested.connect(self.chart_order)
        self.chart.canvas.risk_requested.connect(self.chart_risk)
        self.multi_chart.risk_requested.connect(self.chart_risk)
        self.multi_chart.order_requested.connect(self.chart_order)
        for dock in self.workspace.docks.values():
            dock.visibilityChanged.connect(self.sync_visible)

        self.review = ReviewPage(service)
        self.review.chat_requested.connect(self.discuss_review)
        self.review_tabs = QTabWidget()
        self.review_tabs.addTab(self.review, "交易复盘")
        self._strategy_page = None
        self.review_tabs.addTab(QWidget(), "策略与回测")
        self.review_tabs.currentChanged.connect(self.review_tab_changed)
        self.pages.addTab(self.review_tabs, icon("review"), "复盘")

        self.settings_page = SettingsPage(service, parent=self, owner=settings_owner, updater=updater, workspace=self.workspace)
        self.chart.preferences_requested.connect(lambda: self.open_settings("图表"))
        self.pages.addTab(self.settings_page, icon("settings"), "设置")

        self.status_bar_frame = QFrame()
        self.status_bar_frame.setObjectName("workbenchStatusBar")
        status_row = QHBoxLayout(self.status_bar_frame)
        status_row.setContentsMargins(SPACING_SM, 4, SPACING_SM, 4)
        status_row.setSpacing(SPACING_SM)
        self.status = QLabel()
        self.status.setObjectName("workbenchStatus")
        status_row.addWidget(self.status, 1)
        root.addWidget(self.status_bar_frame)
        self.setCentralWidget(root_widget)

        events.changed.connect(self.apply_theme)
        service.updated.connect(self.refresh)
        self.refresh("environment")
        self.refresh("market")
        self.refresh_watchlist()

    @property
    def strategy_page(self):
        if self._strategy_page is None:
            from coinpilot_ai.research.strategy_panel import StrategyPage

            page = StrategyPage(self.service)
            page.deployed.connect(self._on_strategy_deployed)
            self._strategy_page = page
            tabs = self.review_tabs
            current, label, placeholder = tabs.currentIndex(), tabs.tabText(1), tabs.widget(1)
            blocked = tabs.blockSignals(True)
            try:
                tabs.removeTab(1)
                tabs.insertTab(1, page, label)
                tabs.setCurrentIndex(current)
            finally:
                tabs.blockSignals(blocked)
            if placeholder is not None:
                placeholder.deleteLater()
        return self._strategy_page

    def review_tab_changed(self, index):
        if self.pages.currentWidget() is self.review_tabs and index == 1:
            _ = self.strategy_page

    def make_market(self):
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        split = SavedSplitter(Qt.Orientation.Horizontal, self.service, "workspace_market")
        self.multi_chart = MultiChart(self.service, self.chart)
        split.addWidget(self.multi_chart)

        self.monitor_sidebar = QWidget()
        self.monitor_sidebar.setObjectName("sidePanel")
        self.monitor_sidebar.setMinimumWidth(180)
        self.monitor_sidebar.setMaximumWidth(320)
        watch_layout = QVBoxLayout(self.monitor_sidebar)
        watch_layout.setContentsMargins(SPACING_SM, SPACING_SM, SPACING_SM, SPACING_SM)
        watch_layout.setSpacing(SPACING_SM)
        heading = QLabel("自选列表")
        heading.setObjectName("sectionTitle")
        watch_layout.addWidget(heading)
        self.watchlist = QListWidget()
        self.watchlist.setItemDelegate(WatchlistDelegate(self.watchlist))
        self.watchlist.itemClicked.connect(lambda item: self.service.select(item.data(Qt.ItemDataRole.UserRole)))
        watch_layout.addWidget(self.watchlist, 1)
        self.watch_input = QLineEdit()
        self.watch_input.setPlaceholderText("输入币种，如 BTC、PEPE")
        self.watch_input.returnPressed.connect(self.add_watch)
        watch_layout.addWidget(self.watch_input)
        row = QHBoxLayout()
        row.setSpacing(SPACING_XS)
        row.addWidget(button("添加", self.add_watch))
        row.addWidget(button("移除", self.remove_watch))
        watch_layout.addLayout(row)
        self.watch_feedback = QLabel()
        self.watch_feedback.setWordWrap(True)
        watch_layout.addWidget(self.watch_feedback)
        self.quote_label = QLabel("等待行情")
        self.quote_label.setWordWrap(True)
        watch_layout.addWidget(self.quote_label)
        source_label = QLabel("行情来源  OKX USDT 永续")
        source_label.setObjectName("muted")
        watch_layout.addWidget(source_label)

        split.addWidget(self.monitor_sidebar)
        split.setStretchFactor(0, 1)
        split.restore([740, 180])
        self.monitor_sidebar.hide()
        root.addWidget(split)
        return page

    def make_information(self):
        self.account_summary = QLabel("账户尚未连接")
        self.account_summary.setWordWrap(True)
        self.account_summary.setAlignment(Qt.AlignmentFlag.AlignTop)
        account_page = QWidget()
        account_layout = QVBoxLayout(account_page)
        account_layout.setContentsMargins(SPACING_SM, SPACING_SM, SPACING_SM, SPACING_SM)
        account_layout.setSpacing(SPACING_SM)
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(SPACING_SM)
        top_row.addWidget(self.account_summary, 1)
        top_row.addWidget(
            button("资金历史变化", self.open_balance_history),
            0,
            Qt.AlignmentFlag.AlignTop,
        )
        account_layout.addLayout(top_row)
        account_layout.addWidget(self.trade.equity_curve, 1)
        self.trade.tabs.addTab(account_page, "账户")

    def open_balance_history(self, env=None) -> None:
        dlg = BalanceHistoryDialog(self.service, env=env, parent=self)
        dlg.reload()
        dlg.exec()

    def chart_order(self, environment, instrument, price, direction):
        if self.service.closed or environment != self.service.environment:
            return
        self.trade.load_draft(
            OrderDraft(
                instrument,
                direction=direction,
                order_type="limit",
                price=price,
                margin=self.trade.margin.currentData(),
            )
        )
        self.trade.set_feedback(f"{self.service.environment_label} · 已填入限价 {price}，请填写名义仓位(U)后提交。")

    def chart_risk(self, environment, instrument, price):
        if self.service.closed or environment != self.service.environment:
            return
        dialog = RiskDialog(self.service, instrument, self.trade.apply_risk_plan, self)
        dialog.fields["entry"].setText(price)
        dialog.exec()

    def show_order_form(self):
        self.pages.setCurrentIndex(0)
        self.workspace.set_visible("order", True)
        self.trade.size.setFocus()

    def sync_visible(self, visible):
        if visible and hasattr(self, "settings_page") and not self.service.closed:
            for kind in ("account", "orders", "market"):
                self.refresh(kind)

    def add_watch(self):
        try:
            self.service.save_watchlist(self.service.settings["watchlist"] + [self.watch_input.text()])
            self.watch_input.clear()
            self.watch_feedback.clear()
            self.refresh_watchlist()
        except ValueError as exc:
            self.watch_feedback.setText(str(exc))

    def remove_watch(self):
        item = self.watchlist.currentItem()
        if item:
            inst = item.data(Qt.ItemDataRole.UserRole)
            self.service.save_watchlist([v for v in self.service.settings["watchlist"] if v != inst])
            self.refresh_watchlist()

    def refresh_watchlist(self):
        self.watchlist.clear()
        for inst in self.service.settings["watchlist"]:
            quote = self.service.quotes.get(inst, {})
            text = f"{inst.replace('-USDT-SWAP', '')}   {quote.get('price', '—')}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, inst)
            item.setData(Qt.ItemDataRole.UserRole + 1, quote.get("price", "—"))
            item.setData(Qt.ItemDataRole.UserRole + 2, bool(quote and time.time() - quote["time"] <= 30))
            self.watchlist.addItem(item)
            if inst == self.service.selected:
                item.setSelected(True)

    def load_ai_draft(self, draft: OrderDraft) -> None:
        self.trade.load_draft(draft)
        self.show_order_form()

    def discuss_review(self, kind: str, reference: str, label: str) -> None:
        if kind == "trade":
            self.ai_chat.pin("trade", reference, label)
            self.pages.setCurrentIndex(0)
            self.workspace.set_visible("ai", True)
            self.ai_chat.input.setPlainText("请分析固定的交易记录，区分已知事实与复盘建议。")

    def _on_strategy_deployed(self) -> None:
        self.pages.setCurrentWidget(self.quant_console)
        self.quant_console.main_tabs.setCurrentIndex(0)
        self.quant_console.refresh_all()

    def page_changed(self, index):
        if self.service.closed or not hasattr(self, "settings_page"):
            return
        workspace_index = self.pages.indexOf(self.workspace.host)
        quant_index = self.pages.indexOf(self.quant_console)
        review_index = self.pages.indexOf(self.review_tabs)
        settings_index = self.pages.indexOf(self.settings_page)
        self.workspace.activate(index == workspace_index and self.isVisible())
        if index == workspace_index:
            self.events_seen.emit()
            self.sync_visible(True)
        elif index == quant_index:
            self.quant_console.refresh_all()
        elif index == review_index:
            self.review_tab_changed(self.review_tabs.currentIndex())
            self.review.refresh()
        elif index == settings_index:
            self.settings_page.refresh_status()

    def open_settings(self, section="常规与网络"):
        self.pages.setCurrentWidget(self.settings_page)
        self.settings_page.select_section(section)
        self.settings_page.refresh_status()

    def showEvent(self, a0):
        event = require(a0)
        super().showEvent(event)
        self.title_bar.setup_native_frame()
        if hasattr(self, "workspace"):
            self.workspace.activate(self.pages.currentIndex() == 0)
            self.sync_visible(True)

    def hideEvent(self, a0):
        event = require(a0)
        if hasattr(self, "workspace"):
            self.workspace.activate(False)
        super().hideEvent(event)

    def apply_theme(self, _theme_id):
        self.setStyleSheet(style_sheet())
        self.title_bar.apply_theme()
        if hasattr(self, "quant_console"):
            self.quant_console.apply_theme()
        require(self.watchlist.viewport()).update()
        self.refresh("status")

    # SIP 声明返回 voidptr，Qt 的 Windows 消息处理实际接收整数 LRESULT。
    def nativeEvent(self, eventType, message) -> tuple[bool, int]:  # pyright: ignore[reportIncompatibleMethodOverride]
        if hasattr(self, "title_bar"):
            result = self.title_bar.native_event(message)
            if result is not None:
                return result
        return False, 0

    def refresh(self, kind):
        s = self.service
        if s.closed:
            return
        environment = s.environment_label
        title = f"CoinPilot AI · {environment}"
        if self.windowTitle() != title:
            self.setWindowTitle(title)
        if kind in ("environment", "risk"):
            self.title_bar._sync_caption(title)
            self.title_bar.sync_kill_switch()
        if kind in ("selection", "environment", "market"):
            for key, dock_title in (("market", "盘面"), ("order", "委托下单")):
                self.workspace.docks[key].setWindowTitle(f"{dock_title} · {s.selected} · {environment}")
        if kind in ("price", "selection", "environment", "status", "backend"):
            q = s.quotes.get(s.selected)
            fresh = q and time.time() - q["time"] <= 30
            self.quote_label.setText(
                s.selected + "    " + (str(q["price"]) if q else "—") + ("" if fresh else " · 数据未就绪／过期")
            )
            if kind != "status":
                self.refresh_watchlist()
        if kind in ("account", "environment", "backend", "status"):
            self.title_bar.sync_balance()
        if kind in ("account", "environment"):
            total_eq, avail_eq, upl = account_balance_metrics(s.balance)
            total_text = f"{total_eq:,.2f} U" if total_eq is not None else "—"
            avail_text = f"{avail_eq:,.2f} U" if avail_eq is not None else "—"
            summary_lines = [
                environment,
                f"账户总余额 {total_text}",
                f"可用余额 {avail_text}",
            ]
            if upl is not None:
                sign = "+" if upl > 0 else ""
                summary_lines.append(f"未实现盈亏 {sign}{upl:,.2f} U")
            summary_lines.append(f"持仓 {len(s.positions)} 项")
            summary_lines.append(s.account_error or "账户同步正常")
            self.account_summary.setText("\n".join(summary_lines))
            self.trade.equity_curve.scope = s.scope
            self.trade.equity_curve.update()
            self.settings_page.update_status()
        if kind == "environment":
            self.review.refresh()
        if kind in ("selection", "environment") or self.trade.sidebar.isVisible() or self.trade.bottom.isVisible():
            self.trade.refresh(kind)
        if kind == "history":
            self.review.refresh()

        stale = time.time() - float(str(s.account.get("time") or 0)) > 20
        backend = s.backend
        if backend.configured:
            if backend.last_relay_ok is False:
                relay_mode = "连接异常"
            elif s.chart_feed.stream_state == "云端实时":
                relay_mode = "实时"
            elif backend.last_relay_ok:
                relay_mode = "已连接"
            else:
                relay_mode = "连接中"
            market_part = f"行情({backend.host_label})：{s.market_error or '运行中'} · {relay_mode}"
        else:
            market_part = "OKX 公开行情：" + (s.market_error or "运行中")
        status_text = (
            market_part
            + "  |  账户："
            + (s.account_error or ("数据过期" if stale else "已同步"))
            + "  |  关闭窗口后继续后台运行"
        )
        if self.status.text() != status_text:
            self.status.setText(status_text)

    def closeEvent(self, a0):
        event = require(a0)
        if self.exiting:
            if self._strategy_page is not None:
                self._strategy_page.shutdown()
            self.multi_chart.close()
            self.workspace.shutdown()
            event.accept()
            return
        self.hide()
        event.ignore()

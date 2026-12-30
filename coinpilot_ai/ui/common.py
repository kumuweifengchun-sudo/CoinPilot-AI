"""工作台共用控件与现代桌面卡片原语。"""
from datetime import datetime
from typing import overload

from PyQt6.QtCore import Qt, QSignalBlocker
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from coinpilot_ai.ui.qt import require
from .icons import icon, set_button_icon
from .theme import SPACING_MD, SPACING_SM, SPACING_XS, TABLE_ROW_HEIGHT, style_sheet
from .typography import font

STYLE = style_sheet()


def combo(items):
    widget = QComboBox()
    for value, label in items:
        widget.addItem(label, value)
    return widget


def select_data(widget, value):
    index = widget.findData(value)
    widget.setCurrentIndex(max(0, index))


def repolish(widget: QWidget) -> None:
    """动态属性变更后刷新控件 QSS 样式。"""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def status_badge(text: str, tone: str = "neutral") -> QLabel:
    """语义状态胶囊标签（demo / live / positive / warning / danger / info / neutral）。"""
    label = QLabel(text)
    label.setObjectName("statusBadge")
    label.setProperty("tone", tone)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    return label


def set_badge_tone(label: QLabel, text: str, tone: str) -> None:
    label.setText(text)
    if label.property("tone") != tone:
        label.setProperty("tone", tone)
        repolish(label)


def divider(orientation: Qt.Orientation = Qt.Orientation.Horizontal) -> QFrame:
    line = QFrame()
    if orientation == Qt.Orientation.Horizontal:
        line.setObjectName("cardDivider")
        line.setFixedHeight(1)
    else:
        line.setObjectName("verticalDivider")
        line.setFixedWidth(1)
    return line


def surface_card(
    title: str = "",
    subtitle: str = "",
    *,
    badge: QWidget | None = None,
    padding: int = SPACING_MD,
) -> tuple[QFrame, QVBoxLayout]:
    """现代扁平卡片容器，替代老式缺口 QGroupBox。"""
    card = QFrame()
    card.setObjectName("surfaceCard")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(padding, padding, padding, padding)
    layout.setSpacing(SPACING_SM)
    if title or subtitle or badge is not None:
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(SPACING_SM)
        titles = QVBoxLayout()
        titles.setContentsMargins(0, 0, 0, 0)
        titles.setSpacing(2)
        if title:
            heading = QLabel(title)
            heading.setObjectName("cardTitle")
            titles.addWidget(heading)
        if subtitle:
            sub = QLabel(subtitle)
            sub.setObjectName("cardSubtitle")
            sub.setWordWrap(True)
            titles.addWidget(sub)
        header.addLayout(titles, 1)
        if badge is not None:
            header.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)
        layout.addWidget(divider())
    return card, layout


def empty_state(title: str, description: str, *, icon_name: str = "activity") -> QFrame:
    """带图标与行动引导的现代空状态占位卡片。"""
    frame = QFrame()
    frame.setObjectName("emptyStateCard")
    box = QVBoxLayout(frame)
    box.setContentsMargins(SPACING_MD, SPACING_MD, SPACING_MD, SPACING_MD)
    box.setSpacing(SPACING_XS)
    box.setAlignment(Qt.AlignmentFlag.AlignCenter)
    glyph = QLabel()
    glyph.setPixmap(icon(icon_name, "@text_muted").pixmap(24, 24))
    glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
    box.addWidget(glyph)
    heading = QLabel(title)
    heading.setObjectName("cardTitle")
    heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
    box.addWidget(heading)
    desc = QLabel(description)
    desc.setObjectName("muted")
    desc.setWordWrap(True)
    desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
    box.addWidget(desc)
    return frame


def button(text, callback, primary=False, *, variant: str | None = None, icon_name: str | None = None):
    widget = QPushButton(text)
    resolved_icon = icon_name
    if resolved_icon is None:
        for terms, name in (
            (("添加", "新建", "新增", "＋"), "plus"),
            (("删除", "移除", "清除"), "delete"),
            (("保存",), "save"),
            (("复制",), "copy"),
            (("同步", "刷新", "重试", "查询", "拉取"), "refresh-cw"),
            (("生成", "追问", "草稿"), "sparkles"),
            (("预览",), "eye"),
            (("检查并确认", "对账"), "shield-check"),
            (("恢复", "重置"), "rotate-ccw"),
            (("编辑",), "pencil"),
            (("急停", "平掉"), "power"),
        ):
            if any(term in text for term in terms):
                resolved_icon = name
                break
    icon_color: str | None = None
    if primary or variant == "danger":
        icon_color = "@accent_text"
    elif variant == "danger-outline":
        icon_color = "@negative"
    if resolved_icon is not None:
        set_button_icon(widget, resolved_icon, size=15, color=icon_color)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    if primary:
        widget.setObjectName("primary")
    elif variant:
        widget.setProperty("variant", variant)
    widget.clicked.connect(lambda checked=False: callback())
    return widget


class AccountTabs(QTabWidget):
    """窄面板用分类选择器，避免标签挤压与不可辨认的滚动箭头。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.selector = QComboBox()
        self.selector.setAccessibleName("账户信息分类")
        self.selector.hide()
        self.selector.currentIndexChanged.connect(self.setCurrentIndex)
        self.currentChanged.connect(self._selected)

    @overload
    def addTab(self, widget: QWidget | None, a1: str | None) -> int: ...

    @overload
    def addTab(self, widget: QWidget | None, icon: QIcon, label: str | None) -> int: ...

    def addTab(self, widget: QWidget | None, *args, **kwargs) -> int:
        # SIP 原生重载只接受位置参数；在 Python 层保留声明中的关键字调用契约。
        def add_text(a1: str | None) -> int:
            return super(AccountTabs, self).addTab(widget, a1)

        def add_icon(icon: QIcon, label: str | None) -> int:
            return super(AccountTabs, self).addTab(widget, icon, label)

        if "icon" in kwargs or (args and isinstance(args[0], QIcon)):
            index = add_icon(*args, **kwargs)
        else:
            index = add_text(*args, **kwargs)
        with QSignalBlocker(self.selector):
            self.selector.addItem(self.tabText(index))
            self.selector.setCurrentIndex(self.currentIndex())
        self._fit()
        return index

    def _selected(self, index):
        with QSignalBlocker(self.selector):
            self.selector.setCurrentIndex(index)

    def _fit(self):
        required = sum(self.fontMetrics().horizontalAdvance(self.tabText(i)) + 36 for i in range(self.count()))
        compact = self.width() < required
        require(self.tabBar()).setVisible(not compact)
        self.selector.setVisible(compact)

    def resizeEvent(self, a0):
        event = require(a0)
        super().resizeEvent(event)
        self._fit()


def table(headers, *, readable=False):
    widget = QTableWidget(0, len(headers))
    widget.setFont(font(13, latin=True))
    widget.setHorizontalHeaderLabels(headers)
    widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setAlternatingRowColors(True)
    widget.setShowGrid(False)
    widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    require(widget.verticalHeader()).setDefaultSectionSize(TABLE_ROW_HEIGHT)
    widget.setWordWrap(False)
    require(widget.verticalHeader()).hide()
    header = require(widget.horizontalHeader())
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    header.setHighlightSections(False)
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive if readable else QHeaderView.ResizeMode.Stretch)
    if readable:
        header.setMinimumSectionSize(84)
        header.setStretchLastSection(True)
        for index, text in enumerate(headers):
            width = max(108, widget.fontMetrics().horizontalAdvance(text) + 36)
            widget.setColumnWidth(index, max(width, 160) if text == "合约" else width)
        widget.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    widget.setMinimumHeight(120)
    return widget


def fill_table(widget, rows):
    selected_ids = {
        widget.item(index.row(), 0).data(Qt.ItemDataRole.UserRole)
        for index in require(widget.selectionModel()).selectedRows()
        if widget.item(index.row(), 0)
    }
    widget.setUpdatesEnabled(False)
    widget.setRowCount(len(rows))
    for i, (identity, values) in enumerate(rows):
        for j, value in enumerate(values):
            item = QTableWidgetItem(str(value))
            item.setToolTip(str(value))
            if j == 0:
                item.setData(Qt.ItemDataRole.UserRole, identity)
            widget.setItem(i, j, item)
        if identity in selected_ids:
            for j in range(widget.columnCount()):
                widget.item(i, j).setSelected(True)
    widget.setUpdatesEnabled(True)


def selected_id(widget):
    row = widget.currentRow()
    item = widget.item(row, 0) if row >= 0 else None
    return item.data(Qt.ItemDataRole.UserRole) if item else None


def timestamp(value):
    return datetime.fromtimestamp(float(value)).strftime("%m-%d %H:%M:%S") if value else "—"


def show_text(parent, title, text):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(760, 540)
    layout = QVBoxLayout(dialog)
    editor = QTextEdit()
    editor.setReadOnly(True)
    editor.setPlainText(text)
    layout.addWidget(editor)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.exec()


def confirm(parent, title, text):
    dialog = QMessageBox(parent)
    dialog.setWindowTitle(title)
    dialog.setText(text)
    dialog.setIcon(QMessageBox.Icon.Question)
    yes = dialog.addButton("确认", QMessageBox.ButtonRole.AcceptRole)
    no = dialog.addButton("取消", QMessageBox.ButtonRole.RejectRole)
    dialog.setDefaultButton(no)
    dialog.exec()
    return dialog.clickedButton() == yes

"""应用级语义主题（Obsidian Chronograph 设计系统）。外观与行情来源、交易账户相互独立。"""
from dataclasses import dataclass
from string import Template

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication

from coinpilot_ai.core.paths import resource_path

DEFAULT_THEME_ID = "okx_dark"
LIGHT_THEME_ID = "enterprise_light"
THEME_LABELS = {DEFAULT_THEME_ID: "深色 · 曜石黑", LIGHT_THEME_ID: "浅色 · 陶瓷白"}
SPACING_XS = 4
SPACING_SM = 8
SPACING_MD = 16
RADIUS_DEFAULT = 6
RADIUS_LG = 10
TABLE_ROW_HEIGHT = 36
_ASSETS = resource_path("coinpilot_ai/assets/lucide").as_posix()


@dataclass(frozen=True)
class Theme:
    id: str
    colors: dict[str, str]

    def color(self, name: str) -> str:
        return self.colors[name]


_REQUIRED = frozenset((
    "background", "surface", "surface_raised", "surface_hover", "surface_selected",
    "field", "border", "border_strong", "text", "text_secondary", "text_muted",
    "accent", "accent_text", "focus", "positive", "negative", "warning",
    "chart_background", "chart_grid", "chart_axis", "chart_crosshair", "volume_up",
    "volume_down", "ema_fast", "ema_slow", "mini_background", "mini_border",
    "mini_text", "tooltip",
))
_registry: dict[str, Theme] = {}


def register_theme(theme: Theme) -> None:
    missing = _REQUIRED - theme.colors.keys()
    if missing:
        raise ValueError("主题缺少颜色令牌：" + ", ".join(sorted(missing)))
    if theme.id in _registry:
        raise ValueError("主题已存在：" + theme.id)
    _registry[theme.id] = theme


register_theme(Theme(DEFAULT_THEME_ID, {
    "background": "#0B0D11",
    "surface": "#12151C",
    "surface_raised": "#1A1F29",
    "surface_hover": "#232A38",
    "surface_selected": "#1B3563",
    "field": "#0D1016",
    "border": "#232936",
    "border_strong": "#353F52",
    "text": "#F3F5F8",
    "text_secondary": "#C5CCD9",
    "text_muted": "#7F8A9E",
    "accent": "#3B82F6",
    "accent_text": "#FFFFFF",
    "focus": "#60A5FA",
    "positive": "#10B981",
    "negative": "#EF4444",
    "warning": "#F59E0B",
    "chart_background": "#0B0D11",
    "chart_grid": "#1A1F2B",
    "chart_axis": "#7F8A9E",
    "chart_crosshair": "#60A5FA",
    "volume_up": "#136F55",
    "volume_down": "#993038",
    "ema_fast": "#F59E0B",
    "ema_slow": "#818CF8",
    "mini_background": "#12151C",
    "mini_border": "#2D3546",
    "mini_text": "#F3F5F8",
    "tooltip": "#1D2330",
}))

register_theme(Theme(LIGHT_THEME_ID, {
    "background": "#F4F6F9",
    "surface": "#FFFFFF",
    "surface_raised": "#F8FAFC",
    "surface_hover": "#EEF2F7",
    "surface_selected": "#DBEAFE",
    "field": "#FFFFFF",
    "border": "#E2E8F0",
    "border_strong": "#CBD5E1",
    "text": "#0F172A",
    "text_secondary": "#334155",
    "text_muted": "#64748B",
    "accent": "#2563EB",
    "accent_text": "#FFFFFF",
    "focus": "#3B82F6",
    "positive": "#059669",
    "negative": "#DC2626",
    "warning": "#D97706",
    "chart_background": "#FFFFFF",
    "chart_grid": "#EEF2F7",
    "chart_axis": "#64748B",
    "chart_crosshair": "#2563EB",
    "volume_up": "#10B981",
    "volume_down": "#EF4444",
    "ema_fast": "#D97706",
    "ema_slow": "#4F46E5",
    "mini_background": "#FFFFFF",
    "mini_border": "#CBD5E1",
    "mini_text": "#0F172A",
    "tooltip": "#FFFFFF",
}))


class _ThemeEvents(QObject):
    changed = pyqtSignal(str)


events = _ThemeEvents()
_active_id = DEFAULT_THEME_ID


def get_theme(theme_id: str | None = None) -> Theme:
    return _registry.get(theme_id or _active_id, _registry[DEFAULT_THEME_ID])


def color(name: str) -> str:
    return get_theme().color(name)


def _rgba(hex_color: str, alpha: float) -> str:
    q = QColor(hex_color)
    return f"rgba({q.red()}, {q.green()}, {q.blue()}, {alpha:.3f})"


def _shift(hex_color: str, factor: int) -> str:
    q = QColor(hex_color)
    return (q.lighter(factor) if factor >= 100 else q.darker(round(10000 / max(factor, 1)))).name()


def _derived_tokens(colors: dict[str, str]) -> dict[str, str]:
    dark = QColor(colors["background"]).lightness() < 128
    accent = colors["accent"]
    negative = colors["negative"]
    positive = colors["positive"]
    warning = colors["warning"]
    border = colors["border"]
    text = colors["text"]
    return {
        "accent_hover": _shift(accent, 112 if dark else 90),
        "accent_pressed": _shift(accent, 88 if dark else 80),
        "accent_subtle": _rgba(accent, 0.16 if dark else 0.10),
        "accent_border": _rgba(accent, 0.42 if dark else 0.30),
        "danger_hover": _shift(negative, 112 if dark else 90),
        "danger_pressed": _shift(negative, 85 if dark else 80),
        "danger_subtle": _rgba(negative, 0.14 if dark else 0.09),
        "danger_border": _rgba(negative, 0.45 if dark else 0.35),
        "positive_subtle": _rgba(positive, 0.14 if dark else 0.10),
        "positive_border": _rgba(positive, 0.40 if dark else 0.30),
        "warning_subtle": _rgba(warning, 0.15 if dark else 0.11),
        "warning_border": _rgba(warning, 0.42 if dark else 0.34),
        "neutral_subtle": _rgba(text, 0.07 if dark else 0.05),
        "neutral_border": _rgba(text, 0.14 if dark else 0.12),
        "table_alt": _rgba(text, 0.018 if dark else 0.020),
        "row_divider": _rgba(border, 0.70 if dark else 0.85),
        "card_header": _rgba(text, 0.025 if dark else 0.025),
        "scrollbar_handle": _rgba(colors["text_muted"], 0.38),
        "scrollbar_hover": _rgba(colors["text_muted"], 0.65),
    }


def palette() -> QPalette:
    c = get_theme().colors
    result = QPalette()
    for role, key in (
        (QPalette.ColorRole.Window, "background"),
        (QPalette.ColorRole.WindowText, "text"),
        (QPalette.ColorRole.Base, "field"),
        (QPalette.ColorRole.AlternateBase, "surface"),
        (QPalette.ColorRole.Text, "text"),
        (QPalette.ColorRole.Button, "surface_raised"),
        (QPalette.ColorRole.ButtonText, "text"),
        (QPalette.ColorRole.Highlight, "surface_selected"),
        (QPalette.ColorRole.HighlightedText, "text"),
        (QPalette.ColorRole.PlaceholderText, "text_muted"),
        (QPalette.ColorRole.ToolTipBase, "tooltip"),
        (QPalette.ColorRole.ToolTipText, "text"),
        (QPalette.ColorRole.BrightText, "text"),
    ):
        result.setColor(role, QColor(c[key]))
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        result.setColor(QPalette.ColorGroup.Disabled, role, QColor(c["text_muted"]))
    return result


def activate_theme(theme_id: str) -> str:
    """选择主题并通知已打开的窗口与自绘组件。未知值回退默认主题。"""
    global _active_id
    selected = get_theme(theme_id).id
    changed = selected != _active_id
    _active_id = selected
    app = QApplication.instance()
    if isinstance(app, QApplication):
        app.setPalette(palette())
        app.setStyleSheet(style_sheet())
    if changed:
        events.changed.emit(_active_id)
    return _active_id


_MENU = Template("""
QMenu {
    background: ${surface_raised};
    color: ${text};
    border: 1px solid ${border_strong};
    border-radius: ${radius_lg}px;
    padding: 5px;
}
QMenu::item {
    padding: 7px 26px 7px 12px;
    border-radius: ${radius_default}px;
    color: ${text_secondary};
}
QMenu::item:selected {
    background: ${surface_selected};
    color: ${text};
}
QMenu::item:disabled {
    color: ${text_muted};
}
QMenu::separator {
    height: 1px;
    background: ${border};
    margin: 5px 8px;
}
QToolTip {
    color: ${text};
    background: ${tooltip};
    border: 1px solid ${border_strong};
    border-radius: ${radius_default}px;
    padding: 6px 10px;
    font-size: 12px;
}
""")

_STYLE = Template("""
QMainWindow, QDialog, QWidget#workbenchRoot {
    background: ${background};
}
QWidget {
    color: ${text_secondary};
    font-family: 'HarmonyOS Sans SC', 'Inter Variable', 'Microsoft YaHei UI';
    font-size: 13px;
}

/* ─── 停靠面板与壳层 ─── */
QDockWidget {
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
}
QDockWidget::title {
    background: ${surface_raised};
    padding: 6px 10px;
    color: ${text_secondary};
}
QWidget#dockTitleBar {
    background: ${surface_raised};
    border: 1px solid ${border};
    border-bottom: 1px solid ${border};
    border-top-left-radius: ${radius_lg}px;
    border-top-right-radius: ${radius_lg}px;
}
QWidget#dockTitleBar QLabel {
    color: ${text};
    font-size: 12px;
    font-weight: 600;
}
QFrame#dockPanelSurface {
    background: ${surface};
    border: 1px solid ${border};
    border-top: none;
    border-bottom-left-radius: ${radius_lg}px;
    border-bottom-right-radius: ${radius_lg}px;
}
QWidget#dockTitleBar QToolButton {
    padding: 0;
    border: none;
    border-radius: 5px;
    background: transparent;
}
QWidget#dockTitleBar QToolButton:hover {
    background: ${surface_hover};
}
QWidget#dockTitleBar QToolButton:pressed {
    background: ${surface_selected};
}

/* ─── 排版层级 ─── */
QLabel {
    background: transparent;
    border: none;
}
QLabel#title {
    font-size: 20px;
    font-weight: 600;
    color: ${text};
}
QLabel#pageSubtitle {
    font-size: 12px;
    color: ${text_muted};
}
QLabel#muted {
    color: ${text_muted};
    font-size: 12px;
}
QLabel#sectionTitle {
    font-size: 14px;
    font-weight: 600;
    color: ${text};
    padding: 2px 0;
}
QLabel#cardTitle {
    font-size: 13px;
    font-weight: 600;
    color: ${text};
}
QLabel#cardSubtitle {
    font-size: 12px;
    color: ${text_muted};
}

/* ─── 语义状态胶囊（Chronograph Telemetry Pills） ─── */
QLabel#statusBadge {
    font-size: 11px;
    font-weight: 600;
    border-radius: 10px;
    padding: 2px 10px;
    min-height: 18px;
    max-height: 24px;
    background: ${neutral_subtle};
    color: ${text_secondary};
    border: 1px solid ${neutral_border};
}
QLabel#statusBadge[tone="demo"] {
    background: ${warning_subtle};
    color: ${warning};
    border: 1px solid ${warning_border};
}
QLabel#statusBadge[tone="live"] {
    background: ${danger_subtle};
    color: ${negative};
    border: 1px solid ${danger_border};
}
QLabel#statusBadge[tone="positive"] {
    background: ${positive_subtle};
    color: ${positive};
    border: 1px solid ${positive_border};
}
QLabel#statusBadge[tone="warning"] {
    background: ${warning_subtle};
    color: ${warning};
    border: 1px solid ${warning_border};
}
QLabel#statusBadge[tone="danger"] {
    background: ${danger_subtle};
    color: ${negative};
    border: 1px solid ${danger_border};
}
QLabel#statusBadge[tone="info"] {
    background: ${accent_subtle};
    color: ${focus};
    border: 1px solid ${accent_border};
}

/* ─── 现代卡片、遥测栏与分隔线 ─── */
QFrame#surfaceCard {
    background: ${surface};
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
}
QFrame#telemetryBar {
    background: ${surface};
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
}
QFrame#dangerCluster {
    background: ${danger_subtle};
    border: 1px solid ${danger_border};
    border-radius: 8px;
}
QFrame#toolbarStrip {
    background: ${surface};
    border: 1px solid ${border};
    border-radius: 8px;
}
QFrame#cardDivider {
    background: ${border};
    border: none;
    max-height: 1px;
    min-height: 1px;
}
QFrame#verticalDivider {
    background: ${border};
    border: none;
    max-width: 1px;
    min-width: 1px;
}
QFrame#emptyStateCard {
    background: ${surface};
    border: 1px dashed ${border_strong};
    border-radius: ${radius_lg}px;
}
QFrame#aiUserBubble {
    background: ${accent_subtle};
    border: 1px solid ${accent_border};
    border-radius: ${radius_lg}px;
}
QFrame#aiAssistantBubble {
    background: ${surface_raised};
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
}
QTextBrowser#aiMessageText {
    background: transparent;
    border: none;
    padding: 0;
    color: ${text};
}

/* ─── 侧边栏与模块容器 ─── */
QWidget#sidePanel {
    background: ${surface};
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
}
QWidget#tradeFormContent {
    background: ${surface};
}
QFrame#reviewCard {
    background: ${surface};
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
}
QLabel#reviewSectionTitle {
    color: ${text};
    font-size: 14px;
    font-weight: 600;
}
QLabel#reviewStatistics {
    color: ${text_muted};
    font-size: 12px;
    padding: ${space_xs}px 0;
}
QFrame#reviewMetricTile {
    background: ${surface_raised};
    border: 1px solid ${border};
    border-radius: 8px;
}
QWidget#reviewSummary {
    background: ${surface};
}
QLabel#reviewMetricCaption {
    color: ${text_muted};
    font-size: 11px;
    font-weight: 500;
}
QLabel#reviewMetricValue {
    color: ${text};
    font-size: 22px;
    font-weight: 600;
}
QLabel#reviewMetricValue[tone="positive"] { color: ${positive}; }
QLabel#reviewMetricValue[tone="negative"] { color: ${negative}; }
QLabel#reviewDetailValue {
    color: ${text};
    font-weight: 600;
}
QTableWidget#reviewTable, QListWidget#reviewReports {
    border: none;
    border-radius: 0;
    background: ${surface};
}
QTabWidget#reviewDetails::pane {
    border: none;
    border-top: 1px solid ${border};
    background: ${surface};
}
QGroupBox#reviewAiPanel {
    margin-top: 0;
    padding: 40px ${space_sm}px ${space_sm}px;
}
QGroupBox#reviewAiPanel::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    top: ${space_sm}px;
    left: ${space_sm}px;
    padding: 0 ${space_xs}px;
    color: ${text};
    font-size: 13px;
    font-weight: 600;
}

/* ─── 标签页（去厚重套框，采用清爽底线与分段胶囊） ─── */
QTabWidget::pane {
    border: none;
    border-top: 1px solid ${border};
    background: transparent;
    top: -1px;
}
QTabBar {
    background: transparent;
}
QTabBar::tab {
    background: transparent;
    padding: 8px 16px;
    margin-right: 4px;
    color: ${text_muted};
    font-size: 13px;
    font-weight: 500;
    border: none;
    border-bottom: 2px solid transparent;
}
QTabBar::tab:hover {
    color: ${text};
    background: ${neutral_subtle};
    border-top-left-radius: ${radius_default}px;
    border-top-right-radius: ${radius_default}px;
}
QTabBar::tab:selected {
    color: ${text};
    font-weight: 600;
    border-bottom: 2px solid ${accent};
    background: transparent;
}
QTabBar::tab:disabled {
    color: ${text_muted};
    background: transparent;
}
QTabWidget#navigation::pane {
    border: 0;
    background: ${background};
}
QTabWidget#navigation > QTabBar::tab {
    padding: 10px 22px;
    font-size: 13px;
    font-weight: 600;
}

/* ─── 兼容传统 QGroupBox（现代扁平卡片外观） ─── */
QGroupBox {
    background: ${surface};
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
    margin-top: 0;
    padding: 36px 16px 14px 16px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: padding;
    subcontrol-position: top left;
    top: 12px;
    left: 16px;
    padding: 0;
    color: ${text};
    font-size: 13px;
    font-weight: 600;
}

/* ─── 输入控件 ─── */
QLineEdit, QTextEdit, QTextBrowser, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateTimeEdit {
    background: ${field};
    color: ${text};
    border: 1px solid ${border};
    border-radius: ${radius_default}px;
    padding: 6px 10px;
    min-height: 20px;
    selection-background-color: ${surface_selected};
    selection-color: ${text};
}
QLineEdit:hover, QTextEdit:hover, QPlainTextEdit:hover, QComboBox:hover, QAbstractSpinBox:hover {
    border-color: ${border_strong};
}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QAbstractSpinBox:focus {
    border-color: ${focus};
}
QLineEdit:disabled, QTextEdit:disabled, QPlainTextEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled {
    color: ${text_muted};
    background: ${surface};
    border-color: ${border};
}
QComboBox, QDateTimeEdit {
    padding-right: 28px;
}
QComboBox::drop-down, QDateTimeEdit::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 26px;
    border: none;
}
QComboBox::down-arrow, QDateTimeEdit::down-arrow {
    image: url(${assets}/chevron-down.svg);
    width: 12px;
    height: 12px;
}
QComboBox QAbstractItemView {
    background: ${surface_raised};
    color: ${text};
    border: 1px solid ${border_strong};
    border-radius: ${radius_default}px;
    selection-background-color: ${surface_selected};
    selection-color: ${text};
    outline: 0;
    padding: 4px;
}
QAbstractSpinBox::up-button {
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 20px;
    border: 0;
}
QAbstractSpinBox::down-button {
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 20px;
    border: 0;
}
QAbstractSpinBox::up-arrow {
    image: url(${assets}/chevron-up.svg);
    width: 10px;
    height: 10px;
}
QAbstractSpinBox::down-arrow {
    image: url(${assets}/chevron-down.svg);
    width: 10px;
    height: 10px;
}

/* ─── 按钮体系（普通 / 主行动 / 危险实心 / 危险描边 / 轻量化） ─── */
QPushButton, QToolButton {
    background: ${surface_raised};
    border: 1px solid ${border};
    border-radius: ${radius_default}px;
    padding: 6px 12px;
    min-height: 20px;
    color: ${text_secondary};
    font-weight: 500;
}
QPushButton:hover, QToolButton:hover {
    background: ${surface_hover};
    border-color: ${border_strong};
    color: ${text};
}
QPushButton:pressed, QToolButton:pressed {
    background: ${surface_selected};
    border-color: ${accent_border};
    color: ${text};
}
QPushButton:focus, QToolButton:focus {
    border-color: ${focus};
}
QPushButton:checked, QToolButton:checked {
    background: ${surface_selected};
    border-color: ${accent_border};
    color: ${text};
}
QPushButton#primary {
    background: ${accent};
    border: 1px solid ${accent};
    color: ${accent_text};
    font-weight: 600;
}
QPushButton#primary:hover {
    background: ${accent_hover};
    border-color: ${accent_hover};
    color: ${accent_text};
}
QPushButton#primary:pressed {
    background: ${accent_pressed};
    border-color: ${accent_pressed};
    color: ${accent_text};
}
QPushButton#primary:focus {
    border-color: ${focus};
}
QPushButton[variant="danger"] {
    background: ${negative};
    border: 1px solid ${negative};
    color: #FFFFFF;
    font-weight: 600;
}
QPushButton[variant="danger"]:hover {
    background: ${danger_hover};
    border-color: ${danger_hover};
    color: #FFFFFF;
}
QPushButton[variant="danger"]:pressed {
    background: ${danger_pressed};
    border-color: ${danger_pressed};
    color: #FFFFFF;
}
QPushButton[variant="danger-outline"] {
    background: ${danger_subtle};
    border: 1px solid ${danger_border};
    color: ${negative};
    font-weight: 600;
}
QPushButton[variant="danger-outline"]:hover {
    background: ${negative};
    border-color: ${negative};
    color: #FFFFFF;
}
QPushButton[variant="danger-outline"]:checked {
    background: ${negative};
    border-color: ${negative};
    color: #FFFFFF;
}
QPushButton[variant="ghost"] {
    background: transparent;
    border: 1px solid transparent;
    color: ${text_secondary};
}
QPushButton[variant="ghost"]:hover {
    background: ${surface_hover};
    border-color: ${border};
    color: ${text};
}
QPushButton:disabled, QPushButton#primary:disabled, QToolButton:disabled,
QPushButton[variant="danger"]:disabled, QPushButton[variant="danger-outline"]:disabled {
    color: ${text_muted};
    background: ${surface};
    border-color: ${border};
}

/* ─── 复选框与单选框 ─── */
QCheckBox, QRadioButton {
    spacing: 8px;
    background: transparent;
    min-height: 22px;
    color: ${text_secondary};
}
QCheckBox:hover, QRadioButton:hover {
    color: ${text};
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    background: ${field};
    border: 1px solid ${border_strong};
    border-radius: 4px;
}
QCheckBox::indicator:hover {
    border-color: ${focus};
}
QCheckBox::indicator:checked {
    background: ${accent};
    border-color: ${accent};
    image: url(${assets}/check.svg);
}
QGroupBox::indicator {
    width: 14px;
    height: 14px;
    background: transparent;
    border: none;
    image: url(${assets}/chevron-right.svg);
}
QGroupBox::indicator:checked {
    background: transparent;
    border: none;
    image: url(${assets}/chevron-down.svg);
}
QCheckBox:disabled, QRadioButton:disabled {
    color: ${text_muted};
}
QRadioButton::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid ${border_strong};
    border-radius: 8px;
    background: ${field};
}
QRadioButton::indicator:hover {
    border-color: ${focus};
}
QRadioButton::indicator:checked {
    background: ${accent};
    border-color: ${accent};
}

/* ─── 表格与列表（清晰表头、呼吸感行高、微细分隔） ─── */
QTableWidget, QListWidget {
    background: ${surface};
    color: ${text_secondary};
    alternate-background-color: ${table_alt};
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
    outline: 0;
    gridline-color: transparent;
}
QTableWidget::item {
    padding: 4px 12px;
    border: none;
    border-bottom: 1px solid ${row_divider};
}
QListWidget::item {
    padding: 8px 12px;
    border-radius: ${radius_default}px;
    color: ${text_secondary};
}
QTableWidget::item:selected, QListWidget::item:selected {
    background: ${surface_selected};
    color: ${text};
}
QTableWidget::item:hover:!selected, QListWidget::item:hover:!selected {
    background: ${surface_hover};
    color: ${text};
}
QHeaderView {
    background: ${surface_raised};
    border: none;
    border-top-left-radius: ${radius_lg}px;
    border-top-right-radius: ${radius_lg}px;
}
QHeaderView::section {
    background: ${surface_raised};
    color: ${text_muted};
    font-size: 11.5px;
    font-weight: 600;
    padding: 9px 12px;
    border: none;
    border-bottom: 1px solid ${border};
    text-align: left;
}
QTableCornerButton::section {
    background: ${surface_raised};
    border: none;
}

/* ─── 滚动区与细滚动条 ─── */
QScrollArea {
    border: none;
    background: transparent;
}
QScrollBar:vertical {
    width: 7px;
    background: transparent;
    margin: 4px 1px;
}
QScrollBar:horizontal {
    height: 7px;
    background: transparent;
    margin: 1px 4px;
}
QScrollBar::handle {
    background: ${scrollbar_handle};
    border-radius: 3px;
}
QScrollBar::handle:vertical { min-height: 32px; }
QScrollBar::handle:horizontal { min-width: 32px; }
QScrollBar::handle:hover { background: ${scrollbar_hover}; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

/* ─── 设置侧边导航与底部状态栏 ─── */
QFrame#settingsSidebar {
    background: ${surface};
    border: 1px solid ${border};
    border-radius: ${radius_lg}px;
}
QListWidget#settingsNavigation {
    background: transparent;
    border: none;
    padding: 8px;
}
QListWidget#settingsNavigation::item {
    padding: 10px 12px;
    margin: 2px 0;
    border-radius: 7px;
    color: ${text_secondary};
    font-weight: 500;
}
QListWidget#settingsNavigation::item:hover:!selected {
    background: ${surface_hover};
    color: ${text};
}
QListWidget#settingsNavigation::item:selected {
    background: ${accent_subtle};
    color: ${text};
    font-weight: 600;
}
QFrame#workbenchStatusBar {
    background: ${surface};
    border-top: 1px solid ${border};
}
QLabel#workbenchStatus {
    color: ${text_muted};
    font-size: 12px;
    padding: 4px 12px;
}

/* ─── 进度条 ─── */
QProgressBar {
    background: ${surface_raised};
    border: 1px solid ${border};
    border-radius: ${radius_default}px;
    text-align: center;
    color: ${text};
    min-height: 18px;
    font-size: 11px;
}
QProgressBar::chunk {
    background: ${accent};
    border-radius: 5px;
}
""")


_METRICS = {
    "space_xs": str(SPACING_XS),
    "space_sm": str(SPACING_SM),
    "space_md": str(SPACING_MD),
    "radius_default": str(RADIUS_DEFAULT),
    "radius_lg": str(RADIUS_LG),
}


def menu_style(theme_id: str | None = None) -> str:
    colors = get_theme(theme_id).colors
    return _MENU.substitute(colors | _derived_tokens(colors) | _METRICS)


def style_sheet(theme_id: str | None = None) -> str:
    colors = get_theme(theme_id).colors
    tokens = colors | _derived_tokens(colors) | _METRICS | {"assets": _ASSETS}
    return _STYLE.substitute(tokens) + menu_style(theme_id)


def chart_controls_style() -> str:
    c = get_theme().colors
    d = _derived_tokens(c)
    return (
        "QToolButton {background:%s; border:1px solid transparent; border-radius:5px; padding:3px; min-height:18px;} "
        "QToolButton:hover {background:%s; border-color:%s; color:%s;} "
        "QToolButton:checked {background:%s; border-color:%s; color:%s;} "
        "QPushButton#chartButton {font-size:11.5px; padding:2px 4px; min-height:20px; background:%s; border:1px solid transparent; border-radius:5px;} "
        "QPushButton#chartButton:hover {background:%s; border-color:%s; color:%s;} "
        "QPushButton#chartButton:checked {color:%s; background:%s; border-color:%s; font-weight:600;} "
        "QPushButton#chartButton::menu-indicator {width:0;}"
        % (
            c["surface"], c["surface_hover"], c["border"], c["text"],
            c["surface_selected"], d["accent_border"], c["text"],
            c["surface"], c["surface_hover"], c["border"], c["text"],
            c["text"], c["surface_selected"], d["accent_border"],
        )
    )


# 兼容旧导入；运行时使用 style_sheet()/menu_style()。
STYLE = style_sheet(DEFAULT_THEME_ID)
MENU_STYLE = menu_style(DEFAULT_THEME_ID)

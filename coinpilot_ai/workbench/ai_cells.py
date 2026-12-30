from collections.abc import Callable
import html
import re
from datetime import datetime
from typing import override

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QResizeEvent
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QTextBrowser, QVBoxLayout, QWidget

from coinpilot_ai.ai.models import JsonValue
from coinpilot_ai.trading.models import OrderDraft
from coinpilot_ai.ui.qt import application, require
from coinpilot_ai.ui.theme import SPACING_SM, SPACING_XS


class _MessageBrowser(QTextBrowser):
    @override
    def loadResource(self, type: int, name: QUrl) -> None:
        # 同时阻断直接、引用式 Markdown 和 HTML 资源，不读取网络或本地文件。
        return None


class AiMessageCell(QFrame):
    def __init__(self, text: str, *, user: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("aiUserBubble" if user else "aiAssistantBubble")
        self.message_text = text
        self.render_count = 0
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(SPACING_XS)
        row = QHBoxLayout()
        title = QLabel("你" if user else "CoinPilot AI")
        title.setObjectName("cardTitle")
        row.addWidget(title)
        row.addStretch()
        copy = QPushButton("复制")
        copy.setProperty("variant", "ghost")
        copy.setCursor(Qt.CursorShape.PointingHandCursor)
        copy.clicked.connect(lambda: require(application().clipboard()).setText(self.message_text))
        row.addWidget(copy)
        root.addLayout(row)
        self.browser = _MessageBrowser()
        self.browser.setObjectName("aiMessageText")
        self.browser.setFrameShape(QTextBrowser.Shape.NoFrame)
        self.browser.setOpenExternalLinks(False)
        self.browser.setOpenLinks(False)
        root.addWidget(self.browser)
        self.set_text(text, final=not user)

    def set_text(self, text: str, *, final: bool = False) -> None:
        self.message_text = text
        self.render_count += 1
        if final:
            # 模型不能通过 Markdown/HTML 加载用户本地文件或外部图片。
            safe = re.sub(r"!\[([^]]*)\]\([^)]*\)", r"[图片：\1]", html.escape(text))
            self.browser.setMarkdown(safe)
        else:
            self.browser.setPlainText(text or "正在生成……")
        self._fit()

    def _fit(self) -> None:
        document = require(self.browser.document())
        document.setTextWidth(max(100, require(self.browser.viewport()).width()))
        self.browser.setFixedHeight(min(1200, max(28, int(document.size().height()) + 12)))

    @override
    def resizeEvent(self, a0: QResizeEvent | None) -> None:
        super().resizeEvent(a0)
        self._fit()


TOOL_TITLES = {
    "get_market_snapshot": "读取行情快照", "get_candles": "获取已收盘 K 线", "get_indicators": "计算技术指标",
    "get_derivatives": "读取衍生品数据", "get_account_summary": "读取账户摘要", "get_positions": "读取仓位",
    "get_open_orders": "读取挂单", "get_alerts": "读取提醒", "get_trade_history": "读取交易历史",
    "get_trade_review": "读取交易复盘", "calculate_position_plan": "计算风险仓位", "create_order_draft": "创建订单草稿",
    "propose_order": "Co-pilot 下单提案", "propose_trade_action": "Co-pilot 交易操作提案",
    "execute_order": "自主下单执行", "close_position": "自主平仓",
    "cancel_order": "自主撤单", "set_leverage": "自主调杠杆",
    "list_indicators": "查询指标目录", "get_indicator_definition": "读取指标定义",
    "validate_indicator_script": "编译指标代码", "create_indicator_draft": "生成指标草稿",
    "apply_indicator_to_chart": "准备图表指标草稿",
}


class AiToolCard(QWidget):
    def __init__(self, name: str, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.tool_name = name
        self.root = QVBoxLayout(self)
        self.root.setContentsMargins(SPACING_SM, SPACING_XS, SPACING_SM, SPACING_XS)
        self.toggle = QPushButton("▸ " + TOOL_TITLES.get(name, name) + " · 执行中")
        self.toggle.setCheckable(True)
        self.toggle.toggled.connect(self.expand)
        self.root.addWidget(self.toggle)
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.hide()
        self.root.addWidget(self.detail)

    def expand(self, expanded: bool) -> None:
        self.detail.setVisible(expanded)

    def complete(self, result: dict[str, JsonValue]) -> None:
        ok = result.get("ok") is True
        self.toggle.setText("▸ " + TOOL_TITLES.get(self.tool_name, self.tool_name) + (" · ✓" if ok else " · 未完成"))
        warnings = result.get("warnings", [])
        freshness = {"live": "新鲜", "stale": "已过期", "historical": "历史数据", "replay": "回放", "missing": "缺少数据"}
        stamp = result.get("captured_at")
        captured = "未知"
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
            try:
                captured = datetime.fromtimestamp(stamp).strftime("%m-%d %H:%M:%S")
            except (ValueError, OverflowError, OSError):
                pass
        state = result.get("freshness")
        details = f"来源：{result.get('source', '未知')}\n状态：{freshness.get(state, '未知') if isinstance(state, str) else '未知'}\n获取时间：{captured}"
        data = result.get("data")
        if isinstance(data, dict):
            candles = data.get("candles")
            if isinstance(candles, list):
                details += f"\nK 线：{len(candles)} 根 · {data.get('bar', '')}"
            if "sample_count" in data:
                details += f"\n指标样本：{data['sample_count']} 根"
        if isinstance(warnings, list):
            details += "\n" + "\n".join(str(warning) for warning in warnings)
        self.detail.setText(details)


class AiOrderDraftCard(QFrame):
    def __init__(self, draft: OrderDraft, load: Callable[[OrderDraft], None], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("surfaceCard")
        self.draft = draft
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(SPACING_SM)
        detail = QLabel(f"{draft.instrument} · {'做多' if draft.direction == 'long' else '做空'}\n"
                       f"入场：{draft.price or '市场价／待校验'}\n数量：{draft.size or '待补全'} 张\n"
                       f"止损：{draft.stop_loss or '待补全'}\n止盈：{draft.take_profit or '待补全'}\n"
                       f"{draft.reason}\n草稿尚未提交，载入后仍需校验与人工确认。")
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setWordWrap(True)
        root.addWidget(detail)
        self.load_button = QPushButton("载入订单面板")
        self.load_button.setObjectName("primary")
        self.load_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.load_button.clicked.connect(lambda: load(self.draft))
        root.addWidget(self.load_button)


class AiActionProposalCard(QFrame):
    """Co-pilot 确认执行提案卡片：用户点击「批准执行」后直接通过风控与精度校验并提交。"""

    def __init__(
        self,
        proposal: dict[str, JsonValue],
        approve: Callable[[dict[str, JsonValue]], dict[str, object]],
        load_draft: Callable[[OrderDraft], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("surfaceCard")
        self.proposal = dict(proposal)
        self._decided = False
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(SPACING_SM)

        kind = str(proposal.get("proposal_kind") or "order")
        title = QLabel("Co-pilot 待确认操作提案")
        title.setObjectName("sectionTitle")
        root.addWidget(title)

        draft_obj: OrderDraft | None = None
        if kind == "order":
            raw_draft = proposal.get("draft")
            if isinstance(raw_draft, dict):
                draft_obj = OrderDraft.from_ai(raw_draft)
                summary = (
                    f"{draft_obj.instrument} · {'开仓' if draft_obj.action == 'open' else '平仓'} "
                    f"{'做多' if draft_obj.direction == 'long' else '做空'} · {draft_obj.order_type}\n"
                    f"数量：{draft_obj.size} 张 · 价格：{draft_obj.price or '市价'}\n"
                    f"止损：{draft_obj.stop_loss or '未设'} · 止盈：{draft_obj.take_profit or '未设'}"
                )
                if draft_obj.reason:
                    summary += f"\n理由：{draft_obj.reason}"
            else:
                summary = "订单提案参数不完整"
        elif kind == "cancel_order":
            summary = f"撤单 · {proposal.get('instrument', '')} · ordId={proposal.get('order_id', '')}"
            if proposal.get("reason"):
                summary += f"\n理由：{proposal.get('reason')}"
        else:
            summary = (
                f"调整杠杆 · {proposal.get('instrument', '')} · "
                f"{proposal.get('margin', 'cross')} {proposal.get('leverage', '')}x"
            )
            if proposal.get("reason"):
                summary += f"\n理由：{proposal.get('reason')}"

        detail = QLabel(summary)
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setWordWrap(True)
        root.addWidget(detail)

        actions = QHBoxLayout()
        actions.setSpacing(SPACING_XS)
        self.approve_button = QPushButton("批准执行")
        self.approve_button.setObjectName("primary")
        self.approve_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.approve_button.clicked.connect(lambda: self._on_approve(approve))
        actions.addWidget(self.approve_button)

        self.load_button: QPushButton | None = None
        if draft_obj is not None and load_draft is not None:
            captured_draft = draft_obj
            self.load_button = QPushButton("载入面板")
            self.load_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.load_button.clicked.connect(lambda: load_draft(captured_draft))
            actions.addWidget(self.load_button)

        self.reject_button = QPushButton("拒绝")
        self.reject_button.setProperty("variant", "danger-outline")
        self.reject_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reject_button.clicked.connect(self._on_reject)
        actions.addWidget(self.reject_button)
        root.addLayout(actions)

        self.result_label = QLabel()
        self.result_label.setTextFormat(Qt.TextFormat.PlainText)
        self.result_label.setWordWrap(True)
        self.result_label.hide()
        root.addWidget(self.result_label)

    def _lock_buttons(self) -> None:
        self._decided = True
        self.approve_button.setEnabled(False)
        self.reject_button.setEnabled(False)

    def _on_approve(self, approve: Callable[[dict[str, JsonValue]], dict[str, object]]) -> None:
        if self._decided:
            return
        try:
            res = approve(self.proposal)
        except Exception as exc:
            self.result_label.setText(f"执行失败：{exc}")
            self.result_label.show()
            return
        self._lock_buttons()
        detail = res.get("client_id") or res.get("order_id") or res.get("leverage") or res.get("status", "ok")
        self.result_label.setText(f"已批准并提交执行：{detail}")
        self.result_label.show()

    def _on_reject(self) -> None:
        if self._decided:
            return
        self._lock_buttons()
        self.result_label.setText("已拒绝，未执行任何交易操作。")
        self.result_label.show()


class AiIndicatorDraftCard(QWidget):
    def __init__(self, data: dict[str, JsonValue], preview: Callable[[str], None],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        source = data.get("source")
        self.source = source if isinstance(source, str) and len(source.encode()) <= 256 * 1024 else ""
        root = QVBoxLayout(self)
        title = QLabel("指标代码草稿 · " + ("编译通过" if data.get("valid") is True else "需要修复"))
        title.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(title)
        detail = QLabel(str(data.get("description", "")) + "\n预览并确认后才能保存和添加到当前图表。")
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setWordWrap(True)
        root.addWidget(detail)
        code = QPlainTextEdit(self.source)
        code.setReadOnly(True)
        code.setMaximumHeight(200)
        root.addWidget(code)
        diagnostics = data.get("diagnostics")
        if isinstance(diagnostics, list) and diagnostics:
            messages = [f"{row.get('line')}:{row.get('column')} · {row.get('code')} · {row.get('message')}"
                        for row in diagnostics if isinstance(row, dict)]
            report = QLabel("\n".join(messages))
            report.setTextFormat(Qt.TextFormat.PlainText)
            report.setWordWrap(True)
            root.addWidget(report)
        self.preview_button = QPushButton("预览／修改并添加到当前图表")
        self.preview_button.setEnabled(bool(self.source))
        self.preview_button.clicked.connect(lambda: preview(self.source))
        root.addWidget(self.preview_button)

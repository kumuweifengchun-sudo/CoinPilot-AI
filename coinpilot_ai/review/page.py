"""精简版交易复盘页面：云端成交同步、归集统计、交易日志与一键直达 AI 对话。"""
from __future__ import annotations

from PyQt6.QtCore import QDateTime, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDateTimeEdit,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from coinpilot_ai.ui.common import button, combo, fill_table, selected_id, show_text, table, timestamp
from coinpilot_ai.ui.theme import SPACING_SM, SPACING_XS
from coinpilot_ai.core.store import encode
from coinpilot_ai.trading.models import number
from .equity_curve import EquityCurve
from .panel import edit_journal_note
from .statistics import statistics


class ReviewPage(QWidget):
    chat_requested = pyqtSignal(str, str, str)

    def __init__(self, service, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.trades: list[dict[str, object]] = []
        self._cloud_trades: list[dict[str, object]] | None = None
        self._cloud_curve: list[dict[str, object]] = []
        self._review_generation = 0
        self._remote_req_id: str | None = None
        self.setObjectName("reviewPage")
        root = QVBoxLayout(self)
        root.setSpacing(SPACING_SM)

        filters, filter_layout = self._card()
        filter_row = QHBoxLayout()
        filter_row.setSpacing(SPACING_XS)
        self.direction_filter = combo([("", "全部方向"), ("long", "多"), ("short", "空")])
        self.instrument_filter = QLineEdit()
        self.instrument_filter.setPlaceholderText("合约筛选")
        self.tag_filter = QLineEdit()
        self.tag_filter.setPlaceholderText("标签筛选")
        self.begin, self.end = QDateTimeEdit(), QDateTimeEdit()
        self.begin.setDateTime(QDateTime.currentDateTime().addDays(-30))
        self.end.setDateTime(QDateTime.currentDateTime())
        for widget in (self.begin, self.end):
            widget.setDisplayFormat("yyyy-MM-dd HH:mm")
            widget.setCalendarPopup(True)
        for widget in (self.direction_filter, self.instrument_filter, self.tag_filter, self.begin, self.end):
            filter_row.addWidget(widget)
        filter_row.addWidget(button("应用筛选", self.apply_filter))
        self.sync_button = button("从云端同步并复盘", self.sync, primary=True)
        filter_row.addWidget(self.sync_button)
        filter_layout.addLayout(filter_row)

        self.coverage = QLabel("成交记录由云端服务器拉取并归集，点击「从云端同步历史」刷新。")
        self.coverage.setObjectName("muted")
        self.coverage.setWordWrap(True)
        filter_layout.addWidget(self.coverage)
        root.addWidget(filters)

        splitter = QSplitter(Qt.Orientation.Vertical)
        root.addWidget(splitter, 1)

        records, records_layout = self._card()
        rec_header = QHBoxLayout()
        title = QLabel("交易记录")
        title.setObjectName("reviewSectionTitle")
        rec_header.addWidget(title)
        rec_header.addStretch(1)
        rec_header.addWidget(button("编辑日志", self.edit_note))
        rec_header.addWidget(button("与 AI 讨论", self.discuss_trade))
        records_layout.addLayout(rec_header)
        self.trade_table = table(
            ["开仓时间", "合约 / 方向", "状态", "已实现", "费用", "资金费", "已知净额"],
            readable=True,
        )
        self.trade_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.trade_table.doubleClicked.connect(self.show_trade)
        records_layout.addWidget(self.trade_table, 1)
        splitter.addWidget(records)

        summary, summary_layout = self._card()
        self.stat_values: dict[str, QLabel] = {}
        highlights = QHBoxLayout()
        for key, label in (("known_net", "已知净盈亏 · USDT"), ("win_rate", "胜率"), ("trades", "完整平仓 · 笔")):
            tile = QFrame()
            tile.setObjectName("reviewMetricTile")
            tile_layout = QVBoxLayout(tile)
            tile_layout.setSpacing(SPACING_XS)
            caption = QLabel(label)
            caption.setObjectName("reviewMetricCaption")
            value = QLabel("—")
            value.setObjectName("reviewMetricValue")
            value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            tile_layout.addWidget(caption)
            tile_layout.addWidget(value)
            highlights.addWidget(tile, 1)
            self.stat_values[key] = value
        summary_layout.addLayout(highlights)

        breakdown = QGridLayout()
        for index, (key, label) in enumerate((
            ("profit_factor", "盈亏因子"),
            ("max_drawdown", "最大回撤"),
            ("average_win", "平均盈利"),
            ("average_loss", "平均亏损"),
        )):
            pair = QHBoxLayout()
            caption = QLabel(label)
            value = QLabel("—")
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            pair.addWidget(caption)
            pair.addWidget(value, 1)
            breakdown.addLayout(pair, index // 2, index % 2)
            self.stat_values[key] = value
        summary_layout.addLayout(breakdown)

        self.equity_curve = EquityCurve(service.store, service.scope)
        self.equity_curve.caption = "累计已实现净盈亏 · USDT"
        summary_layout.addWidget(self.equity_curve, 1)
        splitter.addWidget(summary)
        splitter.setSizes([360, 260])

        self.service.updated.connect(self._on_updated)

    def _card(self) -> tuple[QFrame, QVBoxLayout]:
        frame = QFrame()
        frame.setObjectName("reviewCard")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(SPACING_SM, SPACING_SM, SPACING_SM, SPACING_SM)
        layout.setSpacing(SPACING_XS)
        return frame, layout

    def _on_updated(self, kind: str) -> None:
        if kind == "environment":
            self._cloud_trades = None
            self._cloud_curve = []
            self.equity_curve.scope = self.service.scope
            self.refresh()
        elif kind == "history":
            self.equity_curve.scope = self.service.scope
            self.refresh()

    def _filtered_trades(self) -> list[dict[str, object]]:
        begin_ms = self.begin.dateTime().toMSecsSinceEpoch()
        end_ms = self.end.dateTime().toMSecsSinceEpoch()
        direction = str(self.direction_filter.currentData() or "")
        inst_filter = self.instrument_filter.text().strip().upper()
        tag_filter = self.tag_filter.text().strip().lower()
        if self._cloud_trades is not None:
            all_trades = self._cloud_trades
        else:
            all_trades, _ = self.service.journal()
        result: list[dict[str, object]] = []
        for trade in all_trades:
            start = int(str(trade.get("start") or 0))
            end = int(str(trade.get("end") or start))
            if end < begin_ms or start > end_ms:
                continue
            if direction and trade.get("direction") != direction:
                continue
            if inst_filter and inst_filter not in str(trade.get("instrument") or "").upper():
                continue
            if tag_filter:
                note = trade.get("note")
                tags = note.get("tags", []) if isinstance(note, dict) else []
                if not any(tag_filter in str(t).lower() for t in tags):
                    continue
            result.append(trade)
        return result

    def refresh(self) -> None:
        self.trades = self._filtered_trades()
        fill_table(
            self.trade_table,
            [
                (
                    str(trade["id"]),
                    [
                        timestamp(int(str(trade["start"])) / 1000),
                        f"{trade.get('instrument', '')} / {'多' if trade.get('direction') == 'long' else '空'}",
                        str(trade.get("status") or ""),
                        f"{number(trade.get('realized', '0')):.4f}",
                        f"{number(trade.get('fees', '0')):.4f}",
                        f"{number(trade.get('funding', '0')):.4f}",
                        f"{number(trade.get('net', trade.get('known_net', '0'))):.4f}",
                    ],
                )
                for trade in self.trades
            ],
        )
        stats = statistics(self.trades)
        self.stat_values["known_net"].setText(str(stats.get("known_net", "—")))
        win_rate = stats.get("win_rate")
        self.stat_values["win_rate"].setText(f"{float(win_rate) * 100:.1f}%" if win_rate is not None else "—")
        self.stat_values["trades"].setText(str(stats.get("trades", 0)))
        for key in ("profit_factor", "max_drawdown", "average_win", "average_loss"):
            val = stats.get(key)
            self.stat_values[key].setText(str(val) if val is not None else "—")
        if self._cloud_trades is not None:
            pts = []
            cum = number("0")
            for row in sorted(
                (t for t in self.trades if t.get("status") == "closed"),
                key=lambda t: (int(str(t.get("end") or 0)), str(t["id"])),
            ):
                cum += number(row.get("net", "0"))
                pts.append({"time": int(str(row.get("end") or row.get("start") or 0)), "equity": cum})
            self.equity_curve.set_points(pts)
        else:
            self.equity_curve.update()

    def apply_filter(self) -> None:
        if self.service.backend.configured:
            self._fetch_cloud_review(sync=False)
        else:
            self.refresh()

    def _fetch_cloud_review(self, *, sync: bool) -> None:
        if not self.service.backend.configured:
            self.coverage.setText("请先在「设置 → 云端后端」配置服务地址与 Token。")
            return
        begin_ms = self.begin.dateTime().toMSecsSinceEpoch()
        end_ms = self.end.dateTime().toMSecsSinceEpoch()
        if begin_ms >= end_ms:
            self.coverage.setText("结束时间必须晚于起始时间。")
            return
        if self._remote_req_id is not None:
            self.service.transport.cancel(self._remote_req_id)
            self._remote_req_id = None
        self._review_generation += 1
        generation = self._review_generation
        env = self.service.environment
        self.coverage.setText("正在云端同步并归集历史成交…" if sync else "正在读取云端复盘数据…")

        def done(res: dict[str, object] | None, err: object) -> None:
            if generation != self._review_generation or self.service.closed:
                return
            self._remote_req_id = None
            if err or not isinstance(res, dict):
                self.coverage.setText(f"云端复盘加载失败：{err or '无响应'}")
                return
            raw_trades = res.get("trades")
            self._cloud_trades = [dict(row) for row in raw_trades if isinstance(row, dict)] if isinstance(raw_trades, list) else []
            raw_curve = res.get("equity_curve")
            self._cloud_curve = [dict(row) for row in raw_curve if isinstance(row, dict)] if isinstance(raw_curve, list) else []
            synced = res.get("synced_fills", 0)
            note_prefix = f"已从云端同步 {synced} 笔成交并远端归集" if sync else "已从云端加载远端归集复盘"
            self.coverage.setText(f"{note_prefix} · 共 {len(self._cloud_trades)} 笔交易（云端存储，无需下载到本地）")
            self.refresh()

        self._remote_req_id = self.service.backend.execution_review(env, begin_ms, end_ms, done, sync=sync)

    def sync(self) -> None:
        self._fetch_cloud_review(sync=True)

    def show_trade(self) -> None:
        key = selected_id(self.trade_table)
        trade = next((t for t in self.trades if t.get("id") == key), None)
        if trade is not None:
            show_text(self, "交易详情", encode(trade))

    def edit_note(self) -> None:
        key = selected_id(self.trade_table)
        trade = next((t for t in self.trades if t.get("id") == key), None)
        if trade is None:
            return

        def push_note(record: dict[str, object]) -> None:
            trade["note"] = dict(record)
            if self.service.backend.configured:
                self.service.backend.save_review_note(
                    self.service.environment,
                    str(trade["id"]),
                    record,
                    lambda _res, err: self.coverage.setText(
                        f"日志已本地保存，但云端同步失败：{err}" if err else "交易日志已同步保存至云端。"
                    ),
                )

        if edit_journal_note(self.service.store, self.service.scope, trade, self, on_save=push_note):
            self.refresh()

    def discuss_trade(self) -> None:
        key = selected_id(self.trade_table)
        if key:
            self.chat_requested.emit("trade", str(key), f"交易 {key}")

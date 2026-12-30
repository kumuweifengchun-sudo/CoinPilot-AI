"""账户资产与资金历史曲线控件（抗锯齿渐变填充 + 悬停十字准星读数）。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import override

from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QLinearGradient, QMouseEvent, QPainter, QPainterPath, QPaintEvent, QPen
from PyQt6.QtWidgets import QWidget

from coinpilot_ai.ui.qt import require
from coinpilot_ai.ui.theme import color
from coinpilot_ai.ui.typography import font, render_hints


def _fmt_time_label(raw_ts: object) -> str:
    try:
        val = float(str(raw_ts))
    except (ValueError, TypeError):
        return "—"
    if val <= 0:
        return "—"
    if val > 1e11:
        val /= 1000.0
    try:
        return datetime.fromtimestamp(val).strftime("%m-%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return "—"


class EquityCurve(QWidget):
    def __init__(self, store, scope: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.store = store
        self.scope = scope
        self.points: list[Mapping[str, object]] | None = None
        self.caption = "账户余额曲线 · U"
        self.empty_text = "等待记录账户余额变化"
        self._hover_index: int | None = None
        self._rendered_rows: list[tuple[int, float]] = []
        self._plot_rect = QRectF()
        self.setMouseTracking(True)
        self.setMinimumHeight(110)

    def set_points(self, points: Sequence[Mapping[str, object]] | None) -> None:
        self.points = list(points) if points is not None else None
        self._hover_index = None
        self.update()

    def _load_rows(self) -> list[tuple[int, float]]:
        raw_rows: Sequence[Mapping[str, object]]
        if self.points is not None:
            raw_rows = self.points
        else:
            stored = list(self.store.list("account_equity", self.scope))
            if not stored:
                stored = list(self.store.list("paper_equity", self.scope))
            raw_rows = [row for _, row in stored if isinstance(row, Mapping)]
        parsed: list[tuple[int, float]] = []
        for row in raw_rows:
            try:
                ts = int(float(str(row.get("time") or 0)))
                eq = float(str(row.get("equity") or 0))
            except (ValueError, TypeError):
                continue
            parsed.append((ts, eq))
        parsed.sort(key=lambda item: item[0])
        return parsed

    @override
    def mouseMoveEvent(self, a0: QMouseEvent | None) -> None:
        event = require(a0)
        if not self._rendered_rows or self._plot_rect.width() <= 0:
            return
        x = event.position().x()
        if self._plot_rect.left() <= x <= self._plot_rect.right():
            ratio = (x - self._plot_rect.left()) / self._plot_rect.width()
            idx = round(ratio * max(0, len(self._rendered_rows) - 1))
            idx = max(0, min(len(self._rendered_rows) - 1, idx))
            if idx != self._hover_index:
                self._hover_index = idx
                self.update()
        elif self._hover_index is not None:
            self._hover_index = None
            self.update()
        super().mouseMoveEvent(event)

    @override
    def leaveEvent(self, a0: QEvent | None) -> None:
        if self._hover_index is not None:
            self._hover_index = None
            self.update()
        super().leaveEvent(a0)

    @override
    def paintEvent(self, a0: QPaintEvent | None) -> None:
        _ = require(a0)
        p = QPainter(self)
        render_hints(p)

        rect = QRectF(self.rect())
        bg_path = QPainterPath()
        bg_path.addRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 8.0, 8.0)
        p.fillPath(bg_path, QColor(color("chart_background")))
        p.setPen(QPen(QColor(color("border")), 1.0))
        p.drawPath(bg_path)

        p.setFont(font(12, bold=True))
        p.setPen(QColor(color("text_secondary")))
        p.drawText(QRectF(12, 6, max(120.0, rect.width() - 24), 20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.caption)

        rows = self._load_rows()
        self._rendered_rows = rows
        if not rows:
            p.setFont(font(12))
            p.setPen(QColor(color("text_muted")))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self.empty_text)
            return

        left = 14.0
        right = max(left + 20.0, rect.width() - 86.0)
        top = 32.0
        bottom = max(top + 20.0, rect.height() - 24.0)
        if right <= left + 10 or bottom <= top + 10:
            return
        self._plot_rect = QRectF(left, top, right - left, bottom - top)

        values = [val for _, val in rows]
        minimum, maximum = min(values), max(values)
        span = maximum - minimum
        if span <= 0:
            pad = max(1.0, abs(maximum) * 0.02)
            minimum -= pad
            maximum += pad
            span = maximum - minimum
        else:
            pad = span * 0.08
            minimum -= pad
            maximum += pad
            span = maximum - minimum

        # 柔和横向网格线与右侧刻度
        grid_color = QColor(color("border"))
        grid_color.setAlpha(110)
        grid_pen = QPen(grid_color, 1.0, Qt.PenStyle.DashLine)
        axis_font = font(11, latin=True)
        p.setFont(axis_font)
        for ratio in (0.0, 0.5, 1.0):
            y = top + (bottom - top) * ratio
            p.setPen(grid_pen)
            p.drawLine(QPointF(left, y), QPointF(right, y))
            val = maximum - span * ratio
            p.setPen(QColor(color("chart_axis")))
            p.drawText(
                QRectF(right + 6, y - 9, 76, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                f"{val:,.2f}",
            )

        # 坐标点
        n = len(rows)
        coords: list[QPointF] = []
        for idx, (_, value) in enumerate(rows):
            x = left + (right - left) * (idx / max(1, n - 1)) if n > 1 else (left + right) / 2.0
            y = bottom - ((value - minimum) / span) * (bottom - top)
            coords.append(QPointF(x, y))

        is_up = values[-1] >= values[0]
        stroke_color = QColor(color("positive" if is_up else "negative"))

        if n == 1:
            p.setPen(QPen(stroke_color, 2.0))
            p.drawLine(QPointF(left, coords[0].y()), QPointF(right, coords[0].y()))
            p.setBrush(stroke_color)
            p.drawEllipse(coords[0], 4.0, 4.0)
        else:
            line_path = QPainterPath()
            line_path.moveTo(coords[0])
            for pt in coords[1:]:
                line_path.lineTo(pt)

            fill_path = QPainterPath(line_path)
            fill_path.lineTo(QPointF(coords[-1].x(), bottom))
            fill_path.lineTo(QPointF(coords[0].x(), bottom))
            fill_path.closeSubpath()

            grad = QLinearGradient(0, top, 0, bottom)
            top_c = QColor(stroke_color)
            top_c.setAlpha(68)
            bot_c = QColor(stroke_color)
            bot_c.setAlpha(4)
            grad.setColorAt(0.0, top_c)
            grad.setColorAt(1.0, bot_c)
            p.fillPath(fill_path, grad)

            p.setPen(QPen(stroke_color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(line_path)

            # 末端高亮圆点
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(stroke_color)
            p.drawEllipse(coords[-1], 3.5, 3.5)

        # 底部时间刻度（起点 / 中点 / 终点）
        p.setFont(axis_font)
        p.setPen(QColor(color("chart_axis")))
        if n == 1:
            p.drawText(
                QRectF(left, bottom + 4, right - left, 16),
                Qt.AlignmentFlag.AlignCenter,
                _fmt_time_label(rows[0][0]),
            )
        else:
            p.drawText(QRectF(left, bottom + 4, 110, 16), Qt.AlignmentFlag.AlignLeft, _fmt_time_label(rows[0][0]))
            if n >= 3 and (right - left) >= 260:
                mid_ts = rows[n // 2][0]
                p.drawText(
                    QRectF((left + right) / 2.0 - 55, bottom + 4, 110, 16),
                    Qt.AlignmentFlag.AlignCenter,
                    _fmt_time_label(mid_ts),
                )
            p.drawText(
                QRectF(right - 110, bottom + 4, 110, 16),
                Qt.AlignmentFlag.AlignRight,
                _fmt_time_label(rows[-1][0]),
            )

        # 悬停十字准星与右上角实时读数
        if self._hover_index is not None and 0 <= self._hover_index < n:
            h_pt = coords[self._hover_index]
            h_ts, h_val = rows[self._hover_index]
            cross_c = QColor(color("text_muted"))
            cross_c.setAlpha(140)
            p.setPen(QPen(cross_c, 1.0, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(h_pt.x(), top), QPointF(h_pt.x(), bottom))

            glow = QColor(stroke_color)
            glow.setAlpha(70)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(glow)
            p.drawEllipse(h_pt, 7.0, 7.0)
            p.setBrush(stroke_color)
            p.drawEllipse(h_pt, 3.8, 3.8)

            delta = h_val - values[0]
            sign = "+" if delta > 0 else ""
            hud = f"{_fmt_time_label(h_ts)}  ·  {h_val:,.2f} U  ({sign}{delta:,.2f} U)"
            p.setFont(font(11, bold=True, latin=True))
            p.setPen(QColor(color("text")))
            p.drawText(
                QRectF(left + 130, 6, max(120.0, right - left - 130), 20),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                hud,
            )

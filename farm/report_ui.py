"""Native Qt page for fleet utilization and print-job history."""

from __future__ import annotations

import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, time, timedelta
from html import escape
from math import ceil
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QDate,
    QEasingCurve,
    QEvent,
    QModelIndex,
    QPointF,
    QRectF,
    QSignalBlocker,
    QSize,
    Qt,
    QVariantAnimation,
)
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDateEdit,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)


from .widgets import CheckBox, Select, palette

try:
    from a1risk.motion import animate as _animate, cancel as _cancel_animation
except ImportError:  # The plugin also runs independently and on older hosts.
    _animate = _cancel_animation = None


_BACKGROUND = "#111214"
_SURFACE = "#191a1e"
_CONTROL = "#22242a"
_LINE = "#303238"
_TEXT = "#e4e6eb"
_MUTED = "#a9acb5"
_UTILIZATION = "#b1c1df"
_COVERAGE = "#b0a396"
_CHART_KEYS = "左右方向键逐段查看，Home 和 End 跳转，Esc 关闭数据浮层"
_REVEAL_KEY = "trend_reveal"
_STATES = {
    "accepted": "已受理",
    "uploading": "上传中",
    "preparing": "准备中",
    "printing": "打印中",
    "paused": "已暂停",
    "finished": "设备已完成",
    "completed": "已完成",
    "clearing": "待清盘",
    "cleared": "已清盘",
    "failed": "失败",
    "rejected": "已拒绝",
    "interrupted": "已中断",
    "cancelled": "已取消",
    "idle": "空闲",
    "offline": "离线",
    "unknown": "状态未知",
}
_COLUMNS = (
    ("job", "任务名称", 144),
    ("name", "设备", 102),
    ("state", "状态", 83),
    ("start", "开始时间", 143),
    ("end", "结束时间", 143),
    ("cleared", "清盘时间", 143),
    ("material", "耗材", 119),
    ("grams", "用量（g）", 104),
    ("error", "错误", 155),
    ("group", "分组", 82),
    ("model", "机型", 82),
    ("serial", "序列号", 146),
    ("bed_leveling", "热床调平", 84),
    ("flow_cali", "流量校准", 84),
    ("device", "设备 ID", 110),
    ("id", "流水 ID", 140),
)
_NUMERIC_COLUMNS = {"start", "end", "cleared", "grams", "serial", "device", "id"}
_REPORT_STYLE = f"""
    QWidget#reportPage, QWidget#reportTrend, QWidget#reportHistory {{ background: {_BACKGROUND}; }}
    QTabWidget#reportTabs::pane {{ border: 0; border-top: 1px solid {_LINE}; }}
    QTabWidget#reportTabs QTabBar::tab {{
        color: {_MUTED}; background: transparent; padding: 7px 14px;
        border: 0; border-bottom: 2px solid transparent; }}
    QTabWidget#reportTabs QTabBar::tab:hover {{ color: {_TEXT}; }}
    QTabWidget#reportTabs QTabBar::tab:selected {{
        color: {_UTILIZATION}; border-bottom-color: {_UTILIZATION}; font-weight: 600; }}
    QWidget#reportPage QComboBox QLineEdit, QWidget#reportPage QDateEdit QLineEdit {{
        background: transparent; border: 0; padding: 0; min-height: 0; }}
    QFrame[reportPanel="true"] {{
        background: {_SURFACE}; border: 1px solid {_LINE}; border-radius: 8px; }}
    QLabel[reportCaption="true"], QWidget#reportPage QLabel#muted {{ color: {_MUTED}; }}
    QLabel[reportMetric] {{
        color: {_UTILIZATION}; font-family: "Cascadia Mono", "Consolas", monospace;
        font-size: 24px; font-weight: 600; }}
    QLabel[reportMetric="coverage"] {{ color: {_COVERAGE}; }}
    QLabel[reportLegend="printing"] {{ color: {_UTILIZATION}; }}
    QLabel[reportLegend="coverage"] {{ color: {_COVERAGE}; }}
    QTableView#reportTable {{
        background: {_SURFACE}; alternate-background-color: #1e2024;
        color: {_TEXT}; border: 1px solid {_LINE}; border-radius: 7px;
        selection-background-color: #333d50; selection-color: {_TEXT}; outline: 0; }}
    QTableView#reportTable::item {{ border-bottom: 1px solid {_LINE}; padding: 0 7px; }}
    QTableView#reportTable::item:hover {{ background: #292c33; }}
    QTableView#reportTable::item:selected {{ background: #333d50; color: {_TEXT}; }}
    QTableView#reportTable QHeaderView {{ background: {_CONTROL}; }}
    QTableView#reportTable QHeaderView::section {{
        background: {_CONTROL}; color: {_MUTED}; border: 0;
        border-bottom: 1px solid {_LINE}; padding: 6px 7px; font-weight: 600; }}
"""


def _numeric_font(font: QFont) -> QFont:
    result = QFont(font)
    fallback = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()
    result.setFamilies(["Cascadia Mono", "Consolas", fallback])
    return result


def _reduce_motion() -> bool:
    app = QApplication.instance()
    configured = app.property("a1ReduceMotion")
    if configured is not None:
        return bool(configured)
    return os.environ.get("A1_REDUCE_MOTION", "").strip().lower() in ("1", "true", "on", "yes")


def _percentage(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f}%"


def _date_time(value: float) -> datetime:
    return datetime.fromtimestamp(value)


def _local_midnight(day: QDate, offset: int = 0) -> float:
    return datetime.combine(day.toPython() + timedelta(days=offset), time.min).timestamp()


def _combo_value(combo: QComboBox):
    text = combo.currentText()
    current = combo.currentIndex()
    if current >= 0 and text == combo.itemText(current):
        return combo.itemData(current)
    text = text.strip()
    index = combo.findText(text)
    return combo.itemData(index) if index >= 0 else (text or None)


def _set_choices(combo: QComboBox, all_label: str, choices: list[tuple[str, str]]) -> None:
    selected = _combo_value(combo)
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem(all_label, None)
        for label, value in choices:
            combo.addItem(label, value)
        index = combo.findData(selected) if selected is not None else 0
        combo.setCurrentIndex(max(0, index))
        if index < 0 and combo.isEditable():
            combo.setEditText(selected)


class _TrendChart(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("利用率与采样覆盖率趋势图")
        self.setAccessibleDescription(_CHART_KEYS)
        self.setMinimumHeight(138)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.result: dict = {}
        self._filter_key: tuple[str, str | None] | None = None
        self._selected_index: int | None = None
        self._keyboard_selection = False
        self._reveal_pending = True
        self._has_revealed = False
        self._reveal_progress = 1.0
        self._reveal_series: tuple[tuple[QSize, float, QRectF], QPixmap] | None = None
        self._local_reveal = None
        if _animate is None:
            self._local_reveal = QVariantAnimation(self)
            self._local_reveal.setStartValue(0.0)
            self._local_reveal.setEndValue(1.0)
            self._local_reveal.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._local_reveal.valueChanged.connect(self._set_reveal_progress)

    def set_result(self, result: dict, filter_key: tuple[str, str | None]) -> None:
        self._reveal_series = None
        if filter_key != self._filter_key:
            self._filter_key = filter_key
            self._reveal_pending = True
            self._select_point(None)
            self._finish_reveal()
        self.result = result
        count = len(self._points())
        if not count:
            self._select_point(None)
            self._finish_reveal()
        elif self._selected_index is not None:
            self._select_point(min(self._selected_index, count - 1), keyboard=self._keyboard_selection)
        self._start_reveal_if_needed()
        self.update()

    def _points(self) -> list[dict]:
        return self.result.get("points", []) if self.result.get("observed_seconds") else []

    def _start_reveal_if_needed(self) -> None:
        if not self._reveal_pending or not self.isVisible():
            return
        points = self._points()
        if not points:
            return
        self._reveal_pending = False
        duration = 230 if self._has_revealed else 360
        self._has_revealed = True
        if _reduce_motion():
            self._finish_reveal()
            return
        # Prepare the unchanged curves before the clock starts its first frame.
        plot = self._plot(QFontMetrics(_numeric_font(self.font()), self))
        if plot.width() > 0 and plot.height() > 0:
            self._reveal_pixmap(plot, points)
        if _animate is not None:
            _animate(self, _REVEAL_KEY, 0.0, 1.0, self._set_reveal_progress,
                     duration, curve=QEasingCurve.Type.OutCubic)
        elif self._local_reveal is not None:
            self._local_reveal.setDuration(duration)
            self._set_reveal_progress(0.0)
            self._local_reveal.start()

    def _set_reveal_progress(self, progress: float) -> None:
        self._reveal_progress = progress
        self.update()

    def _finish_reveal(self) -> None:
        self._reveal_series = None
        if _cancel_animation is not None:
            _cancel_animation(self, _REVEAL_KEY)
        elif self._local_reveal is not None:
            self._local_reveal.stop()
        if self._reveal_progress != 1.0:
            self._set_reveal_progress(1.0)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._start_reveal_if_needed()

    def hideEvent(self, event) -> None:
        self._finish_reveal()
        self._select_point(None)
        self.unsetCursor()
        super().hideEvent(event)

    def _plot(self, metrics: QFontMetrics) -> QRectF:
        label_width = metrics.horizontalAdvance("100%")
        return QRectF(
            label_width + 11,
            11,
            self.width() - label_width - 29,
            self.height() - metrics.height() - 23,
        )

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setFont(_numeric_font(self.font()))
        metrics = painter.fontMetrics()
        plot = self._plot(metrics)
        if plot.width() <= 0 or plot.height() <= 0:
            return
        if self.hasFocus():
            painter.setPen(QPen(QColor("#626c80"), 1))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 5, 5)
        points = self._points()
        if not points:
            painter.setFont(self.font())
            painter.setPen(QColor(_MUTED))
            painter.drawText(plot, Qt.AlignmentFlag.AlignCenter, "暂无趋势数据")
            return

        label_width = metrics.horizontalAdvance("100%")
        divisions = 4 if plot.width() >= 260 else 2
        for amount in (0, 25, 50, 75, 100):
            y = plot.bottom() - plot.height() * amount / 100
            painter.setPen(QColor(_LINE))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor(_MUTED))
            painter.drawText(
                QRectF(plot.left() - label_width - 8, y - metrics.height() / 2, label_width, metrics.height()),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{amount}%",
            )

        for index in range(divisions + 1):
            x = plot.left() + plot.width() * index / divisions
            painter.setPen(QColor(_LINE))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))

        index = self._selected_index
        if index is not None:
            x = self._point_x(plot, index, len(points))
            painter.setPen(QPen(QColor(_MUTED), 1, Qt.PenStyle.DotLine))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))

        painter.save()
        revealing = self._reveal_progress < 1.0
        if revealing or self._reveal_series is not None:
            if revealing:
                painter.setClipRect(QRectF(0, 0, plot.left() + plot.width() * self._reveal_progress, self.height()))
                painter.setOpacity(0.55 + 0.45 * self._reveal_progress)
            painter.drawPixmap(0, 0, self._reveal_pixmap(plot, points))
            if not revealing:
                self._reveal_series = None
        else:
            self._draw_series(painter, plot, points)
        painter.restore()

        painter.setPen(QColor(_MUTED))
        time_format = "%H:%M" if self.result["period"] == "24h" else "%m-%d"
        for tick in range(divisions + 1):
            fraction = tick / divisions
            stamp = self.result["start"] + fraction * (self.result["end"] - self.result["start"])
            text = _date_time(stamp).strftime(time_format)
            width = metrics.horizontalAdvance(text)
            x = plot.left() + plot.width() * fraction - width / 2
            painter.drawText(
                QPointF(max(0, min(x, self.width() - width)), plot.bottom() + metrics.height() + 6), text
            )

        if index is not None:
            self._draw_inspection(painter, plot, index, points)

    @staticmethod
    def _point_x(plot: QRectF, index: int, count: int) -> float:
        return plot.left() + plot.width() * (index + 0.5) / count

    def _reveal_pixmap(self, plot: QRectF, points: list[dict]) -> QPixmap:
        ratio = self.devicePixelRatioF()
        key = (self.size(), ratio, plot)
        if self._reveal_series is None or self._reveal_series[0] != key:
            pixmap = QPixmap(ceil(self.width() * ratio), ceil(self.height() * ratio))
            pixmap.setDevicePixelRatio(ratio)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            self._draw_series(painter, plot, points)
            painter.end()
            self._reveal_series = (key, pixmap)
        return self._reveal_series[1]

    def _draw_series(self, painter: QPainter, plot: QRectF, points: list[dict]) -> None:
        for key, color, style in (
            ("coverage", _COVERAGE, Qt.PenStyle.DashLine),
            ("utilization", _UTILIZATION, Qt.PenStyle.SolidLine),
        ):
            path = QPainterPath()
            has_previous = False
            isolated_points = []
            hovered_point = None
            for index, point in enumerate(points):
                value = point[key]
                if value is None:
                    has_previous = False
                    continue
                at = QPointF(
                    self._point_x(plot, index, len(points)),
                    plot.bottom() - plot.height() * value / 100,
                )
                if has_previous:
                    path.lineTo(at)
                else:
                    path.moveTo(at)
                    if index + 1 == len(points) or points[index + 1][key] is None:
                        isolated_points.append(at)
                has_previous = True
                if index == self._selected_index:
                    hovered_point = at
            painter.setPen(QPen(QColor(color), 2, style, Qt.PenCapStyle.RoundCap))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(color))
            for at in isolated_points:
                painter.drawEllipse(at, 2, 2)
            if hovered_point is not None:
                painter.setPen(QPen(QColor(_SURFACE), 2))
                painter.drawEllipse(hovered_point, 4.5, 4.5)

    def _inspection(self, index: int, points: list[dict]) -> tuple[str, str, str]:
        point = points[index]
        begin = _date_time(point["time"]).strftime("%m-%d %H:%M")
        end = _date_time(
            points[index + 1]["time"] if index + 1 < len(points) else self.result["end"]
        ).strftime("%m-%d %H:%M")
        return f"{begin} 至 {end}", _percentage(point["utilization"]), _percentage(point["coverage"])

    def _draw_inspection(self, painter: QPainter, plot: QRectF, index: int, points: list[dict]) -> None:
        interval, utilization, coverage = self._inspection(index, points)
        number_font = painter.font()
        number_metrics = painter.fontMetrics()
        text_font = self.font()
        text_metrics = QFontMetrics(text_font)
        row_height = max(number_metrics.height(), text_metrics.height()) + 3
        width = max(
            number_metrics.horizontalAdvance(interval),
            text_metrics.horizontalAdvance("采样覆盖率") + 18 + number_metrics.horizontalAdvance("100.0%"),
        ) + 22
        point_x = self._point_x(plot, index, len(points))
        x = point_x + 12 if point_x + 12 + width <= self.width() - 4 else point_x - 12 - width
        card = QRectF(max(4, x), plot.top() + 5, width, row_height * 3 + 14)
        painter.setPen(QPen(QColor("#444955"), 1))
        painter.setBrush(QColor("#252831"))
        painter.drawRoundedRect(card, 6, 6)
        line = card.adjusted(11, 7, -11, 0)
        line.setHeight(row_height)
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        painter.setPen(QColor(_TEXT))
        painter.drawText(line, left, interval)
        for label, value, color in (
            ("利用率", utilization, _UTILIZATION),
            ("采样覆盖率", coverage, _COVERAGE),
        ):
            line.translate(0, row_height)
            painter.setFont(text_font)
            painter.setPen(QColor(_TEXT))
            painter.drawText(line, left, label)
            painter.setFont(number_font)
            painter.setPen(QColor(color))
            painter.drawText(line, right, value)

    def _select_point(self, index: int | None, *, keyboard: bool = False) -> None:
        changed = (index, keyboard) != (self._selected_index, self._keyboard_selection)
        self._selected_index = index
        self._keyboard_selection = keyboard
        if index is not None:
            self._finish_reveal()
        if keyboard and index is not None:
            interval, utilization, coverage = self._inspection(index, self._points())
            self.setAccessibleDescription(f"{interval}，利用率 {utilization}，采样覆盖率 {coverage}。{_CHART_KEYS}")
        elif self.accessibleDescription() != _CHART_KEYS:
            self.setAccessibleDescription(_CHART_KEYS)
        if changed:
            self.update()

    def mouseMoveEvent(self, event) -> None:
        plot = self._plot(QFontMetrics(_numeric_font(self.font())))
        points = self._points()
        if not points or not plot.contains(event.position()):
            self._leave_plot()
            return
        fraction = (event.position().x() - plot.left()) / plot.width()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._select_point(min(len(points) - 1, int(fraction * len(points))))

    def event(self, event) -> bool:
        if (
            event.type() == QEvent.Type.ShortcutOverride
            and event.key() == Qt.Key.Key_Escape
            and self._selected_index is not None
        ):
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        count = len(self._points())
        if key == Qt.Key.Key_Escape and self._selected_index is not None:
            self._select_point(None)
        elif count and key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End):
            if key == Qt.Key.Key_Home:
                index = 0
            elif key == Qt.Key.Key_End:
                index = count - 1
            elif key == Qt.Key.Key_Right:
                index = 0 if self._selected_index is None else min(count - 1, self._selected_index + 1)
            else:
                index = count - 1 if self._selected_index is None else max(0, self._selected_index - 1)
            self._select_point(index, keyboard=True)
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        if self._keyboard_selection:
            self._select_point(None)
        self.update()

    def _leave_plot(self) -> None:
        self.unsetCursor()
        if not self._keyboard_selection:
            self._select_point(None)

    def leaveEvent(self, event) -> None:
        self._leave_plot()
        super().leaveEvent(event)


class _HistoryFilters(QWidget):
    def __init__(self, fields: tuple[tuple[str, QWidget], ...]) -> None:
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(8)
        self._cells = []
        for label, field in fields:
            cell = QWidget()
            row = QHBoxLayout(cell)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            caption = QLabel(label)
            caption.setBuddy(field)
            field.setAccessibleName(label)
            row.addWidget(caption)
            row.addWidget(field, 1)
            self._cells.append(cell)
        self._columns = 0
        self._arrange(2)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        # Use the two-column minimum even while the active grid has four columns.
        self.setMinimumWidth(self._minimum_width(2))
        self._arrange_for_width(self.width())

    def _minimum_width(self, columns: int) -> int:
        return sum(
            max(cell.minimumSizeHint().width() for cell in self._cells[column::columns])
            for column in range(columns)
        ) + (columns - 1) * self._grid.spacing()

    def _arrange(self, columns: int) -> None:
        if columns == self._columns:
            return
        self._columns = columns
        for cell in self._cells:
            self._grid.removeWidget(cell)
        for column in range(4):
            self._grid.setColumnStretch(column, int(column < columns))
        for index, cell in enumerate(self._cells):
            self._grid.addWidget(cell, index // columns, index % columns)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._arrange_for_width(event.size().width())

    def _arrange_for_width(self, width: int) -> None:
        self._arrange(4 if width >= max(632, self._minimum_width(4) + 24) else 2)


def _display_job_value(key: str, value) -> str:
    if value is None or value == "":
        return "—"
    if key in ("start", "end", "cleared"):
        try:
            return _date_time(value).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return str(value)
    if key in ("bed_leveling", "flow_cali"):
        return "开启" if value else "关闭"
    if key == "state":
        return _STATES.get(value, value)
    if isinstance(value, dict):
        return "，".join(f"{name} {amount}" for name, amount in value.items())
    if isinstance(value, list):
        return "，".join(str(item) for item in value)
    return str(value)


class _JobsModel(QAbstractTableModel):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.rows: list[dict] = []
        self._number_font = _numeric_font(parent.font())

    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(_COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return _COLUMNS[section][1]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        key = _COLUMNS[index.column()][0]
        if key in _NUMERIC_COLUMNS and role == Qt.ItemDataRole.FontRole:
            return self._number_font
        if key == "grams" and role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            row = self.rows[index.row()]
            value = row.get(key)
            if key == "name" and not value:
                value = row.get("device")
            text = _display_job_value(key, value)
            if role == Qt.ItemDataRole.ToolTipRole:
                return f"<qt>{escape(text)}</qt>"
            return text
        return None


class ReportPage(QWidget):
    """Embeddable native page. Use reload() when the active device roster changes."""

    def __init__(self, reports, parent: QWidget | None = None, *, admin: bool = True) -> None:
        super().__init__(parent)
        self._reports = reports
        self._admin = admin
        self.setObjectName("reportPage")
        palette(self)
        self.setStyleSheet(_REPORT_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._tabs = QTabWidget()
        self._tabs.setObjectName("reportTabs")
        layout.addWidget(self._tabs)
        self._tabs.addTab(self._make_trend(), "趋势统计")
        if self._admin:
            self._tabs.addTab(self._make_history(), "打印流水")
        self._tabs.currentChanged.connect(self._refresh_current)
        self.reload([])

    def _make_trend(self) -> QWidget:
        page = QWidget()
        page.setObjectName("reportTrend")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(15, 12, 15, 12)
        layout.setSpacing(9)
        controls = QHBoxLayout()
        self._period = Select()
        for label, value in (("过去 24 小时", "24h"), ("过去 7 天", "7d"), ("过去 30 天", "30d")):
            self._period.addItem(label, value)
        self._period.setAccessibleName("趋势时间范围")
        controls.addWidget(self._period)
        self._trend_group = Select()
        self._trend_group.setAccessibleName("趋势设备分组")
        self._trend_group.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._trend_group.setMinimumContentsLength(6)
        controls.addWidget(self._trend_group)
        controls.addStretch()
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self._refresh_trend)
        controls.addWidget(refresh)
        layout.addLayout(controls)

        cards = QHBoxLayout()
        self._metrics: dict[str, QLabel] = {}
        for key, label in (("live", "实时利用率"), ("utilization", "时段利用率"), ("coverage", "采样覆盖率")):
            card = QFrame()
            card.setProperty("reportPanel", True)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(12, 8, 12, 8)
            card_layout.setSpacing(3)
            caption = QLabel(label)
            caption.setProperty("reportCaption", True)
            card_layout.addWidget(caption)
            value = QLabel("—")
            value.setAccessibleName(label)
            value.setProperty("reportMetric", key)
            self._metrics[key] = value
            card_layout.addWidget(value)
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        chart_panel = QFrame()
        chart_panel.setProperty("reportPanel", True)
        chart_layout = QVBoxLayout(chart_panel)
        chart_layout.setContentsMargins(11, 9, 11, 5)
        chart_layout.setSpacing(4)
        legend = QHBoxLayout()
        legend.setSpacing(14)
        for kind, label in (("printing", "实线 · 利用率"), ("coverage", "虚线 · 采样覆盖率")):
            item = QLabel(label)
            item.setProperty("reportLegend", kind)
            legend.addWidget(item)
        legend.addStretch()
        chart_layout.addLayout(legend)
        self._chart = _TrendChart()
        chart_layout.addWidget(self._chart, 1)
        layout.addWidget(chart_panel, 1)
        self._trend_status = QLabel()
        self._trend_status.setObjectName("muted")
        self._trend_status.setWordWrap(True)
        self._trend_status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._trend_status)
        self._period.currentIndexChanged.connect(self._refresh_trend)
        self._trend_group.currentIndexChanged.connect(self._refresh_trend)
        return page

    def _make_history(self) -> QWidget:
        page = QWidget()
        page.setObjectName("reportHistory")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(13, 12, 13, 12)
        layout.setSpacing(8)
        self._device = Select()
        self._group = Select()
        self._model = Select()
        self._state = Select()
        for combo in (self._device, self._group, self._model, self._state):
            combo.setEditable(True)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(6)
        _set_choices(self._state, "全部状态", [(label, value) for value, label in _STATES.items()])
        self._job = QLineEdit()
        self._job.setPlaceholderText("输入关键词")
        self._job.returnPressed.connect(self._refresh_history)
        self._material = QLineEdit()
        self._material.setPlaceholderText("如 PLA, PETG")
        self._material.setToolTip("多个耗材用逗号或顿号隔开，筛选同时使用这些耗材的任务")
        self._material.returnPressed.connect(self._refresh_history)
        today = QDate.currentDate()
        self._after = QDateEdit(today.addDays(-7))
        self._before = QDateEdit(today)
        for date in (self._after, self._before):
            date.setCalendarPopup(True)
            date.setDisplayFormat("yyyy-MM-dd")
            date.setEnabled(False)
        fields = (
            ("设备", self._device),
            ("分组", self._group),
            ("机型", self._model),
            ("状态", self._state),
            ("任务", self._job),
            ("耗材", self._material),
            ("起始日", self._after),
            ("截止日", self._before),
        )
        layout.addWidget(_HistoryFilters(fields))

        actions = QHBoxLayout()
        self._limit_date = CheckBox("按任务开始日期筛选")
        self._limit_date.toggled.connect(self._after.setEnabled)
        self._limit_date.toggled.connect(self._before.setEnabled)
        actions.addWidget(self._limit_date)
        actions.addStretch()
        query = QPushButton("查询")
        query.setObjectName("primary")
        query.clicked.connect(self._refresh_history)
        actions.addWidget(query)
        export = QPushButton("导出 CSV")
        export.clicked.connect(self._export_history)
        actions.addWidget(export)
        layout.addLayout(actions)

        self._table = QTableView()
        self._table.setAccessibleName("打印流水表")
        self._table.setObjectName("reportTable")
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._table.setShowGrid(False)
        self._table.setWordWrap(False)
        self._table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._table.verticalHeader().hide()
        self._table.verticalHeader().setDefaultSectionSize(29)
        self._jobs = _JobsModel(self._table)
        self._table.setModel(self._jobs)
        for index, (_, _, width) in enumerate(_COLUMNS):
            self._table.setColumnWidth(index, width)
        layout.addWidget(self._table, 1)
        self._history_status = QLabel()
        self._history_status.setObjectName("muted")
        self._history_status.setTextFormat(Qt.TextFormat.PlainText)
        self._history_status.setWordWrap(True)
        layout.addWidget(self._history_status)
        return page

    def reload(self, devices: list[dict] | None = None) -> None:
        """Refresh the visible tab, optionally replacing selectable devices and groups."""
        if devices is not None:
            groups = sorted({row.get("group") or "" for row in devices}, key=str.casefold)
            group_choices = [(name or "未分组", name) for name in groups]
            _set_choices(self._trend_group, "全部分组", group_choices)
            if self._admin:
                names = [row.get("name") or row["id"] for row in devices]
                name_counts = Counter(names)
                device_choices = [
                    (f"{name} · {row['id']}" if name_counts[name] > 1 else name, row["id"])
                    for row, name in zip(devices, names)
                ]
                device_choices.sort(key=lambda item: item[0].casefold())
                models = sorted({row["model"] for row in devices if row.get("model")}, key=str.casefold)
                _set_choices(self._device, "全部设备", device_choices)
                _set_choices(self._group, "全部分组", group_choices)
                _set_choices(self._model, "全部机型", [(name, name) for name in models])
        self._refresh_current()

    def _refresh_current(self) -> None:
        if self._tabs.currentIndex() == 0:
            self._refresh_trend()
        elif self._admin:
            self._refresh_history()

    def _refresh_trend(self) -> None:
        period = self._period.currentData()
        group = self._trend_group.currentData()
        filter_key = (period, group)
        try:
            result = self._reports.trend(period, group)
        except (OSError, sqlite3.Error, ValueError) as error:
            self._chart.set_result({}, filter_key)
            for value in self._metrics.values():
                value.setText("—")
            self._trend_status.setText(f"读取统计失败（{error}）")
            return

        self._chart.set_result(result, filter_key)
        for key, value in self._metrics.items():
            value.setText(_percentage(result[key]))
        if not result["observed_seconds"]:
            self._trend_status.setText("采集到设备状态后会显示历史变化。")
            return
        durations = [
            f"{label} {result[key] / 3600:.2f} h"
            for key, label in (
                ("online_seconds", "在线"),
                ("offline_seconds", "离线"),
                ("unknown_seconds", "状态未知"),
                ("uncovered_seconds", "未覆盖"),
            )
        ]
        self._trend_status.setText("设备累计时间　" + "　|　".join(durations))

    def _filters(self) -> dict:
        filters = {
            key: _combo_value(combo)
            for key, combo in (
                ("device", self._device),
                ("group", self._group),
                ("model", self._model),
                ("state", self._state),
            )
        }
        filters["job"] = self._job.text().strip() or None
        filters["material"] = [
            part.strip() for part in re.split(r"[,，、]", self._material.text()) if part.strip()
        ]
        if self._limit_date.isChecked():
            if self._after.date() > self._before.date():
                raise ValueError("起始日必须早于或等于截止日")
            filters["after"] = _local_midnight(self._after.date())
            filters["before"] = _local_midnight(self._before.date(), offset=1)
        return filters

    def _refresh_history(self) -> None:
        if not self._admin:
            return
        try:
            rows = self._reports.search(**self._filters())
        except (OSError, sqlite3.Error, ValueError) as error:
            self._jobs.set_rows([])
            self._history_status.setText(f"查询失败（{error}）")
            return
        self._jobs.set_rows(rows)
        self._history_status.setText(f"共 {len(rows)} 条流水" if rows else "没有符合筛选条件的打印流水")

    def _export_history(self) -> None:
        if not self._admin:
            return
        try:
            filters = self._filters()
            selected, _ = QFileDialog.getSaveFileName(
                self, "导出打印流水", "打印流水.csv", "CSV 文件 (*.csv)"
            )
            if not selected:
                return
            path = Path(selected)
            if not path.suffix:
                path = path.with_suffix(".csv")
            count = self._reports.export(path, **filters)
        except (OSError, sqlite3.Error, ValueError) as error:
            self._history_status.setText(f"导出失败（{error}）")
            return
        self._history_status.setText(f"已导出 {count} 条流水到 {path.name}")

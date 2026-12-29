"""Native Qt page for fleet utilization and print-job history."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from datetime import datetime, time, timedelta
from html import escape
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QDate, QModelIndex, QPointF, QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QTableView,
    QToolTip,
    QVBoxLayout,
    QWidget,
)


from .widgets import CheckBox


_TEAL = "#087F72"
_COVERAGE = "#516A83"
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
_REPORT_STYLE = """
    QWidget#reportPage, QWidget#reportTrend, QWidget#reportHistory { background: #fff; }
    QWidget#reportPage QLabel, QWidget#reportPage QCheckBox { color: #253736; }
    QWidget#reportPage QLabel#muted { color: #516361; }
    QWidget#reportPage QComboBox, QWidget#reportPage QLineEdit, QWidget#reportPage QDateEdit {
        color: #253736; background: #fff; border: 1px solid #b8c9c6; border-radius: 4px; padding: 3px; }
    QWidget#reportPage QComboBox QLineEdit { border: 0; padding: 0; }
    QWidget#reportPage QDateEdit:disabled { color: #687875; background: #f2f6f5; }
    QWidget#reportPage QPushButton { color: #253736; background: #eef5f3;
        border: 1px solid #b8c9c6; border-radius: 4px; padding: 4px 11px; }
    QWidget#reportPage QPushButton#primary { color: #fff; background: #087f72; border-color: #087f72; }
    QTabWidget#reportTabs::pane { border: 1px solid #dce5e3; background: #fff; }
    QTabWidget#reportTabs QTabBar::tab { background: #f2f6f5; color: #344745;
        padding: 6px 15px; border-bottom: 2px solid #dce5e3; }
    QTabWidget#reportTabs QTabBar::tab:selected { background: #fff; color: #087f72;
        border-bottom: 2px solid #087f72; }
    QFrame[reportCard="true"] { background: #f4f9f8; border: 1px solid #dce9e6; border-radius: 7px; }
    QWidget#reportPage QLabel[reportMetric="true"] { color: #087f72; font-size: 22px; font-weight: bold; }
    QWidget#reportPage QLabel[reportLegend="printing"] { color: #087f72; }
    QWidget#reportPage QLabel[reportLegend="coverage"] { color: #516a83; }
    QTableView#reportTable { background: #fff; alternate-background-color: #f5f9f8;
        color: #253736; border: 1px solid #dce5e3; gridline-color: #e6edeb;
        selection-background-color: #d6eee9; selection-color: #193c36; }
    QTableView#reportTable QHeaderView::section { background: #f2f6f5; color: #344745;
        border: 0; border-right: 1px solid #dce5e3; border-bottom: 1px solid #dce5e3; padding: 4px; }
"""


def _light_palette() -> QPalette:
    palette = QPalette()
    role = QPalette.ColorRole
    for member, color in (
        (role.Window, "#ffffff"),
        (role.Base, "#ffffff"),
        (role.AlternateBase, "#f5f9f8"),
        (role.WindowText, "#253736"),
        (role.Text, "#253736"),
        (role.ButtonText, "#253736"),
        (role.Button, "#eef5f3"),
        (role.PlaceholderText, "#627773"),
        (role.Highlight, "#d6eee9"),
        (role.HighlightedText, "#193c36"),
        (role.ToolTipBase, "#f4f9f8"),
        (role.ToolTipText, "#253736"),
    ):
        palette.setColor(member, QColor(color))
    for member in (role.WindowText, role.Text, role.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, member, QColor("#687875"))
    return palette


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
        self.setMinimumHeight(215)
        self.setMouseTracking(True)
        self.result: dict = {}

    def set_result(self, result: dict) -> None:
        self.result = result
        self.update()

    def _plot(self) -> QRectF:
        return QRectF(
            self.fontMetrics().horizontalAdvance("100%") + 16,
            13,
            self.width() - self.fontMetrics().horizontalAdvance("100%") - 39,
            self.height() - 45,
        )

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        plot = self._plot()
        if plot.width() <= 0 or plot.height() <= 0:
            return
        points = self.result.get("points", [])
        if not self.result.get("observed_seconds"):
            painter.setPen(QColor("#516361"))
            painter.drawText(plot, Qt.AlignmentFlag.AlignCenter, "暂无趋势数据")
            return

        metrics = painter.fontMetrics()
        for amount in (0, 25, 50, 75, 100):
            y = plot.bottom() - plot.height() * amount / 100
            painter.setPen(QColor("#e0e8e6"))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor("#516361"))
            label = f"{amount}%"
            painter.drawText(
                QPointF(plot.left() - metrics.horizontalAdvance(label) - 8, y + metrics.ascent() / 2 - 1),
                label,
            )

        for key, color, style in (
            ("coverage", _COVERAGE, Qt.PenStyle.DashLine),
            ("utilization", _TEAL, Qt.PenStyle.SolidLine),
        ):
            painter.setPen(QPen(QColor(color), 2, style))
            previous = None
            for index, point in enumerate(points):
                value = point[key]
                if value is None:
                    previous = None
                    continue
                at = QPointF(
                    plot.left() + plot.width() * (index + 0.5) / len(points),
                    plot.bottom() - plot.height() * value / 100,
                )
                if previous is not None:
                    painter.drawLine(previous, at)
                painter.drawEllipse(at, 1.4, 1.4)
                previous = at

        painter.setPen(QColor("#516361"))
        time_format = "%H:%M" if self.result["period"] == "24h" else "%m-%d"
        for index in range(5):
            fraction = index / 4
            stamp = self.result["start"] + fraction * (self.result["end"] - self.result["start"])
            text = _date_time(stamp).strftime(time_format)
            width = metrics.horizontalAdvance(text)
            x = plot.left() + plot.width() * fraction - width / 2
            painter.drawText(
                QPointF(max(0, min(x, self.width() - width)), plot.bottom() + metrics.height() + 6), text
            )

    def mouseMoveEvent(self, event) -> None:
        plot = self._plot()
        points = self.result.get("points", [])
        if not self.result.get("observed_seconds") or not plot.contains(event.position()):
            QToolTip.hideText()
            return
        fraction = (event.position().x() - plot.left()) / plot.width()
        index = min(len(points) - 1, int(fraction * len(points)))
        point = points[index]
        begin = _date_time(point["time"]).strftime("%m-%d %H:%M")
        end = _date_time(
            points[index + 1]["time"] if index + 1 < len(points) else self.result["end"]
        ).strftime("%m-%d %H:%M")
        QToolTip.showText(
            event.globalPosition().toPoint(),
            f"{begin} 至 {end}\n利用率 {_percentage(point['utilization'])}"
            f"\n采样覆盖率 {_percentage(point['coverage'])}",
            self,
        )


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
        if index.isValid() and role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            key = _COLUMNS[index.column()][0]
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
        self.setPalette(_light_palette())
        self.setStyleSheet(_REPORT_STYLE)
        self.setMinimumSize(830, 530)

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
        self._period = QComboBox()
        for label, value in (("过去 24 小时", "24h"), ("过去 7 天", "7d"), ("过去 30 天", "30d")):
            self._period.addItem(label, value)
        self._period.setAccessibleName("趋势时间范围")
        controls.addWidget(self._period)
        self._trend_group = QComboBox()
        self._trend_group.setAccessibleName("趋势设备分组")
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
            card.setProperty("reportCard", True)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(12, 6, 12, 6)
            card_layout.setSpacing(0)
            card_layout.addWidget(QLabel(label))
            value = QLabel("—")
            value.setAccessibleName(label)
            value.setProperty("reportMetric", True)
            self._metrics[key] = value
            card_layout.addWidget(value)
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        legend = QHBoxLayout()
        for kind, label in (("printing", "实线 · 利用率"), ("coverage", "虚线 · 采样覆盖率")):
            item = QLabel(label)
            item.setProperty("reportLegend", kind)
            legend.addWidget(item)
        legend.addStretch()
        layout.addLayout(legend)
        self._chart = _TrendChart()
        layout.addWidget(self._chart, 1)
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
        filters = QGridLayout()
        self._device = QComboBox()
        self._group = QComboBox()
        self._model = QComboBox()
        self._state = QComboBox()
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
        for index, (label, field) in enumerate(fields):
            cell = QHBoxLayout()
            caption = QLabel(label)
            caption.setBuddy(field)
            field.setAccessibleName(label)
            cell.addWidget(caption)
            cell.addWidget(field, 1)
            filters.addLayout(cell, index // 4, index % 4)
        for column in range(4):
            filters.setColumnStretch(column, 1)
        layout.addLayout(filters)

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
        self._table.setWordWrap(False)
        self._table.verticalHeader().hide()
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
        try:
            result = self._reports.trend(self._period.currentData(), self._trend_group.currentData())
        except (OSError, sqlite3.Error, ValueError) as error:
            self._chart.set_result({})
            for value in self._metrics.values():
                value.setText("—")
            self._trend_status.setText(f"读取统计失败（{error}）")
            return

        self._chart.set_result(result)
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

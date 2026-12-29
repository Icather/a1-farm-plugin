"""Small, native desktop controls shared across pages."""

from __future__ import annotations
import datetime as dt
from PySide6.QtCore import Qt, Signal, QObject, QRunnable, QThreadPool
from PySide6.QtGui import QColor, QPalette, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QStyle,
    QStyleOptionButton,
)

CSS = """
QMainWindow#center, QWidget#desk, QDialog {background:#f4f7f8;color:#192d36;}
QWidget {font-family:'Microsoft YaHei UI','Noto Sans CJK SC';font-size:13px;color:#243847;}
QLabel {background:transparent;color:#263c46;padding:0;}
QFrame#sheet,QWidget#sheet {background:#fff;border:1px solid #e1e8ea;border-radius:9px;}
QLabel#title {color:#142e38;font-size:19px;font-weight:700;}
QLabel#muted {color:#687d86;font-size:12px;}
QLabel#warning {color:#a85823;font-size:12px;}
QLabel#key {color:#00796e;font-weight:600;}
QLabel#number {color:#183642;font-size:23px;font-weight:700;}
QLabel#small {font-size:11px;color:#637980;}
QLabel#brand {color:#102f36;font-size:17px;font-weight:700;}
QPushButton {background:white;color:#243f49;border:1px solid #d5e0e3;padding:6px 12px;border-radius:6px;font-weight:500;min-height:18px;}
QPushButton:hover {border-color:#178778;color:#076f63;background:#f1fbf8;}
QPushButton:pressed {background:#deefed;}
QPushButton:checked {background:#dff3ef;border-color:#b2e1da;color:#036b5e;}
QPushButton#primary {background:#087f72;color:white;border-color:#087f72;font-weight:600;}
QPushButton#primary:hover {background:#046e64;}
QPushButton#danger {background:#fff7f4;color:#a53c2e;border-color:#f0d0c8;}
QPushButton#link {background:transparent;color:#08796d;border:0;padding:4px 6px;}
QPushButton:disabled,QPushButton#primary:disabled,QPushButton#danger:disabled {color:#94a6ad;background:#edf2f4;border-color:#e4ebee;}
QPushButton#nav {text-align:left;padding:10px 14px;background:transparent;border:0;color:#536871;font-size:14px;}
QPushButton#nav:checked {background:#e0f2ef;color:#046f63;font-weight:700;}
QPushButton#nav:hover {background:#ebf6f3;}
QPushButton::menu-indicator {width:8px;subcontrol-position:right center;right:3px;}
QLineEdit,QSpinBox,QDoubleSpinBox,QComboBox,QDateEdit,QPlainTextEdit,QTextEdit {background:white;color:#203942;border:1px solid #d5e1e5;border-radius:5px;padding:5px 7px;min-height:19px;selection-background-color:#148a7b;selection-color:white;}
QComboBox {padding-right:22px;}
QLineEdit:focus,QComboBox:focus,QSpinBox:focus {border-color:#198c79;}
QComboBox QAbstractItemView,QMenu,QListWidget {background:#fff;color:#233843;border:1px solid #dee6e9;selection-background-color:#dcf3ef;selection-color:#124841;}
QMenu::item {padding:7px 22px;}
QMenu::item:selected {background:#e5f4f1;color:#0b695c;}
QTableWidget {background:white;alternate-background-color:#fafcfc;border:1px solid #dae5e8;border-radius:6px;gridline-color:#edf1f2;selection-color:#124841;selection-background-color:#e0f3ef;outline:0;}
QTableWidget::item {border:0;border-bottom:1px solid #eef2f4;padding:5px;}
QTableWidget::item:selected {background:#e2f4f1;color:#125b52;}
QHeaderView::section {background:#f0f5f6;color:#5c737d;border:0;padding:8px 6px;text-align:left;font-weight:600;font-size:12px;}
QTableCornerButton::section {background:#f0f5f6;border:0;}
QCheckBox,QRadioButton {spacing:6px;background:transparent;}
QCheckBox::indicator {width:14px;height:14px;}
QCheckBox::indicator:unchecked {background:#fff;border:1px solid #91a8ad;border-radius:3px;}
QCheckBox::indicator:unchecked:hover {border-color:#087f72;}
QCheckBox::indicator:checked {background:#087f72;border:1px solid #087f72;border-radius:3px;}
QCheckBox::indicator:disabled {border:1px solid #d4e1e2;background:#edf1f2;}
QTabWidget::pane {border:0;}
QTabBar::tab {padding:9px 17px;color:#617781;border-bottom:2px solid transparent;}
QTabBar::tab:selected {color:#087f72;border-color:#087f72;font-weight:700;}
QProgressBar {background:#e7edef;color:#253840;border:0;border-radius:4px;text-align:center;}
QProgressBar::chunk {background:#55b7a4;border-radius:4px;}
QScrollArea {border:0;background:transparent;}
QToolTip {background:#17363e;color:white;padding:5px;border:0;}
QGroupBox {border:1px solid #dae5e8;border-radius:7px;margin-top:10px;padding-top:9px;font-weight:600;}
QGroupBox::title {subcontrol-origin: margin;left:10px;padding:0 6px;}
"""


def palette(widget):
    pal = QPalette()
    for role, color in (
        (QPalette.Window, "#f4f7f8"),
        (QPalette.Base, "white"),
        (QPalette.Button, "white"),
        (QPalette.Text, "#243847"),
        (QPalette.WindowText, "#243847"),
        (QPalette.ButtonText, "#243847"),
        (QPalette.Highlight, "#087f72"),
        (QPalette.HighlightedText, "white"),
        (QPalette.AlternateBase, "#fafcfc"),
        (QPalette.PlaceholderText, "#788990"),
    ):
        pal.setColor(role, QColor(color))
    widget.setPalette(pal)


def box(parent=None, horizontal=False, margin=0, gap=9):
    b = QHBoxLayout(parent) if horizontal else QVBoxLayout(parent)
    b.setContentsMargins(margin, margin, margin, margin)
    b.setSpacing(gap)
    return b


def line(parent, gap=8):
    row = box(horizontal=True, gap=gap)
    parent.addLayout(row)
    return row


def card(parent, stretch=0, *, horizontal=False, margin=13, gap=6):
    w = QFrame()
    w.setObjectName("sheet")
    parent.addWidget(w, stretch)
    return box(w, horizontal=horizontal, margin=margin, gap=gap)


def label(parent, text, style="", stretch=0, wrap=False):
    w = QLabel()
    w.setTextFormat(Qt.PlainText)
    w.setObjectName(style)
    w.setText(str(text))
    w.setWordWrap(wrap)
    parent.addWidget(w, stretch)
    return w


def button(parent, name, fn=None, style="", *, tip=""):
    w = QPushButton(name)
    w.setAutoDefault(False)
    w.setObjectName(style)
    w.setCursor(Qt.PointingHandCursor)
    if tip:
        w.setToolTip(tip)
    if fn:
        w.clicked.connect(lambda _=False: fn())
    parent.addWidget(w)
    return w


class CheckBox(QCheckBox):
    """A visible tick even when the host replaces the native checkbox indicator."""

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.isChecked():
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        rect = self.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, self)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.translate(rect.x(), rect.y())
            painter.scale(rect.width() / 16, rect.height() / 16)
            painter.setPen(
                QPen(
                    QColor("#ffffff" if self.isEnabled() else "#567575"),
                    2,
                    Qt.SolidLine,
                    Qt.RoundCap,
                    Qt.RoundJoin,
                )
            )
            painter.drawLine(3, 8, 7, 12)
            painter.drawLine(7, 12, 13, 4)


def check(parent, text, value=False):
    w = CheckBox(text)
    w.setChecked(value)
    parent.addWidget(w)
    return w


class Select(QComboBox):
    """Keep the dropdown indicator legible with both Fusion and Windows styles."""

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(
                QPen(
                    QColor("#58788b" if self.isEnabled() else "#a2b4bc"),
                    1.5,
                    Qt.SolidLine,
                    Qt.RoundCap,
                    Qt.RoundJoin,
                )
            )
            x, y = self.width() - 14, self.height() // 2
            painter.drawLine(x - 4, y - 2, x, y + 2)
            painter.drawLine(x, y + 2, x + 4, y - 2)

    def wheelEvent(self, event):
        if self.view().isVisible():
            super().wheelEvent(event)
        else:
            event.ignore()


def combo(parent, entries, *, stretch=0):
    w = Select()
    for key, name in entries:
        w.addItem(str(name), key)
    parent.addWidget(w, stretch)
    return w


def spin(lo, hi, default, suffix=""):
    w = QSpinBox()
    w.setButtonSymbols(QSpinBox.PlusMinus)
    w.setRange(lo, hi)
    w.setValue(default)
    w.setSuffix(suffix)
    return w


def choose(w, value):
    i = w.findData(value)
    w.setCurrentIndex(max(i, 0))


def refill(w, entries):
    last = w.currentData()
    w.blockSignals(True)
    w.clear()
    for key, name in entries:
        w.addItem(name, key)
    choose(w, last)
    w.blockSignals(False)


def table(parent, columns, *, stretch=0, multi=True, height=40):
    w = QTableWidget(0, len(columns))
    w.setHorizontalHeaderLabels([t[0] for t in columns])
    w.setEditTriggers(QAbstractItemView.NoEditTriggers)
    w.setSelectionBehavior(QAbstractItemView.SelectRows)
    w.setSelectionMode(QAbstractItemView.ExtendedSelection if multi else QAbstractItemView.SingleSelection)
    w.setShowGrid(False)
    w.setAlternatingRowColors(True)
    w.setWordWrap(False)
    w.verticalHeader().hide()
    w.verticalHeader().setDefaultSectionSize(height)
    header = w.horizontalHeader()
    header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    header.setMinimumSectionSize(50)
    for i, (_, width) in enumerate(columns):
        if width:
            w.setColumnWidth(i, width)
        else:
            header.setSectionResizeMode(i, QHeaderView.Stretch)
    parent.addWidget(w, stretch)
    return w


def cell(w, i, j, text, *, key=None, tip="", color=None):
    item = QTableWidgetItem(str(text))
    if key is not None:
        item.setData(Qt.UserRole, key)
    item.setToolTip(tip or str(text))
    if color:
        item.setForeground(QColor(color))
    w.setItem(i, j, item)
    return item


def selected(w):
    return [
        w.item(i.row(), 0).data(Qt.UserRole) for i in w.selectionModel().selectedRows() if w.item(i.row(), 0)
    ]


def select_rows(w, keys):
    from PySide6.QtCore import QItemSelectionModel

    selection = w.selectionModel()
    selection.clearSelection()
    for i in range(w.rowCount()):
        if w.item(i, 0).data(Qt.UserRole) in keys:
            selection.select(w.model().index(i, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)


def confirm(parent, title, message, action="确认", danger=False):
    d = QMessageBox(parent)
    d.setWindowTitle(title)
    d.setTextFormat(Qt.PlainText)
    d.setText(message)
    ok = d.addButton(action, QMessageBox.AcceptRole)
    if danger:
        ok.setObjectName("danger")
    stop = d.addButton("取消", QMessageBox.RejectRole)
    d.setDefaultButton(stop)
    d.setEscapeButton(stop)
    d.exec()
    return d.clickedButton() is ok


def notice(parent, title, message):
    d = QMessageBox(parent)
    d.setWindowTitle(title)
    d.setTextFormat(Qt.PlainText)
    d.setText(str(message))
    d.addButton("知道了", QMessageBox.AcceptRole)
    d.exec()


def safe_text(error):
    from .devices import safe_reason

    if isinstance(error, ValueError):
        return str(error)[:280]
    return safe_reason(error)


def stamp(t, seconds=False):
    if not t:
        return "—"
    return dt.datetime.fromtimestamp(t).strftime("%m-%d %H:%M:%S" if seconds else "%m-%d %H:%M")


def duration(minutes):
    if minutes is None or minutes < 0:
        return "—"
    m = int(minutes)
    return f"{m // 60} 小时 {m % 60} 分" if m >= 60 else f"{m} 分"


class Signals(QObject):
    ready = Signal(object, object)


class Task(QRunnable):
    def __init__(self, fn):
        super().__init__()
        self.fn, self.signals = fn, Signals()

    def run(self):
        try:
            data = self.fn()
        except Exception as exc:
            self.signals.ready.emit(None, exc)
        else:
            self.signals.ready.emit(data, None)


class Runner(QObject):
    """Deliver worker results on the GUI thread. A closing owner waits for outstanding operations."""

    def __init__(self, parent):
        super().__init__(parent)
        self.active = {}
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(6)

    def start(self, key, fn, on_done, on_error=None):
        if key in self.active:
            return False
        t = Task(fn)
        self.active[key] = (t, on_done, on_error)
        t.signals.ready.connect(self._delivered, Qt.QueuedConnection)
        self.pool.start(t)
        return True

    def _delivered(self, data, error):
        target = self.sender()
        for key, (task, callback, fail) in list(self.active.items()):
            if task.signals is target:
                self.active.pop(key)
                try:
                    if error is None:
                        callback(data)
                    elif fail:
                        fail(error)
                    else:
                        notice(self.parent(), "操作未完成", safe_text(error))
                except Exception as exc:
                    notice(self.parent(), "请刷新后重试", safe_text(exc))
                break


# Align with the native host without depending on its global stylesheet.
CSS += """
QMainWindow#center, QWidget#desk, QWidget#orderDesk {background:transparent;}
QFrame#sheet {border-color:#dce6eb;border-radius:12px;}
QLabel#title {font-size:22px;color:#102e3b;font-weight:700;}
QLabel#muted {color:#627c8c;}
QLabel#caption {font-size:14px;font-weight:600;color:#183643;}
QLabel#section {font-size:16px;font-weight:700;color:#142f40;}
QLabel#number {font-weight:700;font-size:23px;color:#112f3d;}
QPushButton {padding:6px 12px;border-radius:7px;}
QPushButton#primary {background:#067a69;border-color:#067a69;}
QPushButton#primary:hover {background:#056455;}
QPushButton#link:hover {background:#e1f3ee;color:#005e50;}
QPushButton#soft {background:#e6f4f1;color:#026e60;border-color:#cee7e2;font-weight:600;}
QPushButton#soft:hover {background:#d5eee7;border-color:#9ed6cc;}
QPushButton#primary:disabled,QPushButton#soft:disabled {color:#8ea4ad;background:#edf2f4;border-color:#e2ebee;}
QHeaderView::section {padding:9px 5px;color:#60788a;background:#f3f7fa;}
QTableWidget {border-radius:9px;background:white;alternate-background-color:#fff;border-color:#dee7ed;}
QTableWidget::item {border-bottom:1px solid #edf2f5;}
QTableWidget::item:hover {background:#f4f9fa;}
QTableWidget::item:selected {background:#e7f5f1;}
QLineEdit,QComboBox,QSpinBox,QPlainTextEdit {border-radius:7px;}
QComboBox::drop-down {border:none;width:24px;}
QComboBox::down-arrow {image:none;width:0;height:0;}
QComboBox:hover {border-color:#89baaf;}
QTableView {background:#ffffff;border:1px solid #dae5ea;border-radius:9px;alternate-background-color:#fafcfd;selection-background-color:#e0f3ef;}
QTableView::item {padding:5px;border:0;border-bottom:1px solid #edf2f5;}
QScrollBar:vertical {background:transparent;width:9px;margin:0;}
QScrollBar:horizontal {background:transparent;height:9px;margin:0;}
QScrollBar::handle {background:#c8d6dd;min-height:26px;min-width:26px;border-radius:4px;}
QScrollBar::handle:hover {background:#99b2bd;}
QScrollBar::add-page,QScrollBar::sub-page,QScrollBar::sub-line,QScrollBar::add-line {background:transparent;height:0;width:0;}
"""


def symbol(name, color="#087a6a", size=22, *, tile=False):
    """Use the host's high-DPI glyphs. Standalone widget tests may omit the desktop host."""
    from PySide6.QtGui import QPixmap

    try:
        from a1risk.workspace_ui import glyph
    except ImportError:
        image = QPixmap(size, size)
        image.fill(Qt.transparent)
        return image
    return glyph(name, color, size, tile)


def decorate(btn, name, color="#087a6a"):
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon

    btn.setIcon(QIcon(symbol(name, color, 18)))
    btn.setIconSize(QSize(17, 17))
    return btn


def time_text(seconds):
    if seconds is None:
        return "待核"
    minutes = max(1, int(seconds + 59) // 60) if seconds else 0
    h, m = divmod(minutes, 60)
    return (f"{h} 小时" + (f" {m} 分" if m else "")) if h else f"{m} 分"


def mass_text(grams):
    if grams is None:
        return "待核"
    return f"{grams / 1000:.2f} kg" if grams >= 1000 else f"{grams:.1f} g"


def total(rows, field):
    values = [row[field] for row in rows]
    return None if None in values else sum(values)

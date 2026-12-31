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

try:
    from a1risk import motion
except ImportError:  # Native workspace hosts before 0.14.
    motion = None

ActionButton = motion.ActionButton if motion else QPushButton


def panel_reads(fn):
    """Use one read handle per pass; a shared farm can come from an older plugin."""
    from functools import wraps

    @wraps(fn)
    def read(self, *args, **kwargs):
        scope = getattr(self.farm.store, "panel_reads", None)
        if scope is None:
            return fn(self, *args, **kwargs)
        with scope():
            return fn(self, *args, **kwargs)
    return read


# Plugins are individually installable. Keep the workspace readable on older hosts too.
CSS = """
QMainWindow#center, QWidget#desk, QWidget#orderDesk {background:#111214;}
QDialog, QMessageBox {background:#191a1e;}
QWidget {font-family:"Microsoft YaHei UI","Noto Sans CJK SC"; font-size:13px; color:#d8dbe3;
         selection-background-color:#343f52; selection-color:#e9eef7;}
QLabel {background:transparent; color:#d8dbe3; padding:0;}
QFrame#sheet, QWidget#sheet {background:#191a1e; border:1px solid #303238; border-radius:7px;}
QLabel#title {color:#f3f5f9; font-size:22px; font-weight:700;}
QLabel#muted {color:#a1a6b1; font-size:12px;}
QLabel#metricName {color:#bec8d6; font-size:13px; font-weight:500;}
QLabel#warning {color:#d1ab78; font-size:12px;}
QLabel#key {color:#aec0dd; font-weight:600;}
QLabel#number {font-family:"Cascadia Mono","Consolas","Microsoft YaHei UI"; color:#e6e8ed; font-size:22px; font-weight:600;}
QLabel#small {font-size:11px; color:#a1a6b1;}
QLabel#brand {color:#e6e8ed; font-size:17px; font-weight:700;}
QLabel#caption {font-size:14px; font-weight:600; color:#e2e7ef;}
QLabel#section {font-size:15px; font-weight:700; color:#e6e8ed;}
QPushButton {background:#22242a; color:#d8dbe3; border:1px solid #363d48; padding:6px 12px;
             border-radius:5px; font-weight:500; min-height:18px;}
QPushButton:hover {background:#2b313c; border-color:#515d6e; color:#fff;}
QPushButton:pressed {background:#303845;}
QPushButton:checked {background:#2c3443; border-color:#535f73; color:#d4dfed;}
QPushButton#primary {background:#dfe5ee; color:#171a22; border-color:#dfe5ee; font-weight:600;}
QPushButton#primary:hover {background:#f1f4f9; border-color:#f1f4f9;}
QPushButton#primary:pressed {background:#c4cedf;}
QPushButton#danger {background:#301e21; color:#db918a; border-color:#58393d;}
QPushButton#danger:hover {background:#48272b; border-color:#b36967;}
QPushButton#link {background:transparent; color:#bac5d4; border:1px solid transparent; padding:4px 6px;}
QPushButton#link:hover {background:#252c35; color:#d5deee;}
QPushButton#soft {background:#222830; color:#d8e1ef; border-color:#3c4553; font-weight:600;}
QPushButton#soft:hover {background:#2e3743; border-color:#586575;}
QPushButton:focus, QPushButton#soft:focus, QPushButton#link:focus, QPushButton#danger:focus {border-color:#aec0dd;}
QPushButton#primary:focus {border-color:#ffffff;}
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#danger:disabled, QPushButton#soft:disabled,
QPushButton#link:disabled {color:#808b9b; background:#191d23; border-color:#292f38;}
QPushButton::menu-indicator {width:8px; subcontrol-position:right center; right:3px;}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QDateEdit, QPlainTextEdit, QTextEdit {
    background:#141519; color:#e3e9f2; border:1px solid #353d49; border-radius:5px; padding:5px 7px;
    min-height:19px; selection-background-color:#354258; selection-color:#edf2f9;}
QSpinBox, QDoubleSpinBox {padding-right:14px;}
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {width:20px;}
QComboBox {padding-right:22px;}
QComboBox::drop-down {border:none; width:24px;}
QComboBox::down-arrow {image:none; width:0; height:0;}
QComboBox:hover, QLineEdit:hover {border-color:#5b697a;}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDateEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {border-color:#93a9c9;}
QComboBox:disabled, QLineEdit:disabled, QSpinBox:disabled, QDateEdit:disabled, QCheckBox:disabled {color:#808b9b;}
QComboBox QAbstractItemView, QMenu, QListWidget {background:#202127; color:#e6e8ed; border:1px solid #363d48;
    selection-background-color:#333f53; selection-color:#e1eaf8;}
QMenu::item {padding:7px 22px;}
QMenu::item:selected {background:#2b3545; color:#e0e9f7;}
QTableView {background:#191a1e; alternate-background-color:#1c1f25; border:1px solid #303238;
    border-radius:6px; gridline-color:#2b313b; selection-color:#e9eef7; selection-background-color:#2b3546; outline:0;}
QTableView::item {border:0; border-bottom:1px solid #262c35; padding:5px;}
QTableView::item:hover {background:#232a34;}
QTableView::item:selected {background:#2b3546; color:#edf2f9;}
QHeaderView::section {background:#22242a; color:#b0bccd; border:0; padding:8px 6px;
    text-align:left; font-weight:600; font-size:12px;}
QTableCornerButton::section {background:#22242a; border:0;}
QCheckBox, QRadioButton {spacing:6px; background:transparent; padding:2px;}
QCheckBox::indicator {width:14px; height:14px;}
QCheckBox::indicator:unchecked {background:#11141a; border:1px solid #647082; border-radius:3px;}
QCheckBox::indicator:unchecked:hover {border-color:#aec0dd;}
QCheckBox::indicator:checked {background:#aec0dd; border:1px solid #aec0dd; border-radius:3px;}
QCheckBox::indicator:disabled {border:1px solid #3d4653; background:#232932;}
QTabWidget::pane {border:0;}
QTabBar::tab {padding:9px 17px; color:#a1a6b1; border-bottom:2px solid transparent;}
QTabBar::tab:selected {color:#aec0dd; border-color:#aec0dd; font-weight:700;}
QProgressBar {background:#2c333e; color:#f5f8fc; border:0; border-radius:3px; text-align:center;}
QProgressBar::chunk {background:#47576f; border-radius:3px;}
QScrollArea {border:0; background:transparent;}
QScrollBar:vertical {background:transparent; width:10px; margin:0;}
QScrollBar:horizontal {background:transparent; height:10px; margin:0;}
QScrollBar::handle {background:#414b5a; margin:1px; min-height:26px; min-width:26px; border-radius:4px;}
QScrollBar::handle:hover {background:#65748a;}
QScrollBar::add-page, QScrollBar::sub-page, QScrollBar::sub-line, QScrollBar::add-line {background:transparent; height:0; width:0;}
QToolTip {background:#282a31; color:#e6e8ed; padding:5px; border:1px solid #444e5c;}
QGroupBox {border:1px solid #303742; border-radius:6px; margin-top:10px; padding-top:9px; font-weight:600;}
QGroupBox::title {subcontrol-origin:margin; left:10px; padding:0 6px;}
"""


def palette(widget):
    pal = widget.palette()
    for role, color in (
        (QPalette.Window, "#111214"), (QPalette.Base, "#141519"), (QPalette.Button, "#22242a"),
        (QPalette.Text, "#e6e8ed"), (QPalette.WindowText, "#e6e8ed"), (QPalette.ButtonText, "#e6e8ed"),
        (QPalette.Highlight, "#333f53"), (QPalette.HighlightedText, "#edf2f9"),
        (QPalette.AlternateBase, "#1c1f25"), (QPalette.PlaceholderText, "#929eb0"),
        (QPalette.Link, "#aec0dd"), (QPalette.Accent, "#aec0dd"),
    ):
        pal.setColor(role, QColor(color))
    for role in (QPalette.ButtonText, QPalette.Text, QPalette.WindowText):
        pal.setColor(QPalette.Disabled, role, QColor("#808b9b"))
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
    w = ActionButton(name)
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
                    QColor("#171a22" if self.isEnabled() else "#92a0b1"),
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
                    QColor("#a9b6c7" if self.isEnabled() else "#737f90"),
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
    w.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    w.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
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


def symbol(name, color="#aec0dd", size=22, *, tile=False):
    """Use the host's high-DPI glyphs. Standalone widget tests may omit the desktop host."""
    from PySide6.QtGui import QPixmap

    try:
        from a1risk.workspace_ui import glyph
    except ImportError:
        image = QPixmap(size, size)
        image.fill(Qt.transparent)
        return image
    return glyph(name, color, size, tile)


def decorate(btn, name, color="#aec0dd"):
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

"""Native dark desktop components for the project board."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QRectF, QSize, QPointF
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractButton, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)
from .board_store import STAGES, bucket
from .board_files import preview

C = {"plan":"#b9a6fc", "ready":"#f3bc79", "printing":"#55ddbd", "review":"#8ebdff",
     "done":"#9fda8c", "hold":"#b4bac9", "archived":"#858e9f", "open":"#d6e2f7"}
TEXT, MUTED, DIM = "#ebeff6", "#a8b1c1", "#8c96a9"
LINE = "#30363e"
DOTS = ["#5bd6ba", "#91b9fc", "#c1a2fb", "#efb67d", "#f394a6"]
CSS = """
QWidget#projectBoard, QDialog#boardDialog {background:#121418;color:#e1e6ef;}
QLabel {color:#dfe5ed;background:transparent; font-size:14px;}
QLabel#bt {font-size:23px;font-weight:700;color:#f3f5f9;}
QLabel#bh {font-size:16px;font-weight:600;color:#e5eaf4;}
QLabel#hint {font-size:13px;color:#a0abbb;}
QLabel#warn {font-size:13px;color:#f2bd7d;padding:3px;}
QLabel#info {font-size:13px;color:#9cd7c9;}
QPushButton,QToolButton {padding:6px 12px;color:#d6dde8;background:#20252e;
    border:1px solid #363d48;border-radius:6px;font-size:13px;font-weight:500;min-height:18px;}
QPushButton:hover,QToolButton:hover,QPushButton:focus {background:#2a323e;border-color:#65758a;}
QPushButton:disabled {color:#738093;}
QPushButton#bAction {color:#10251e;background:#76dfc0;border:1px solid #76dfc0;font-weight:600;}
QPushButton#bAction:hover {background:#9ae9d2;border-color:#9ae9d2;}
QPushButton#bLink {color:#b2c6e4;background:transparent;border-color:transparent;padding:5px 7px;}
QPushButton#bLink:hover,QPushButton#bLink:focus {background:#232b39;}
QPushButton#bTab {background:transparent;border:1px solid transparent;color:#aeb7c9;padding:5px 10px;}
QPushButton#bTab:checked {border-color:#3b465b;background:#293142;color:#e2eaff;}
QLineEdit,QComboBox,QSpinBox,QPlainTextEdit {font-size:14px;color:#e4e8f2;background:#181c22;border:1px solid #343d4b;
    border-radius:6px;padding:6px 9px;selection-background-color:#415577;}
QComboBox {padding-right:20px;min-height:19px;}
QComboBox QAbstractItemView {background:#1a1f26;color:#e0e5ed;selection-background-color:#323e4d;}
QLineEdit:focus,QComboBox:focus,QSpinBox:focus,QPlainTextEdit:focus {border-color:#6f98bf;}
QFrame#cardBox {background:#191d23;border:1px solid #30363f;border-radius:9px;}
QFrame#cut {background:#30363e;max-height:1px;border:none;}
QScrollArea#bScroll,QWidget#canvas {border:none;background:#121418;}
QScrollBar:vertical {background:transparent;width:10px;border:none;margin:0;}
QScrollBar::handle:vertical {background:#38424e;border-radius:4px;min-height:35px;}
QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}
QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;}
QTabWidget::pane {border:1px solid #353c48;background:#171b20;}
QTabBar::tab{background:#1c2129;color:#b6becb;padding:7px 16px;border:none;border-bottom:2px solid transparent;}
QTabBar::tab:selected{color:#82e3c7;border-bottom:2px solid #74d9be;}
QToolTip {color:#e2eaf3; background:#212833; border:1px solid #465061; padding:5px;}
"""


def layout(parent, horizontal=False, margins=(0,0,0,0), gap=8):
    lay = (QHBoxLayout if horizontal else QVBoxLayout)(parent)
    lay.setContentsMargins(*margins)
    lay.setSpacing(gap)
    return lay


def block(lay, horizontal=True, tag="", margins=(0,0,0,0), gap=8, stretch=0):
    w = QFrame() if tag else QWidget()
    if tag:
        w.setObjectName(tag)
    lay.addWidget(w, stretch)
    return layout(w, horizontal, margins, gap)


def label(lay, text="", tag="", stretch=0, wrap=False):
    w = QLabel()
    w.setTextFormat(Qt.PlainText)
    w.setText(str(text))
    w.setObjectName(tag)
    w.setWordWrap(wrap)
    if stretch:
        w.setMinimumWidth(0)
        w.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    lay.addWidget(w, stretch)
    return w


def button(lay, text, fn, tag="", tip=""):
    w = QPushButton(text)
    w.setAutoDefault(False)
    w.setObjectName(tag)
    w.setAccessibleName(text)
    w.setCursor(Qt.PointingHandCursor)
    w.clicked.connect(lambda _checked=False: fn())
    if tip:
        w.setToolTip(tip)
    lay.addWidget(w)
    return w


def stamp(at, full=False):
    if not at:
        return "尚无记录"
    d = datetime.fromtimestamp(at)
    return d.strftime("%m/%d %H:%M" if full or d.date() != datetime.now().date() else "%H:%M")


def flat(s):
    return " ".join(str("" if s is None else s).split())


def describe(counts):
    return "    ".join(f"{STAGES[k]} {counts[k]}" for k in STAGES if counts.get(k)) or "暂无任务"


def _font(p, size, bold=False):
    f = QFont(p.font())
    f.setPixelSize(size)
    f.setWeight(QFont.DemiBold if bold else QFont.Normal)
    p.setFont(f)


def _draw(p, rect, s, color, size=13, bold=False, align=Qt.AlignLeft):
    if rect.width() <= 0:
        return
    _font(p, size, bold)
    p.setPen(QColor(color))
    txt = p.fontMetrics().elidedText(flat(s), Qt.ElideRight, int(rect.width()))
    p.drawText(rect, align | Qt.AlignVCenter | Qt.TextSingleLine, txt)


def _box(p, rect, color, radius=6, outline=None):
    p.setPen(QPen(QColor(outline), 1) if outline else Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawRoundedRect(rect, radius, radius)


def _dot(p, x, y, color, r=3.5):
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(QPointF(x,y),r,r)


class Surface(QAbstractButton):
    def __init__(self, height, name):
        super().__init__()
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName(name)
        self.setAttribute(Qt.WA_Hover)

    def sizeHint(self):
        return QSize(80, self.height())

    def enterEvent(self, e):
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.update()
        super().leaveEvent(e)

    def painter(self):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        return p


class Metric(Surface):
    def __init__(self, key, caption):
        super().__init__(59, caption)
        self.key, self.caption, self.value = key, caption, 0
        self.setCheckable(True)

    def count(self, value):
        self.value = value
        self.setAccessibleName(f"{self.caption} {value} 盘")
        self.update()

    def paintEvent(self, _):
        p = self.painter()
        w, h = self.width(), self.height()
        color = C[self.key]
        on = self.isChecked()
        back = "#252e38" if on else "#20262e" if self.underMouse() else "#191d23"
        _box(p, QRectF(1,1,w-2,h-2),back,8,color if on else "#52647c" if self.hasFocus() else "#2b313a")
        if w > 138:
            _dot(p,15,h/2,color)
            _draw(p,QRectF(26,0,w-65,h),self.caption,TEXT if on else MUTED,14,on)
            _draw(p,QRectF(w-62,0,49,h),self.value,color,22 if self.value<1000 else 17,True,Qt.AlignRight)
        else:
            _draw(p,QRectF(0,3,w,22),self.caption,TEXT if on else MUTED,12,on,Qt.AlignCenter)
            _draw(p,QRectF(0,22,w,32),self.value,color,20,True,Qt.AlignCenter)
        p.end()


class Handoff(Surface):
    def __init__(self):
        super().__init__(62, "查看 AI 和人工交接记录")
        self.title, self.note, self.time = "", "", ""

    def paintEvent(self, _):
        p = self.painter()
        w = self.width()
        _box(p,QRectF(.5,.5,w-1,61),"#19242a",8,"#304049")
        _box(p,QRectF(13,15,34,32),"#22423f",7)
        _draw(p,QRectF(13,15,34,32),"AI","#82e3ca",15,True,Qt.AlignCenter)
        _draw(p,QRectF(60,6,w-177,25),self.title,"#def0f0",14,True)
        _draw(p,QRectF(60,29,w-177,24),self.note,"#a5bfc8",13)
        _draw(p,QRectF(w-109,6,92,24),self.time,"#a5bfc8",12,False,Qt.AlignRight)
        _draw(p,QRectF(w-111,29,94,24),"交接记录  ›","#89d7c6",13,False,Qt.AlignRight)
        p.end()


class TaskRow(Surface):
    def __init__(self, task, stage, first=False):
        super().__init__(74, task["title"] + " · " + describe(task["counts"]))
        self.task, self.first = task, first
        self.stage = stage if stage in STAGES and task["counts"][stage] else bucket(task["counts"])
        meta = task["meta"]
        self.img = QPixmap()
        if data := preview(meta.get("file", {})):
            self.img.loadFromData(data, "PNG")
        sub = [meta.get("version"), meta.get("material")]
        if meta.get("grams"):
            sub.append(f"{meta['grams']:g} g / 盘")
        if task["total"] > task["counts"][self.stage]:
            sub.insert(0, describe(task["counts"]))
        self.sub = "  ·  ".join(x for x in sub if x) or (meta.get("order_name") or "未关联切片")
        self.setToolTip("\n".join(x for x in (task["title"], describe(task["counts"]),
                                      task["progress"], task["next_step"], meta.get("note")) if x))

    def paintEvent(self, _):
        p = self.painter()
        w, h = self.width(), self.height()
        step = self.stage
        c = self.task
        n = c["counts"][step]
        over = self.hasFocus() or self.underMouse()
        if over:
            _box(p,QRectF(3,2,w-6,h-4),"#252c36",6,"#435264" if self.hasFocus() else None)
        elif not self.first:
            p.setPen(QColor("#2a3039"))
            p.drawLine(16,0,w-16,0)
        x = 13
        if not self.img.isNull():
            _box(p,QRectF(x,12,50,50),"#b3bfcb",6)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.drawPixmap(QRectF(x+2,14,46,46),self.img,QRectF(self.img.rect()))
        else:
            _box(p,QRectF(x,12,50,50),"#242b34",6)
            p.setPen(QPen(QColor("#8593a9"),1.5))
            p.setBrush(Qt.NoBrush)
            for k in (0,5,10):
                p.drawLine(26,31+k,38,37+k)
                p.drawLine(38,37+k,50,31+k)
            p.drawLine(26,31,38,25)
            p.drawLine(38,25,50,31)
        x = 76
        wide = w >= 970
        sx = int(w*.365) if wide else max(210,int(w*.402))
        bw = 106 if w >= 735 else 97
        _draw(p,QRectF(x,10,sx-x-10,27),c["title"],TEXT,15,True)
        _draw(p,QRectF(x,37,sx-x-10,24),self.sub,DIM,12)
        color = C[step]
        bg = QColor(color)
        bg.setAlpha(24)
        _box(p,QRectF(sx,23,bw-8,28),bg,6)
        _draw(p,QRectF(sx,22,bw-8,29),f"{STAGES[step]} {n} 盘",color,13 if n<100 else 11,True,Qt.AlignCenter)
        dx = sx + bw + 8
        end = w - 104 if wide else w - 38
        dw = max(0, end - dx)
        runs = c.get("runs", [])
        if step == "printing" and runs:
            r = runs[0]
            live = r.get("fresh")
            pct = r.get("percent", -1)
            line = r["device"] + (f" 等 {len(runs)} 台" if len(runs)>1 else "")
            if live and r["state"] == "paused":
                line += " · 已暂停"
            elif not live:
                line += " · 进度待核"
            elif r["layers"]>0 and r["layer"]>=0:
                line += f"   {r['layer']} / {r['layers']} 层"
            _draw(p,QRectF(dx,9,dw-49,26),line,TEXT,13,True)
            if live and pct >= 0:
                _draw(p,QRectF(end-48,9,48,25),f"{pct}%",color,14,True,Qt.AlignRight)
            _box(p,QRectF(dx,39,dw,4),"#343e4b",2)
            if live and pct > 0:
                _box(p,QRectF(dx,39,max(3,dw*pct/100),4),color,2)
            _draw(p,QRectF(dx,46,dw,20),c["next_step"] or c["progress"],MUTED,12)
        else:
            _draw(p,QRectF(dx,11,dw,25),c["progress"] or "尚未填写进度",TEXT,13)
            follow = c["next_step"] or c["meta"].get("note") or "点击查看详情"
            _draw(p,QRectF(dx,37,dw,23),follow,MUTED,12)
        if wide:
            _draw(p,QRectF(end,10,68,26),c["actor"],MUTED,12,False,Qt.AlignRight)
            _draw(p,QRectF(end-19,37,87,21),stamp(c["updated"]),DIM,12,False,Qt.AlignRight)
        _draw(p,QRectF(w-29,0,20,h),"›","#b2e9dc" if over else "#79869b",22,False,Qt.AlignCenter)
        p.end()

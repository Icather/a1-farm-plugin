"""Reusable views for choosing library plates and reviewing an order."""

from __future__ import annotations

from PySide6.QtCore import Qt, QRectF, QPointF, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QSpinBox,
    QWidget,
)

from .widgets import (
    CSS,
    box,
    button,
    cell,
    combo,
    label,
    line,
    mass_text,
    palette,
    refill,
    selected,
    stamp,
    symbol,
    table,
    time_text,
    total,
)


def materials(plate):
    return (
        " / ".join(dict.fromkeys(f["type"] for f in plate.get("filaments", []) if f.get("type")))
        or "材料待核"
    )


def description(plate):
    nozzle = plate.get("nozzle")
    return "  ·  ".join(
        (
            f"第 {plate['plate']} 盘",
            materials(plate),
            plate.get("model") or "机型待核",
            f"{nozzle:g} mm" if nozzle else "喷嘴待核",
        )
    )


def estimate(lines):
    """Estimate machine time (not elapsed time). Do not treat unknown estimates as zero."""
    rows = [
        {key: p[key] * count if p.get(key) is not None else None for key in ("grams", "seconds")}
        for p, count in lines
    ]
    return total(rows, "seconds"), total(rows, "grams")


def target_choices(devices):
    return (
        [("", "自动匹配可用设备")]
        + [("g:" + g, "分组 · " + g) for g in sorted({d["group"] for d in devices if d["group"]})]
        + [("d:" + d["id"], d["name"]) for d in devices]
    )


def targets(key):
    if not key:
        return [], ""
    if key.startswith("g:") and key[2:]:
        return [], key[2:]
    if key.startswith("d:") and key[2:]:
        return [key[2:]], ""
    raise ValueError("请重新选择目标设备或分组")


def update_target(widget, entries):
    value = widget.currentData()
    if value and value not in {key for key, _ in entries}:
        entries = entries + [(value, "目标已移除，请重选")]
    refill(widget, entries)
    widget.setToolTip(widget.currentText())


class Art(QWidget):
    """A native, scalable isometric stack of build plates."""

    def __init__(self):
        super().__init__()
        self.setFixedSize(160, 100)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#e9f3f4"))
            p.drawRoundedRect(QRectF(14, 77, 131, 8), 4, 4)

            def poly(fill, points):
                p.setBrush(QColor(fill))
                p.setPen(Qt.NoPen)
                p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))

            for offset, base, edge in [
                (13, "#b7dcd6", "#79b7b1"),
                (5, "#d1eae4", "#91c8c0"),
                (-3, "#e0f3ed", "#5daca4"),
            ]:
                poly(
                    edge,
                    [
                        (27, 46 + offset),
                        (80, 24 + offset),
                        (133, 46 + offset),
                        (133, 51 + offset),
                        (80, 75 + offset),
                        (27, 51 + offset),
                    ],
                )
                poly(base, [(27, 46 + offset), (80, 23 + offset), (133, 46 + offset), (80, 70 + offset)])
            p.setPen(QPen(QColor("#b4ddd6"), 0.85))
            for i in range(1, 8):
                dx, dy = i * 6.625, i * 2.95
                p.drawLine(QPointF(27 + dx, 43 - dy), QPointF(80 + dx, 67 - dy))
                p.drawLine(QPointF(27 + dx, 43 + dy), QPointF(80 + dx, 20 + dy))
            for x, y, w, h in [(78, 29, 23, 24), (103, 44, 12, 12), (58, 46, 10, 9)]:
                q = w * 0.47
                poly("#0c8a79", [(x - w, y), (x, y + q), (x, y + q + h), (x - w, y + h)])
                poly("#04695f", [(x + w, y), (x, y + q), (x, y + q + h), (x + w, y + h)])
                poly("#5ec1ad", [(x - w, y), (x, y - q), (x + w, y), (x, y + q)])
            p.setPen(QPen(QColor("#51a999"), 2, Qt.SolidLine, Qt.RoundCap))
            for x, y, r in [(34, 25, 4), (119, 19, 3), (143, 63, 2)]:
                p.drawLine(x - r, y, x + r, y)
                p.drawLine(x, y - r, x, y + r)


class Elided(QLabel):
    def __init__(self, text, style="caption"):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(40)
        self.setTextFormat(Qt.PlainText)
        self.setObjectName(style)
        self.set_full(text)

    def set_full(self, text):
        self.full = str(text)
        self.setText(self.fontMetrics().elidedText(self.full, Qt.ElideMiddle, max(1, self.width() - 2)))
        self.setToolTip(self.full)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.set_full(self.full)


class Thumb(QLabel):
    def __init__(self, preview, size=60):
        super().__init__()
        self.setFixedSize(size, size)
        self.setAlignment(Qt.AlignCenter)
        self.setStyleSheet("background:#eff5f7;border-radius:10px;")
        pix = QPixmap()
        if preview and pix.loadFromData(preview):
            pix = pix.scaled((size - 8) * 2, (size - 8) * 2, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pix.setDevicePixelRatio(2)
        else:
            pix = symbol("box", "#6c83a1", size // 2)
        self.setPixmap(pix)


class Stepper(QWidget):
    changed = Signal()

    def __init__(self, name, count=1):
        super().__init__()
        row = box(self, horizontal=True, gap=0)
        self.setStyleSheet("""
        QPushButton {border:1px solid #dae4e9;background:#f6f9fa;color:#294752;padding:0;
            min-height:30px;font-size:17px;font-weight:500;}
        QPushButton:hover {background:#ddf2ec;color:#007969;}
        QPushButton:disabled {color:#adbcc3;}
        QPushButton#minus {border-radius:0;border-top-left-radius:7px;border-bottom-left-radius:7px;}
        QPushButton#plus {border-radius:0;border-top-right-radius:7px;border-bottom-right-radius:7px;}
        QSpinBox {padding:0 2px;min-height:30px;border:1px solid #dae4e9;border-radius:0;
            border-left:none;border-right:none;font-size:14px;font-weight:600;}
        """)
        self.minus = button(row, "−", lambda: self.adjust(-1), "minus")
        self.count = QSpinBox()
        self.count.setRange(1, 9999)
        self.count.setValue(count)
        self.count.setButtonSymbols(QSpinBox.NoButtons)
        self.count.setAlignment(Qt.AlignCenter)
        self.count.setFixedWidth(48)
        self.count.setAccessibleName(name + "打印份数")
        row.addWidget(self.count)
        self.plus = button(row, "+", lambda: self.adjust(1), "plus")
        for btn, verb in ((self.minus, "减少"), (self.plus, "增加")):
            btn.setFixedWidth(29)
            btn.setAccessibleName(verb + name + "打印份数")
            btn.setAutoRepeat(True)
        self.count.valueChanged.connect(self.sync)
        self.sync()

    def adjust(self, delta):
        self.count.setValue(self.count.value() + delta)
        self.count.lineEdit().deselect()

    def sync(self, *_):
        self.minus.setEnabled(self.count.value() > 1)
        self.plus.setEnabled(self.count.value() < 9999)
        self.changed.emit()


class PlateLine(QFrame):
    def __init__(self, panel, plate, preview, count=1):
        super().__init__()
        self.plate = plate
        self.setObjectName("cartItem")
        self.setStyleSheet("QFrame#cartItem{border-bottom:1px solid #e8eff2;background:white;}")
        outer = box(self, gap=7)
        outer.setContentsMargins(0, 12, 0, 12)
        r = line(outer, 10)
        r.addWidget(Thumb(preview))
        left = box(gap=3)
        r.addLayout(left, 1)
        self.title = Elided(plate["name"])
        left.addWidget(self.title)
        self.subtitle = Elided(description(plate), "muted")
        left.addWidget(self.subtitle)
        self.cost = Elided("", "muted")
        left.addWidget(self.cost)
        self.step = Stepper(plate["name"], count)
        r.addWidget(self.step)
        self.remove = button(r, "×", lambda: panel.remove(plate["id"]), "link", tip="从本单移除")
        self.remove.setAccessibleName("移除" + plate["name"])
        self.remove.setFixedWidth(24)
        self.remove.setStyleSheet(
            "QPushButton{font-size:18px;color:#79909d;padding:0;}QPushButton:hover{color:#ad4136;background:#fff2ef;}"
        )
        bottom = line(outer, 5)
        for f in plate.get("filaments", [])[:6]:
            if not f.get("color"):
                continue
            swatch = label(bottom, "")
            swatch.setFixedSize(14, 14)
            color = QColor("#" + f["color"])
            swatch.setStyleSheet(f"background:{color.name()};border:1px solid #b9cacf;border-radius:7px;")
            swatch.setToolTip(f"{f['type']}  {color.name()}")
        self.predict = button(bottom, "预测风险", lambda: panel.predict(plate["id"]), "link")
        bottom.addStretch()
        self.target = combo(bottom, [("-", "跟随订单")])
        self.target.setAccessibleName("第 " + str(plate["plate"]) + " 盘的目标设备")
        self.target.setMaximumWidth(205)
        self.target.setMinimumWidth(134)
        self.target.setSizeAdjustPolicy(self.target.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.target.currentIndexChanged.connect(panel.recalculate)
        self.step.changed.connect(panel.recalculate)
        self.update_cost()

    def update_cost(self):
        count = self.step.count.value()
        seconds, grams = estimate([(self.plate, count)])
        self.cost.set_full(
            f"{time_text(seconds)}   ·   {mass_text(grams)}" + (f"   ·   {count} 份" if count > 1 else "")
        )


class Catalog(QDialog):
    """Multi-select without losing selections when narrowing by folder or material."""

    def __init__(self, parent, plates, cart):
        super().__init__(parent)
        self.setWindowTitle("从切片库选盘")
        self.resize(825, 536)
        self.setMinimumSize(640, 395)
        palette(self)
        self.setStyleSheet(CSS)
        self.plates = plates
        self.in_cart = set(cart)
        self.picks = set()
        base = box(self, margin=18, gap=11)
        head = line(base)
        label(head, "选择切片", "section", 1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜名称、材料、目录或盘号")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(225)
        head.addWidget(self.search)
        self.fold = combo(
            head, [("", "全部目录")] + [(s, s) for s in sorted({p["folder"] for p in plates if p["folder"]})]
        )
        self.fold.setMaximumWidth(190)
        self.grid = table(
            base,
            [("切片", 0), ("盘号", 62), ("耗材", 99), ("机时", 110), ("用料", 82), ("选择", 82)],
            stretch=1,
            height=47,
        )
        self.grid.setSelectionMode(QAbstractItemView.SingleSelection)
        self.grid.cellClicked.connect(self.toggle)
        self.grid.cellActivated.connect(self.activate)
        self.search.textChanged.connect(self.reload)
        self.fold.currentIndexChanged.connect(self.reload)
        self.grid.setAccessibleName("点击选择切片，再点取消")
        bottom = line(base)
        self.tip = label(bottom, "", "muted", 1)
        self.all = button(bottom, "全选当前", self.select_all)
        button(bottom, "取消", self.reject)
        self.ok = button(bottom, "加入本单", self.accept, "primary")
        self.ok.setDefault(True)
        self.reload()

    def reload(self, *_):
        query = self.search.text().casefold().split()
        folder = self.fold.currentData()
        self.shown = [
            p
            for p in self.plates
            if (not folder or p["folder"] == folder)
            and all(
                word in (p["name"] + " " + description(p) + " " + p["folder"]).casefold() for word in query
            )
        ]
        self.grid.setRowCount(len(self.shown))
        for i, p in enumerate(self.shown):
            name = ("★  " if p["pinned"] else "") + p["name"]
            for j, text in enumerate(
                (name, str(p["plate"]), materials(p), time_text(p.get("seconds")), mass_text(p.get("grams")))
            ):
                cell(
                    self.grid,
                    i,
                    j,
                    text,
                    key=p["id"] if j == 0 else None,
                    tip=(name + "\n" + p["folder"]) if j == 0 else "",
                )
        self.refresh()

    def activate(self, i, col):
        if not self.grid.underMouse():
            self.toggle(i, col)

    def toggle(self, i, col):
        key = self.shown[i]["id"]
        if key in self.in_cart:
            return
        self.picks.symmetric_difference_update({key})
        self.refresh()

    def select_all(self):
        available = {p["id"] for p in self.shown} - self.in_cart
        if available <= self.picks:
            self.picks -= available
        else:
            self.picks.update(available)
        self.refresh()

    def refresh(self):
        available = {p["id"] for p in self.shown} - self.in_cart
        self.all.setText("取消全选" if available and available <= self.picks else "全选当前")
        self.all.setEnabled(bool(available))
        for i, p in enumerate(self.shown):
            key = p["id"]
            text = "已在单内" if key in self.in_cart else "已选" if key in self.picks else "＋ 选择"
            item = cell(self.grid, i, 5, text, color="#09816e" if key in self.picks else "#637e8b")
            for col in range(6):
                self.grid.item(i, col).setBackground(QColor("#e7f6f1" if key in self.picks else "#ffffff"))
            item.setTextAlignment(Qt.AlignCenter)
        self.tip.setText(
            f"{len(self.shown)} 盘可见   ·   已选 {len(self.picks)} 盘"
            if self.plates
            else "切片库为空，请先导入已切片的 3MF"
        )
        self.ok.setEnabled(bool(self.picks))

    def result_ids(self):
        return [p["id"] for p in self.plates if p["id"] in self.picks]


class OrderBook(QDialog):
    """Review complete order groups, including jobs added by the v1 library."""

    def __init__(self, panel):
        super().__init__(panel)
        self.setWindowTitle("订单记录")
        self.resize(880, 530)
        palette(self)
        self.setStyleSheet(CSS)
        self.intent = None
        self.groups = {}
        for job in sorted(panel.farm.store.jobs(history=True), key=lambda j: j["created"], reverse=True):
            self.groups.setdefault(job.get("order_id") or job["id"], []).append(job)
        root = box(self, margin=17, gap=12)
        top = line(root)
        label(top, "订单记录", "section")
        label(top, f"共 {len(self.groups)} 单", "muted", 1)
        self.query = QLineEdit()
        self.query.setPlaceholderText("搜索订单、明细或申请人")
        self.query.setClearButtonEnabled(True)
        self.query.setMinimumWidth(248)
        top.addWidget(self.query)
        self.grid = table(
            root,
            [
                ("订单 / 任务名称", 0),
                ("申请人", 92),
                ("已完成 / 总数", 105),
                ("待打", 62),
                ("已提交", 116),
                ("交期", 111),
            ],
            multi=False,
            stretch=1,
            height=44,
        )
        self.grid.itemSelectionChanged.connect(self.detail)
        self.info = label(root, "", "muted", wrap=True)
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        bottom = line(root)
        self.status = label(bottom, "", "muted", 1)
        button(bottom, "返回", self.reject)
        self.view = button(bottom, "定位队列", lambda: self.finish("queue"))
        self.view.setVisible(panel.queue_available())
        self.again = button(bottom, "按原单新建", lambda: self.finish("copy"), "primary")
        self.again.setToolTip("复用切片和数量，按新单重新核对目标与选项")
        self.query.textChanged.connect(self.reload)
        self.reload()

    def reload(self, *_):
        self.grid.blockSignals(True)
        self.grid.setRowCount(0)
        q = self.query.text().strip().casefold()
        for key, group in self.groups.items():
            first = group[0]
            caption = first["order_name"] or first["name"]
            if (
                q
                and q
                not in " ".join(
                    [key, caption, first["owner"], first["note"], *(j["name"] for j in group)]
                ).casefold()
            ):
                continue
            row = self.grid.rowCount()
            self.grid.insertRow(row)
            counts = f"{sum(j['completed'] for j in group)} / {sum(j['copies'] for j in group)}"
            for col, val in enumerate(
                (
                    caption,
                    first["owner"],
                    counts,
                    sum(j["remaining"] for j in group),
                    stamp(first["created"]),
                    first["due"] or "—",
                )
            ):
                cell(self.grid, row, col, val, key=key if not col else None)
        if self.grid.rowCount():
            self.grid.selectRow(0)
        self.grid.blockSignals(False)
        self.detail()

    def detail(self):
        keys = selected(self.grid)
        self.group = self.groups[keys[0]] if keys else []
        self.view.setEnabled(bool(keys))
        self.again.setEnabled(bool(keys) and not any(j["running"] for j in self.group))
        if not keys:
            self.info.setText("没有符合条件的订单" if self.groups else "提交后可在这里查找订单，按原单再打。")
            self.status.clear()
            return
        lines = "    ·    ".join(j["name"] + " × " + str(j["copies"]) for j in self.group)
        detail = lines + ("\n" + self.group[0]["note"] if self.group[0]["note"] else "")
        self.info.setText(detail if len(detail) <= 220 else detail[:219] + "…")
        self.info.setToolTip(detail)
        busy = sum(j["running"] for j in self.group)
        failed = sum(j["failed"] for j in self.group)
        cancelled = sum(j["state"] == "cancelled" for j in self.group)
        self.status.setText(
            f"{len(self.group)} 项   ·   在途 {busy}   ·   失败或中断 {failed}   ·   已撤销 {cancelled}"
        )

    def finish(self, intent):
        self.intent = intent
        self.accept()

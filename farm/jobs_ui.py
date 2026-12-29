"""Queue editor, plate preflight and multi-printer dispatch confirmation."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, Qt, Signal, QTimer
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHeaderView,
    QFrame,
    QPushButton,
    QLineEdit,
    QTableWidget,
    QStyle,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QWidget,
)
from . import ORDERS
from .queue_summary import summarize
from .matching import STATES, match, options
from .widgets import (
    box,
    button,
    card,
    cell,
    check,
    choose,
    combo,
    confirm,
    duration,
    label,
    line,
    notice,
    select_rows,
    selected,
    spin,
    stamp,
    total,
    time_text,
    mass_text,
    decorate,
    symbol,
    table,
)


def flags(opts):
    return (
        "、".join(
            n
            for k, n in (
                ("bed_leveling", "热床调平"),
                ("flow_cali", "流量动态校准"),
                ("timelapse", "延时摄影"),
            )
            if opts[k]
        )
        or "不启用校准或延时摄影"
    )


def _detail(plate):
    n = plate.get("nozzle")
    grams = plate.get("grams")
    seconds = plate.get("seconds")
    return "  ·  ".join(
        (
            f"第 {plate['plate']} 盘",
            plate.get("model") or "未知机型",
            f"{n:g} mm" if n else "未知喷嘴",
            plate.get("bed") or "板材待核",
            f"{grams:.1f} g" if grams else "用量待核",
            duration(seconds / 60 if seconds else None),
        )
    )


def _risk(data, n):
    plate = data.get("plates", {}).get(n, {})
    if not plate:
        return "未获得这盘的预测结果"
    runs, failed = plate.get("same_toolpath_runs", 0), plate.get("same_toolpath_failures", 0)
    text = f"相同刀路有 {runs} 次记录，{failed} 次炸单" if runs else "没有相同刀路的人工复核记录"
    if plate.get("status") == "experimental_baseline":
        pct = plate.get("neighbor_failure_fraction")
        if pct is not None:
            text += f"  ·  近邻失败占比 {pct:.1%}（实验参考）"
    elif plate.get("status") == "insufficient_data":
        text += "  ·  样本不足"
    else:
        text += "  ·  暂无可用预测"
    return text


class Schedule(QDialog):
    def __init__(self, window, plate_id, direct=False, job=None, selected_ids=None):
        super().__init__(window)
        self.win, self.farm = window, window.farm
        self.job, self.direct = job, direct
        self.plate = self.farm.library.get(plate_id)
        self.devices = self.farm.devices()
        self.setWindowTitle("直接打印" if direct else "编辑任务" if job else "加入打印队列")
        self.resize(820, 650)
        b = box(self, margin=18, gap=10)
        top = card(b, horizontal=True, gap=13)
        self.thumb = label(top, "切片")
        self.thumb.setFixedSize(72, 72)
        self.thumb.setAlignment(Qt.AlignCenter)
        raw = self.farm.library.preview(plate_id)
        pm = QPixmap()
        if raw and pm.loadFromData(raw, "PNG"):
            self.thumb.setPixmap(pm.scaled(72, 72, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        head = box(gap=5)
        top.addLayout(head, 1)
        title = label(head, "", "title")
        title.setText(title.fontMetrics().elidedText(self.plate["name"], Qt.ElideMiddle, 570))
        title.setToolTip(self.plate["name"])
        label(head, _detail(self.plate), "muted", wrap=True)
        self.risk = label(head, "正在核对当前库中的同刀路记录…", "key", wrap=True)
        button(top, "看预测", self.show_prediction, "link")
        s = job["options"] if job else options()
        tools = line(b)
        self.bed = check(tools, "热床自动调平", s["bed_leveling"])
        self.flow = check(tools, "流量动态校准", s["flow_cali"])
        self.flow.setToolTip("开打前由打印机进行 K 值校准，耗材流量比例独立设置")
        self.lapse = check(tools, "延时摄影", s["timelapse"])
        tools.addStretch()
        label(tools, "剩余次数" if job else "打印次数")
        self.copies = spin(1, 9999, job["remaining"] if job else 1)
        tools.addWidget(self.copies)
        self.copies.setEnabled(not direct)
        feeds = line(b)
        label(feeds, "供料")
        self.source = combo(feeds, [("auto", "自动匹配"), ("external", "外挂"), ("ams", "AMS Lite")])
        choose(self.source, s["source"])
        self.fixed = {}
        for f in self.plate["filaments"][:4]:
            i = f["slot"]
            tag = label(feeds, f"{i + 1} · {f['type']}")
            tag.setToolTip(f"切片颜色 #{f['color'] or '未知'}")
            if f["color"]:
                tag.setStyleSheet(f"border-left:5px solid #{f['color']};padding-left:4px;")
            c = combo(feeds, [(None, "自动")] + [(v, "A" + str(v + 1)) for v in range(4)])
            choose(c, s["mapping"].get(str(i)))
            self.fixed[i] = c
            c.setMaximumWidth(92)
        feeds.addStretch()
        self.color = check(b, "已核对实物，允许颜色差异较大或颜色未知的同类耗材", s["allow_color"])
        targets = line(b)
        label(targets, "分配范围")
        self.mode = combo(targets, [("all", "全部适配设备"), ("group", "指定组"), ("single", "指定设备")])
        groups = {d["group"] for d in self.devices}
        if job and job["team"]:
            groups.add(job["team"])
        self.group = combo(targets, [(g, g) for g in sorted(groups)])
        choose(
            self.mode,
            "single"
            if direct or selected_ids or (job and job["targets"])
            else "group"
            if job and job["team"]
            else "all",
        )
        if job:
            choose(self.group, job["team"])
        targets.addStretch()
        self.summary = label(targets, "", "muted")
        self.grid = table(
            b,
            [("设备", 155), ("分组", 103), ("状态", 92), ("匹配与开打条件", 0)],
            stretch=1,
            multi=not direct,
            height=36,
        )
        self.grid.setMinimumHeight(115)
        self.grid.horizontalHeader().setMinimumSectionSize(64)
        self.grid.setRowCount(len(self.devices))
        for i, d in enumerate(self.devices):
            cell(self.grid, i, 0, d["name"], key=d["id"])
            cell(self.grid, i, 1, d["group"])
            cell(self.grid, i, 2, STATES[d["state"]])
        selection = job["targets"] if job else (selected_ids or [])
        if direct and not selection and self.devices:
            selection = [next((d["id"] for d in self.devices if d["clear"]), self.devices[0]["id"])]
        select_rows(self.grid, selection)
        self.note = label(b, "", "muted", wrap=True)
        buttons = line(b)
        button(buttons, "取消", self.reject)
        buttons.addStretch()
        self.save = button(
            buttons, "预检并继续" if direct else ("保存设置" if job else "加入队列"), self.validate, "primary"
        )
        for c in [self.source, self.group, self.mode, *self.fixed.values()]:
            c.currentIndexChanged.connect(self.update_checks)
        self.color.toggled.connect(self.update_checks)
        self.grid.itemSelectionChanged.connect(self.update_checks)
        if direct:
            self.mode.setEnabled(False)
        self.update_checks()
        self.waiting = True
        work = self.farm.context
        path = Path(self.plate["path"])
        self.win.runner.start(
            "risk-" + str(id(self)), lambda: work.analyze(path), self.risk_ready, self.risk_failed
        )
        self.finished.connect(self._closed)

    def _closed(self, *_):
        self.waiting = False

    def risk_ready(self, result):
        if self.waiting:
            self.risk.setText("当前库  ·  " + _risk(result, self.plate["plate"]))

    def risk_failed(self, *_):
        if self.waiting:
            self.risk.setText("当前样本库无法给出预测，请核对切片和设备。")

    def show_prediction(self):
        self.reject()
        self.win.predict(Path(self.plate["path"]), plate=self.plate["plate"])

    def config(self):
        return options(
            {
                "bed_leveling": self.bed.isChecked(),
                "flow_cali": self.flow.isChecked(),
                "timelapse": self.lapse.isChecked(),
                "source": self.source.currentData(),
                "allow_color": self.color.isChecked(),
                "mapping": {
                    str(i): w.currentData()
                    for i, w in self.fixed.items()
                    if self.source.currentData() == "ams" and w.currentData() is not None
                },
            }
        )

    def scope(self):
        mode = self.mode.currentData()
        return selected(
            self.grid
        ) if mode == "single" else [], self.group.currentData() if mode == "group" else ""

    def update_checks(self, *_):
        self.grid.blockSignals(True)
        try:
            self.group.setVisible(self.mode.currentData() == "group")
            for c in self.fixed.values():
                c.setEnabled(self.source.currentData() == "ams")
            targets, group = self.scope()
            count = 0
            ready = 0
            for i, d in enumerate(self.devices):
                hit = (not group or d["group"] == group) and (
                    self.mode.currentData() != "single" or d["id"] in targets
                )
                result = match(self.plate, d, self.config())
                count += int(hit)
                ready += int(hit and result.ok)
                cell(self.grid, i, 3, result.summary(), color="#087f72" if result.ok else "#937038")
                self.grid.setRowHidden(i, bool(group and d["group"] != group))
            self.summary.setText(f"范围内 {count} 台   ·   可开打 {ready} 台")
            ok = bool(ready) if self.direct else (self.mode.currentData() == "all" or count > 0)
            self.save.setEnabled(ok and bool(self.plate.get("model")))
            self.note.setText(
                "直接打印需要直连刷新、开启本次控制、确认清盘，再选择一台适配设备。"
                if self.direct
                else "只登记待打次数。排队不会开打，需在任务队列确认派单。指定设备时按 Ctrl 多选。"
            )
        finally:
            self.grid.blockSignals(False)

    def validate(self):
        targets, team = self.scope()
        if self.mode.currentData() == "single" and not targets:
            return
        if self.mode.currentData() == "group" and not team:
            return
        if self.direct and len(targets) != 1:
            return
        self.accept()


class StatusDelegate(QStyledItemDelegate):
    """Paint a single, accessible state and its next step on separate lines."""

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        opt.widget.style().drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        painter.save()
        try:
            area = opt.rect.adjusted(6, 0, -5, 0)
            painter.setClipRect(area)
            title = area.adjusted(0, 1, 0, -area.height() // 2)
            caption = area.adjusted(0, area.height() // 2 - 1, 0, -2)
            ink = index.data(Qt.ForegroundRole)
            painter.setPen(ink.color() if ink else QColor("#2f7064"))
            font = opt.font
            font.setPixelSize(12)
            font.setBold(True)
            painter.setFont(font)
            painter.drawText(title, Qt.AlignBottom | Qt.AlignLeft, "●  " + str(index.data() or ""))
            font.setBold(False)
            font.setPixelSize(11)
            painter.setFont(font)
            painter.setPen(QColor("#5c7786"))
            text = QFontMetrics(font).elidedText(
                str(index.data(Qt.UserRole) or ""), Qt.ElideRight, caption.width()
            )
            painter.drawText(caption, Qt.AlignTop | Qt.AlignLeft, text)
        finally:
            painter.restore()


class QueueGrid(QTableWidget):
    moved = Signal(str, int)

    def __init__(self):
        super().__init__(0, 7)
        self.setItemDelegateForColumn(6, StatusDelegate(self))
        self.setHorizontalHeaderLabels(
            ["任务 / 订单", "目标设备", "待打 / 总计", "在途", "打印前选项", "申请人", "状态与建议"]
        )
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setShowGrid(False)
        self.setAlternatingRowColors(True)
        self.verticalHeader().setDefaultSectionSize(56)
        self.horizontalHeader().setMinimumSectionSize(45)
        self.verticalHeader().setMinimumWidth(30)
        self.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for j, width in enumerate((0, 145, 82, 52, 171, 76, 164)):
            if width:
                self.setColumnWidth(j, width)
            else:
                self.horizontalHeader().setSectionResizeMode(j, QHeaderView.Stretch)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setDragDropOverwriteMode(False)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setDropIndicatorShown(True)
        self.setWordWrap(False)

    def dropEvent(self, event):
        keys = selected(self)
        if event.source() is not self or not keys or not self.dragEnabled():
            event.ignore()
            return
        row = self.indexAt(event.position().toPoint()).row()
        self.moved.emit(keys[0], row if row >= 0 else self.rowCount())
        event.acceptProposedAction()


class QueuePage(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win, self.farm = win, win.farm
        self.rows, self.summary, self.scopes = {}, {}, {}
        self._jobs, self._names = [], {}
        b = box(self, gap=10)
        self.main_layout = b
        head = line(b)
        label(head, "队列管理", "title")
        self.totals = label(head, "", "muted", 1)
        self.inspect_devices = button(
            head, "直连刷新", win.refresh, "link", tip="读取设备看板中所选的打印机，未选择时刷新全部"
        )
        self.add = decorate(button(head, "打印下单", win.open_order), "plus")
        self.batch = decorate(button(head, "批量预检", self.plan_all, "primary"), "check", "#ffffff")
        metrics = line(b, 10)
        self.metric_values = {}
        for key, title, icon, ink in (
            ("pending", "待打份数", "layers", "#5163d8"),
            ("ready", "本批可派", "send", "#087b69"),
            ("active", "在途设备", "grid", "#2476bf"),
            ("attention", "需处理", "alert", "#c77920"),
        ):
            tile = QFrame()
            tile.setObjectName("sheet")
            metrics.addWidget(tile, 1)
            linebox = box(tile, horizontal=True, margin=0, gap=9)
            linebox.setContentsMargins(13, 10, 12, 10)
            pic = label(linebox, "")
            pic.setPixmap(symbol(icon, ink, 34, tile=True))
            col = box(gap=0)
            linebox.addLayout(col, 1)
            label(col, title, "muted")
            self.metric_values[key] = label(col, "0", "number")
            target = QPushButton(tile)
            target.setCursor(Qt.PointingHandCursor)
            target.setAccessibleName(title)
            target.setToolTip(
                {
                    "attention": "筛选待清盘、待核准与需要核对的任务",
                    "pending": "查看剩余份数，拖动任务调整优先级",
                    "ready": "筛选当前可派发的任务",
                    "active": "查看正在发送或等待清盘的任务",
                }[key]
            )
            target.setStyleSheet(
                "QPushButton{background:transparent;border:none;padding:0;border-radius:12px;}QPushButton:hover{background:rgba(49,128,129,10);border:1px solid #92c9c1;}QPushButton:focus{border:1px solid #279384;}"
            )
            target.clicked.connect(lambda _=False, k=key: self.show_scope(k))
            self.scopes[key] = target
        toolbar = line(b)
        self.scope = combo(
            toolbar,
            [
                ("pending", "所有待打"),
                ("ready", "本批可派"),
                ("queued", "已排队"),
                ("held", "待核准 / 暂缓"),
                ("active", "在途设备"),
                ("attention", "需处理"),
                ("clear", "待清盘"),
                ("retry", "失败待复核"),
                ("all", "含历史记录"),
            ],
        )
        self.scope.setMinimumWidth(140)
        self.query = QLineEdit()
        self.query.setAccessibleName("搜索订单和任务")
        self.query.setPlaceholderText("搜索订单、盘名、申请人或备注")
        self.query.setClearButtonEnabled(True)
        self.query.setMaximumWidth(345)
        self.query.addAction(QIcon(symbol("search", "#648093", 17)), QLineEdit.LeadingPosition)
        toolbar.addWidget(self.query, 1)
        toolbar.addStretch()
        self.note = label(toolbar, "", "muted")
        self.grid = QueueGrid()
        self.grid.setMinimumHeight(90)
        b.addWidget(self.grid, 1)
        self.empty = QWidget(self.grid.viewport())
        blank = box(self.empty, gap=5)
        blank.addStretch()
        glyph = label(blank, "")
        glyph.setPixmap(symbol("layers", "#5666cc", 41, tile=True))
        glyph.setAlignment(Qt.AlignCenter)
        self.empty_title = label(blank, "", "caption")
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_info = label(blank, "", "muted")
        self.empty_info.setAlignment(Qt.AlignCenter)
        blank.addStretch()
        self.empty.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.grid.viewport().installEventFilter(self)
        details = card(b, margin=12, gap=5)
        top = line(details)
        self.reason = label(top, "", "caption", 1)
        self.where = label(top, "", "key")
        self.locate = button(top, "定位设备", self.focus_devices, "link")
        self.detail = label(details, "", "muted", wrap=True)
        self.order = label(details, "", "muted", wrap=True)
        self.order.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.order.hide()
        controls = line(b, 6)
        self.edit = button(controls, "编辑", self.edit_job)
        self.pin = button(controls, "置顶", lambda: self.move_selected(0))
        self.up = button(controls, "上移", lambda: self.shift(-1))
        self.down = button(controls, "下移", lambda: self.shift(1))
        self.hold = button(controls, "暂缓", self.toggle)
        self.cancel = button(controls, "撤销剩余", self.cancel_job, "danger")
        controls.addStretch()
        self.repeat = button(controls, "再打一单", self.reorder, "soft")
        self.send = button(controls, "预检此项", self.plan_one, "primary")
        self.query.textChanged.connect(self.apply_filter)
        self.scope.currentIndexChanged.connect(self.apply_filter)
        self.grid.itemSelectionChanged.connect(self.update_detail)
        self.grid.cellDoubleClicked.connect(lambda *_: self.edit_job())
        self.grid.moved.connect(self.move)

    def eventFilter(self, target, event):
        if target is self.grid.viewport() and event.type() == QEvent.Resize:
            self.empty.setGeometry(target.rect())
            self.empty_info.setVisible(target.height() >= 103)
        return super().eventFilter(target, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        for target in self.scopes.values():
            target.setGeometry(target.parentWidget().rect())
            target.raise_()
        compact = self.width() < 905
        short = self.height() < 510
        self.main_layout.setSpacing(6 if short else 10)
        self.grid.verticalHeader().setDefaultSectionSize(46 if short else 56)
        self.grid.setColumnHidden(4, compact)
        self.grid.setColumnHidden(5, self.width() < 810)
        self.note.setVisible(not compact)
        self.totals.setVisible(not compact)
        for i, width in [(1, 115 if compact else 145), (6, 126 if compact else 164)]:
            self.grid.setColumnWidth(i, width)

    def show_scope(self, key):
        self.query.clear()
        choose(self.scope, key)
        self.reload()

    def focus_jobs(self, keys):
        if not keys:
            return
        self.show_scope("pending")
        if keys[0] not in self.rows:
            self.show_scope("all")
        if keys[0] in self.rows:
            select_rows(self.grid, keys[:1])
            self.grid.scrollToItem(self.grid.item(list(self.rows).index(keys[0]), 0))
            self.win.status.setText(f"已定位此单的 {len(keys)} 项任务，当前选中第一项。")

    def current(self):
        keys = selected(self.grid)
        return self.rows.get(keys[0]) if keys else None

    def reload(self, *_):
        self._jobs = self.farm.store.jobs(history=True)
        devices = self.farm.devices()
        self._names = {d["id"]: d["name"] for d in devices}
        self.summary = summarize(self.farm, self._jobs, devices)
        waiting = [self.summary[j["id"]] for j in self._jobs if j["remaining"]]
        pending = sum(j["remaining"] for j in self._jobs)
        self.batch.setEnabled(any(j["remaining"] and j["state"] == "queued" for j in self._jobs))
        self.batch.setToolTip("按当前队列优先级检查全部任务，每台空闲设备最多分配一盘")
        uses_orders = bool(self.win.context and self.win.context.available(ORDERS))
        self.add.setText("打印下单" if uses_orders else "从切片库添加")
        self.metric_values["pending"].setText(str(pending))
        self.metric_values["ready"].setText(str(sum(s["ready"] for s in waiting)))
        self.metric_values["active"].setText(str(sum(j["running"] for j in self._jobs)))
        self.metric_values["attention"].setText(
            str(sum(s["state"] in ("attention", "clear", "held") for s in self.summary.values()))
        )
        if self.win.context:
            self.win.context.badge(pending)
        seconds = total(waiting, "remaining_seconds")
        grams = total(waiting, "remaining_grams")
        self.totals.setText(
            f"剩余机时 {time_text(seconds)}    ·    预计用料 {mass_text(grams)}" if pending else ""
        )
        self.totals.setToolTip(
            "各待打盘用时相加，未计入设备并行、在途任务与人工清盘时间。缺少数据时显示待核。"
        )
        self.apply_filter()

    def apply_filter(self, *_):
        old = selected(self.grid)
        scroll = self.grid.verticalScrollBar().value()
        self.rows = {}
        self.grid.blockSignals(True)
        self.grid.setUpdatesEnabled(False)
        self.grid.setRowCount(0)
        q = self.query.text().strip().casefold()
        scope = self.scope.currentData()
        for j in self._jobs:
            summary = self.summary[j["id"]]
            state = summary["state"]
            if scope == "active" and not j["running"]:
                continue
            if scope == "attention" and state not in ("attention", "clear", "held"):
                continue
            if scope == "retry" and not summary["failed"]:
                continue
            if scope in ("held", "queued") and (j["state"] != scope or not j["remaining"]):
                continue
            if scope == "ready" and not summary["ready"]:
                continue
            if scope == "clear" and state != "clear":
                continue
            if scope == "pending" and not (j["remaining"] or j.get("transferring")):
                continue
            where = j["team"] or "、".join(self._names.get(k, "未连接") for k in j["targets"]) or "自动匹配"
            if (
                q
                and q
                not in " ".join(
                    [
                        j["name"],
                        where,
                        j["owner"],
                        j["order_name"],
                        j["order_id"],
                        j["note"],
                        j["due"],
                        summary["reason"],
                        *summary["devices"],
                    ]
                ).casefold()
            ):
                continue
            index = self.grid.rowCount()
            self.grid.insertRow(index)
            self.rows[j["id"]] = j
            suffix = "第 " + j["plate"].split(":")[-1] + " 盘"
            name = j["name"].removesuffix(suffix).removesuffix(suffix.replace(" ", "")).rstrip(" ·")
            plate = name + "  ·  " + suffix if name else suffix
            caption = j["order_name"]
            if j["due"]:
                caption += ("  ·  " if caption else "") + j["due"] + " 交付"
            values = (
                plate + ("\n" + caption if caption else ""),
                where,
                f"{j['remaining']} / {j['copies']}",
                j["running"] or "—",
                flags(j["options"]),
                j["owner"],
                summary["label"],
            )
            ink = {
                "held": "#986124",
                "ready": "#007968",
                "queued": "#5369b2",
                "active": "#2876ad",
                "attention": "#b24b39",
                "clear": "#b3630a",
            }.get(state, "#647b85")
            for col, text in enumerate(values):
                item = cell(
                    self.grid,
                    index,
                    col,
                    text,
                    key=j["id"] if not col else None,
                    tip=summary["label"] + " · " + summary["reason"] if col == 6 else "",
                    color=ink if col == 6 else None,
                )
                if col == 6:
                    item.setData(Qt.UserRole, summary["reason"])
                if col in (2, 3):
                    item.setTextAlignment(Qt.AlignCenter)
        if old and old[0] in self.rows:
            select_rows(self.grid, old)
        elif self.rows:
            self.grid.selectRow(0)
        if old and old[0] in self.rows:
            self.grid.verticalScrollBar().setValue(scroll)
        self.grid.blockSignals(False)
        self.grid.setUpdatesEnabled(True)
        self.empty.setVisible(not self.rows)
        self.empty.setGeometry(self.grid.viewport().rect())
        self.empty.raise_()
        any_job = any(j["remaining"] or j["running"] for j in self._jobs)
        filtered = bool(q or scope != "pending")
        self.empty_title.setText(
            "没有符合条件的任务" if filtered else "暂无待打任务" if any_job else "队列已空"
        )
        self.empty_info.setText(
            "换个关键词或筛选条件"
            if filtered
            else "点击上方「在途设备」查看正在进行的任务"
            if any_job
            else f"点「{self.add.text()}」添加第一盘"
        )
        move = not q and scope == "pending"
        self.grid.setDragEnabled(move)
        self.note.setText("拖动任务调整优先级" if move else f"筛选出 {len(self.rows)} 项")
        self.update_detail()

    def update_detail(self):
        job = self.current()
        editable = bool(job and job["remaining"])
        data = self.summary.get(job["id"], {}) if job else {}
        self.edit.setEnabled(editable)
        self.locate.setVisible(bool(job and (editable or job["running"])))
        self.locate.setText("核对清盘" if data.get("state") == "clear" else "定位设备")
        for item in (self.cancel, self.hold):
            item.setEnabled(editable or bool(job and job.get("transferring")))
        self.hold.setText("核准 / 恢复" if job and job["state"] == "held" else "暂缓")
        for item in (self.pin, self.up, self.down):
            item.setEnabled(editable and self.grid.dragEnabled())
        self.send.setEnabled(editable and job["state"] == "queued")
        repeatable = bool(
            job and not job["running"] and not editable and data["state"] in ("done", "cancelled")
        )
        self.repeat.setVisible(repeatable)
        self.repeat.setText("补打失败项" if data.get("failed") else "再打一单")
        self.repeat.setToolTip("先在下单页核对数量和设备，确认后再加入队列。")
        self.order.hide()
        self.where.clear()
        if not job:
            self.reason.setText("等待选择任务")
            self.detail.setText("下单后先核对设备、耗材和热床状态，预检通过并确认后才会发送。")
            return
        reason = data["reason"]
        rec = "、".join([self._names.get(k, "未连接") for k in data["devices_in_use"]] or data["devices"])
        text = reason + ("  ·  " + rec if rec else "")
        self.reason.setText(
            self.reason.fontMetrics().elidedText(text, Qt.ElideRight, max(245, self.width() - 348))
        )
        self.reason.setToolTip(reason + ("  ·  " + rec if rec else ""))
        self.where.setText(
            f"机时 {time_text(data['remaining_seconds'])}    ·    用料 {mass_text(data['remaining_grams'])}"
            if editable
            else stamp(job["created"])
        )
        self.detail.setText(
            f"{job['owner'][:18]}    ·    {flags(job['options'])}    ·    完成 {job['completed']} 盘    ·    失败或中断 {job['failed']} 次"
        )
        info = "    ·    ".join(
            x
            for x in [
                job["order_name"],
                "交期 " + job["due"] if job["due"] else "",
                job["note"].replace("\n", " "),
            ]
            if x
        )
        if info:
            self.order.setText(
                self.order.fontMetrics().elidedText(info, Qt.ElideRight, max(290, self.width() - 45))
            )
            self.order.setToolTip(info)
            self.order.show()

    def focus_devices(self):
        job = self.current()
        if not job or self.win.locked:
            return
        status = self.summary[job["id"]]
        ids = status["devices_in_use"] or status["proposed_ids"] or job["targets"]
        self.win.page(0)
        dash = self.win.dashboard
        dash.search.clear()
        dash.errors.setChecked(False)
        choose(dash.state, "")
        choose(dash.group, "" if ids else job["team"])
        dash.render()
        select_rows(dash.grid, ids)
        found = dash.grid.selectionModel().selectedRows()
        if found:
            dash.grid.scrollTo(found[0])
            self.win.status.setText(f"已选中 {len(found)} 台相关设备，请核对实际状态。")
        else:
            if job["team"] and dash.group.currentData() == job["team"]:
                self.win.status.setText(
                    f"已定位到「{job['team']}」，共 {dash.grid.rowCount()} 台设备，尚未选中具体设备。"
                )
            else:
                self.win.status.setText("任务尚未指定可定位的设备，请核对分组和直连状态。")

    def reorder(self):
        j = self.current()
        if j and not j["running"] and not j["remaining"]:
            self.win.open_order(j, self.summary[j["id"]]["failed"] or j["copies"])

    def edit_job(self):
        job = self.current()
        if job and job["remaining"]:
            self.win.schedule(job["plate"], job=job)

    def toggle(self):
        job = self.current()
        if job:
            try:
                self.farm.store.edit(job["id"], state="queued" if job["state"] == "held" else "held")
            except ValueError:
                notice(self, "任务状态已变", "请刷新队列并核对设备。")
            self.reload()

    def cancel_job(self):
        job = self.current()
        if job and confirm(
            self,
            "撤销待打次数",
            f"撤销「{job['name']}」尚未派出的 {job['remaining']} 盘"
            f"和仍在传输的 {job.get('transferring', 0)} 盘？已发出请求的任务继续运行。",
            "撤销剩余",
            True,
        ):
            try:
                self.farm.store.edit(job["id"], state="cancelled")
            except ValueError:
                notice(self, "任务状态已变", "本次请求已经发出。请核对设备结果。")
            self.reload()

    def move(self, key, index):
        self.farm.store.move(key, index)
        self.reload()

    def move_selected(self, index):
        if self.current():
            self.move(self.current()["id"], index)

    def shift(self, delta):
        rows = self.grid.selectionModel().selectedRows()
        if rows:
            self.move_selected(rows[0].row() + delta)

    def plan_one(self):
        if self.current():
            self.win.preflight([self.current()["id"]])

    def plan_all(self):
        self.win.preflight(None)


class Preflight(QDialog):
    def __init__(self, win, offers, conflicts=None):
        super().__init__(win)
        self.setWindowTitle("派单预检")
        self.resize(945, 565)
        self.offers = offers
        self.host = win.farm.context
        self.runner = win.runner
        self.profiles = {d["id"]: d.get("profile") for d in win.farm.devices()}
        self.plates = {}
        self.history = {}
        self.active_row = None
        self.closed = False
        self.wait_for_row = QTimer(self)
        self.wait_for_row.setSingleShot(True)
        self.wait_for_row.timeout.connect(self._analyze_row)
        self.finished.connect(self._stop)
        b = box(self, margin=19, gap=11)
        head = line(b)
        label(head, f"本批可发 {len(offers)} 台", "title")
        settings = win.farm.store.settings()
        label(
            head, f"并行加热上限 {settings['heating']} 台   ·   开打间隔 {settings['stagger']} 秒", "muted", 1
        )
        self.grid = table(
            b,
            [
                ("设备 / 序列号末位", 150),
                ("文件与盘号", 0),
                ("耗材", 190),
                ("开打选项", 185),
                ("打印板", 150),
            ],
            stretch=1,
            height=52,
        )
        self.grid.setRowCount(len(offers))
        summary = []
        for i, o in enumerate(offers):
            plate = win.farm.library.get(o["plate"])
            self.plates[i] = (Path(plate["path"]), plate["plate"])
            suffix = "第 " + str(plate["plate"]) + " 盘"
            name = o["name"] if o["name"].endswith(suffix) else o["name"] + " · " + suffix
            info = [
                o["printer"] + " · " + o["serial"][-4:],
                name,
                o["match"],
                flags(o["settings"]),
                plate.get("bed") or "请现场核对",
            ]
            for j, v in enumerate(info):
                cell(self.grid, i, j, v, tip=info[j] + "\n" + _detail(plate))
            if "请核对" in o["match"] or "颜色" in o["match"]:
                summary.append(f"{o['printer']}  {o['match']}")
        self.message = label(b, "选中一行可查看完整选料与开打选项。", "muted", wrap=True)
        self.risk = label(b, "", "key", wrap=True)
        self.risk.setVisible(bool(offers))
        self.grid.itemSelectionChanged.connect(self.detail)
        if offers:
            self.grid.selectRow(0)
        if conflicts or summary:
            from PySide6.QtWidgets import QPlainTextEdit

            notes = QPlainTextEdit("\n".join([*summary, *(conflicts or [])]))
            notes.setReadOnly(True)
            notes.setMaximumHeight(104)
            b.addWidget(notes)
        self.reviewed = check(b, "已核对本批设备、文件、打印板、余料及现场安全，允许立即开打")
        self.reviewed.setEnabled(bool(offers))
        foot = line(b)
        label(foot, "只发送上表中的任务。等待回执时不要重复发单。", "muted", 1)
        button(foot, "返回", self.reject)
        self.start = button(foot, f"发送并开打 · {len(offers)} 台", self.accept, "primary")
        self.start.setEnabled(False)
        self.reviewed.toggled.connect(self.start.setEnabled)

    def detail(self):
        rows = self.grid.selectionModel().selectedRows()
        self.wait_for_row.stop()
        self.active_row = None
        if rows:
            row = rows[0].row()
            self.active_row = row
            self.message.setText("  ·  ".join(self.grid.item(row, i).text() for i in range(5)))
            if row in self.history:
                self.risk.setText(self.history[row])
            elif not self.profiles.get(self.offers[row]["device"]):
                self.risk.setText("所选设备没有关联的预测库。请以实机检查为准。")
            else:
                self.risk.setText("正在查询所选设备的刀路历史…")
                self.wait_for_row.start(130)
        else:
            self.risk.clear()
            self.message.setText("选中一行可查看这台设备的刀路历史。")

    def _stop(self, *_):
        self.closed = True
        self.wait_for_row.stop()

    def _analyze_row(self):
        row = self.active_row
        if self.closed or row is None:
            return
        offer = self.offers[row]
        profile = self.profiles[offer["device"]]
        path, number = self.plates[row]
        host = self.host

        def analyze():
            # A missing device library must never fall back to the current window's device.
            return _risk(host.analyze(path, profile=profile), number)

        def done(text):
            if not self.closed:
                self.history[row] = f"{offer['printer']}  ·  {text}"
                if self.active_row == row:
                    self.risk.setText(self.history[row])

        self.runner.start(
            f"preflight-{id(self)}-{row}", analyze, done, lambda _exc: done("暂时无法核对这台设备的预测记录")
        )


def conflicts(farm, keys, offers):
    devices = farm.devices()
    allocation = {o["device"] for o in offers}
    used = {o["job"] for o in offers}
    result = []
    for j in farm.store.jobs():
        if (keys is not None and j["id"] not in keys) or j["state"] != "queued" or not j["remaining"]:
            continue
        if j["id"] in used:
            continue
        p = farm.library.get(j["plate"])
        reasons = []
        for d in devices:
            if not farm.applies(j, d):
                continue
            m = match(p, d, j["options"])
            issue = ("已分给前项" if d["id"] in allocation else "并发名额已满") if m.ok else m.summary()
            reasons.append(f"{d['name']} · {issue}")
        result.append(f"{j['name']}  " + ("；".join(reasons) or "没有符合范围的设备"))
    return result

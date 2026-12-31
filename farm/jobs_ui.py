"""Queue editor, direct printing and multi-printer dispatch."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QRect, Qt, QSignalBlocker, Signal
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHeaderView,
    QMenu,
    QInputDialog,
    QFrame,
    QStackedWidget,
    QLineEdit,
    QTableWidget,
    QStyle,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QWidget,
)
from . import ORDERS
from .queue_summary import summarize
from .project_board import STATUS, ProjectBoard
from .matching import STATES, match, options
from .widgets import (
    ActionButton,
    motion,
    panel_reads,
    box,
    button,
    card,
    cell,
    check,
    choose,
    refill,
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
        self.project = None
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
        if not job and not direct:
            row = line(head)
            label(row, "所属项目")
            self.project = combo(row, [("", "未分项目")] + [(p["id"], p["name"]) for p in self.farm.store.projects()])
            self.project.setMaximumWidth(305)
            choose(self.project, window.queue.project.currentData())
            row.addStretch()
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
            buttons, "发送并开打" if direct else ("保存设置" if job else "加入队列"), self.validate, "primary"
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
                cell(self.grid, i, 3, result.summary(), color="#8fb6a7" if result.ok else "#d1ab78")
                self.grid.setRowHidden(i, bool(group and d["group"] != group))
            self.summary.setText(f"范围内 {count} 台   ·   可开打 {ready} 台")
            ok = bool(ready) if self.direct else (self.mode.currentData() == "all" or count > 0)
            self.save.setEnabled(ok and bool(self.plate.get("model")))
            self.note.setText(
                "直接打印需要直连刷新、开启本次控制、确认清盘，再选择一台适配设备。"
                if self.direct
                else "只登记待打次数。要开始打印，请在任务队列派单。指定设备时按 Ctrl 多选。"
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
            painter.setPen(ink.color() if ink else QColor("#aec0dd"))
            font = opt.font
            font.setPixelSize(12)
            font.setBold(True)
            painter.setFont(font)
            painter.drawText(title, Qt.AlignBottom | Qt.AlignLeft, "●  " + str(index.data() or ""))
            font.setBold(False)
            font.setPixelSize(11)
            painter.setFont(font)
            painter.setPen(QColor("#a3afc0"))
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
            ["任务 / 项目", "目标设备", "待打 / 总计", "在途", "打印前选项", "申请人", "状态与建议"]
        )
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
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
        self._criteria = self._return_to = self._rendered = None
        self._board_dirty = False
        self._jobs, self._names = [], {}
        b = box(self, gap=10)
        self.main_layout = b
        head = line(b)
        label(head, "队列管理", "title")
        self.totals = label(head, "", "muted")
        self.totals.setMinimumWidth(0)
        head.addStretch()
        self.inspect_devices = button(
            head, "直连刷新", win.refresh, "link", tip="刷新全部已登记设备，不受看板选中项影响"
        )
        self.add = decorate(button(head, "打印下单", win.open_order), "plus")
        self.batch = decorate(button(head, "批量派单", self.dispatch_all, "primary"), "check", "#171a22")
        metrics = card(b, horizontal=True, margin=4, gap=1)
        self.metric_layouts = []
        self.metric_values = {}
        for key, title, icon, ink in (
            ("pending", "待打份数", "layers", "#a6b6d0"),
            ("ready", "本批可派", "send", "#8fb6a7"),
            ("active", "在途设备", "grid", "#9aafd1"),
            ("attention", "需处理", "alert", "#d1ab78"),
        ):
            if metrics.count():
                divider = QFrame()
                divider.setFixedSize(1, 26)
                divider.setStyleSheet("background:#333945;")
                metrics.addWidget(divider)
            tile = QFrame()
            metrics.addWidget(tile, 1)
            linebox = box(tile, horizontal=True, margin=0, gap=9)
            self.metric_layouts.append(linebox)
            linebox.setContentsMargins(12, 9, 14, 9)
            pic = label(linebox, "")
            pic.setPixmap(symbol(icon, ink, 20))
            label(linebox, title, "metricName", 1)
            self.metric_values[key] = label(linebox, "0", "number")
            self.metric_values[key].setStyleSheet(f"color:{ink};")
            target = ActionButton(tile)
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
                "QPushButton{background:transparent;border:1px solid transparent;padding:0;border-radius:4px;}"
                "QPushButton:hover{background:rgba(187,215,255,14);border-color:#434c5b;}"
                "QPushButton:focus{border-color:#bccee8;}"
            )
            target.clicked.connect(lambda _=False, k=key: self.show_scope(k))
            self.scopes[key] = target
        self.scope_marker = None
        if motion and hasattr(motion, "ScopeMarker"):
            self.scope_marker = motion.ScopeMarker(metrics.parentWidget())
            for btn in self.scopes.values():
                self.scope_marker.track(btn)
        toolbar = line(b)
        self.project = combo(toolbar, [("*", "全部项目")])
        self.project.setAccessibleName("按项目筛选")
        self.project.setSizeAdjustPolicy(self.project.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.project.setMinimumWidth(177)
        self.project.setMaximumWidth(220)
        self.project_btn = button(toolbar, "项目管理", self.manage_project, "soft")
        self.project.currentIndexChanged.connect(self.reload)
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
        self.query.setPlaceholderText("搜索项目、订单、盘名或备注     Ctrl+F")
        self.query.setToolTip("搜索项目、订单、盘名或备注  (Ctrl+F)")
        self.find_key = QShortcut(QKeySequence("Ctrl+F"), self)
        self.find_key.setContext(Qt.WidgetWithChildrenShortcut)
        self.find_key.activated.connect(self.query.setFocus)
        self.find_key.activated.connect(self.query.selectAll)
        self.query.setClearButtonEnabled(True)
        self.query.setMaximumWidth(345)
        self.query.addAction(QIcon(symbol("search", "#a0aec3", 17)), QLineEdit.LeadingPosition)
        toolbar.addWidget(self.query, 1)
        toolbar.addStretch()
        self.note = label(toolbar, "", "muted")
        self.view_toggle = button(toolbar, "列表视图", self.switch_view, "soft")
        self.board = ProjectBoard(self.farm.library)
        self.board_mode = True
        self.board.picked.connect(self.pick_card)
        self.board.edit.connect(self.edit_card)
        self.board.moved.connect(self.move)
        self.views = QStackedWidget()
        self.views.addWidget(self.board)
        b.addWidget(self.views, 1)
        self.grid = QueueGrid()
        for target in self.scopes.values():
            target.parentWidget().installEventFilter(self)
        self.grid.setMinimumHeight(90)
        self.views.addWidget(self.grid)
        if motion:
            self._switch = motion.PageTransition(self.views, (0, 1))
            self.board.transition = self._switch
        self.empty = QWidget(self.grid.viewport())
        blank = box(self.empty, gap=5)
        blank.addStretch()
        glyph = label(blank, "")
        glyph.setPixmap(symbol("layers", "#a6b6d0", 41, tile=True))
        glyph.setAlignment(Qt.AlignCenter)
        self.empty_title = label(blank, "", "caption")
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_info = label(blank, "", "muted")
        self.empty_info.setAlignment(Qt.AlignCenter)
        blank.addStretch()
        self.empty.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.grid.viewport().installEventFilter(self)
        self.details = details = card(b, margin=12, gap=5)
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
        self.send = button(controls, "派发此项", self.dispatch_one, "primary")
        self.query.installEventFilter(self)
        self.query.textChanged.connect(self.apply_filter)
        self.scope.currentIndexChanged.connect(self.apply_filter)
        self.grid.itemSelectionChanged.connect(self._picked)
        self.grid.cellDoubleClicked.connect(lambda *_: self.edit_job())
        self.grid.moved.connect(self.move)

    def eventFilter(self, target, event):
        if target is self.query and event.type() in (QEvent.ShortcutOverride, QEvent.KeyPress):
            if event.key() == Qt.Key_Escape and self.query.text():
                event.accept()
                if event.type() == QEvent.KeyPress:
                    self.query.clear()
                return True
        if event.type() == QEvent.Resize and target is not self.grid.viewport():
            for button in self.scopes.values():
                if button.parentWidget() is target:
                    button.setGeometry(target.rect())
                    button.raise_()
                    break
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
        short = self.height() < 530
        self.main_layout.setSpacing(5 if short else 10)
        self.details.setContentsMargins(10, 5 if short else 12, 10, 5 if short else 12)
        self.details.setSpacing(2 if short else 5)
        for row in self.metric_layouts:
            row.setContentsMargins(10, 3 if short else 9, 12, 3 if short else 9)
        self.query.setPlaceholderText("搜索任务   Ctrl+F" if self.width() < 830 else
                                      "搜索项目、订单、盘名或备注     Ctrl+F")
        self.grid.verticalHeader().setDefaultSectionSize(46 if short else 56)
        self.grid.setColumnHidden(4, compact)
        self.grid.setColumnHidden(5, self.width() < 810)
        self.note.setVisible(self.width() > 1080)
        self.totals.setVisible(not compact)
        for i, width in [(1, 115 if compact else 145), (6, 126 if compact else 164)]:
            self.grid.setColumnWidth(i, width)

    def _selection_rect(self):
        job = self.current()
        if job is None or job["id"] not in self.rows:
            return QRect()
        if self.board_mode:
            pid, row = self.board.locations.get(job["id"], (None, -1))
            if row < 0:
                return QRect()
            listing = self.board.lanes[pid].listing
            view = listing.viewport()
            rect = listing.visualItemRect(listing.item(row)).adjusted(2, 3, -3, -5)
        else:
            view = self.grid.viewport()
            index = list(self.rows).index(job["id"])
            rect = self.grid.visualItemRect(self.grid.item(index, 0))
            rect.setLeft(0)
            rect.setWidth(view.width())
        rect = rect.intersected(view.rect())
        if rect.isEmpty():
            return QRect()
        surface = self.views.currentWidget()
        rect.moveTopLeft(view.mapTo(surface, rect.topLeft()))
        return rect.intersected(self.views.rect())

    def switch_view(self):
        track = motion and hasattr(self._switch, "track_selection")
        if track:
            source = self._selection_rect()
        self.board_mode = not self.board_mode
        self.view_toggle.setText("列表视图" if self.board_mode else "项目看板")
        if motion and hasattr(self._switch, "prepare"):
            self._switch.prepare(0 if self.board_mode else 1)
        self.views.setCurrentWidget(self.board if self.board_mode else self.grid)
        # The table is also the selection model for the project board. Only
        # build the board again if its rows changed while the table was visible.
        self._present()
        job = self.current()
        if job and self.board_mode:
            self.board.select(job["id"], reveal=True)
        elif job:
            self.grid.scrollToItem(self.grid.item(list(self.rows).index(job["id"]), 0))
        if track:
            self._switch.track_selection(source, self._selection_rect())

    def pick_card(self, key):
        if self.board_mode and key in self.rows:
            self.grid.selectRow(list(self.rows).index(key))
            self.update_detail()

    def edit_card(self, key):
        if self.board_mode and key in self.rows:
            self.pick_card(key)
            self.edit_job()

    def manage_project(self):
        store, job = self.farm.store, self.current()
        projects = {p["id"]: p["name"] for p in store.projects()}
        pid = self.project.currentData()
        menu = QMenu(self)
        try:
            create = menu.addAction("新建项目…")
            rename = menu.addAction("重命名当前项目…")
            rename.setEnabled(pid in projects)
            remove = menu.addAction("删除空项目…")
            remove.setEnabled(pid in projects and not any(j["project_id"] == pid for j in self._jobs))
            menu.addSeparator()
            choices = {}
            for entire, text in [(False, "移动所选任务到"), (True, "移动整单到")]:
                sub = menu.addMenu(text)
                sub.setEnabled(bool(job and (not entire or job["order_id"])))
                for key, name in [*projects.items(), ("", "未分项目")]:
                    action = sub.addAction(name.replace("&", "&&"))
                    choices[action] = (key, entire)
            action = menu.exec(self.project_btn.mapToGlobal(self.project_btn.rect().bottomLeft()))
            if not action:
                return
            if action in (create, rename):
                old = projects[pid] if action == rename else ""
                name, ok = QInputDialog.getText(self, "项目管理", "项目名称（最多 48 字）", text=old)
                if not ok:
                    return
                pid = store.save_project(name, pid if old else None)
            elif action == remove:
                if not confirm(self, "删除空项目", "确认删除「" + projects[pid] + "」？", "删除", True):
                    return
                store.remove_project(pid)
                pid = "*"
            elif action in choices and job:
                pid, whole = choices[action]
                store.assign_project(job["id"], pid, whole_order=whole)
            else:
                return
            across = self.board_mode and self.project.currentData() == "*"
            self.reload()
            choose(self.project, "*" if across else pid)
            self.query.clear()
            if across and action == create:
                choose(self.scope, "pending")
            if across and pid in self.board.lanes:
                self.board.reveal_lane(pid)
            if job and job["id"] in self.rows:
                select_rows(self.grid, [job["id"]])
                if across and action in choices:
                    self.board.select(job["id"], reveal=True)
            if self.win.session:
                self.win.session.changed(self.win)
        except ValueError as exc:
            notice(self, "项目管理", str(exc))
            self.reload()
        finally:
            menu.deleteLater()

    def show_scope(self, key):
        # A metric is a local filter. Avoid rebuilding twice or rerunning the planner.
        with QSignalBlocker(self.query), QSignalBlocker(self.scope):
            self.query.clear()
            choose(self.scope, key)
        self.apply_filter()

    def focus_jobs(self, keys):
        if not keys:
            return
        try:
            pid = self.farm.store.get(keys[0])["project_id"]
            self.reload()
            choose(self.project, pid or "*")
        except ValueError:
            return
        self.show_scope("pending")
        if keys[0] not in self.rows:
            self.show_scope("all")
        if keys[0] in self.rows:
            select_rows(self.grid, keys[:1])
            self.grid.scrollToItem(self.grid.item(list(self.rows).index(keys[0]), 0))
            if self.board_mode:
                self.board.select(keys[0], reveal=True)
            self.win.status.setText(f"已定位此单的 {len(keys)} 项任务，当前选中第一项。")

    def current(self):
        keys = selected(self.grid)
        return self.rows.get(keys[0]) if keys else None

    @panel_reads
    def reload(self, *_, current_devices=None):
        jobs = self.farm.store.jobs(history=True)
        pending_total = sum(j["remaining"] for j in jobs)
        counts = {}
        for j in jobs:
            key = j["project_id"]
            counts[key] = counts.get(key, 0) + j["remaining"]
        entries = [("*", f"全部项目 · {pending_total}")]
        self.projects = {p["id"]: p["name"] for p in self.farm.store.projects()}
        for key, name in self.projects.items():
            entries.append((key, f"{name} · {counts.get(key, 0)}"))
        entries.append(("", f"未分项目 · {counts.get('', 0)}"))
        if entries != [(self.project.itemData(i), self.project.itemText(i)) for i in range(self.project.count())]:
            refill(self.project, entries)
        pid = self.project.currentData()
        self.project.setToolTip(self.project.currentText() + " 份待打，含暂缓")
        self._jobs = [j for j in jobs if pid == "*" or j["project_id"] == pid]
        devices = self.farm.devices() if current_devices is None else current_devices
        self._names = {d["id"]: d["name"] for d in devices}
        self.summary = summarize(self.farm, self._jobs, devices)
        waiting = [self.summary[j["id"]] for j in self._jobs if j["remaining"]]
        pending = sum(j["remaining"] for j in self._jobs)
        self.batch.setEnabled("dispatch" not in self.win.runner.active and any(
            j["remaining"] and j["state"] == "queued" for j in self._jobs))
        self.batch.setText("批量派单" if pid == "*" else "项目派单")
        self.batch.setToolTip("立即按当前项目范围的优先级派发，跳过暂缓项。文字搜索和状态筛选不改变派单范围。")
        uses_orders = bool(self.win.context and self.win.context.available(ORDERS))
        self.add.setText("打印下单" if uses_orders else "从切片库添加")
        self.metric_values["pending"].setText(str(pending))
        self.metric_values["ready"].setText(str(sum(s["ready"] for s in waiting)))
        self.metric_values["active"].setText(str(sum(j["running"] for j in self._jobs)))
        self.metric_values["attention"].setText(
            str(sum(s["state"] in ("attention", "clear", "held") for s in self.summary.values()))
        )
        if self.win.context:
            self.win.context.badge(pending_total)
        seconds = total(waiting, "remaining_seconds")
        grams = total(waiting, "remaining_grams")
        self.totals.setText(
            f"剩余机时 {time_text(seconds)}    ·    预计用料 {mass_text(grams)}" if pending else ""
        )
        self.totals.setToolTip(
            "各待打盘用时相加，未计入设备并行、在途任务与人工清盘时间。缺少数据时显示待核。"
        )
        self.apply_filter()
        return pending_total

    def _picked(self):
        # Manual selection while filtering wins over the previous anchor.
        self._return_to = None
        self.update_detail()

    def apply_filter(self, *_):
        q = self.query.text().strip().casefold()
        scope = self.scope.currentData()
        criteria = (self.project.currentData(), q, scope)
        # A periodic refresh still reads the current data and checks state.
        # Do not destroy live cells, keyboard focus or a scroll during an
        # unchanged pass. Order is significant for both projects and jobs.
        rendered = (criteria, self.add.text(), tuple(self.projects.items()),
                    self._jobs, self._names, self.summary)
        if self._rendered == rendered:
            self.update_detail()
            return
        changed = self._criteria is not None and self._criteria != criteria
        shared = changed and self._criteria[0] == criteria[0]
        old = selected(self.grid)
        scroll = self.grid.verticalScrollBar().value()
        restore = None
        if changed and not shared:
            self._return_to = None
        elif shared and self._criteria[1:] == ("", "pending"):
            self._return_to = (old, scroll, self.board.horizontalScrollBar().value(),
                               {pid: lane.listing.verticalScrollBar().value()
                                for pid, lane in self.board.lanes.items()})
        elif shared and self._return_to and criteria[1:] == ("", "pending"):
            restore, self._return_to = self._return_to, None
            old, scroll = restore[:2]
        self._criteria = criteria
        if self.scope_marker:
            self.scope_marker.follow(self.scopes.get(scope), slide=changed)
        animate = (changed and not q and not self.board_mode and motion
                   and hasattr(self._switch, "prepare") and self._switch.prepare())

        self.rows = {}
        self.grid.blockSignals(True)
        self.grid.setUpdatesEnabled(False)
        self.grid.setRowCount(0)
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
            where = j["team"] or "、".join(self._names.get(k, "未连接") for k in j["targets"]) or "全部设备"
            if (
                q
                and q
                not in " ".join(
                    [
                        j["name"],
                        where,
                        j["owner"],
                        j["project"],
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
            caption = " · ".join(x for x in [j["project"], j["order_name"]] if x)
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
            ink = STATUS[state][1] if state in STATUS else "#a4b3c4"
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
        self._board_dirty = True
        self._present(changed)
        if restore and self.board_mode:
            self.board.horizontalScrollBar().setValue(restore[2])
            for pid, lane in self.board.lanes.items():
                if pid in restore[3]:
                    lane.listing.verticalScrollBar().setValue(restore[3][pid])
            # Keep the prior scroll unless it would leave the restored task
            # outside the visible rows. Only reveal the nearest edge.
            job = self.current()
            if job:
                self.board.select(job["id"], reveal=True)
        if animate:
            self._switch.reflow()
        self._rendered = rendered

    def _present(self, changed=False):
        move = self.grid.dragEnabled()
        if self.board_mode and self._board_dirty:
            pid = self.project.currentData()
            projects = {key: name for key, name in self.projects.items() if pid in ("*", key)}
            for job in self.rows.values():
                projects.setdefault(job["project_id"], job["project"] or "未分项目")
            if pid == "" or (not projects and not self.projects):
                projects[""] = "未分项目"
            if not move:
                active_ids = {j["project_id"] for j in self.rows.values()}
                projects = {key: name for key, name in projects.items() if key in active_ids}
            self.board.render_jobs(projects, self.rows, self.summary, move,
                                   self.empty_title.text(), transition=changed)
            self._board_dirty = False
        hint = "列内拖动排序" if self.board_mode else "拖动任务调整优先级"
        self.note.setText(hint if move else f"筛选出 {len(self.rows)} 项")
        self.update_detail()

    def update_detail(self):
        job = self.current()
        if self.board_mode:
            self.board.select(job["id"] if job else None)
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
        self.send.setEnabled(editable and job["state"] == "queued" and "dispatch" not in self.win.runner.active)
        repeatable = bool(
            job and not job["running"] and not editable and data["state"] in ("done", "cancelled")
        )
        self.repeat.setVisible(repeatable)
        self.repeat.setText("补打失败项" if data.get("failed") else "再打一单")
        self.repeat.setToolTip("先在下单页核对数量和设备，确认后再加入队列。")
        self.order.hide()
        self.where.clear()
        if not job:
            self.detail.setToolTip("")
            self.reason.setText("等待选择任务")
            self.detail.setText("选中任务可单独派发。批量派单会按优先级分配给可用机器，暂缓项留在队列。")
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
        # Keep the selected task identifiable when its row scrolls out of view.
        name = self.detail.fontMetrics().elidedText(job["name"], Qt.ElideMiddle, min(230, self.width()//5))
        plate = job["plate"].rsplit(":", 1)[-1].zfill(2)
        self.detail.setToolTip(job["name"])
        self.detail.setText(
            f"#{plate}  {name}    ·    {job['owner'][:18]}    ·    {flags(job['options'])}    ·    完成 {job['completed']} 盘    ·    失败或中断 {job['failed']} 次"
        )
        info = "    ·    ".join(
            x
            for x in [
                job["project"],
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
        pid = self.project.currentData()
        if self.board_mode:
            if key not in self.rows or not self.grid.dragEnabled():
                return
            pid = self.rows[key]["project_id"]
        try:
            self.farm.store.move(key, index, project_id=None if pid == "*" else pid)
        except ValueError as exc:
            notice(self, "顺序已变化", str(exc))
        self.reload()
        if self.board_mode and key in self.rows:
            self.pick_card(key)
            self.board.select(key, reveal=True)

    def move_selected(self, index):
        if self.current():
            self.move(self.current()["id"], index)

    def shift(self, delta):
        rows = self.grid.selectionModel().selectedRows()
        if rows:
            job = self.current()
            if self.board_mode and job:
                keys = [j["id"] for j in self.rows.values() if j["project_id"] == job["project_id"] and j["remaining"]]
                if job["id"] in keys:
                    self.move_selected(keys.index(job["id"]) + delta)
            else:
                self.move_selected(rows[0].row() + delta)

    def dispatch_one(self):
        job = self.current()
        if job and job["state"] == "queued" and job["remaining"]:
            self.win.dispatch_jobs([job["id"]])

    def dispatch_all(self):
        # Snapshot the scope on click. Later additions belong to a future batch.
        keys = [j["id"] for j in self._jobs if j["remaining"] and j["state"] == "queued"]
        if keys:
            self.win.dispatch_jobs(keys)

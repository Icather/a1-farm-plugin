"""Queue editor, plate preflight and multi-printer dispatch confirmation."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHeaderView,
    QLineEdit,
    QTableWidget,
    QWidget,
)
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


class QueueGrid(QTableWidget):
    moved = Signal(str, int)

    def __init__(self):
        super().__init__(0, 7)
        self.setHorizontalHeaderLabels(["任务 / 盘号", "分配范围", "剩余", "运行", "选项", "申请人", "状态"])
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setShowGrid(False)
        self.setAlternatingRowColors(True)
        self.verticalHeader().setDefaultSectionSize(49)
        self.verticalHeader().setMinimumWidth(30)
        self.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for j, width in enumerate((0, 116, 66, 59, 186, 82, 80)):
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
        b = box(self, gap=11)
        head = line(b)
        label(head, "任务队列", "title")
        self.totals = label(head, "", "muted", 1)
        button(head, "从文件库添加", lambda: win.page(1))
        self.batch = button(head, "全部预检", self.plan_all, "primary")
        toolbar = line(b)
        self.query = QLineEdit()
        self.query.setPlaceholderText("搜索任务、分组、申请人")
        toolbar.addWidget(self.query, 1)
        self.scope = combo(
            toolbar,
            [
                ("pending", "所有待打"),
                ("queued", "已排队"),
                ("held", "待核准 / 暂缓"),
                ("active", "在途设备"),
                ("all", "含历史记录"),
            ],
        )
        self.note = label(toolbar, "拖动行可调整顺序", "muted")
        self.grid = QueueGrid()
        b.addWidget(self.grid, 1)
        self.detail = label(b, "", "muted", wrap=True)
        controls = line(b)
        self.edit = button(controls, "编辑", self.edit_job)
        self.pin = button(controls, "置顶", lambda: self.move_selected(0))
        self.up = button(controls, "上移", lambda: self.shift(-1))
        self.down = button(controls, "下移", lambda: self.shift(1))
        self.hold = button(controls, "暂缓", self.toggle)
        self.cancel = button(controls, "撤销剩余", self.cancel_job, "danger")
        controls.addStretch()
        self.send = button(controls, "预检此项", self.plan_one, "primary")
        self.query.textChanged.connect(self.reload)
        self.scope.currentIndexChanged.connect(self.reload)
        self.grid.itemSelectionChanged.connect(self.update_detail)
        self.grid.cellDoubleClicked.connect(lambda *_: self.edit_job())
        self.grid.moved.connect(self.move)
        self.rows = {}

    def current(self):
        keys = selected(self.grid)
        return self.rows.get(keys[0]) if keys else None

    def reload(self, *_):
        jobs = self.farm.store.jobs(history=self.scope.currentData() == "all")
        devices = {d["id"]: d["name"] for d in self.farm.devices()}
        self.totals.setText(
            f"剩余 {sum(j['remaining'] for j in jobs)} 盘  ·  在途 {sum(j['running'] for j in jobs)} 台"
        )
        old = selected(self.grid)
        self.rows = {}
        self.grid.blockSignals(True)
        self.grid.setRowCount(0)
        q = self.query.text().strip().casefold()
        scope = self.scope.currentData()
        for j in jobs:
            if scope == "active" and not j["running"]:
                continue
            if scope in ("queued", "held") and (j["state"] != scope or not j["remaining"]):
                continue
            if scope == "pending" and not (j["remaining"] or j.get("transferring")):
                continue
            where = j["team"] or "、".join(devices.get(k, "未连接") for k in j["targets"]) or "全部适配设备"
            if q and q not in (j["name"] + where + j["owner"]).casefold():
                continue
            index = self.grid.rowCount()
            self.grid.insertRow(index)
            self.rows[j["id"]] = j
            state = (
                "已撤销"
                if j["state"] == "cancelled"
                else "待核准"
                if j["state"] == "held"
                else "传输中"
                if j.get("transferring")
                else "已排队"
                if j["remaining"]
                else "在途"
                if j["running"]
                else "已结束"
            )
            suffix = "第 " + j["plate"].split(":")[-1] + " 盘"
            values = (
                j["name"] if j["name"].endswith(suffix) else j["name"] + " · " + suffix,
                where,
                f"{j['remaining']} / {j['copies']}",
                j["running"],
                flags(j["options"]),
                j["owner"],
                state,
            )
            for col, text in enumerate(values):
                cell(
                    self.grid,
                    index,
                    col,
                    text,
                    key=j["id"] if not col else None,
                    color=("#a45b26" if j["state"] == "held" else "#087f72") if col == 6 else None,
                )
        if old and old[0] in self.rows:
            select_rows(self.grid, old)
        elif self.rows:
            self.grid.selectRow(0)
        self.grid.blockSignals(False)
        move = not q and scope == "pending"
        self.grid.setDragEnabled(move)
        self.note.setText("拖动行可调整顺序" if move else "回到所有待打可调序")
        self.update_detail()

    def update_detail(self):
        job = self.current()
        editable = bool(job and job["remaining"])
        self.edit.setEnabled(editable)
        for item in (self.cancel, self.hold):
            item.setEnabled(editable or bool(job and job.get("transferring")))
        self.hold.setText("核准 / 恢复" if job and job["state"] == "held" else "暂缓")
        for item in (self.pin, self.up, self.down):
            item.setEnabled(editable and self.grid.dragEnabled())
        self.send.setEnabled(editable and job["state"] == "queued")
        self.detail.setText(
            "选择一项任务查看设置。队列不会自行开打。"
            if not job
            else f"{stamp(job['created'])}  ·  {flags(job['options'])}  ·  已完成 {job['completed']} 盘"
            f"  ·  失败或中断 {job['failed']} 次  ·  撤销剩余次数会保留正在打印的任务。"
        )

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

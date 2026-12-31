"""Local multi-plate intake. This page has no device control or dispatch path."""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import Qt, QSaveFile, QIODevice, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QLayout,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QWidget,
)
from a1risk.workspace_ui import Switch

from . import QUEUE
from .matching import match, options
from .order_widgets import (
    Art,
    Catalog,
    Elided,
    OrderBook,
    PlateLine,
    Thumb,
    description,
    estimate,
    target_choices,
    targets,
    update_target,
)
from .widgets import (
    motion,
    panel_reads,
    CSS,
    Runner,
    box,
    button,
    choose,
    combo,
    confirm,
    decorate,
    label,
    line,
    mass_text,
    palette,
    safe_text,
    time_text,
)


def submit_order(farm, lines, fields):
    """Validate all archive bytes once, then reserve all job positions in a single transaction."""
    if not lines:
        raise ValueError("请先选择要打印的切片盘")
    hashes = set()
    for pid, _, _, _ in lines:
        plate = farm.library.get(pid)
        if plate["sha256"] not in hashes:
            farm.library.verify(pid)
            hashes.add(plate["sha256"])
    choices = dict(target_choices(farm.devices()))
    items = []
    with farm.store.lock:
        for pid, count, key, opts in lines:
            if key not in choices:
                raise ValueError("目标设备或分组已变化，请重新选择")
            ids, group = targets(key)
            plate = farm.library.get(pid)
            if plate["sha256"] not in hashes:
                raise ValueError("切片已发生变化，请重新选盘")
            items.append(dict(plate=plate, copies=count, targets=ids, team=group, settings=opts))
        return farm.store.add_many(items, **fields)


def load_plates(library, paths, preferred=None):
    result = {}
    errors = []
    for file in paths:
        try:
            plates = library.import_file(file)
            if preferred is not None:
                plates = [p for p in plates if p["plate"] == preferred]
                if not plates:
                    raise ValueError("找不到预测页指定的盘号，请重新选择")
            result.update((p["id"], p) for p in plates)
        except (OSError, ValueError) as error:
            errors.append(f"{Path(file).name} · {safe_text(error)}")
    return list(result.values()), errors


def line_edit(parent, caption, hint, limit, stretch=1):
    edit = QLineEdit()
    edit.setPlaceholderText(hint)
    edit.setAccessibleName(caption)
    edit.setMaxLength(limit)
    edit.setMinimumWidth(80)
    edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    parent.addWidget(edit, stretch)
    return edit


def add_switch(parent, text, tip, default=True):
    row = line(parent)
    label(row, text, "", 1).setToolTip(tip)
    control = Switch(text)
    control.setToolTip(tip)
    control.setChecked(default)
    row.addWidget(control)
    return control


def separator(parent):
    rule = QFrame()
    rule.setStyleSheet("background:#32353d;")
    rule.setFixedHeight(1)
    parent.addWidget(rule)


class OrderPanel(QWidget):
    def __init__(self, farm, *, session, context):
        super().__init__()
        self.farm, self.session, self.context = farm, session, context
        self.runner = Runner(self)
        self.cart = {}
        self.last_keys = []
        self.devices = []
        self.plates = []
        self.restoring = True
        self.closed = False
        self.draft = farm.root / "下单草稿.json"
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.timeout.connect(self.save_draft)
        self.setObjectName("orderDesk")
        self.setAcceptDrops(True)
        self.setMinimumWidth(688)
        self.showing_receipt = False
        palette(self)
        self.setStyleSheet(
            CSS
            + """
            QFrame#drop {background:#12151a;border:1px dashed #455266;border-radius:6px;}
            QFrame#drop[over="true"] {background:#282f3c;border:2px dashed #aec0dd;}
            QFrame#receipt {background:#282f3c;border-radius:5px;border:1px solid #424d63;}
            QPushButton#primary {padding:8px 13px;}
            QFrame#summary {background:#20262e;border-radius:5px;}
            QFrame#recent {border-bottom:1px solid #32353d;}
            QLabel#money {font-size:16px;font-weight:700;color:#aec0dd;}
        """
        )
        root = box(self, gap=12)
        head = line(root)
        label(head, "打印下单", "title")
        self.state = label(head, "", "muted")
        head.addStretch()
        self.history = decorate(button(head, "订单记录", self.orders), "clock")
        self.queue_btn = decorate(button(head, "查看队列", self.go_queue, "soft"), "layers")
        self.receipt = QFrame()
        self.receipt.setObjectName("receipt")
        root.addWidget(self.receipt)
        toast = box(self.receipt, horizontal=True, gap=9)
        toast.setContentsMargins(14, 7, 9, 7)
        self.message = label(toast, "", "key", 1, wrap=True)
        self.jump = button(toast, "定位到队列", lambda: self.go_queue(True), "link")
        button(toast, "×", self.receipt.hide, "link", tip="关闭消息")
        self.receipt.hide()
        body = line(root, 14)
        root.setStretchFactor(body, 1)
        self.sheet = QFrame()
        self.sheet.setObjectName("sheet")
        body.addWidget(self.sheet, 1)
        left = box(self.sheet, margin=16, gap=10)
        tools = line(left, 6)
        self.cart_title = label(tools, "待打印切片", "section", 1)
        self.clear_btn = button(tools, "清空", self.clear_order, "link")
        self.library_btn = decorate(button(tools, "切片库", self.catalog), "book")
        self.import_btn = decorate(button(tools, "导入切片", self.pick_files, "soft"), "plus")
        self.scroller = QScrollArea()
        self.scroller.setFrameShape(QFrame.NoFrame)
        self.scroller.setWidgetResizable(True)
        self.scroller.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroller.viewport().setAutoFillBackground(False)
        self.list = QWidget()
        self.scroller.setWidget(self.list)
        self.list.setAutoFillBackground(False)
        self.lines = box(self.list, gap=0)
        self.lines.addStretch()
        left.addWidget(self.scroller, 1)
        self.placeholder = QFrame()
        self.placeholder.setObjectName("drop")
        left.addWidget(self.placeholder, 1)
        empty = box(self.placeholder, margin=13, gap=7)
        empty.addStretch()
        empty.addWidget(Art(), 0, Qt.AlignCenter)
        label(empty, "把切片拖到这里", "section").setAlignment(Qt.AlignCenter)
        label(empty, "支持已切片的 3MF，可同时导入多盘", "muted", wrap=True).setAlignment(Qt.AlignCenter)
        empty.addSpacing(6)
        select = line(empty)
        select.addStretch()
        decorate(button(select, "选择切片文件", self.pick_files, "primary"), "plus", "#171a22")
        select.addStretch()
        empty.addStretch()
        self.recent = QWidget()
        self.recents = box(self.recent, gap=5)
        left.addWidget(self.recent)
        self.drop_more = label(left, "拖入更多切片，或在「切片库」中多选", "muted")
        self.drop_more.setAlignment(Qt.AlignCenter)
        self.sidebar = QFrame()
        self.sidebar.setObjectName("sheet")
        body.addWidget(self.sidebar)
        self.right = box(self.sidebar, margin=17, gap=9)
        self.build_form()
        self.sync()
        self.restore_draft()
        self.restoring = False
        self.recalculate()
        QApplication.instance().aboutToQuit.connect(self.end_session)

    def build_form(self):
        form = self.right
        title = line(form)
        label(title, "订单设置", "section", 1)
        self.advanced = button(title, "更多选项", self.more, "link")
        self.advanced.setCheckable(True)
        group = line(form)
        self.project = combo(group, [("", "未分项目")], stretch=1)
        self.project.setAccessibleName("订单所属项目")
        self.project.setSizeAdjustPolicy(self.project.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.project.setMinimumWidth(90)
        self.project.setMaximumWidth(165)
        self.project.currentIndexChanged.connect(self.defer_save)
        self.name = line_edit(group, "订单名称", "订单名称（选填）", 180)
        user = line(form)
        self.owner = line_edit(user, "申请人", "申请人，默认本机", 64)
        self.due = line_edit(user, "交付日期", "交期（选填）", 10)
        self.due.setToolTip("可选，格式 YYYY-MM-DD")
        self.note = line_edit(form, "备注", "备注、装配要求或取件位置（选填）", 1000)
        separator(form)
        label(form, "分配范围", "caption")
        self.target = combo(form, [])
        self.target.setSizeAdjustPolicy(self.target.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.target.setAccessibleName("订单默认目标设备")
        self.availability = label(form, "", "muted", wrap=True)
        separator(form)
        self.level = add_switch(form, "自动热床调平", "每盘开打前请求打印机执行热床调平")
        self.flow = add_switch(
            form, "流量动态校准", "每盘开打前请求流量动态校准，实际执行取决于打印机固件和切片"
        )
        self.extra = QWidget()
        form.addWidget(self.extra)
        # Only the viewport shrinks. The controls keep their natural row spacing.
        clip = box(self.extra, gap=0)
        clip.setSizeConstraint(QLayout.SetNoConstraint)
        self.extra_body = QWidget()
        self.extra_body.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        clip.addWidget(self.extra_body, 0, Qt.AlignTop)
        extras = box(self.extra_body, gap=7)
        self.lapse = add_switch(extras, "延时摄影", "需要设备与当前切片支持", False)
        self.hold = add_switch(extras, "暂缓派单", "提交后需要在队列内恢复排队，才能派单", False)
        mode = line(extras)
        label(mode, "料源")
        self.source = combo(
            mode, [("auto", "自动匹配"), ("external", "外置料架"), ("ams", "AMS Lite")], stretch=1
        )
        self.extra.hide()
        form.addStretch()
        summary = QFrame()
        summary.setObjectName("summary")
        form.addWidget(summary)
        totals = box(summary, margin=12, gap=7)
        self.summary_layout = totals
        self.copies = label(totals, "", "caption")
        r = line(totals)
        label(r, "预计机时", "muted", 1)
        label(r, "预计用料", "muted", 1)
        r = line(totals)
        self.time = label(r, "", "money", 1)
        self.mass = label(r, "", "money", 1)
        self.time.setToolTip("所有份数的单机打印时间之和，不是并行完成时间。")
        self.submit_btn = decorate(button(form, "提交到队列", self.submit, "primary"), "send", "#171a22")
        self.submit_btn.setMinimumHeight(40)
        self.footnote = label(form, "只加入队列，派单时开打", "muted")
        self.footnote.setAlignment(Qt.AlignCenter)
        for s in (self.flow, self.level, self.lapse, self.hold):
            s.toggled.connect(self.recalculate)
        for edit in (self.name, self.owner, self.note, self.due):
            edit.textEdited.connect(self.defer_save)
        self.target.currentIndexChanged.connect(self.recalculate)
        self.source.currentIndexChanged.connect(self.recalculate)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sidebar.setFixedWidth(max(280, min(353, int(self.width() * 0.35))))
        tight = self.height() < 625
        small = self.height() < 555
        self.right.setSpacing(3 if small else 7 if tight else 10)
        self.right.setContentsMargins(*(4 * [9 if small else 14 if tight else 18]))
        self.summary_layout.setContentsMargins(*(4 * [7 if small else 12]))
        self.summary_layout.setSpacing(3 if small else 7)
        self.footnote.setVisible(not small)
        self.availability.setVisible(not small or self.advanced.isChecked() or self.receipt.isHidden())
        self.note.setVisible(not small or self.advanced.isChecked() or bool(self.note.text()))
        self.recent.setVisible(bool(self.plates) and not self.cart and not small)
        self.state.setVisible(self.width() > 840)
        self.import_btn.setVisible(bool(self.cart) or self.width() >= 860)

    def more(self):
        expanded = self.advanced.isChecked()
        self.advanced.setText("收起选项" if expanded else "更多选项")
        if motion:
            self.extra_body.setMinimumHeight(self.extra_body.sizeHint().height())
            motion.disclose(self.extra, expanded)
        else:
            self.extra.setVisible(expanded)
        self.note.setVisible(expanded or self.height() >= 555 or bool(self.note.text()))
        self.updateGeometry()

    def queue_available(self):
        return self.context.available(QUEUE)

    def on_activate(self, action, payload):
        if self.session.exclusive or self.runner.active:
            self.feedback("当前操作尚未完成，请稍后重试。", error=True)
            return
        self.sync()
        if action == "project" and payload:
            if self.cart and self.project.currentData() != payload["id"]:
                self.feedback("已保留草稿原项目。需要更换时，在订单设置中选择项目。")
            else:
                choose(self.project, payload["id"])
        elif action == "prediction" and payload:
            self.import_files([Path(payload["path"])], preferred=payload.get("plate"))
        elif action == "reorder" and payload:
            self.repeat([self.farm.store.get(payload["job"])], payload.get("copies"))

    @panel_reads
    def sync(self):
        if self.closed or self.session.exclusive:
            return
        self.queue_btn.setVisible(self.queue_available())
        self.jump.setVisible(self.showing_receipt and self.queue_available())
        entries = [("", "未分项目")] + [(p["id"], p["name"]) for p in self.farm.store.projects()]
        previous = self.project.currentData()
        if previous and previous not in dict(entries) and self.cart:
            entries.append((previous, "项目已移除，请重选"))
        self.project.blockSignals(True)
        self.project.clear()
        for key, name in entries:
            self.project.addItem(name, key)
        choose(self.project, previous)
        self.project.blockSignals(False)
        self.devices = self.farm.devices()
        self.plates = self.farm.library.list_plates()
        entries = target_choices(self.devices)
        update_target(self.target, entries)
        for row in self.cart.values():
            update_target(row.target, [("-", "跟随订单")] + entries)
        self.render_recent()
        self.recalculate()

    def render_recent(self):
        freq = {}
        if self.plates:
            for j in self.farm.store.jobs(history=True):
                freq[j["plate"]] = freq.get(j["plate"], 0) + j["copies"]
        plates = sorted(self.plates, key=lambda p: (not p["pinned"], -freq.get(p["id"], 0)))[:3]
        # Keep the same controls when only the workspace changed. Library ids
        # identify the file and plate; a rename or changed description refreshes it.
        signature = tuple((p["id"], p["name"], description(p)) for p in plates)
        if signature == getattr(self, "_recent_signature", None):
            return
        self._recent_signature = signature
        while self.recents.count():
            item = self.recents.takeAt(0)
            if child := item.widget():
                child.hide()
                child.deleteLater()
        if not plates:
            self.recent.hide()
            return
        label(self.recents, "常用切片", "caption")
        for p in plates:
            container = QFrame()
            container.setObjectName("recent")
            self.recents.addWidget(container)
            r = box(container, horizontal=True, gap=10)
            r.setContentsMargins(0, 5, 0, 5)
            try:
                preview = self.farm.library.preview(p["id"])
            except (OSError, ValueError):
                preview = None
            r.addWidget(Thumb(preview, 39))
            col = box(gap=3)
            r.addLayout(col, 1)
            col.addWidget(Elided(p["name"]))
            col.addWidget(Elided(description(p), "muted"))
            button(r, "＋ 加入", lambda key=p["id"]: self.add_ids([key]), "link")

    def pick_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "导入已切片的 3MF", "", "已切片工程 (*.3mf)")
        if paths:
            self.import_files([Path(path) for path in paths])

    def dragEnterEvent(self, event):
        paths = self.local_files(event)
        if paths and not self.runner.active and not self.session.exclusive:
            self.drop_style(True)
            event.acceptProposedAction()

    @staticmethod
    def local_files(event):
        urls = event.mimeData().urls()
        if not urls or not all(
            url.isLocalFile() and url.toLocalFile().lower().endswith(".3mf") for url in urls
        ):
            return []
        return [Path(url.toLocalFile()) for url in urls]

    def drop_style(self, over):
        self.placeholder.setProperty("over", over)
        self.placeholder.style().unpolish(self.placeholder)
        self.placeholder.style().polish(self.placeholder)
        self.drop_more.setText("松开鼠标导入" if over else "拖入更多切片，或在「切片库」中多选")

    def dragLeaveEvent(self, event):
        self.drop_style(False)
        event.accept()

    def dropEvent(self, event):
        self.drop_style(False)
        files = self.local_files(event)
        if files and not self.runner.active and not self.session.exclusive:
            event.acceptProposedAction()
            self.import_files(files)

    def import_files(self, paths, preferred=None):
        if self.runner.active or self.session.exclusive:
            return
        self.receipt.hide()
        self.working(True, "正在校验并导入切片…")

        def done(result):
            plates, errors = result
            self.working(False)
            self.sync()
            count = self.add_ids([p["id"] for p in plates])
            if errors:
                self.feedback(f"加入 {count} 盘，{len(errors)} 个文件未导入。" + errors[0], error=True)
                self.message.setToolTip("\n".join(errors))
            elif preferred is not None:
                self.feedback(
                    f"已带入预测结果中的第 {preferred} 盘"
                    if count
                    else f"第 {preferred} 盘已在本单内，份数未变"
                )
            elif plates:
                self.feedback(
                    f"加入 {count} 盘，已在本单内的切片保留原份数。"
                    if count < len(plates)
                    else f"已加入 {count} 盘，核对份数和设备后提交。"
                )
            self.session.changed(self)

        self.runner.start(
            "import", lambda: load_plates(self.farm.library, paths, preferred), done, self.failed
        )

    def catalog(self):
        self.sync()
        dlg = Catalog(self, self.plates, self.cart)
        try:
            if dlg.exec() == QDialog.Accepted:
                self.add_ids(dlg.result_ids())
        finally:
            dlg.deleteLater()

    def add_ids(self, ids, *, counts=None, targets_by_id=None):
        ids = list(dict.fromkeys(ids))
        additions = []
        try:
            for pid in ids:
                if pid in self.cart:
                    continue
                p = self.farm.library.get(pid)
                additions.append((p, self.farm.library.preview(pid)))
        except (ValueError, OSError) as exc:
            self.feedback("未能加入切片。" + safe_text(exc), error=True)
            return 0
        return self.add_plates(
            additions, counts=counts, targets_by_id=targets_by_id, focus=ids[0] if ids else None
        )

    def add_plates(self, additions, *, counts=None, targets_by_id=None, focus=None):
        additions = [(p, preview) for p, preview in additions if p["id"] not in self.cart]
        if additions:
            self.receipt.hide()
        for p, preview in additions:
            pid = p["id"]
            row = PlateLine(self, p, preview, (counts or {}).get(pid, 1))
            self.cart[pid] = row
            entries = [("-", "跟随订单")] + target_choices(self.devices)
            requested = (targets_by_id or {}).get(pid, "-")
            if requested not in dict(entries):
                entries.append((requested, "目标已移除，请重选"))
            update_target(row.target, entries)
            choose(row.target, requested)
            self.lines.insertWidget(self.lines.count() - 1, row)
        self.recalculate()
        if focus is None and additions:
            focus = additions[0][0]["id"]
        if row := self.cart.get(focus):
            QTimer.singleShot(0, row, lambda current=row: self.scroller.ensureWidgetVisible(current))
        return len(additions)

    def remove(self, pid):
        row = self.cart.pop(pid)
        self.lines.removeWidget(row)
        row.hide()
        row.deleteLater()
        self.recalculate()

    def reset(self):
        for row in self.cart.values():
            self.lines.removeWidget(row)
            row.hide()
            row.deleteLater()
        self.cart.clear()
        choose(self.project, "")
        for editor in (self.name, self.due, self.note, self.owner):
            editor.clear()
        self.level.setChecked(True)
        self.flow.setChecked(True)
        self.lapse.setChecked(False)
        self.hold.setChecked(False)
        choose(self.target, "")
        choose(self.source, "auto")
        self.advanced.setChecked(False)
        self.more()
        self.recalculate()

    def clear_order(self):
        if self.cart and confirm(
            self, "清空本单", "移除本单所有切片和填写内容？切片库和已提交的订单会保留。", "清空"
        ):
            self.reset()
            self.receipt.hide()

    def predict(self, pid):
        try:
            p = self.farm.library.get(pid)
            self.context.show_prediction(Path(p["path"]), plate=p["plate"])
        except (ValueError, OSError, RuntimeError) as exc:
            self.feedback(safe_text(exc), error=True)

    def orders(self):
        dlg = OrderBook(self)
        try:
            if dlg.exec() != QDialog.Accepted:
                return
            if dlg.intent == "queue":
                self.context.navigate(QUEUE, "jobs", [j["id"] for j in dlg.group])
            elif dlg.intent == "copy":
                self.repeat(dlg.group)
        finally:
            dlg.deleteLater()

    def repeat(self, jobs, copies=None):
        counts = {}
        for j in jobs:
            pid = j["plate"]
            counts[pid] = counts.get(pid, 0) + (copies if copies is not None else j["copies"])
        available = {p["id"] for p in self.plates}
        if not counts or any(pid not in available for pid in counts):
            self.feedback("原切片已移出文件库，请重新导入后再下单。", error=True)
            return
        if any(type(n) is not int or not 1 <= n <= 9999 for n in counts.values()):
            self.feedback("单盘数量需要在 1 到 9999 之间，请分单下单。", error=True)
            return
        if self.cart and not confirm(self, "按原单新建", "用原单的切片和份数替换当前草稿？", "替换草稿"):
            return
        self.reset()
        self.add_ids(list(counts), counts=counts)
        projects = {j["project_id"] for j in jobs}
        choose(self.project, projects.pop() if len(projects) == 1 else "")
        self.name.setText(jobs[0]["order_name"] or jobs[0]["name"])
        self.owner.setText(jobs[0]["owner"])
        self.note.setText(jobs[0]["note"])
        self.recalculate()
        self.feedback("已带入原单的切片与数量，请重新核对设备、交期和打印设置。")

    def go_queue(self, focus=False):
        if self.queue_available():
            if self.last_keys and focus:
                self.context.navigate(QUEUE, "jobs", self.last_keys)
            else:
                self.context.navigate(QUEUE, "jobs", [])

    def settings(self):
        return options(
            dict(
                bed_leveling=self.level.isChecked(),
                flow_cali=self.flow.isChecked(),
                timelapse=self.lapse.isChecked(),
                source=self.source.currentData(),
            )
        )

    def allocation(self, row):
        scope = row.target.currentData()
        return self.target.currentData() if scope == "-" else scope

    def recalculate(self, *_):
        if self.closed:
            return
        rows = list(self.cart.values())
        filled = bool(rows)
        self.scroller.setVisible(filled)
        self.placeholder.setVisible(not filled)
        self.recent.setVisible(not filled and bool(self.plates) and self.height() >= 555)
        self.drop_more.setVisible(filled)
        self.clear_btn.setVisible(filled)
        self.import_btn.setVisible(filled or self.width() >= 860)
        self.cart_title.setText(f"待打印切片  {len(rows)}" if filled else "待打印切片")
        count = sum(r.step.count.value() for r in rows)
        seconds, grams = estimate([(r.plate, r.step.count.value()) for r in rows])
        self.copies.setText(f"{len(rows)} 盘    ·    共 {count} 份")
        self.time.setText(time_text(seconds) if filled else "—")
        self.mass.setText(mass_text(grams) if filled else "—")
        self.submit_btn.setEnabled(filled and not self.runner.active)
        self.submit_btn.setText("提交到队列" if not self.hold.isChecked() else "提交并暂缓")
        self.target.setToolTip(self.target.currentText())
        if not self.runner.active:
            self.state.setText("每盘按总份数分配" if filled else "从本机文件或切片库选盘")
        candidates = set()
        for row in rows:
            row.update_cost()
            row.target.setToolTip(row.target.currentText())
            ids, team = targets(self.allocation(row))
            ready = []
            for d in self.devices:
                if (
                    (not ids or d["id"] in ids)
                    and (not team or team == d["group"])
                    and match(row.plate, d, self.settings()).ok
                ):
                    ready.append(d["name"])
            if ready:
                candidates.add(row.plate["id"])
            row.subtitle.setToolTip(
                description(row.plate)
                + "\n"
                + ("目前匹配 · " + "、".join(ready) if ready else "暂时没有匹配的打印机，仍可排队")
            )
        if not self.devices:
            self.availability.setText("暂无设备，可先下单，稍后在队列添加。")
        elif not filled:
            self.availability.setText(f"已登记 {len(self.devices)} 台设备，选盘后检查匹配情况")
        elif not candidates:
            self.availability.setText("可先下单，派发前请刷新并核对设备。")
        else:
            self.availability.setText(f"{len(candidates)} / {len(rows)} 盘当前有匹配设备")
        self.defer_save()

    def fields(self):
        name = self.name.text().strip()
        if not name and self.cart:
            name = next(iter(self.cart.values())).plate["name"][:180]
        return dict(
            owner=self.owner.text().strip() or "本机",
            order_name=name,
            project_id=self.project.currentData() or "",
            note=self.note.text().strip(),
            due=self.due.text().strip(),
            hold=self.hold.isChecked(),
        )

    def submit(self, *, on_done=None, on_error=None):
        if not self.cart or self.runner.active or self.session.exclusive:
            return
        fields = self.fields()
        opts = self.settings()
        items = [(pid, row.step.count.value(), self.allocation(row), opts) for pid, row in self.cart.items()]
        count = sum(n for _, n, _, _ in items)
        self.receipt.hide()
        self.working(True, "正在核对原始切片…")
        self.save_draft()

        def done(keys):
            self.last_keys = keys
            self.working(False)
            self.reset()
            self.save_draft()
            state = "已暂缓" if fields["hold"] else "已入队"
            suffix = "，等待派单" if self.queue_available() else "，启用「队列管理」后可派发"
            self.feedback(f"{len(keys)} 盘、{count} 份{state}" + suffix, jump=True)
            self.session.changed(self)
            if on_done:
                on_done(keys)

        def failed(error):
            self.failed(error)
            if on_error:
                on_error(error)

        return self.runner.start("submit", lambda: submit_order(self.farm, items, fields), done, failed)

    def working(self, busy, text=""):
        for control in (self.sidebar, self.sheet, self.history, self.queue_btn):
            control.setEnabled(not busy)
        self.state.setText(text)
        self.state.setVisible(busy or self.width() > 840)

    def failed(self, exc):
        self.working(False)
        self.recalculate()
        self.feedback("操作未完成，" + safe_text(exc), error=True)

    def feedback(self, text, *, error=False, jump=False):
        self.message.setText(text if len(text) <= 124 else text[:123] + "…")
        self.message.setToolTip(text)
        self.message.setStyleSheet("color:#ffbd8a;" if error else "color:#aec0dd;")
        self.receipt.setStyleSheet(
            "QFrame#receipt{background:#3a281e;border:1px solid #6a4d30;}" if error else ""
        )
        self.showing_receipt = jump
        self.jump.setVisible(jump and self.queue_available())
        self.receipt.show()

    def defer_save(self, *_):
        if not self.restoring and not self.closed:
            self.save_timer.start(420)

    def save_draft(self):
        self.save_timer.stop()
        if self.restoring or self.closed:
            return
        try:
            if not self.cart:
                self.draft.unlink(missing_ok=True)
                return
            data = dict(
                version=1,
                fields=self.fields(),
                settings=self.settings(),
                target=self.target.currentData(),
                cart=[
                    (pid, row.step.count.value(), row.target.currentData()) for pid, row in self.cart.items()
                ],
            )
            encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            save = QSaveFile(str(self.draft))
            if not save.open(QIODevice.WriteOnly) or save.write(encoded) != len(encoded) or not save.commit():
                raise OSError
        except (OSError, ValueError):
            self.feedback("草稿无法保存，请检查数据目录和磁盘空间。", error=True)

    def restore_draft(self):
        if not self.draft.exists():
            return
        try:
            if self.draft.stat().st_size > 2_000_000:
                raise ValueError
            data = json.loads(self.draft.read_bytes())
            if data["version"] != 1:
                raise ValueError
            saved = data["fields"]
            pid = saved.get("project_id", "")
            if pid and self.project.findData(pid) < 0:
                self.project.addItem("项目已移除，请重选", pid)
            choose(self.project, pid)
            opts = options(data["settings"])
            counts = {pid: n for pid, n, _ in data["cart"]}
            scopes = {pid: k for pid, _, k in data["cart"]}
            if any(type(n) is not int or not 1 <= n <= 9999 for n in counts.values()):
                raise ValueError
            if any(
                not isinstance(k, str) or (k != "-" and k and not k.startswith(("d:", "g:")))
                for k in [data["target"], *scopes.values()]
            ):
                raise ValueError
            if not set(counts) <= {p["id"] for p in self.plates}:
                raise ValueError
            for field, control in [
                ("order_name", self.name),
                ("owner", self.owner),
                ("due", self.due),
                ("note", self.note),
            ]:
                control.setText(saved[field])
            self.note.setVisible(bool(saved["note"]) or self.height() >= 555 or self.advanced.isChecked())
            self.level.setChecked(opts["bed_leveling"])
            self.flow.setChecked(opts["flow_cali"])
            self.lapse.setChecked(opts["timelapse"])
            self.hold.setChecked(saved["hold"])
            choose(self.source, opts["source"])
            if self.hold.isChecked() or self.lapse.isChecked() or opts["source"] != "auto":
                self.advanced.setChecked(True)
                self.more()
            if self.target.findData(data["target"]) < 0:
                self.target.addItem("目标已移除，请重选", data["target"])
            choose(self.target, data["target"])
            self.add_ids(list(counts), counts=counts, targets_by_id=scopes)
            self.feedback("已恢复上次的本机草稿，请核对后提交。")
        except (ValueError, TypeError, KeyError, OSError, AttributeError, OverflowError):
            self.reset()
            self.feedback("上次草稿异常或切片已移除，请重新选盘。", error=True)

    def can_close(self):
        return not self.runner.active

    def end_session(self):
        if self.closed:
            return
        self.save_draft()
        self.closed = True
        self.session.release(self.context)

    def closeEvent(self, event):
        if not self.can_close():
            event.ignore()
            return
        self.end_session()
        event.accept()

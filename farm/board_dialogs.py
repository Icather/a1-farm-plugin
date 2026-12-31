"""Human edits use the same revision and event ledger as AI edits."""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4
import sqlite3

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QFormLayout,
    QHBoxLayout, QLineEdit, QPlainTextEdit, QScrollArea, QSpinBox, QTabWidget, QWidget, QVBoxLayout)
from .board_widgets import CSS, block, button, label, layout, describe, stamp, flat
from .board_store import STAGES, BoardError, bucket
from .board_api import DEVELOPER_GUIDE, LAN_AUTHORITY, LAN_CONNECTIONS, LAN_PATH, LAN_SAFETY, guide


def line(value="", placeholder="", cap=500):
    w = QLineEdit()
    w.setMaxLength(cap)
    w.setClearButtonEnabled(True)
    w.setText(flat(value))
    w.setPlaceholderText(placeholder)
    w.setMinimumWidth(60)
    return w


def count(n, maxn=9999, minimum=1):
    w = QSpinBox()
    w.setRange(minimum, maxn)
    w.setValue(n)
    w.setSuffix("  盘")
    w.setFixedWidth(106)
    return w


def field(lay, title, value="", hint="", cap=500):
    row = block(lay)
    label(row, title, "hint").setFixedWidth(72)
    edit = line(value, hint, cap)
    edit.setAccessibleName(title)
    row.addWidget(edit, 1)
    return edit


def choice(pairs, current=None):
    w = QComboBox()
    for k, caption in pairs:
        w.addItem(caption, k)
    if current is not None:
        w.setCurrentIndex(max(0, w.findData(current)))
    w.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    w.setMinimumContentsLength(4)
    return w


def history_text(entries):
    return "\n\n".join(
        f'{stamp(e["at"],True)}   ·   {e["actor"]}    {e["project"]}\n' +
        ((e["title"] + "   /   ") if e["title"] else "") + e["text"] +
        (("\n下一步    " + e["next_step"]) if e["next_step"] else "") for e in entries
    ) or "还没有交接记录。添加任务或记录进展后会出现在这里。"


def reader(lay, value):
    area = QPlainTextEdit()
    area.setReadOnly(True)
    area.setPlainText(value)
    area.setMinimumHeight(120)
    lay.addWidget(area, 1)
    return area


def direct_tab(tabs):
    """Static, opt-in help. Never resolve a device or open a URL on behalf of a task."""
    scroll = QScrollArea()
    scroll.setObjectName("bScroll")
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    tabs.addTab(scroll, "AI 直打准备")
    body = QWidget()
    body.setObjectName("canvas")
    scroll.setWidget(body)
    content = layout(body, False, (15, 13, 15, 14), 10)
    main = block(content, False, "cardBox", (14, 12, 14, 13), 7)
    title = block(main)
    label(title, "A1  ·  开发者模式", "bh", 1)
    def official_help():
        if not QDesktopServices.openUrl(QUrl(DEVELOPER_GUIDE)):
            fallback.show()
    button(title, "拓竹官方图解 ↗", official_help, "bLink", "在浏览器打开拓竹官方 A 系列指南")
    fallback = label(main, DEVELOPER_GUIDE, "hint", wrap=True)
    fallback.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
    fallback.hide()
    label(main, "让 AI 通过局域网直打时才需核对。登记计划或用 Bambu Studio 打印可跳过。", "info", wrap=True)
    label(main, LAN_PATH, wrap=True)
    label(main, LAN_SAFETY, "warn", wrap=True)
    label(content, "已开启，仍然连不上？", "bh")
    label(content, LAN_CONNECTIONS, wrap=True)
    label(content, LAN_AUTHORITY + "若已尝试发送，先核对机身任务，避免重复打印。", "hint", wrap=True)
    content.addStretch()


class Editor(QDialog):
    def __init__(self, page, title, width=626):
        super().__init__(page)
        self.page = page
        self.setObjectName("boardDialog")
        self.setWindowTitle(title)
        self.setStyleSheet(CSS)
        self.setWindowModality(Qt.WindowModal)
        self.setMinimumWidth(min(width, 520))
        self.root = layout(self, False, (20, 16, 20, 17), 11)
        self.head = label(self.root, title, "bh", wrap=True)
        self.msg = label(self.root, "", "warn", wrap=True)
        self.msg.hide()
        self.result_id = ""
        self.resize(width, 220)

    def footer(self, text="保存"):
        row = block(self.root)
        self.desc = label(row, "只更新看板，不会操作打印机", "hint", 1)
        button(row, "关闭" if not text else "取消", self.reject)
        if text:
            self.commit_btn = button(row, text, self.commit, "bAction")

    def submit(self, action, data):
        try:
            result = self.page.store.write(action, dict(data, request_id=uuid4().hex), who="人工")
        except BoardError as e:
            self.msg.setText(str(e) + ("。本窗口尚未保存，请关闭后重新打开。" if e.code == "revision_conflict" else ""))
            self.msg.show()
            return
        except (sqlite3.Error, OSError, ValueError) as e:
            self.msg.setText(str(e)[:170] if isinstance(e, ValueError) else "本机库暂时无法写入，内容已保留。")
            self.msg.show()
            return
        self.result_id = result["id"]
        self.page.changed()
        self.accept()


class ProjectEditor(Editor):
    def __init__(self, page, data=None):
        super().__init__(page, "编辑项目" if data else "新建项目")
        self.data = data or {}
        self.name = field(self.root, "项目名称", self.data.get("name"), "例如 旋转靶", 60)
        self.goal = field(self.root, "项目目标", self.data.get("goal"), "需要交付什么", 1000)
        self.step = field(self.root, "下一步", self.data.get("next_step"), "留给下一个会话的具体事项")
        self.footer()

    def commit(self):
        data = dict(name=self.name.text(), goal=self.goal.text(), next_step=self.step.text())
        if self.data:
            data.update(project_id=self.data["id"], revision=self.data["revision"])
        self.submit("project", data)


class TaskEditor(Editor):
    def __init__(self, page, projects, project_id="", card=None, payload=None, *, source_stage=None):
        super().__init__(page, "任务详情" if card else "添加任务", 690)
        self.card = card or {}
        self.payload = payload or {}
        self.resize(690, 515 if card else 490)
        if card:
            self.head.setText(card["title"])
            label(self.root, card["project"] + "   ·   " + describe(card["counts"]), "info", wrap=True)
            self.tabs = QTabWidget()
            self.root.addWidget(self.tabs, 1)
            self.build_status(self.tab("记录进度"), source_stage)
            form = self.tab("任务资料")
        else:
            form = self.root
        self.build_form(form, projects, project_id)
        if card:
            history = self.tab("变更记录")
            reader(history, history_text(card["history"]))
            guide_lay = self.tab("操作提示")
            info = guide(card)
            notes = [v for v in (card["next_step"], card["meta"].get("note")) if v]
            reader(guide_lay, "\n\n".join([info["scope"], *(["交接记录", *notes] if notes else []), *info["steps"]]))
            if info["has_direct_guide"]:
                direct_tab(self.tabs)
            self.tabs.currentChanged.connect(self.tab_changed)
        self.footer("保存进度" if card else "添加到看板")
        if card:
            self.tab_changed(0)

    def tab(self, title):
        w = QWidget()
        self.tabs.addTab(w, title)
        return layout(w, False, (13,12,13,12), 9)

    def tab_changed(self, i):
        self.commit_btn.setVisible(i < 2)
        self.commit_btn.setText("保存修改")
        self.msg.hide()

    def build_form(self, form, projects, pid):
        c = self.card
        meta = c.get("meta", {})
        f = meta.get("file", {})
        row = block(form)
        label(row, "项目", "hint").setFixedWidth(72)
        self.project = choice([(p["id"], p["name"]) for p in projects], c.get("project_id", pid))
        self.project.setAccessibleName("所属项目")
        row.addWidget(self.project, 1)
        label(row, "总盘数", "hint")
        self.qty = count(c.get("total", 1))
        row.addWidget(self.qty)
        self.stage = choice([(k, STAGES[k]) for k in ("plan", "ready", "hold")],
                            next((k for k in ("ready","plan","hold") if c.get("counts",{}).get(k)), "plan"))
        self.stage.setToolTip("调整总数时，增减的份数放在这个阶段" if c else "任务所处阶段")
        self.stage.setMinimumWidth(104)
        if c:
            label(row, "调整到", "hint")
        row.addWidget(self.stage)
        path = str(self.payload.get("path") or f.get("path") or "")
        name = c.get("title", Path(path).stem.removesuffix(".gcode") if path else "")
        self.title = field(form, "任务名称", name, "每盘包含哪些零件", 180)
        row = block(form)
        label(row, "版本", "hint").setFixedWidth(72)
        self.version = line(meta.get("version"), "例如 R11C", 64)
        row.addWidget(self.version, 1)
        label(row, "材料", "hint")
        self.material = line(meta.get("material"), "材料和颜色", 100)
        row.addWidget(self.material, 1)
        row = block(form)
        label(row, "关联文件", "hint").setFixedWidth(72)
        self.file = line(path, "计划阶段可留空", 1500)
        self.file.setToolTip(path)
        row.addWidget(self.file, 1)
        browse = button(row, "选择", self.select_path)
        if c and path:
            button(row, "复制路径", lambda: QApplication.clipboard().setText(self.file.text()), "bLink")
        self.plate = count(int(self.payload.get("plate") or f.get("plate") or 0), minimum=0)
        self.plate.setPrefix("第 ")
        self.plate.setSpecialValueText("自动识别")
        self.plate.setToolTip("多盘工程请填写需要的盘号")
        row.addWidget(self.plate)
        if c and (meta.get("file_locked") or c.get("runs")):
            self.file.setReadOnly(True)
            self.plate.setEnabled(False)
            browse.setEnabled(False)
        if not c:
            self.progress = field(form,"当前进度",hint="例如 已完成建模，等待切片",cap=800)
            self.step = field(form, "下一步", hint="下一个会话需要接着做什么")
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText("项目要求、已有件、版本取舍、设备限制或现场注意事项")
        self.note.setPlainText(meta.get("note",""))
        self.note.setMinimumHeight(56)
        row = block(form, stretch=1)
        label(row, "备注", "hint").setFixedWidth(72)
        row.addWidget(self.note, 1)
        if c:
            part = [meta.get("order_name") or "看板任务"]
            if f.get("toolpath"):
                part.append("刀路 " + f["toolpath"][:14])
            part.append("任务 " + c["id"][:10])
            label(form,"    ·    ".join(part),"hint",wrap=True)

    def select_path(self):
        file, _ = QFileDialog.getOpenFileName(self, "关联现有文件", "",
                       "打印与工程文件 (*.3mf *.gcode *.stl *.step *.stp *.sldprt *.sldasm)")
        if file:
            self.file.setText(file)
            if not self.title.text().strip():
                self.title.setText(Path(file).stem.removesuffix(".gcode"))
            self.plate.setValue(0)

    def build_status(self, lay, source_stage):
        c = self.card
        self.counts = c["counts"]
        label(lay, c["progress"] or "尚未记录进度", "hint", wrap=True).setMaximumHeight(50)
        for r in [r for r in c["runs"] if r["bucket"]=="printing"][:3]:
            state = (f'{r["layer"]} / {r["layers"]} 层' if r.get("fresh") and r["layer"]>=0 else "进度待核")
            label(lay, f'{r["device"]}   ·   {state}   ·   ' +
                  ("盘内刀路一致" if r["matched"]=="toolpath" else "切片包及盘号一致"), "info")
        row = block(lay)
        source_stage = source_stage if self.counts.get(source_stage, 0) > 0 else bucket(self.counts)
        self.src = choice([(k,f"{STAGES[k]} · {v} 盘") for k,v in self.counts.items() if v], source_stage)
        self.src.setAccessibleName("原阶段")
        row.addWidget(self.src, 1)
        label(row, "→", "hint")
        self.dst = choice([("", "只记进度"), *STAGES.items()])
        self.dst.setAccessibleName("新阶段")
        row.addWidget(self.dst, 1)
        self.amount = count(1)
        self.amount.setEnabled(False)
        row.addWidget(self.amount)
        self.run = QComboBox()
        self.run.setAccessibleName("要调整的实打记录")
        lay.addWidget(self.run)
        self.src.currentIndexChanged.connect(self.update_amount)
        self.dst.currentIndexChanged.connect(self.update_amount)
        self.amount.valueChanged.connect(self.pick_run)
        self.update_amount()
        self.progress = QPlainTextEdit()
        self.progress.setPlaceholderText("发生了什么？如已验收，请写明实际收件和检查结果。")
        self.progress.setMinimumHeight(56)
        self.progress.setAccessibleName("进展记录")
        lay.addWidget(self.progress, 1)
        self.step = field(lay, "下一步", c["next_step"], "接下来需要做什么")
        label(lay, "实打完成后先进入待验收，实际合格再标为已完成。", "hint")

    def update_amount(self):
        self.amount.setMaximum(self.counts[self.src.currentData()])
        self.amount.setEnabled(bool(self.dst.currentData()))
        self.pick_run()

    def pick_run(self):
        active = [r for r in self.card["runs"] if r["bucket"]=="printing"]
        show = self.src.currentData()=="printing" and bool(self.dst.currentData()) and active and (
            self.counts["printing"] > self.amount.value())
        self.run.setVisible(bool(show))
        self.run.clear()
        self.run.addItem("选择本次调整的实打记录", "")
        for r in active:
            self.run.addItem(r["device"] + "   " + stamp(r["started"], True) + "   " + r["key"][:7], r["key"])

    def commit(self):
        c = self.card
        if c and self.tabs.currentIndex() > 1:
            return
        data = dict(project_id=self.project.currentData(), title=self.title.text(), version=self.version.text(),
                    material=self.material.text(), note=self.note.toPlainText())
        meta = c.get("meta", {})
        f = meta.get("file", {})
        if c:
            data = {k: v for k,v in data.items() if v != c.get(k, meta.get(k, ""))}
        if self.file.text() != f.get("path","") or self.plate.value() != f.get("plate",0):
            data.update(path=self.file.text(), plate=self.plate.value())
        if not c:
            data.update(quantity=self.qty.value(), progress=self.progress.text(),
                        next_step=self.step.text(), stage=self.stage.currentData())
            self.submit("add", data)
            return
        move = bool(self.dst.currentData())
        if self.qty.value() != c["total"]:
            data["total_quantity" if move else "quantity"] = self.qty.value()
            data["adjust_stage"] = self.stage.currentData()
        if move and data:
            data["edit_details"] = True
        if info := self.progress.toPlainText().strip():
            data["progress"] = info
        if self.step.text() != c["next_step"]:
            data["next_step"] = self.step.text()
        if move:
            data.update(from_stage=self.src.currentData(), to_stage=self.dst.currentData(), quantity=self.amount.value())
            if not self.run.isHidden() and self.run.currentData():
                data["run_key"] = self.run.currentData()
        if not data:
            self.msg.setText("请先填写进度、修改任务资料或选择新阶段。")
            self.msg.show()
            return
        data.update(task_id=c["id"], revision=c["revision"])
        self.submit("move" if move else "update", data)


class Activity(Editor):
    def __init__(self, page, pid="", tips=False):
        super().__init__(page, "操作提示" if tips else "项目交接记录", 670)
        self.resize(670, 495)
        if tips:
            text = guide()
            self.tabs = QTabWidget()
            self.root.addWidget(self.tabs, 1)
            basic = QWidget()
            self.tabs.addTab(basic, "常规流程")
            reader(layout(basic, margins=(12, 12, 12, 12)), text["scope"] + "\n\n" + "\n\n".join(
                f"{i}. {s}" for i,s in enumerate(text["steps"],1)) +
                "\n\n跨会话接手\n" + text["workflow"] + "\n" + text["write_rule"])
            direct_tab(self.tabs)
        else:
            self.pid = pid
            self.actor = choice([("","全部来源"),("AI","AI 记录"),("人工","人工记录"),
                                 ("本机记录","本机采集"),("旧队列","旧队列")])
            self.root.addWidget(self.actor)
            self.area = reader(self.root, "")
            self.actor.currentIndexChanged.connect(self.load)
            self.load()
        self.footer("")

    def load(self):
        rows = self.page.store.history(self.pid, actor=self.actor.currentData(), limit=150)
        self.area.setPlainText(history_text(rows))

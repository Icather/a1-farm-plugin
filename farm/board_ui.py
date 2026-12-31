"""One workspace for planning, verified counts and human/AI handoffs."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QFrame, QWidget, QScrollArea, QStackedWidget,
                               QHBoxLayout, QVBoxLayout, QSizePolicy, QComboBox)
from .board_store import Ledger, STAGES, CORE, BoardError, totals, bucket
from .board_api import find
from .board_sync import sync
from .board_widgets import CSS, DOTS, block, label, button, layout, Handoff, Metric, TaskRow, describe, stamp
from .board_dialogs import ProjectEditor, TaskEditor, Activity, choice, line

SORT = ["printing", "review", "ready", "plan", "hold", "done", "archived"]


class Board(QWidget):
    def __init__(self, context):
        super().__init__()
        self.context = context
        self.store = Ledger(context.data_dir)
        self.setObjectName("projectBoard")
        self.setStyleSheet(CSS)
        self.setWindowTitle("打印看板")
        self.setMinimumWidth(594)
        self.dialog = None
        self.stage = "open"
        self.active_project = ""
        self.last = {"at": 0, "warnings": []}
        self.running = False
        self.collapsed = set()
        self._snap = {}
        self._rendered = None
        self._build()
        self.timer = QTimer(self)
        self.timer.setInterval(12000)
        self.timer.timeout.connect(self.on_tick)
        self.timer.start()
        self.writes = QTimer(self)
        self.writes.setInterval(1350)
        self.writes.timeout.connect(self.detect_updates)
        self.writes.start()
        self.sync_now()

    def _build(self):
        self.body = body = layout(self, False, (18,12,18,12), 10)
        top = block(body, gap=6)
        label(top, "打印看板", "bt")
        self.time = label(top, "", "hint", 1)
        self.time.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        button(top, "刷新", self.sync_now, "bLink", "仅同步本机记录")
        button(top, "操作提示", lambda: self.present(Activity(self, tips=True)), "bLink")
        button(top, "＋ 新建项目", self.create_project)
        button(top, "＋ 添加任务", self.add, "bAction")

        self.scope = block(body, gap=8)
        self.projects = choice([("", "全部项目")])
        self.projects.setMinimumWidth(128)
        self.projects.setMaximumWidth(320)
        self.projects.setAccessibleName("按项目查看")
        self.scope.addWidget(self.projects, 3)
        self.edit_proj = button(self.scope, "项目资料", self.edit_project, "bLink")
        self.search = line("", "搜索任务、材料、进展或设备", 140)
        self.search.setAccessibleName("搜索打印任务")
        self.scope.addWidget(self.search, 4)
        self.more = choice([("", "当前任务"), ("hold", "暂缓"), ("archived", "归档"), ("all", "全部历史")])
        self.more.setMinimumWidth(121)
        self.more.setToolTip("默认只列计划中、待打印、打印中与待验收")
        self.scope.addWidget(self.more)
        self.scope.parentWidget().setObjectName("boardScope")
        self.project_goal = label(body, "", "hint", wrap=True)
        self.project_goal.hide()
        stats = block(body, gap=7)
        self.metrics = {}
        for k, name in (("open","未完成"), *((k,STAGES[k]) for k in CORE)):
            w = Metric(k, name)
            w.clicked.connect(lambda _checked=False,k=k: self.set_stage(k))
            w.setToolTip("计划中、待打印、打印中和待验收合计" if k=="open" else "查看" + name + "的盘")
            stats.addWidget(w, 1)
            self.metrics[k] = w
        self.handoff = Handoff()
        self.handoff.clicked.connect(lambda: self.present(Activity(self, self.active_project)))
        body.addWidget(self.handoff)
        self.notice = label(body, "", "warn")
        self.notice.hide()
        self.scroll = QScrollArea()
        self.scroll.setObjectName("bScroll")
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setMinimumHeight(104)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body.addWidget(self.scroll, 1)
        self.search.textChanged.connect(self.filter_changed)
        self.projects.currentIndexChanged.connect(self.project_changed)
        self.more.currentIndexChanged.connect(lambda: self.set_stage(self.more.currentData() or "open"))
        self.foot = label(body, "", "hint")
        self.foot.setMaximumHeight(20)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, "metrics"):
            return
        compact = self.height() < 560
        m = 10 if self.width() < 820 or compact else 18
        self.body.setContentsMargins(m, 7 if compact else 13, m, 6 if compact else 11)
        self.body.setSpacing(6 if compact else 10)
        self.foot.setVisible(not compact)
        self.time.setVisible(self.width() >= 748)
        self.edit_proj.setVisible(bool(self.active_project) and self.width() >= 700)
        self.project_goal.setVisible(bool(self.project_goal.text()) and not compact)

    def present(self, dlg, changed=None):
        if self.dialog is not None:
            self.dialog.raise_()
            self.dialog.activateWindow()
            dlg.deleteLater()
            return
        self.dialog = dlg
        def done(ok):
            self.dialog = None
            if ok and changed:
                changed(dlg.result_id)
            self.refresh()
            dlg.deleteLater()
        dlg.finished.connect(done)
        dlg.open()

    def create_project(self):
        self.present(ProjectEditor(self), self.choose_project)

    def edit_project(self, pid=None):
        target = pid or self.active_project
        item = next((p for p in self._snap["projects"] if p["id"] == target), None)
        if item:
            self.present(ProjectEditor(self, item), self.choose_project)

    def choose_project(self, pid):
        self.active_project = pid
        self.search.clear()
        self.set_stage("open")

    def add(self, payload=None):
        if not self._snap.get("projects"):
            def first(pid):
                self.choose_project(pid)
                QTimer.singleShot(0, self, lambda: self.add(payload))
            self.present(ProjectEditor(self), first)
            return
        self.present(TaskEditor(self, self._snap["projects"], self.active_project, payload=payload),
                     self.after_edit)

    def after_edit(self, tid):
        c = self.store.detail(tid)
        if self.active_project:
            self.active_project = c["project_id"]
        self.collapsed.discard(c["project_id"])
        self.search.clear()
        if self.stage not in c["counts"] or not c["counts"].get(self.stage):
            self.set_stage(c["stage"] if c["stage"] in ("hold","archived","done") else "open")

    def open_task(self, tid):
        try:
            c = self.store.detail(tid)
            self.present(TaskEditor(self, self._snap["projects"], card=c, source_stage=self.stage),
                         self.after_edit)
        except (sqlite3.Error, ValueError, OSError):
            self.show_notice(["读取任务失败，请刷新"])

    def set_stage(self, key):
        self.stage = key
        self.more.blockSignals(True)
        self.more.setCurrentIndex(max(0, self.more.findData(key)))
        self.more.blockSignals(False)
        self.collapsed.clear()
        self.refresh(reset=True)

    def project_changed(self):
        self.choose_project(self.projects.currentData() or "")

    def filter_changed(self):
        self.collapsed.clear()
        self.refresh(reset=True)

    def detect_updates(self):
        if not self.isVisible() or not self._snap:
            return
        try:
            with self.store.db() as db:
                last = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            if last != self._snap.get("cursor"):
                self.refresh()
        except sqlite3.Error:
            pass

    def on_tick(self):
        if self.isVisible() and time.time() - self.last["at"] > 9:
            self.sync_now()

    def sync_info(self):
        return self.last

    def sync_now(self):
        if self.running:
            return self.last
        self.running = True
        try:
            self.last = sync(self.store, self.context.profiles())
            self.refresh()
        except (sqlite3.Error, ValueError, OSError, TypeError, KeyError):
            self.last = {"at": self.last["at"], "warnings": ["本机采集或旧库暂时不可用，已保留上次的数量"]}
            self.refresh()
        finally:
            self.running = False
        return self.last

    def show_notice(self, notes):
        self.notice.setVisible(bool(notes))
        self.notice.setText((" · ".join(notes))[:68])
        self.notice.setToolTip("\n".join(notes))

    def changed(self):
        self.refresh()

    def on_activate(self, action="open", payload=None):
        if time.time() - self.last["at"] > 6:
            self.sync_now()
        else:
            self.refresh()
        if action == "prediction" and payload:
            self.add(payload)
        elif action == "history":
            self.present(Activity(self,self.active_project))
        elif action == "new":
            self.add()

    def can_close(self):
        return self.dialog is None and not self.running

    def closeEvent(self, event):
        if not self.can_close():
            event.ignore()
            return
        self.timer.stop()
        self.writes.stop()
        super().closeEvent(event)

    def refresh(self, reset=False):
        try:
            snap = self.store.snapshot()
        except sqlite3.Error:
            self.show_notice(["看板正在写入，稍后刷新"])
            return
        self._snap = snap
        projects = snap["projects"]
        projects.sort(key=lambda p:(-p["counts"]["printing"],-p["counts"]["ready"],-p["counts"]["plan"],p["name"]))
        if self.active_project and not any(p["id"]==self.active_project for p in projects):
            self.active_project = ""
        pairs = [("", "全部项目")] + [(p["id"],p["name"]) for p in projects]
        current = [(self.projects.itemData(i), self.projects.itemText(i)) for i in range(self.projects.count())]
        if current != pairs:
            self.projects.blockSignals(True)
            self.projects.clear()
            for k, caption in pairs:
                self.projects.addItem(caption, k)
            self.projects.blockSignals(False)
        self.projects.blockSignals(True)
        self.projects.setCurrentIndex(max(0, self.projects.findData(self.active_project)))
        self.projects.blockSignals(False)
        self.edit_proj.setVisible(bool(self.active_project) and self.width()>=700)
        scopes = [p for p in projects if not self.active_project or p["id"] == self.active_project]
        goal = scopes[0]["goal"] if self.active_project and scopes else ""
        self.project_goal.setText(goal)
        self.project_goal.setMaximumHeight(38)
        self.project_goal.setToolTip(goal)
        self.project_goal.setVisible(bool(goal) and self.height()>=560)
        self.time.setText("  本机记录 " + stamp(self.last["at"]))
        self.show_notice(self.last["warnings"])
        q = self.search.text().strip()
        found = find(snap,self.active_project,"all",q)
        counts = totals(found)
        counts["open"] = sum(counts[k] for k in ("plan","ready","printing","review"))
        for key,w in self.metrics.items():
            w.count(counts[key])
            w.setChecked(self.stage==key)
        self.more.setItemText(1, "已暂缓  " + str(counts["hold"]))
        self.more.setItemText(2, "已归档  " + str(counts["archived"]))
        self.more.setItemText(0, "当前任务")
        rows = [c for c in found if (self.stage=="all" or (
            self.stage=="open" and any(c["counts"][s] for s in ("plan","ready","printing","review"))) or
            (self.stage in STAGES and c["counts"][self.stage]))]
        readings = self.store.history(self.active_project,limit=1,actor="AI")
        if readings:
            e = readings[0]
            self.handoff.title = e["project"] + "   /   " + e["text"]
            self.handoff.note = ("下一步    " + e["next_step"]) if e["next_step"] else e["title"] or "查看项目交接记录"
            self.handoff.time = stamp(e["at"])
        else:
            self.handoff.title = "AI 交接记录"
            self.handoff.note = ((scopes[0]["next_step"] if self.active_project else "") or
                                 "AI 更新项目或任务后，最新进展和下一步会显示在这里。")
            self.handoff.time = ""
        self.handoff.setToolTip(self.handoff.title + "\n" + self.handoff.note)
        self.handoff.update()
        self.foot.setText(f"{len(rows)} 项任务    ·    数量按盘统计    ·    在打数据来自本机采集，结束后需验收")
        if hasattr(self.context,"badge"):
            self.context.badge(snap["counts"]["review"])
        render_key = (self.active_project, self.stage, q, frozenset(self.collapsed), snap["cursor"],
                      tuple((c["id"],tuple((r["key"],r["fresh"],r["layer"],r["percent"]) for r in c["runs"])) for c in rows))
        if not reset and self._rendered == render_key:
            return
        self._rendered = render_key
        self.draw_rows(scopes, rows, reset)


    def draw_rows(self, scopes, rows, reset):
        pos = self.scroll.verticalScrollBar().value()
        previous = self.scroll.takeWidget()
        if previous:
            previous.deleteLater()
        panel = QWidget()
        panel.setObjectName("canvas")
        stack = layout(panel,False,(0,0,4,0),10)
        projects = 0
        for i,p in enumerate(scopes):
            pid = p["id"]
            items = [c for c in rows if c["project_id"]==pid]
            if not items:
                continue
            projects += 1
            folded = pid in self.collapsed
            group = block(stack,False,"cardBox", (1,1,1,2), 0)
            heading = block(group, True, margins=(10,4,9,3), gap=6)
            caption = ("›  " if folded else "⌄  ") + p["name"]
            pick = button(heading, caption[:30], lambda x=pid: self.fold(x),"bLink",p["name"])
            pick.setStyleSheet("QPushButton {font-size:15px; font-weight:600; color:"+DOTS[i%len(DOTS)]+";}")
            pick.setMaximumWidth(255)
            tx = totals(items)
            shown = [self.stage] if self.stage in STAGES else list(STAGES)
            brief = "    ".join(f"{STAGES[k]} {tx[k]} 盘" for k in shown if tx[k])
            label(heading,brief,"hint",1).setToolTip(brief)
            button(heading,"项目资料" if self.active_project else "查看项目",
                   lambda x=pid:self.edit_project(x) if self.active_project else self.choose_project(x),"bLink")
            if folded:
                continue
            line = QFrame()
            line.setObjectName("cut")
            line.setFixedHeight(1)
            group.addWidget(line)
            items.sort(key=lambda c:(SORT.index(bucket(c["counts"])),c["title"].lower()))
            for j,card in enumerate(items):
                row = TaskRow(card,self.stage,not j)
                row.clicked.connect(lambda _=False,tid=card["id"]:self.open_task(tid))
                group.addWidget(row)
        if not projects:
            empty = block(stack, False, "cardBox", (24,20,24,20),7)
            if not scopes:
                title, reason = "还没有打印项目", "先创建一个项目，再添加计划。没有切片的任务也可以记录。"
            elif self.search.text().strip():
                title, reason = "没有匹配任务", "试试缩短关键词或切换任务阶段。"
            else:
                title, reason = "这个阶段暂无任务", "点击其他阶段查看进度，或先添加一项计划。"
                if self.stage == "open" and any(p["counts"]["hold"] for p in scopes):
                    reason = "还有暂缓任务，可从右上角切换到已暂缓。"
                    button(empty, "查看暂缓任务", lambda:self.set_stage("hold"), "bLink")
            label(empty,title,"bh",wrap=True)
            label(empty,reason,"hint",wrap=True)
        stack.addStretch(1)
        self.scroll.setWidget(panel)
        self.scroll.verticalScrollBar().setValue(0 if reset else pos)

    def fold(self, pid):
        self.collapsed.symmetric_difference_update({pid})
        self.refresh()

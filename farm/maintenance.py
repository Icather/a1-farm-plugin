"""Local settings, alerts, operation history, backup and optional members."""

from __future__ import annotations

import csv
import datetime
import os
import subprocess
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog,
    QGridLayout,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QTabWidget,
    QWidget,
)
from . import VERSION
from .backup import backup, restore
from .matching import STATES
from .store import LIMITS
from .widgets import box, button, card, cell, check, confirm, label, line, notice, spin, stamp, table


def voice(paused, finished):
    """Use the installed Windows voice. No files, service or user-supplied string."""
    if os.name != "nt":
        return
    parts = []
    if paused:
        parts.append(f"有{int(paused)}台打印机暂停或出现异常。")
    if finished:
        parts.append(f"有{int(finished)}台打印机已结束，请取件。")
    if not parts:
        return
    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = (
        "Add-Type -AssemblyName System.Speech; "
        "$v=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "try { $v.Speak('" + "".join(parts) + "') } finally { $v.Dispose() }"
    )
    subprocess.run(
        [str(ps), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", command],
        timeout=25,
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class Alerts:
    def __init__(self):
        self.previous = {}
        self.pending = {}
        self.last = 0

    def feed(self, devices, active, now):
        live = set()
        for d in devices:
            key = d["id"]
            if not d.get("fresh"):
                continue
            live.add(key)
            state = "failed" if d.get("errors") else d["state"]
            if state not in ("paused", "failed", "finished") or d.get("clear"):
                self.pending.pop(key, None)
            elif self.previous.get(key) != state:
                self.pending[key] = state
            self.previous[key] = state
        if not active or now - self.last < 300:
            return None
        events = [s for k, s in self.pending.items() if k in live]
        if not events:
            return None
        self.pending.clear()
        self.last = now
        ended = events.count("finished")
        return len(events) - ended, ended


class Maintenance(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win, self.farm = win, win.farm
        b = box(self, gap=12)
        bar = line(b)
        label(bar, "调度与维护", "title")
        label(bar, f"打印农场   v{VERSION}   ·   插件接口 v2", "muted", 1)
        button(bar, "局域网共享", win.show_shared, "primary")
        self.tabs = QTabWidget()
        b.addWidget(self.tabs, 1)
        for name, fn in (
            ("调度设置", self.settings),
            ("派单记录", self.runs),
            ("操作日志", self.log),
            ("备份与恢复", self.files),
            ("使用说明", self.guide),
        ):
            page = QWidget()
            self.tabs.addTab(page, name)
            fn(box(page, margin=12, gap=11))
        self.tabs.currentChanged.connect(self.reload)

    @staticmethod
    def scrollable(layout):
        # Keep the action row accessible when the viewport is shorter than the form.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        body = box(content, gap=11)
        scroll.setWidget(content)
        content.setAutoFillBackground(False)
        layout.addWidget(scroll, 1)
        return body

    def settings(self, outer):
        b = self.scrollable(outer)
        self.inputs = {}
        current = self.farm.store.settings()
        panel = card(b, margin=17, gap=12)
        label(panel, "加热与传输", "key")
        grid = QGridLayout()
        grid.setHorizontalSpacing(22)
        grid.setVerticalSpacing(13)
        panel.addLayout(grid)
        from PySide6.QtWidgets import QLabel

        for index, (key, name, unit) in enumerate(
            (
                ("heating", "最多同时预热", " 台"),
                ("stagger", "两次开打最小间隔", " 秒"),
                ("wifi", "无线并行上传", " 台"),
                ("wired", "有线并行上传", " 台"),
                ("interval", "持续刷新间隔", " 秒"),
            )
        ):
            self.inputs[key] = spin(*LIMITS[key], current[key], unit)
            r, c = divmod(index, 2)
            grid.addWidget(QLabel(name), r, 2 * c)
            grid.addWidget(self.inputs[key], r, 2 * c + 1)
        label(
            panel,
            "限制仅覆盖由此插件发出的任务。检测到热床已达目标附近或进入实际打印层后释放预热名额。"
            "无法核实回执时保留名额。请按现场允许的并行数量设置。",
            "muted",
            wrap=True,
        )
        alerts = card(b, margin=17, gap=9)
        label(alerts, "异常与取件提醒", "key")
        self.sound = check(alerts, "使用 Windows 语音播报暂停、异常和待取件设备", current["sound"])
        self.background = check(alerts, "窗口不在前台时也播报", current["speak_background"])
        label(alerts, "持续刷新期间检测状态变化。同一批变化合并播报，间隔至少 5 分钟。", "muted", wrap=True)
        tail = line(outer)
        button(tail, "试播", lambda: self.win.run("sound", "正在试播…", lambda: voice(1, 1)))
        tail.addStretch()
        button(tail, "保存设置", self.apply, "primary")
        b.addStretch()

    def apply(self):
        self.farm.store.configure(
            **{k: w.value() for k, w in self.inputs.items()},
            sound=self.sound.isChecked(),
            speak_background=self.background.isChecked(),
        )
        self.win.monitor.setInterval(self.inputs["interval"].value() * 1000)
        self.win.status.setText("已保存调度设置")

    def runs(self, b):
        bar = line(b)
        label(bar, "每次派单单独记录。接单后仍需核对实际运行状态。", "muted", 1, wrap=True)
        self.missing = button(bar, "核对已移除设备", self.resolve_missing)
        self.missing.hide()
        self.run_table = table(
            b,
            [("发起时间", 132), ("设备", 116), ("任务", 0), ("状态", 95), ("标识", 152), ("说明", 170)],
            stretch=1,
        )
        self.run_note = label(b, "", "muted", wrap=True)
        self.run_table.itemSelectionChanged.connect(self.show_run)

    def resolve_missing(self):
        if self.win.locked or self.win.runner.active:
            notice(self, "稍后再试", "待当前操作结束后再核对。")
            return
        for key, rows in self.farm.missing_holds().items():
            details = []
            for kind, value, at in rows:
                name = {
                    "bed_temp": "热床",
                    "nozzle_temp": "喷嘴",
                    "calibrate": "校准",
                    "filament": "进料",
                    "unload": "退料",
                }.get(kind, str(value))
                details.append(f"{stamp(at, True)}  ·  {name}")
            message = (
                "主程序中已找不到以下设备档案。\n"
                + key
                + "\n"
                + "\n".join(details)
                + "\n\n请到现场核对设备已经停机、停止加热并结束任务。无法辨认设备时请取消并恢复原档案。"
                "确认后解除对应占用，结果不明的任务按中断记录，不会补打或授予清盘许可。"
            )
            if not confirm(self, "核对已移除设备", message, "已核实停机，解除占用", danger=True):
                break
            try:
                self.farm.resolve_missing(key, rows, confirmed=True)
            except ValueError:
                notice(self, "未解除占用", "档案或任务有变化，请重新核对。")
                break
        self.win.refresh_view()

    def show_run(self):
        rows = self.run_table.selectionModel().selectedRows()
        if rows:
            self.run_note.setText(
                "   ·   ".join(self.run_table.item(rows[0].row(), i).text() for i in (1, 2, 3, 4, 5))
            )

    def log(self, b):
        top = line(b)
        self.find = QLineEdit()
        self.find.setPlaceholderText("筛选设备、操作或结果")
        self.find.textChanged.connect(self.reload)
        top.addWidget(self.find, 1)
        button(top, "导出本地日志", self.export)
        self.log_table = table(
            b, [("时间", 128), ("操作者", 86), ("设备", 130), ("操作", 163), ("结果", 0)], stretch=1
        )
        label(b, "日志和导出仅供本机管理。设备别名和任务名称可能包含私人信息。", "muted", wrap=True)

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出当前日志", "农场操作记录.csv", "CSV 文件 (*.csv)")
        if not path:
            return
        target = Path(path)
        if target.suffix.lower() != ".csv" or target.exists():
            notice(self, "未写入", "请选择一个未被占用的新 CSV 文件名。")
            return
        try:
            with target.open("x", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["时间", "操作者", "设备", "操作", "结果"])
                for i in range(self.log_table.rowCount()):
                    values = [self.log_table.item(i, j).text() for j in range(5)]
                    writer.writerow(
                        [("'" if v.lstrip().startswith(("=", "+", "-", "@")) else "") + v for v in values]
                    )
            self.win.status.setText("已导出本机日志")
        except OSError:
            notice(self, "导出未完成", "请检查目标目录。")

    def files(self, outer):
        b = self.scrollable(outer)
        panel = card(b, margin=17, gap=12)
        label(panel, "本机备份", "key")
        label(
            panel,
            "保留设备档案、分组、队列、统计和文件库索引。备份不带访问码、CA 文件、共享账户和会话。"
            "ZIP 未加密，含设备地址与任务记录，请仅保存在可信目录。",
            wrap=True,
        )
        self.include = check(panel, "包含已归档的切片原件（建议）", True)
        label(panel, "若只备份索引，恢复时本机必须仍有相同的切片文件。", "muted", wrap=True)
        row = line(panel)
        button(row, "创建备份", self.backup, "primary")
        button(
            row, "打开插件数据目录", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.farm.root)))
        )
        row.addStretch()
        restore_box = card(b, margin=17, gap=12)
        label(restore_box, "从备份恢复", "key")
        label(
            restore_box,
            "恢复前先自动保留一份回滚包。现有任务有未核实占用时不能覆盖。"
            "恢复的设备默认只读，排队任务需重新核准。独立配对的设备需要重新指定可信 CA。",
            wrap=True,
        )
        row = line(restore_box)
        button(row, "选择本机备份…", self.restore, "danger")
        row.addStretch()
        b.addStretch()

    def ready(self):
        if self.win.locked or self.win.runner.active or self.win.library._jobs or self.win.shared_running():
            notice(self, "需要独占数据目录", "请等待当前操作完成，并先停止局域网共享。")
            return False
        return True

    def backup(self):
        if not self.ready():
            return
        name = datetime.datetime.now().strftime("打印农场备份_%Y%m%d_%H%M%S.zip")
        filename, _ = QFileDialog.getSaveFileName(self, "保存本机私有备份", name, "ZIP 备份 (*.zip)")
        if filename and self.ready():
            with_files = self.include.isChecked()
            self.win.exclusive(
                "正在校验并备份…",
                lambda: backup(self.farm.root, Path(filename), include_files=with_files),
                lambda data: notice(self, "已备份", f"{data['files']} 个文件，保存于\n{data['path']}"),
            )

    def restore(self):
        if not self.ready():
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择本机备份", "", "ZIP 备份 (*.zip)")
        if (
            not path
            or not confirm(
                self,
                "恢复插件数据",
                "请确认备份来源可信。准备覆盖本机的插件数据库和切片库，"
                "完成后关闭插件。主程序采集库保持原样。",
                "确认恢复",
                True,
            )
            or not self.ready()
        ):
            return

        def done(data):
            self.farm.authorized.clear()
            self.farm.release.clear()
            notice(
                self,
                "已恢复，重新打开插件后生效",
                f"已暂缓 {data['held_jobs']} 项任务，{data['unknown_runs']} 台需核对。"
                f"\n回滚备份\n{data['rollback']}",
            )
            if self.win.session:
                self.win.session.after_restore(self.win)
            else:
                self.win.close()

        self.win.exclusive("正在验证备份与回滚文件…", lambda: restore(self.farm.root, Path(path)), done)

    def guide(self, b):
        page = QPlainTextEdit()
        page.setReadOnly(True)
        page.setPlainText(
            "第一次派单\n\n"
            "1   在设备概览查看已配对的 A1，或在设备与网络登记新机。仅在授权的局域网使用。"
            "设备需要允许第三方控制。插件不会修改设备模式、固件、云端绑定或访问码。\n\n"
            "2   点直连刷新，检查型号、机身号、喷嘴、供料、打印板和现场。选中目标机，开启本次控制。"
            "逐台取件并确认清盘，有效期 10 分钟。相机画面用于辅助核对，不能代替现场检查。\n\n"
            "3   从文件库导入含打印刀路的 .3mf，也可以取用主程序炸单预测里选中的切片。"
            "选择盘号，核对用料和同刀路历史。可分别开启热床调平、流量动态校准和延时摄影。"
            "流量动态校准是 K 值校准，不会修改耗材的流量比例。\n\n"
            "4   直接打印一次或加入队列。点击派单即向可用设备发送任务并请求开打。只想看设备分配时，可查看任务队列的可派状态。"
            "本批完成后先取件、确认清盘，再开始下一批。取消队列保留已经开打的任务。"
            "接单未知时请核对实机和派单标识，不要重发。\n\n"
            "5   设备概览的持续刷新在本窗口内运行。关闭插件会停止查看与共享，已经开打的任务不会被停止。"
            "手机成员可以看状态或申请排队，只有本机操作员能核准和开打。\n\n"
            "能力范围\n\n"
            "局域网控制当前面向已配对 A1。「设备与网络」可选择多台设备读取固件版本。设备未上报的内容以未核实显示。"
            "不调用官方农场服务，不能代替厂家签发设备授权、推送固件、远程改 Wi-Fi、控制机身触屏或自动清盘。"
            "报表从插件采集状态起计，缺失时段不按设备空闲处理。"
        )
        b.addWidget(page, 1)

    def reload(self, *_):
        index = self.tabs.currentIndex()
        if index not in (1, 2):
            return
        names = {d["id"]: d["name"] for d in self.farm.devices()}
        if index == 1:
            self.missing.setVisible(bool(self.farm.missing_holds()))
            rows = self.farm.store.runs()
            self.run_table.setRowCount(len(rows))
            for i, r in enumerate(rows):
                for j, v in enumerate(
                    (
                        stamp(r["started"], True),
                        names.get(r["device"], "未连接"),
                        r["name"],
                        STATES.get(r["state"], r["state"]),
                        r["marker"],
                        r["note"],
                    )
                ):
                    cell(self.run_table, i, j, v)
        else:
            q = self.find.text().strip().casefold()
            rows = [
                (stamp(r["at"], True), r["actor"], names.get(r["device"], "—"), r["what"], r["outcome"])
                for r in self.farm.store.events(1200)
            ]
            rows = [r for r in rows if q in " ".join(r).casefold()]
            self.log_table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                for j, v in enumerate(row):
                    cell(self.log_table, i, j, v)

"""The farm session is local to a single plugin window and is never started in the background."""

from __future__ import annotations

import time
from pathlib import Path
from PySide6.QtCore import Qt, QLockFile, QTimer
from PySide6.QtGui import QKeySequence, QShortcut, QIcon, QPixmap, QPainter, QColor, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QMainWindow,
    QStackedWidget,
    QWidget,
)
from . import VERSION
from .dashboard import Dashboard
from .engine import Farm
from .jobs_ui import Schedule, QueuePage, Preflight, conflicts
from .library_ui import LibraryPage
from .maintenance import Maintenance, Alerts, voice
from .network_ui import NetworkPage
from .report_ui import ReportPage
from .share_ui import ShareDialog
from .widgets import CSS, Runner, box, button, label, line, notice, palette, safe_text, select_rows, stamp


def mark():
    icon = QPixmap(72, 72)
    icon.fill(Qt.transparent)
    painter = QPainter(icon)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor("#087f72"))
    painter.drawRoundedRect(1, 1, 70, 70, 17, 17)
    pen = QPen(QColor("white"), 5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    painter.setPen(pen)
    for y in (20, 34, 48):
        painter.drawLine(15, y, 36, y + 9)
        painter.drawLine(36, y + 9, 57, y)
    painter.end()
    return icon


def open_window(context):
    root = Path(context.data_dir)
    root.mkdir(parents=True, exist_ok=True)
    if root.resolve() != root.absolute():
        raise ValueError("插件数据目录不能指向外部位置")
    lock = QLockFile(str(root / "管理会话.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        notice(context.window, "打印农场已在运行", "请切回已打开的农场窗口。同一套设备只允许一个调度窗口。")
        return None
    try:
        return Window(Farm(context), lock=lock)
    except BaseException:
        lock.unlock()
        raise


class Window(QMainWindow):
    def __init__(self, farm, lock=None):
        super().__init__(getattr(farm.context, "window", None), Qt.Window)
        self.farm, self.file_lock, self.locked = farm, lock, False
        self.closing = False
        self.sharing = None
        self.setObjectName("center")
        self.setWindowTitle("打印农场  ·  炸单预测")
        self.setWindowIcon(QIcon(mark()))
        self.setMinimumSize(1030, 665)
        self.resize(1250, 790)
        palette(self)
        self.setStyleSheet(CSS)
        self.runner = Runner(self)
        self.alerts = Alerts()
        self.monitor = QTimer(self)
        self.monitor.setInterval(farm.store.settings()["interval"] * 1000)
        self.monitor.timeout.connect(self.poll)
        self.tick = QTimer(self)
        self.tick.setInterval(5000)
        self.tick.timeout.connect(self.periodic)
        self.tick.start()
        base = QWidget()
        base.setObjectName("desk")
        self.setCentralWidget(base)
        outer = box(base, horizontal=True, gap=0)
        self.rail = QFrame()
        self.rail.setObjectName("rail")
        self.rail.setStyleSheet("QFrame#rail {background:#fff;border-right:1px solid #dfe9ea;}")
        self.rail.setFixedWidth(157)
        outer.addWidget(self.rail)
        side = box(self.rail, margin=12, gap=6)
        side.addSpacing(8)
        brand = line(side)
        label(brand, "").setPixmap(mark().scaled(32, 32, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        label(brand, "打印农场", "brand", 1)
        side.addSpacing(21)
        self.nav = []
        for i, name in enumerate(
            ("设备概览", "切片文件库", "任务队列", "统计与流水", "设备与网络", "调度与维护")
        ):
            w = button(side, name, lambda index=i: self.page(index), "nav")
            w.setCheckable(True)
            self.nav.append(w)
        side.addStretch()
        self.connection = label(side, "本机管理", "key")
        self.license = label(side, f"v{VERSION}  ·  A1 直连", "muted")
        side.addSpacing(9)
        content = box(margin=18, gap=9)
        outer.addLayout(content, 1)
        self.stack = QStackedWidget()
        content.addWidget(self.stack, 1)
        footer = line(content)
        self.status = label(footer, "本机档案已加载。插件未启动设备连接。", "muted", 1)
        self.status.setMinimumWidth(120)
        self.status.setMaximumHeight(41)
        self.status.setWordWrap(True)
        self.share_btn = button(footer, "成员共享", self.show_shared, "link")
        self.full_btn = button(footer, "全屏  F11", self.fullscreen, "link")
        self.dashboard = Dashboard(self)
        self.library = LibraryPage(
            farm.library, self, in_use=farm.store.in_use, context=self, remove=farm.remove
        )
        self.queue = QueuePage(self)
        self.report = ReportPage(farm.reports, self)
        self.network = NetworkPage(self)
        self.settings = Maintenance(self)
        for page in (self.dashboard, self.library, self.queue, self.report, self.network, self.settings):
            self.stack.addWidget(page)
        self.library.enqueue.connect(lambda pid: self.schedule(pid))
        self.library.direct.connect(lambda pid: self.schedule(pid, direct=True))
        self.full_key = QShortcut(QKeySequence("F11"), self)
        self.full_key.activated.connect(self.fullscreen)
        self.esc = QShortcut(QKeySequence("Esc"), self)
        self.esc.activated.connect(lambda: self.fullscreen() if self.isFullScreen() else None)
        QApplication.instance().aboutToQuit.connect(self.end_session)
        self.page(0)
        selected = farm.context.selection()
        if selected and str(selected["path"]).lower().endswith(".3mf"):
            self.status.setText("可在切片文件库导入主程序正在预测的切片。")

    def page(self, index):
        if self.locked:
            return
        if index != 0:
            self.dashboard.snaps.setChecked(False)
        self.stack.setCurrentIndex(index)
        for i, w in enumerate(self.nav):
            w.setChecked(i == index)
        if index == 1:
            self.library.reload()
        self.refresh_view()

    def add_device(self):
        self.page(4)
        self.network.add_device()

    def selection(self):
        return self.farm.context.selection()

    def show_prediction(self, path, plate=None):
        self.predict(path, plate=plate)

    def predict(self, path, plate=None):
        try:
            self.farm.context.show_prediction(path, plate=plate)
        except (ValueError, OSError, RuntimeError) as e:
            notice(self, "无法显示预测", safe_text(e))
            return
        if getattr(self.farm.context, "window", None):
            self.showMinimized()

    def fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            self.rail.show()
            self.full_btn.setText("全屏  F11")
        else:
            self.showFullScreen()
            self.rail.hide()
            self.full_btn.setText("退出全屏  Esc")
        QTimer.singleShot(120, self.dashboard.render)

    def show_shared(self):
        if self.sharing is None:
            self.sharing = ShareDialog(
                self.farm.root, self.farm.devices, self.farm.library.list_plates, self.farm.submit, self
            )
        self.sharing.show()
        self.sharing.raise_()
        self.sharing.activateWindow()

    def shared_running(self):
        return self.sharing is not None and self.sharing.is_running()

    def run(self, key, message, action, done=None):
        if self.locked or self.closing:
            return

        def ok(data):
            if self.closing:
                return
            self.status.setText("操作完成")
            self.refresh_view()
            if done:
                done(data)

        def fail(exc):
            if not self.closing:
                self.status.setText("操作未完成")
                self.refresh_view()
                notice(self, "未完成操作", safe_text(exc))

        if self.runner.start(key, action, ok, fail):
            self.status.setText(message)
        else:
            self.status.setText("相同操作正在处理，请稍候。")

    def exclusive(self, message, fn, done):
        if self.locked or self.runner.active or self.library._jobs or self.shared_running():
            notice(self, "数据目录忙", "请先结束其他操作。")
            return
        self.dashboard.live.setChecked(False)
        self.dashboard.snaps.setChecked(False)
        self.locked = True
        self.rail.setEnabled(False)
        self.stack.setEnabled(False)
        self.share_btn.setEnabled(False)
        if self.sharing:
            self.sharing.hide()
            self.sharing.setEnabled(False)
        self.status.setText(message)

        def reset():
            self.locked = False
            self.rail.setEnabled(True)
            self.stack.setEnabled(True)
            self.share_btn.setEnabled(True)
            if self.sharing:
                self.sharing.setEnabled(True)

        def success(result):
            reset()
            self.status.setText("操作完成")
            done(result)

        def fail(exc):
            reset()
            self.status.setText("操作未完成")
            notice(self, "文件操作未完成", safe_text(exc))

        self.runner.start("exclusive", fn, success, fail)

    def periodic(self):
        if self.closing or self.locked:
            return
        self.connection.setText("共享已开启" if self.shared_running() else "本机管理")
        if self.stack.currentIndex() == 0:
            self.dashboard.reload(self.farm.devices())
            self.dashboard.capture()
        elif (
            self.stack.currentIndex() == 2
            and (self.shared_running() or "dispatch" in self.runner.active)
            and not QApplication.activeModalWidget()
        ):
            self.queue.reload()
        if self.farm.report_pending:
            self.status.setText("派单记录已保留，统计流水写入待恢复。请检查磁盘后刷新。")

    def refresh_view(self):
        if self.locked or self.closing:
            return
        index = self.stack.currentIndex()
        devices = self.farm.devices()
        self.dashboard.reload(devices)
        if index == 2:
            self.queue.reload()
        elif index == 3:
            self.report.reload(devices)
        elif index == 4:
            self.network.reload(devices)
        elif index == 5:
            self.settings.reload()
        remaining = sum(j["remaining"] for j in self.farm.store.jobs())
        self.nav[2].setText(f"任务队列  {remaining}" if remaining else "任务队列")

    def monitor_changed(self, live):
        if live:
            self.monitor.start()
            self.poll()
        else:
            self.monitor.stop()
            self.status.setText("已关闭持续刷新")

    def refresh(self):
        self.poll(manual=True)

    def poll(self, manual=False):
        if (
            self.closing
            or self.locked
            or any(s in self.runner.active for s in ("refresh", "dispatch", "clear", "command", "exclusive"))
        ):
            return
        keys = [d["id"] for d in self.dashboard.chosen()] if manual else []
        if not keys:
            keys = [d["id"] for d in self.farm.devices()]
        if not keys:
            self.status.setText("尚无本机 A1 档案。请先添加设备。")
            return
        if manual:
            self.status.setText(f"正在核对 {len(keys)} 台设备的直连状态…")
        self.runner.start("refresh", lambda: self.farm.refresh_all(keys), self.refreshed)

    def refreshed(self, devices):
        if self.closing:
            return
        self.refresh_view()
        reached = sum(d["fresh"] for d in devices)
        self.status.setText(
            f"{stamp(time.time(), True)}  ·  本轮直连成功 {reached} / {len(devices)} 台。"
            + ("未连接的设备不能接单。" if reached < len(devices) else "")
        )
        opts = self.farm.store.settings()
        if opts["sound"] and self.dashboard.live.isChecked():
            pending = self.alerts.feed(
                devices, self.isActiveWindow() or opts["speak_background"], time.time()
            )
            if pending:
                self.runner.start(
                    "sound",
                    lambda: voice(*pending),
                    lambda *_: None,
                    lambda _: self.status.setText("语音不可用，请检查本机 Windows 语音包。"),
                )

    def schedule(self, plate_id, direct=False, job=None):
        if self.locked:
            return
        try:
            dlg = Schedule(
                self,
                plate_id,
                direct,
                job,
                selected_ids=None
                if job
                else [d["id"] for d in self.dashboard.chosen()][: 1 if direct else None],
            )
            accepted = dlg.exec()
            dlg.deleteLater()
            if not accepted:
                return
            targets, team = dlg.scope()
            if job:
                self.farm.store.edit(
                    job["id"], remaining=dlg.copies.value(), targets=targets, team=team, settings=dlg.config()
                )
                self.refresh_view()
                return
            key = self.farm.enqueue(plate_id, dlg.copies.value(), targets, team, dlg.config())
            if direct:
                self.preflight([key], direct=key)
            else:
                self.page(2)
                select_rows(self.queue.grid, [key])
                self.status.setText("已加入本地队列，尚未发往设备。")
        except Exception as e:
            notice(self, "未完成任务设置", safe_text(e))

    def preflight(self, keys, direct=None):
        approved = False
        try:
            if "dispatch" in self.runner.active or self.locked:
                notice(self, "派单正在处理", "请等当前批次完成核对。")
                return
            offers = self.farm.plan(jobs=keys)
            reasons = conflicts(self.farm, keys, offers)
            if not offers and not reasons:
                self.status.setText("暂时没有可派发的排队任务。")
                return
            dlg = Preflight(self, offers, reasons)
            ok = dlg.exec() and dlg.reviewed.isChecked() and bool(offers)
            dlg.deleteLater()
            if not ok:
                return
            approved = True
            self.run(
                "dispatch",
                "正在验证、传输并接收设备回执…",
                lambda: self.farm.dispatch_batch(offers, confirmed=True),
                self.outcomes,
            )
        except Exception as e:
            notice(self, "预检未完成", safe_text(e))
        finally:
            if direct and not approved:
                self.farm.store.edit(direct, state="cancelled")
                self.refresh_view()
                self.status.setText("已取消直接打印，未保留待打次数。")

    def outcomes(self, results):
        status = {"accepted": "设备已接受", "unknown": "待核对，勿重发", "rejected": "未接受"}
        lines = [f"{r['name']} · {status.get(r['status'], '待核对')}\n{r['message']}" for r in results]
        self.refresh_view()
        self.status.setText("请核对实际设备状态。接单回执不代表打印已完成。")
        notice(self, "本次操作回执", "\n\n".join(lines))

    def end_session(self):
        if self.closing:
            return
        self.closing = True
        self.monitor.stop()
        self.tick.stop()
        self.farm.stop.set()
        if self.sharing is not None:
            self.sharing.shutdown()
            self.sharing.hide()
        self.farm.authorized.clear()
        self.farm.release.clear()
        if self.file_lock and not self.runner.active:
            self.file_lock.unlock()

    def closeEvent(self, event):
        if self.runner.active or self.library._jobs:
            self.dashboard.live.setChecked(False)
            self.dashboard.snaps.setChecked(False)
            self.status.setText("正在收尾，请在后台操作完成后关闭。")
            event.ignore()
            return
        self.end_session()
        event.accept()

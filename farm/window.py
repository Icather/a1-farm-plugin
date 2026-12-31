"""The farm session is local to a single plugin window and is never started in the background."""

from __future__ import annotations

import time
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut, QIcon, QPixmap, QPainter, QColor, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QMainWindow,
    QStackedWidget,
    QWidget,
)
from . import ORDERS
from .dashboard import Dashboard
from .jobs_ui import Schedule, QueuePage
from .library_ui import LibraryPage
from .maintenance import Maintenance, Alerts, voice
from .network_ui import NetworkPage
from .report_ui import ReportPage
from .share_ui import ShareDialog
from .widgets import motion, panel_reads, CSS, Runner, box, button, label, line, notice, palette, safe_text, stamp


def mark():
    icon = QPixmap(72, 72)
    icon.fill(Qt.transparent)
    painter = QPainter(icon)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor("#aec0dd"))
    painter.drawRoundedRect(1, 1, 70, 70, 17, 17)
    pen = QPen(QColor("#171a22"), 5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    painter.setPen(pen)
    for y in (20, 34, 48):
        painter.drawLine(15, y, 36, y + 9)
        painter.drawLine(36, y + 9, 57, y)
    painter.end()
    return icon


class PageStack(QStackedWidget):
    """Only the visible workspace contributes to the host viewport size."""

    def sizeHint(self):
        return self.currentWidget().sizeHint() if self.currentWidget() else super().sizeHint()

    def minimumSizeHint(self):
        return self.currentWidget().minimumSizeHint() if self.currentWidget() else super().minimumSizeHint()


class Window(QMainWindow):
    def __init__(self, farm, lock=None, *, session=None, context=None):
        super().__init__(
            None if session else getattr(farm.context, "window", None), Qt.Widget if session else Qt.Window
        )
        self.context, self.session = context, session
        self.immersive = False
        self.was_maximized = False
        self.farm, self.file_lock, self.locked = farm, lock, False
        self.closing = False
        self.sharing = None
        self.setObjectName("center")
        self.setWindowTitle("队列管理")
        self.setWindowIcon(QIcon(mark()))
        self.setMinimumSize(694, 435)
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
        content = box(base, margin=0 if session else 18, gap=10)
        self.rail = QFrame()
        self.rail.setObjectName("queueTabs")
        self.rail.setStyleSheet("""
            QFrame#queueTabs {background:transparent;border-bottom:1px solid #303238;}
            QPushButton#sub {border:none;border-bottom:2px solid transparent;color:#adb8c7;
                padding:6px 12px 10px 12px;background:transparent;border-radius:0;font-size:14px;}
            QPushButton#sub:checked {border-bottom-color:transparent;color:#e5eaf4;font-weight:600;}
            QPushButton#sub:hover, QPushButton#sub:focus {background:#21262e;color:#e4e9f4;}
        """)
        tabs = box(self.rail, horizontal=True, gap=2)
        self.nav = [None] * 6
        for i, name in (
            (2, "任务队列"),
            (0, "设备看板"),
            (1, "切片库"),
            (3, "统计流水"),
            (4, "设备与网络"),
            (5, "调度设置"),
        ):
            w = button(tabs, name, lambda index=i: self.page(index), "sub")
            w.setCheckable(True)
            self.nav[i] = w
        tabs.addStretch()
        self.connection = label(tabs, "本机管理", "muted")
        self.connection.setContentsMargins(4, 0, 8, 5)
        content.addWidget(self.rail)
        self.stack = PageStack()
        if motion:
            self._slide = motion.PageTransition(self.stack, (2, 0, 1, 3, 4, 5))
            self._marker = motion.Marker(self.rail)
            for tab in self.nav:
                self._marker.track(tab)
        content.addWidget(self.stack, 1)
        footer = line(content)
        self.status = label(footer, "已读取本机档案，尚未连接设备", "muted", 1)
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
        self.esc.activated.connect(lambda: self.fullscreen() if self.immersive else None)
        self.full_key.setContext(Qt.WidgetWithChildrenShortcut)
        self.esc.setContext(Qt.WidgetWithChildrenShortcut)
        QApplication.instance().aboutToQuit.connect(self.end_session)
        self.page(2 if session else 0)

    def on_activate(self, action, payload):
        if self.locked:
            return
        pages = {"jobs": 2, "devices": 0, "library": 1, "report": 3, "network": 4, "settings": 5}
        if action in pages:
            self.page(pages[action])
            if action == "jobs" and payload:
                self.queue.focus_jobs(payload)
        else:
            self.sync()

    def on_deactivate(self):
        self.dashboard.snaps.setChecked(False)
        if self.immersive:
            self.fullscreen()

    def sync(self):
        if self.stack.currentIndex() == 1 and not self.locked:
            self.library.reload()
        self.refresh_view()

    def open_order(self, job=None, copies=None):
        if self.context and self.context.available(ORDERS):
            if job:
                self.context.navigate(ORDERS, "reorder", {"job": job["id"], "copies": copies})
            else:
                project = self.queue.project.currentData()
                if project and project != "*":
                    self.context.navigate(ORDERS, "project", {"id": project})
                else:
                    self.context.navigate(ORDERS)
        elif job:
            self.schedule(job["plate"])
        else:
            self.page(1)

    def page(self, index):
        if self.locked:
            return
        if index != 0:
            self.dashboard.snaps.setChecked(False)
        if motion and hasattr(self._slide, "prepare"):
            self._slide.prepare(index)
        self.stack.setCurrentIndex(index)
        self.stack.updateGeometry()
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
        if not self.session and getattr(self.farm.context, "window", None):
            self.showMinimized()

    def fullscreen(self):
        host = self.context.window if self.session else self
        if self.immersive:
            if not self.was_fullscreen:
                host.showMaximized() if self.was_maximized else host.showNormal()
            self.rail.show()
            self.full_btn.setText("全屏  F11")
        else:
            self.was_maximized = host.isMaximized()
            self.was_fullscreen = host.isFullScreen()
            host.showFullScreen()
            self.rail.hide()
            self.full_btn.setText("退出全屏  Esc")
        self.immersive = not self.immersive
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

    def run(self, key, message, action, done=None, on_error=None):
        if self.locked or self.closing:
            return False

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
                if on_error:
                    on_error(exc)
                else:
                    notice(self, "未完成操作", safe_text(exc))

        if self.runner.start(key, action, ok, fail):
            self.status.setText(message)
            return True
        else:
            self.status.setText("相同操作正在处理，请稍候。")
            return False

    def exclusive(self, message, fn, done, on_error=None):
        if (
            self.locked
            or self.runner.active
            or self.library._jobs
            or self.shared_running()
            or (self.session and self.session.other_busy(self))
        ):
            if on_error:
                on_error(ValueError("数据目录忙"))
            else:
                notice(self, "数据目录忙", "请先结束其他操作。")
            return False
        self.dashboard.live.setChecked(False)
        self.dashboard.snaps.setChecked(False)
        self.locked = True
        if self.session:
            self.session.set_exclusive(self, True)
        self.rail.setEnabled(False)
        self.stack.setEnabled(False)
        self.share_btn.setEnabled(False)
        if self.sharing:
            self.sharing.hide()
            self.sharing.setEnabled(False)
        self.status.setText(message)

        def reset():
            self.locked = False
            if self.session:
                self.session.set_exclusive(self, False)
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
            if on_error:
                on_error(exc)
            else:
                notice(self, "文件操作未完成", safe_text(exc))

        return self.runner.start("exclusive", fn, success, fail)

    def periodic(self):
        if self.closing or self.locked:
            return
        self.connection.setText("共享已开启" if self.shared_running() else "本机管理")
        if self.stack.currentIndex() == 0:
            self.dashboard.reload(self.farm.devices())
            self.dashboard.capture()
        elif (
            self.stack.currentIndex() == 2
            and (
                self.shared_running()
                or "dispatch" in self.runner.active
                or self.isVisible()
                and self.farm.snapshots
            )
            and not QApplication.activeModalWidget()
            and not QApplication.mouseButtons()
        ):
            self.queue.reload()
        if self.farm.report_pending:
            self.status.setText("派单记录已保留，统计流水写入待恢复。请检查磁盘后刷新。")

    @panel_reads
    def refresh_view(self):
        if self.locked or self.closing:
            return
        index = self.stack.currentIndex()
        devices = self.farm.devices()
        if index == 0:
            self.dashboard.reload(devices)
        elif index == 2:
            remaining = self.queue.reload(current_devices=devices)
        elif index == 3:
            self.report.reload(devices)
        elif index == 4:
            self.network.reload(devices)
        elif index == 5:
            self.settings.reload()
        if index != 2:
            remaining = sum(j["remaining"] for j in self.farm.store.jobs())
            if self.context:
                self.context.badge(remaining)
        if not self.context:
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
        # Queue refresh checks the entire pool. The device dashboard retains explicit selection.
        keys = [d["id"] for d in self.dashboard.chosen()] if manual and self.stack.currentIndex() == 0 else []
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
                # A prior dashboard selection is only relevant to a one-off direct print.
                selected_ids=[d["id"] for d in self.dashboard.chosen()][:1] if direct and not job else None,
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
            if direct:
                self.dispatch_jobs([], direct=(plate_id, targets[0], dlg.config()))
            else:
                project = dlg.project.currentData() if dlg.project is not None else ""
                key = self.farm.enqueue(plate_id, dlg.copies.value(), targets, team, dlg.config(),
                                        project_id=project)
                self.page(2)
                self.queue.focus_jobs([key])
                self.status.setText("已加入本地队列，尚未发往设备。")
        except Exception as e:
            notice(self, "未完成任务设置", safe_text(e))

    def dispatch_jobs(self, keys, direct=None):
        farm = self.farm
        if self.run(
            "dispatch",
            "正在分配设备、传输并接收回执…",
            lambda: farm.print_once(*direct) if direct else farm.dispatch_jobs(keys),
            self.dispatch_result,
            lambda error: self.status.setText("派单未完成 · " + safe_text(error)),
        ):
            self.queue.batch.setEnabled(False)
            self.queue.send.setEnabled(False)

    def dispatch_result(self, results):
        if not results:
            self.status.setText("本次未发送 · 暂无可用设备，请查看任务的待打原因。")
            self.status.setToolTip("")
            return
        accepted = sum(r["status"] == "accepted" for r in results)
        unknown = sum(r["status"] == "unknown" for r in results)
        rejected = len(results) - accepted - unknown
        summary = f"设备已接单 {accepted} 台"
        if rejected:
            summary += f"  ·  未接受 {rejected} 台"
        if unknown:
            summary += f"  ·  {unknown} 台回执不明，请核对现场，勿重发"
        self.status.setText(summary)
        labels = {"accepted": "已接受", "rejected": "未接受", "unknown": "待核对"}
        self.status.setToolTip("\n".join(
            f"{r['name']} · {labels.get(r['status'], '待核对')}  {r.get('message', '')}"
            for r in results
        ))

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
        if self.immersive:
            self.fullscreen()
        if not self.session:
            self.farm.stop.set()
        if self.sharing is not None:
            self.sharing.shutdown()
            self.sharing.hide()
        self.farm.authorized.clear()
        self.farm.release.clear()
        if self.file_lock and not self.runner.active:
            self.file_lock.unlock()

        if self.session:
            self.session.release(self.context)

    def can_close(self):
        return not (self.locked or self.runner.active or self.library._jobs)

    def closeEvent(self, event):
        if not self.can_close():
            self.dashboard.live.setChecked(False)
            self.dashboard.snaps.setChecked(False)
            self.status.setText("正在收尾，请在后台操作完成后关闭。")
            event.ignore()
            return
        self.end_session()
        event.accept()

"""Run the real Qt workflow against Lab only, with no printer or credential access."""

from collections import deque
import os
from tempfile import TemporaryDirectory
from time import sleep
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtTest, QtWidgets
except ImportError:
    QtWidgets = None

from support import Lab, package

if QtWidgets is not None:
    from farm.jobs_ui import QueuePage, Schedule
    from farm.window import Window


@unittest.skipIf(QtWidgets is None, "PySide6 未安装")
class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        for name in (
            "farm.devices.Gateway.connect",
            "farm.devices.Gateway._auth",
            "farm.devices.passive_discovery",
            "farm.engine.bind",
            "farm.engine.unbind",
        ):
            guard = self.enterContext(
                patch(name, side_effect=AssertionError("Workflow tests must use Lab only"))
            )
            self.addCleanup(guard.assert_not_called)
        root = self.enterContext(TemporaryDirectory())
        self.lab = Lab(root)
        self.farm = self.lab.farm
        # The synthetic project has two actual G-code entries. Select the non-first plate.
        self.farm.library.import_file(package(root, numbers=(2, 15)))
        self.notices = []
        for name in ("farm.window.notice", "farm.widgets.notice", "farm.jobs_ui.notice"):
            self.enterContext(
                patch(name, side_effect=lambda _parent, title, message: self.notices.append((title, message)))
            )
        self.window = Window(self.farm)
        self.addCleanup(self.close_window)
        self.window.tick.stop()
        self.window.monitor.stop()
        self.window.show()
        self.assertIsInstance(self.window.queue, QueuePage)
        self.assertEqual(self.lab.calls, 0)

    def close_window(self):
        self.window.library._preview_timer.stop()
        self.wait_for(lambda: not self.window.runner.active and not self.window.library._jobs)
        self.assertTrue(self.window.close())
        self.window.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.app.processEvents()

    @staticmethod
    def click(widget):
        QtTest.QTest.mouseClick(widget, QtCore.Qt.MouseButton.LeftButton)

    def wait_for(self, predicate, milliseconds=3000):
        timer = QtCore.QElapsedTimer()
        timer.start()
        while not predicate() and timer.elapsed() < milliseconds:
            self.app.processEvents()
            sleep(0.01)
        self.assertTrue(predicate(), "Qt interaction did not finish in time")

    def button(self, widget, text):
        return next(button for button in widget.findChildren(QtWidgets.QPushButton) if button.text() == text)

    def modal_flow(self, trigger, *expected, await_dispatch=False):
        """Interact inside the real modal event loop, with a deadline to avoid a stuck suite."""
        waiting = deque(expected)
        errors = []
        timer = QtCore.QTimer(self.window)
        deadline = QtCore.QElapsedTimer()
        deadline.start()

        def step():
            modal = self.app.activeModalWidget()
            if deadline.elapsed() > 3000:
                errors.append(
                    AssertionError(f"Expected modal dialogs: {[cls.__name__ for cls, _ in waiting]}")
                )
                timer.stop()
                if isinstance(modal, QtWidgets.QDialog):
                    modal.reject()
                return
            if modal is None:
                return
            if not waiting or not isinstance(modal, waiting[0][0]):
                errors.append(AssertionError(f"Unexpected modal dialog: {modal.windowTitle()}"))
                modal.reject()
                return
            _, action = waiting.popleft()
            try:
                action(modal)
            except Exception as error:
                errors.append(error)
                modal.reject()

        timer.timeout.connect(step)
        timer.start(10)
        try:
            trigger()
            if await_dispatch:
                self.wait_for(lambda: "dispatch" not in self.window.runner.active)
        finally:
            timer.stop()
            timer.deleteLater()
        if errors:
            raise errors[0]
        self.assertFalse(waiting, f"Expected modal dialogs: {[cls.__name__ for cls, _ in waiting]}")
        self.assertEqual(self.notices, [])

    def select_plate_15(self):
        self.click(self.window.nav[1])
        page = self.window.library
        self.wait_for(lambda: page._model.rowCount() == 2)
        row = next(row for row, plate in enumerate(page._model.plates) if plate["plate"] == 15)
        index = page._model.index(row, 0)
        page._table.scrollTo(index)
        rect = page._table.visualRect(index)
        self.assertTrue(rect.isValid())
        QtTest.QTest.mouseClick(page._table.viewport(), QtCore.Qt.MouseButton.LeftButton, pos=rect.center())
        plate = page.selected()
        self.assertIsNotNone(plate)
        self.assertEqual(plate["plate"], 15)
        return plate["id"]

    def assert_nothing_sent(self):
        self.assertEqual(self.farm.store.active(), {})
        for node in self.lab.nodes:
            self.assertEqual(node.uploads, [])
            self.assertEqual(node.requests, [])
            self.assertEqual(node.commands, [])

    def queue_selected(self, customize=lambda _dialog: None):
        def configure(dialog):
            self.assertEqual(dialog.plate["plate"], 15)
            self.assertTrue(dialog.bed.isChecked())
            self.assertTrue(dialog.flow.isChecked())
            customize(dialog)
            self.assertTrue(dialog.save.isEnabled())
            self.click(dialog.save)

        self.modal_flow(lambda: self.click(self.window.library._enqueue_button), (Schedule, configure))
        self.assertIs(self.window.stack.currentWidget(), self.window.queue)
        job = self.window.queue.current()
        self.assertIsNotNone(job)
        return job["id"]

    def test_compact_queue_and_keyboard_search(self):
        first, second = self.farm.library.list_plates()
        store, page = self.farm.store, self.window.queue
        for i in range(3):
            pid = store.save_project(f"组{i}")
            store.add(first, 2, (), "", {}, project_id=pid)
            store.add(second, 1, (), "", {}, project_id=pid)
        self.window.resize(718, 458)
        self.window.page(2)
        self.window.activateWindow()
        QtTest.QTest.qWait(60)
        for lane in page.board.lanes.values():
            if lane.listing.count():
                self.assertGreaterEqual(lane.listing.viewport().height(), lane.listing.sizeHintForRow(0))
        self.assertGreater(page.board.horizontalScrollBar().maximum(), 0)
        page.query.setText("组1")
        self.assertEqual(len(page.rows), 2)
        page.scope.setFocus()
        QtTest.QTest.qWait(10)
        QtTest.QTest.keyClick(page.scope, QtCore.Qt.Key_F, QtCore.Qt.ControlModifier)
        self.assertTrue(page.query.hasFocus())
        self.assertEqual(page.query.selectedText(), "组1")
        QtTest.QTest.keyClick(page.query, QtCore.Qt.Key_Escape)
        self.assertEqual(page.query.text(), "")
        self.assertEqual(len(page.rows), 6)
        page.view_toggle.click()
        self.assertIs(page.views.currentWidget(), page.grid)
        page.view_toggle.click()
        self.assertIs(page.views.currentWidget(), page.board)
        self.window.resize(1280, 800)
        QtTest.QTest.qWait(40)
        for tile in page.scopes.values():
            self.assertEqual(tile.geometry(), tile.parentWidget().rect())
        self.assertEqual(len(page.rows), 6)
        self.assertEqual(self.lab.calls, 0)

    def test_filter_restores_manual_selection_and_scroll_without_replanning(self):
        store, page = self.farm.store, self.window.queue
        first, second = self.farm.library.list_plates()
        groups = [store.save_project(f"样件组{i}") for i in range(4)]
        targets = [store.add(first, 1, (), "", {}, project_id=groups[-1]) for _ in range(7)]
        a, b = [store.add(second, 1, (), "", {}, project_id=groups[n], hold=True) for n in (0, 1)]
        self.window.resize(900, 650)
        self.window.page(2)
        self.app.processEvents()
        current = targets[-1]
        page.pick_card(current)
        page.board.select(current, reveal=True)
        column = page.board.lanes[groups[-1]]
        bar = column.listing.verticalScrollBar()
        x = page.board.horizontalScrollBar()
        bar.setValue(bar.maximum())
        start = x.value(), bar.value()
        self.assertGreater(min(start), 0)
        with patch.object(self.farm, "plan", side_effect=AssertionError("UI filter recomputed dispatch")):
            page.show_scope("held")
            self.assertEqual(set(page.rows), {a, b})
            self.assertNotIn(groups[-1], page.board.lanes)
            page.show_scope("pending")
            self.app.processEvents()
            self.assertEqual(page.current()["id"], current)
            self.assertIs(page.board.lanes[groups[-1]], column)
            self.assertEqual((x.value(), bar.value()), start)
            page.query.setText("样件组0")
            self.assertEqual(list(page.rows), [a])
            page.query.clear()
            self.assertEqual(page.current()["id"], current)
            page.show_scope("held")
            choice = a if page.current()["id"] == b else b
            page.pick_card(choice)
            page.show_scope("pending")
            self.assertEqual(page.current()["id"], choice)
            page.switch_view()
            page.switch_view()
            self.assertEqual(page.current()["id"], choice)
        self.assertEqual(self.lab.calls, 0)

    def test_interrupted_filter_moves_same_column_and_finishes_at_real_layout(self):
        from farm.widgets import motion
        if not motion or not hasattr(motion, "glide"):
            self.skipTest("Requires the desktop motion runtime")
        prev = self.app.property("a1ReduceMotion")
        self.addCleanup(self.app.setProperty, "a1ReduceMotion", prev)
        self.app.setProperty("a1ReduceMotion", False)
        store, page = self.farm.store, self.window.queue
        plate = self.farm.library.list_plates()[0]
        groups = [store.save_project(f"装配组{i}") for i in range(3)]
        for i, pid in enumerate(groups):
            store.add(plate, 1, (), "", {}, project_id=pid, hold=i == 0)
        self.window.resize(1140, 700)
        self.window.page(2)
        QtTest.QTest.qWait(280)
        lane = page.board.lanes[groups[0]]
        rect = lane.geometry()
        page.show_scope("held")
        run = lane._ease_lane
        run.pause()
        run.setCurrentTime(74)
        midway = lane.geometry()
        self.assertGreater(midway.width(), rect.width())
        self.assertTrue(page._switch.isHidden())
        page.show_scope("pending")
        self.assertIs(page.board.lanes[groups[0]], lane)
        self.assertEqual(lane.geometry(), midway)
        QtTest.QTest.qWait(330)
        self.assertIsNone(lane._ease_lane)
        self.assertEqual(lane.geometry(), rect)
        self.assertEqual(self.lab.calls, 0)

    def test_panel_reads_never_share_with_writer_or_other_thread(self):
        import sqlite3
        from concurrent.futures import ThreadPoolExecutor
        store = self.farm.store
        def read_other():
            with store.panel_reads(), store.db(False) as db:
                return db, db.execute("PRAGMA query_only").fetchone()[0]
        with store.panel_reads():
            with store.db(False) as one, store.panel_reads(), store.db(False) as two:
                self.assertIs(one, two)
                self.assertEqual(one.execute("PRAGMA query_only").fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    one.execute("DELETE FROM audit WHERE 0")
            with ThreadPoolExecutor(1) as pool:
                other, ro = pool.submit(read_other).result(timeout=5)
            self.assertIsNot(other, one)
            self.assertEqual(ro, 1)
            store.log("测试写入")
            self.assertEqual(store.events()[0]["what"], "测试写入")
        with self.assertRaises(sqlite3.ProgrammingError):
            one.execute("SELECT 1")
        with store.db(False) as outside:
            self.assertIsNot(one, outside)

    def test_refresh_keeps_cells_but_reflects_live_changes(self):
        store, page = self.farm.store, self.window.queue
        plate = self.farm.library.list_plates()[0]
        key = store.add(plate, 1, (), "", {})
        self.window.page(2)
        self.app.processEvents()
        cell = page.grid.item(0, 0)
        self.assertIsNotNone(cell)
        page.reload()
        self.assertIs(page.grid.item(0, 0), cell)
        self.assertTrue(page.send.isEnabled())
        store.edit(key, state="held")
        page.reload()
        self.assertFalse(page.send.isEnabled())
        self.assertEqual(page.current()["state"], "held")
        page.show_scope("queued")
        self.assertFalse(page.rows)
        store.edit(key, state="queued")
        page.reload()
        self.assertEqual(list(page.rows), [key])
        self.assertTrue(page.send.isEnabled())
        self.assertEqual(self.lab.calls, 0)

    def test_clearing_filter_reveals_the_restored_task_if_offscreen(self):
        store, page = self.farm.store, self.window.queue
        plate = self.farm.library.list_plates()[0]
        pid = store.save_project("定位")
        ids = [store.add(plate, 1, (), "", {}, project_id=pid, hold=i == 0) for i in range(9)]
        self.window.resize(940, 640)
        self.window.page(2)
        self.app.processEvents()
        page.pick_card(ids[-1])
        lane = page.board.lanes[pid].listing
        lane.verticalScrollBar().setValue(0)
        self.assertFalse(lane.visualItemRect(lane.item(8)).intersects(lane.viewport().rect()))
        page.show_scope("held")
        page.show_scope("pending")
        self.app.processEvents()
        self.assertEqual(page.current()["id"], ids[-1])
        self.assertTrue(lane.viewport().rect().contains(lane.visualItemRect(lane.item(8))))
        self.assertIn("#", page.detail.text())
        self.assertEqual(self.lab.calls, 0)

    def test_view_switch_reuses_rows_and_applies_edits_made_in_list(self):
        store, page = self.farm.store, self.window.queue
        first, second = self.farm.library.list_plates()
        group = store.save_project("装配夹具")
        a = store.add(first, 1, (), "", {}, project_id=group)
        self.window.page(2)
        self.app.processEvents()
        cell = page.grid.item(0, 0)
        card = page.board.lanes[group].listing.item(0)
        page.switch_view()
        page.switch_view()
        self.assertIs(page.grid.item(0, 0), cell)
        self.assertIs(page.board.lanes[group].listing.item(0), card)
        page.switch_view()
        b = store.add(second, 1, (), "", {}, project_id=group, hold=True)
        page.reload()
        page.show_scope("held")
        page.switch_view()
        self.assertEqual(list(page.board.locations), [b])
        self.assertIn(b, page.board.lanes[group].listing.cards)
        self.assertNotIn(a, page.board.lanes[group].listing.cards)
        self.assertFalse(page.send.isEnabled())
        self.assertEqual(self.lab.calls, 0)

    def test_small_settings_keep_controls_separate(self):
        self.window.resize(718, 458)
        self.window.page(5)
        QtTest.QTest.qWait(40)
        page = self.window.settings
        areas = [item.geometry() for item in page.inputs.values()]
        for i, rect in enumerate(areas):
            for other in areas[i + 1:]:
                self.assertFalse(rect.intersects(other))
        self.assertTrue(self.button(page, "保存设置").isVisible())
        self.assertEqual(self.lab.calls, 0)

    def test_board_project_columns_scroll_and_selection_survive_refresh(self):
        s, page = self.farm.store, self.window.queue
        first, second = self.farm.library.list_plates()
        ids = [s.save_project("测试项目" + str(i)) for i in range(11)]
        a = s.add(first, 2, (), "", {}, project_id=ids[0])
        held = s.add(second, 1, (), "", {}, project_id=ids[-1], hold=True)
        extra = s.add(first, 1, (), "", {})
        self.window.resize(900, 670)
        self.window.page(2)
        self.app.processEvents()
        board = page.board
        self.assertTrue(board.isVisible())
        self.assertEqual(list(board.lanes), ids + [""])
        self.assertEqual(board.lanes[ids[0]].count.text(), "2 份待打")
        self.assertTrue(board.lanes[ids[1]].blank.isVisible())
        bar = board.horizontalScrollBar()
        self.assertGreater(bar.maximum(), 1500)
        # Use the horizontal thumb, not a programmatically selected project.
        opt = QtWidgets.QStyleOptionSlider()
        bar.initStyleOption(opt)
        part = bar.style().subControlRect(QtWidgets.QStyle.CC_ScrollBar, opt,
                                          QtWidgets.QStyle.SC_ScrollBarSlider, bar)
        start = part.center()
        end = QtCore.QPoint(bar.width()-2, start.y())
        QtTest.QTest.mousePress(bar, QtCore.Qt.LeftButton, pos=start)
        QtTest.QTest.mouseMove(bar, end)
        QtTest.QTest.mouseRelease(bar, QtCore.Qt.LeftButton, pos=end)
        self.app.processEvents()
        self.assertGreater(bar.value(), bar.maximum() * .85)
        lane = board.lanes[ids[-1]].listing
        QtTest.QTest.mouseClick(lane.viewport(), QtCore.Qt.LeftButton,
                                pos=lane.visualItemRect(lane.item(0)).center())
        self.assertEqual(page.current()["id"], held)
        self.assertFalse(page.send.isEnabled())
        self.assertFalse(board.lanes[ids[0]].listing.selectedItems())
        position = bar.value()
        page.reload()
        self.assertEqual(bar.value(), position)
        self.assertEqual(page.current()["id"], held)
        self.click(page.view_toggle)
        self.assertTrue(page.grid.isVisible())
        self.assertEqual(page.current()["id"], held)
        self.click(page.view_toggle)
        self.assertTrue(board.isVisible())
        self.assertEqual(board.selected_key, held)
        self.assertEqual([j["id"] for j in s.jobs()], [a, held, extra])
        self.assertEqual(self.lab.calls, 0)

    def test_board_lane_order_and_filter_are_local_to_project(self):
        s, page = self.farm.store, self.window.queue
        first, second = self.farm.library.list_plates()
        p, q = s.save_project("甲"), s.save_project("乙")
        a = s.add(first, 2, (), "", {}, project_id=p)
        b = s.add(second, 1, (), "", {}, project_id=q)
        c = s.add(second, 1, (), "", {}, project_id=p)
        self.window.page(2)
        self.app.processEvents()
        board = page.board
        board.lanes[p].listing.setCurrentRow(1)
        self.assertEqual(page.current()["id"], c)
        self.click(page.up)
        self.assertEqual([j["id"] for j in s.jobs()], [c, b, a])
        self.assertEqual(board.lanes[p].listing.currentRow(), 0)
        board.moved.emit(c, 1)
        self.assertEqual([j["id"] for j in s.jobs()], [a, b, c])
        page.query.setText("乙")
        self.assertEqual(list(board.lanes), [q])
        self.assertFalse(board.lanes[q].listing.dragEnabled())
        page.query.setText("没有匹配的任务")
        self.assertFalse(board.lanes)
        self.assertTrue(board.empty.isVisible())
        page.query.clear()
        self.assertEqual(list(board.lanes), [p, q])
        self.assertEqual(self.lab.calls, 0)

    def test_project_dispatch_sends_only_selected_project_and_skips_held_jobs(self):
        self.lab.ready()
        s, page = self.farm.store, self.window.queue
        first, second = self.farm.library.list_plates()
        first_project = s.save_project("一号")
        second_project = s.save_project("二号")
        first_node, second_node = self.lab.nodes
        outside = s.add(first, 1, [first_node.key], "", {}, project_id=first_project)
        held = s.add(first, 1, [first_node.key], "", {}, project_id=second_project, hold=True)
        intended = s.add(second, 1, [second_node.key], "", {}, project_id=second_project)
        self.window.page(2)
        self.app.processEvents()
        self.assertEqual(page.batch.text(), "批量派单")

        page.project.setCurrentIndex(page.project.findData(first_project))
        self.assertEqual(set(page.rows), {outside})
        page.project.setCurrentIndex(page.project.findData(second_project))
        self.assertEqual(set(page.rows), {held, intended})
        self.assertEqual(page.metric_values["pending"].text(), "2")
        self.assertEqual(page.batch.text(), "项目派单")
        self.assert_nothing_sent()

        self.modal_flow(lambda: self.click(page.batch), await_dispatch=True)

        self.assertEqual(s.active()[second_node.key]["job"], intended)
        self.assertEqual(len(second_node.requests), 1)
        self.assertEqual(first_node.requests, [])
        self.assertEqual(s.get(outside)["remaining"], 1)
        self.assertEqual(s.get(held)["state"], "held")
        page.project.setCurrentIndex(page.project.findData(first_project))
        self.assertEqual(set(page.rows), {outside})
        self.assertEqual(first_node.requests, [])

    def test_queue_reload_retains_independent_calibration_choices_and_can_withdraw(self):
        plate_id = self.select_plate_15()

        def customize(dialog):
            dialog.copies.setValue(2)
            self.click(dialog.bed)
            self.assertFalse(dialog.bed.isChecked())
            self.assertTrue(dialog.flow.isChecked())

        job_id = self.queue_selected(customize)
        job = self.farm.store.get(job_id)
        self.assertEqual(job["plate"], plate_id)
        self.assertEqual(job["remaining"], 2)
        self.assertFalse(job["options"]["bed_leveling"])
        self.assertTrue(job["options"]["flow_cali"])
        self.assertIn("第 15 盘", self.window.queue.grid.item(0, 0).text())
        self.assertEqual(self.window.queue.grid.item(0, 4).text(), "流量动态校准")
        self.assert_nothing_sent()

        def edit(dialog):
            self.assertEqual(dialog.copies.value(), 2)
            self.assertFalse(dialog.bed.isChecked())
            self.assertTrue(dialog.flow.isChecked())
            self.click(dialog.bed)
            self.click(dialog.flow)
            self.click(dialog.save)

        self.modal_flow(lambda: self.click(self.window.queue.edit), (Schedule, edit))
        job = self.farm.store.get(job_id)
        self.assertTrue(job["options"]["bed_leveling"])
        self.assertFalse(job["options"]["flow_cali"])
        self.assertEqual(self.window.queue.grid.item(0, 4).text(), "热床调平")

        def withdraw(dialog):
            self.assertIn("尚未派出的 2 盘", dialog.text())
            self.click(self.button(dialog, "撤销剩余"))

        self.modal_flow(lambda: self.click(self.window.queue.cancel), (QtWidgets.QMessageBox, withdraw))
        job = self.farm.store.get(job_id)
        self.assertEqual(job["state"], "cancelled")
        self.assertEqual(job["remaining"], 0)
        self.assertTrue(job["options"]["bed_leveling"])
        self.assertFalse(job["options"]["flow_cali"])
        self.assertEqual(self.window.queue.grid.rowCount(), 0)
        self.assertFalse(self.farm.store.in_use(plate_id))
        self.assertEqual(self.lab.calls, 0)
        self.assert_nothing_sent()

    def test_queued_job_one_click_dispatches_selected_plate_and_shows_receipt(self):
        self.lab.ready()
        plate_id = self.select_plate_15()
        job_id = self.queue_selected()
        self.assertEqual(self.farm.store.get(job_id)["plate"], plate_id)
        self.assert_nothing_sent()
        self.assertEqual(self.window.queue.send.text(), "派发此项")
        self.modal_flow(lambda: self.click(self.window.queue.send), await_dispatch=True)

        [(device, run)] = self.farm.store.active().items()
        self.assertEqual(run["job"], job_id)
        self.assertEqual(run["state"], "accepted")
        self.assertEqual(self.farm.store.get(job_id)["remaining"], 0)
        [(_, request)] = self.lab.mapping[device].requests
        self.assertEqual(request["param"], "Metadata/plate_15.gcode")
        self.assertTrue(request["bed_leveling"])
        self.assertTrue(request["flow_cali"])
        self.assertEqual(sum(len(node.requests) for node in self.lab.nodes), 1)
        self.assertIn("设备已接单 1 台", self.window.status.text())

    def test_queued_job_without_clearance_stays_pending(self):
        self.farm.authorize(self.lab.keys, True)
        self.farm.refresh_all()
        self.select_plate_15()
        job_id = self.queue_selected()
        self.modal_flow(lambda: self.click(self.window.queue.send), await_dispatch=True)
        job = self.farm.store.get(job_id)
        self.assertEqual(job["state"], "queued")
        self.assertEqual(job["remaining"], 1)
        self.assert_nothing_sent()

    def test_direct_settings_send_once_only_to_selected_device(self):
        self.lab.ready()
        plate_id = self.select_plate_15()
        destination = self.lab.nodes[1]

        def configure(dialog):
            self.assertTrue(dialog.direct)
            self.assertEqual(dialog.plate["id"], plate_id)
            row = next(row for row, device in enumerate(dialog.devices) if device["id"] == destination.key)
            dialog.grid.selectRow(row)
            self.click(dialog.flow)
            self.assertTrue(dialog.save.isEnabled())
            self.assertEqual(dialog.save.text(), "发送并开打")
            self.assert_nothing_sent()
            self.click(dialog.save)

        self.modal_flow(lambda: self.click(self.window.library._direct_button), (Schedule, configure),
                        await_dispatch=True)

        [(device, run)] = self.farm.store.active().items()
        self.assertEqual(device, destination.key)
        self.assertEqual(self.farm.store.get(run["job"])["remaining"], 0)
        [(_, request)] = destination.requests
        self.assertEqual(request["param"], "Metadata/plate_15.gcode")
        self.assertTrue(request["bed_leveling"])
        self.assertFalse(request["flow_cali"])
        self.assertEqual(self.lab.nodes[0].requests, [])

    def test_cancel_direct_settings_never_enters_queue_or_sends(self):
        self.lab.ready()
        plate_id = self.select_plate_15()

        def configure(dialog):
            self.assertTrue(dialog.direct)
            self.assertEqual(dialog.plate["id"], plate_id)
            self.assertTrue(dialog.bed.isChecked())
            self.assertTrue(dialog.flow.isChecked())
            self.assertTrue(dialog.save.isEnabled())
            self.click(self.button(dialog, "取消"))

        with patch.object(self.farm, "dispatch_batch", wraps=self.farm.dispatch_batch) as dispatch:
            self.modal_flow(
                lambda: self.click(self.window.library._direct_button),
                (Schedule, configure),
                await_dispatch=True,
            )
            dispatch.assert_not_called()
        self.assertEqual(self.farm.store.jobs(history=True), [])
        self.assertFalse(self.farm.store.in_use(plate_id))
        self.assert_nothing_sent()

    def test_direct_print_with_revoked_permission_leaves_no_pending_job(self):
        self.lab.ready()
        self.select_plate_15()

        def configure(dialog):
            self.assertTrue(dialog.save.isEnabled())
            self.farm.authorize(self.lab.keys, False)
            self.click(dialog.save)

        self.modal_flow(lambda: self.click(self.window.library._direct_button), (Schedule, configure),
                        await_dispatch=True)
        self.assertEqual(self.farm.store.jobs(), [])
        self.assert_nothing_sent()

    def test_failed_direct_print_leaves_no_pending_job(self):
        self.lab.ready()
        plate_id = self.select_plate_15()
        for node in self.lab.nodes:
            node.fail = "upload"

        self.modal_flow(lambda: self.click(self.window.library._direct_button),
                        (Schedule, lambda dialog: self.click(dialog.save)), await_dispatch=True)

        [run] = self.farm.store.runs()
        self.assertEqual(run["state"], "rejected")
        self.assertEqual(self.farm.store.jobs(), [])
        self.assertFalse(self.farm.store.in_use(plate_id))
        self.assert_nothing_sent()


if __name__ == "__main__":
    unittest.main()

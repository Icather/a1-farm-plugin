"""Run the real Qt workflow against Lab only, with no printer or credential access."""

from collections import deque
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtTest, QtWidgets
except ImportError:
    QtWidgets = None

from support import Lab, package

if QtWidgets is not None:
    from farm.jobs_ui import Preflight, QueuePage, Schedule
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
            QtTest.QTest.qWait(10)
        self.assertTrue(predicate(), "Qt interaction did not finish in time")

    def button(self, widget, text):
        return next(button for button in widget.findChildren(QtWidgets.QPushButton) if button.text() == text)

    def modal_flow(self, trigger, *expected):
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
            if not waiting or not isinstance(modal, waiting[0][0]):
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

    def cancel_preflight(self, dialog):
        self.assertGreater(dialog.grid.rowCount(), 0)
        self.assertIn("第 15 盘", dialog.grid.item(0, 1).text())
        self.assertEqual(dialog.grid.item(0, 3).text(), "热床调平、流量动态校准")
        self.assertFalse(dialog.start.isEnabled())
        QtTest.QTest.keyClick(dialog.reviewed, QtCore.Qt.Key.Key_Space)
        self.assertTrue(dialog.start.isEnabled())
        self.click(self.button(dialog, "返回"))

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

    def test_preflight_uses_only_the_selected_devices_prediction_library(self):
        self.lab.ready()
        plate = next(p for p in self.farm.library.list_plates() if p["plate"] == 15)
        self.farm.enqueue(plate["id"], 2)
        offers = self.farm.plan()
        self.assertEqual(len(offers), 2)
        expected = {d["id"]: d["profile"] for d in self.farm.devices()}
        with patch.object(self.lab, "analyze", wraps=self.lab.analyze) as analyze:
            dialog = Preflight(self.window, offers)
            dialog.show()
            try:
                for row in (0, 1):
                    dialog.grid.selectRow(row)
                    self.wait_for(lambda index=row: index in dialog.history)
                    self.assertIn(offers[row]["printer"], dialog.risk.text())
                    self.assertIn("1 次炸单", dialog.risk.text())
                    self.assertEqual(analyze.call_args.kwargs["profile"], expected[offers[row]["device"]])
                dialog.grid.selectRow(0)
                self.assertEqual(analyze.call_count, 2)
            finally:
                dialog.reject()
                dialog.deleteLater()
        self.assert_nothing_sent()

    def test_cancel_queued_preflight_after_review_keeps_job_without_sending(self):
        self.lab.ready()
        plate_id = self.select_plate_15()
        job_id = self.queue_selected()
        self.assertEqual(self.farm.store.get(job_id)["plate"], plate_id)
        with patch.object(self.farm, "dispatch_batch", wraps=self.farm.dispatch_batch) as dispatch:
            self.modal_flow(lambda: self.click(self.window.queue.send), (Preflight, self.cancel_preflight))
            dispatch.assert_not_called()
        job = self.farm.store.get(job_id)
        self.assertEqual(job["state"], "queued")
        self.assertEqual(job["remaining"], 1)
        self.assertTrue(job["options"]["bed_leveling"])
        self.assertTrue(job["options"]["flow_cali"])
        self.assertEqual(self.window.queue.current()["id"], job_id)
        self.assert_nothing_sent()

    def test_cancel_direct_preflight_leaves_no_pending_job_and_never_sends(self):
        self.lab.ready()
        plate_id = self.select_plate_15()

        def configure(dialog):
            self.assertTrue(dialog.direct)
            self.assertEqual(dialog.plate["id"], plate_id)
            self.assertTrue(dialog.bed.isChecked())
            self.assertTrue(dialog.flow.isChecked())
            self.assertTrue(dialog.save.isEnabled())
            self.click(dialog.save)

        with patch.object(self.farm, "dispatch_batch", wraps=self.farm.dispatch_batch) as dispatch:
            self.modal_flow(
                lambda: self.click(self.window.library._direct_button),
                (Schedule, configure),
                (Preflight, self.cancel_preflight),
            )
            dispatch.assert_not_called()
        [history] = self.farm.store.jobs(history=True)
        self.assertEqual(history["plate"], plate_id)
        self.assertEqual(history["state"], "cancelled")
        self.assertEqual(history["remaining"], 0)
        self.assertEqual(self.farm.store.jobs(), [])
        self.assertFalse(self.farm.store.in_use(plate_id))
        self.assert_nothing_sent()


if __name__ == "__main__":
    unittest.main()

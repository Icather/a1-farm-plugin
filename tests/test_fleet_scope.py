"""Fleet scope regressions with five simulated printers and offscreen widgets."""

import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from support import Lab

try:
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    from farm.orders_ui import submit_order
except ModuleNotFoundError as error:
    if error.name not in {"PySide6", "a1risk", "a1risk.workspace_ui"}:
        raise
    QT_HOST = False
else:
    QT_HOST = True
    from farm.jobs_ui import Schedule
    from farm.order_widgets import target_choices
    from farm.widgets import choose, select_rows
    from farm.window import Window


@unittest.skipUnless(QT_HOST, "需要 PySide6 和支持 API 2 的 a1risk")
class FleetScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.lab = Lab(root, count=5)
        self.farm = self.lab.farm
        self.plate = self.lab.import_plate()["id"]
        # Leave enough capacity for all five, so a scheduling limit cannot mask extra copies.
        self.farm.store.configure(heating=5, wifi=5)
        self.lab.ready()
        self.addCleanup(self.assert_no_device_commands)

    def assert_no_device_commands(self):
        for node in self.lab.nodes:
            self.assertFalse(node.uploads)
            self.assertFalse(node.requests)
            self.assertFalse(node.commands)

    def offered_devices(self, job):
        return [offer["device"] for offer in self.farm.plan(jobs=[job])]

    def queue_window(self):
        window = Window(self.farm)
        window.tick.stop()

        def close():
            window.close()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)

        self.addCleanup(close)
        return window

    def enqueue_two(self, window, configure):
        def complete_dialog(dialog):
            configure(dialog)
            dialog.copies.setValue(2)
            dialog.validate()
            return dialog.result()

        with (
            patch.object(Schedule, "exec", complete_dialog),
            patch.object(window.runner, "start"),
            patch("farm.window.notice") as notice,
        ):
            window.library.enqueue.emit(self.plate)

        notice.assert_not_called()
        return window.queue.current()

    def order(self, copies, scope):
        [job] = submit_order(self.farm, [(self.plate, copies, scope, {})], {})
        return job

    def test_two_order_copies_are_total_across_five_ready_printers(self):
        devices = self.farm.devices()
        self.assertEqual(len(devices), 5)
        self.assertTrue(all(device["clear"] for device in devices))
        automatic, _ = target_choices(devices)[0]
        job = self.order(2, automatic)

        record = self.farm.store.get(job)
        self.assertEqual((record["copies"], record["remaining"]), (2, 2))
        self.assertEqual((record["targets"], record["team"]), ([], ""))
        offered = self.offered_devices(job)
        self.assertEqual(len(offered), 2)
        self.assertEqual(len(set(offered)), 2)
        self.assertLessEqual(set(offered), set(self.lab.keys))

        failed = offered[0]
        self.lab.mapping[failed].fail = "status"
        self.farm.refresh(failed)
        replacement = self.offered_devices(job)
        self.assertEqual(len(replacement), 2)
        self.assertEqual(len(set(replacement)), 2)
        self.assertNotIn(failed, replacement)

    def test_normal_enqueue_defaults_to_all_after_selecting_one_dashboard_printer(self):
        window = self.queue_window()
        selected = self.lab.keys[0]
        select_rows(window.dashboard.grid, [selected])
        self.assertEqual([device["id"] for device in window.dashboard.chosen()], [selected])
        dialogs = []

        def record_scope(dialog):
            dialogs.append((dialog.mode.currentData(), dialog.scope(), dialog.grid.rowCount()))

        job = self.enqueue_two(window, record_scope)
        self.assertEqual(dialogs, [("all", ([], ""), 5)])
        self.assertEqual((job["copies"], job["targets"], job["team"]), (2, [], ""))
        self.assertEqual(len(set(self.offered_devices(job["id"]))), 2)

    def test_order_keeps_an_explicit_group_or_printer(self):
        first, second, single, *_ = self.lab.keys
        for key in (first, second):
            self.farm.customize(key, group="东区")
        self.lab.ready()

        grouped_job = self.order(2, "g:东区")
        grouped = self.farm.store.get(grouped_job)
        self.assertEqual((grouped["targets"], grouped["team"]), ([], "东区"))
        self.assertCountEqual(self.offered_devices(grouped_job), [first, second])

        single_job = self.order(2, "d:" + single)
        targeted = self.farm.store.get(single_job)
        self.assertEqual((targeted["targets"], targeted["team"], targeted["remaining"]), ([single], "", 2))
        self.assertEqual(self.offered_devices(single_job), [single])

    def test_queue_keeps_an_explicit_group_or_printer(self):
        first, second, single, *_ = self.lab.keys
        for key in (first, second):
            self.farm.customize(key, group="东区")
        self.lab.ready()
        window = self.queue_window()

        def choose_group(dialog):
            choose(dialog.mode, "group")
            choose(dialog.group, "东区")

        def choose_printer(dialog):
            choose(dialog.mode, "single")
            select_rows(dialog.grid, [single])

        for configure, scope, offers in (
            (choose_group, ([], "东区"), [first, second]),
            (choose_printer, ([single], ""), [single]),
        ):
            with self.subTest(scope=scope):
                job = self.enqueue_two(window, configure)
                self.assertEqual((job["targets"], job["team"]), scope)
                self.assertCountEqual(self.offered_devices(job["id"]), offers)


if __name__ == "__main__":
    unittest.main()

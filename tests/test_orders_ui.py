"""Run both released API 2 workspaces in a temporary offscreen host."""

import os
import json
from pathlib import Path
import socket
import sqlite3
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtTest, QtWidgets
    from a1risk.plugin_ui import Extensions
    from a1risk.plugins import Registry, inspect_package
    from a1risk.workspace_ui import SideRail
except ModuleNotFoundError as error:
    if (error.name or "").split(".", 1)[0] not in {"PySide6", "a1risk"}:
        raise
    QT_HOST = False
else:
    QT_HOST = True
    from build_plugin import _write_package, V2_SOURCE_ONLY
    from support import Lab, package


ORDERS = "a1_print_orders"
QUEUE = "a1_print_queue"


if QT_HOST:

    class _Host(QtWidgets.QWidget):
        def __init__(self, root, registry):
            super().__init__()
            self.root = root
            root.mkdir(parents=True)
            layout = QtWidgets.QHBoxLayout(self)
            self.rail = SideRail(self)
            self.pages = QtWidgets.QStackedWidget(self)
            layout.addWidget(self.rail)
            layout.addWidget(self.pages, 1)
            view = QtWidgets.QWidget()
            column = QtWidgets.QVBoxLayout(view)
            view.path, view.data = None, None
            view.results = QtWidgets.QFrame(view)
            column.addWidget(view.results)
            view.plates = QtWidgets.QComboBox(view)
            column.addWidget(view.plates)
            view.plugin_actions = QtWidgets.QHBoxLayout()
            column.addLayout(view.plugin_actions)
            column.addStretch()
            self.prediction = view
            self.pages.addWidget(view)
            self.extensions = Extensions(self, self.rail.manage, registry, rail=self.rail)
            self.resize(1360, 880)


@unittest.skipUnless(QT_HOST, "需要 PySide6 和支持 API 2 的 a1risk")
class OrdersUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        staged = Path(cls.enterClassContext(TemporaryDirectory())).resolve()
        # This regression target represents the pre-board pair and never enters a release.
        repo = Path(__file__).resolve().parents[1]
        cls.packages = {}
        for key, stem, display in ((ORDERS, "orders", "打印下单"), (QUEUE, "queue", "队列管理")):
            old = repo / "dist" / (display + "_v2.6.1.a1plugin")
            expected = {QUEUE: "7fa8b780a38f034549b96084627b2a54b0d7ed25327e0e6698b8844e02ae9397",
                        ORDERS: "e170cab6fd06ca9226ffd4d26981f41327ba50d63e59041ce4a7a1d63a1e7b48"}[key]
            if old.exists():
                pkg = inspect_package(old)
                if pkg.digest != expected:
                    raise AssertionError("历史回归包已变动")
                cls.packages[key] = (pkg, pkg.digest)
            else:
                files = {"plugin.json": (repo / "manifests" / (stem + ".json")).read_bytes()}
                for mod in V2_SOURCE_ONLY:
                    name = "__init__" if mod == "legacy_v2" else mod
                    files[f"plugin/{name}.py"] = (repo / "farm" / (mod + ".py")).read_bytes()
                path = staged / (stem + ".a1plugin")
                digest = _write_package(path, files)
                cls.packages[key] = (inspect_package(path), digest)
        if set(cls.packages) != {ORDERS, QUEUE}:
            raise AssertionError("需要两个真实插件包")

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.host_number = 0
        for name in ("connect", "connect_ex", "sendto", "recvfrom", "bind"):
            guard = self.enterContext(
                patch.object(socket.socket, name, side_effect=AssertionError("仅允许离屏本机测试"))
            )
            self.addCleanup(guard.assert_not_called)
        try:
            import win32cred
        except ImportError:
            pass
        else:
            for name in ("CredRead", "CredWrite", "CredDelete"):
                guard = self.enterContext(
                    patch.object(win32cred, name, side_effect=AssertionError("不得访问本机凭据"))
                )
                self.addCleanup(guard.assert_not_called)
        self.warnings = []
        for method in ("warning", "critical", "information"):
            self.enterContext(
                patch.object(
                    QtWidgets.QMessageBox,
                    method,
                    side_effect=lambda _, title, text: self.warnings.append((title, text)),
                )
            )

    def host(self, *keys):
        self.host_number += 1
        root = self.work / f"宿主{self.host_number}"
        registry = Registry(root / "注册表")
        for key in keys:
            registry.install(*self.packages[key])
        host = _Host(root / "临时数据", registry)
        host.show()
        self.addCleanup(self.close_host, host)
        return host

    def close_host(self, host):
        ext = host.extensions
        self.wait_for(lambda: all(view.can_close() for view in ext.opened.values()))
        self.assertTrue(ext.shutdown())
        self.assertFalse(ext.services)
        host.close()
        host.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.assertEqual(self.warnings, [])

    def wait_for(self, check, timeout=5000):
        timer = QtCore.QElapsedTimer()
        timer.start()
        while not check() and timer.elapsed() < timeout:
            QtTest.QTest.qWait(10)
        self.assertTrue(check(), "离屏交互未在预期时间内完成")

    def launch(self, host, key):
        ext = host.extensions
        self.assertTrue(ext.launch(key), self.warnings)
        view = ext.opened[key]
        self.assertFalse(view.isWindow())
        self.assertIs(host.pages.currentWidget(), ext.containers[key])
        self.assertEqual(view.farm.root, host.root / "插件数据" / "a1_local_farm")
        return view

    def submit(self, panel):
        self.assertTrue(panel.submit_btn.isEnabled())
        panel.submit_btn.click()
        self.wait_for(lambda: not panel.runner.active)

    @staticmethod
    def choose(combo, value):
        index = combo.findData(value)
        if index < 0:
            raise AssertionError(f"没有目标选项：{value}")
        combo.setCurrentIndex(index)

    def fixture(self, host, panel, numbers=(2, 15)):
        plates = panel.farm.library.import_file(package(host.root, numbers=numbers))
        panel.sync()
        return plates

    def modal(self, trigger, title, respond):
        failures, seen = [], []
        elapsed = QtCore.QElapsedTimer()
        elapsed.start()
        timer = QtCore.QTimer()

        def act():
            dialog = self.app.activeModalWidget()
            if dialog is None:
                return
            if dialog.windowTitle() != title and elapsed.elapsed() <= 3000:
                return
            timer.stop()
            try:
                self.assertEqual(dialog.windowTitle(), title)
                seen.append(dialog)
                respond(dialog)
            except Exception as error:
                failures.append(error)
            finally:
                if isinstance(dialog, QtWidgets.QDialog) and dialog.isVisible():
                    dialog.reject()

        timer.timeout.connect(act)
        timer.start(10)
        try:
            trigger()
        finally:
            timer.stop()
        if failures:
            raise failures[0]
        self.assertEqual(len(seen), 1, f"未打开 {title}")

    def pick_from_catalog(self, panel, numbers):
        def choose(dialog):
            self.assertFalse(dialog.ok.isEnabled())
            for number in numbers:
                dialog.search.setText(f"第 {number} 盘")
                self.assertEqual(dialog.grid.rowCount(), 1)
                idx = dialog.grid.model().index(0, 5)
                rect = dialog.grid.visualRect(idx)
                QtTest.QTest.mouseClick(
                    dialog.grid.viewport(), QtCore.Qt.MouseButton.LeftButton, pos=rect.center()
                )
            self.assertTrue(dialog.ok.isEnabled())
            dialog.ok.click()

        self.modal(panel.library_btn.click, "从切片库选盘", choose)
        self.assertEqual({row.plate["plate"] for row in panel.cart.values()}, set(numbers))

    def assert_no_dispatch(self, farm):
        self.assertEqual(farm.store.runs(), [])
        self.assertEqual(farm.store.active(), {})

    def test_disclosure_clips_without_squeezing_or_losing_choices(self):
        host = self.host(ORDERS)
        panel = self.launch(host, ORDERS)
        previous = self.app.property("a1ReduceMotion")
        self.addCleanup(self.app.setProperty, "a1ReduceMotion", previous)
        self.app.setProperty("a1ReduceMotion", False)
        panel.advanced.click()
        self.wait_for(lambda: panel.extra.isVisible() and panel.extra.maximumHeight() > 10000)
        panel.hold.click()
        chosen = panel.hold.isChecked()
        full = panel.extra_body.height()
        self.assertGreater(full, 60)
        panel.advanced.click()
        anim = getattr(panel.extra, "_ease_reveal", None)
        if anim is not None:
            anim.setCurrentTime(66)
            self.app.processEvents()
            self.assertLess(panel.extra.height(), full)
            self.assertEqual(panel.extra_body.height(), full)
            self.assertLess(panel.lapse.geometry().bottom(), panel.hold.geometry().top())
        panel.advanced.click()
        self.wait_for(lambda: panel.extra.isVisible() and panel.extra.maximumHeight() > 10000)
        self.assertEqual(panel.hold.isChecked(), chosen)
        panel.advanced.click()
        self.wait_for(panel.extra.isHidden)
        self.assertEqual(panel.extra.maximumHeight(), 16777215)

    def test_orders_alone_keeps_unsubmitted_draft_and_clears_after_submit(self):
        host = self.host(ORDERS)
        ext = host.extensions
        panel = self.launch(host, ORDERS)
        self.assertFalse(ext.available(QUEUE))
        self.assertTrue(panel.queue_btn.isHidden())
        [plate] = self.fixture(host, panel, (15,))
        self.pick_from_catalog(panel, [15])
        panel.cart[plate["id"]].step.count.setValue(3)
        pid = panel.farm.store.save_project("工装")
        panel.sync()
        self.choose(panel.project, pid)
        panel.name.setText("重开草稿")
        panel.note.setText("装配前检查")
        panel.level.setChecked(False)
        draft = panel.draft

        self.assertTrue(ext.close_page(ORDERS))
        self.assertTrue(draft.exists())
        self.assertFalse(ext.services)
        panel = self.launch(host, ORDERS)
        self.assertEqual(panel.cart[plate["id"]].step.count.value(), 3)
        self.assertEqual(panel.name.text(), "重开草稿")
        self.assertEqual(panel.note.text(), "装配前检查")
        self.assertFalse(panel.level.isChecked())
        self.assertTrue(panel.flow.isChecked())
        self.assertEqual(panel.farm.store.jobs(history=True), [])

        self.submit(panel)
        [job] = panel.farm.store.jobs()
        self.assertEqual(job["copies"], 3)
        self.assertEqual(job["order_name"], "重开草稿")
        self.assertEqual(job["project"], "工装")
        self.assertEqual(job["note"], "装配前检查")
        self.assertEqual([job["options"]["bed_leveling"], job["options"]["flow_cali"]], [False, True])
        self.assertFalse(panel.cart)
        self.assertFalse(draft.exists())
        self.assertTrue(panel.jump.isHidden())
        self.assertEqual(set(ext.opened), {ORDERS})
        self.assert_no_dispatch(panel.farm)
        self.assertTrue(ext.close_page(ORDERS))
        self.assertFalse(self.launch(host, ORDERS).cart)

    def test_both_open_orders_share_session_and_survive_either_close_order(self):
        for first, second in ((ORDERS, QUEUE), (QUEUE, ORDERS)):
            with self.subTest(first=first):
                host = self.host(ORDERS, QUEUE)
                ext = host.extensions
                a = self.launch(host, first)
                b = self.launch(host, second)
                self.assertIs(a.farm, b.farm)
                self.assertIs(a.session, b.session)
                self.assertEqual(len(ext.services), 1)
                farm = a.farm
                order_panel = ext.opened[ORDERS]
                queue_panel = ext.opened[QUEUE]
                [plate] = self.fixture(host, order_panel, (15,))
                self.assertEqual(queue_panel.farm.library.get(plate["id"])["plate"], 15)
                self.wait_for(a.can_close)
                self.assertTrue(ext.close_page(first))
                self.assertEqual(set(ext.opened), {second})
                self.assertFalse(farm.stop.is_set())
                self.assertEqual(len(ext.services), 1)
                if second == ORDERS:
                    b.add_ids([plate["id"]])
                    self.submit(b)
                else:
                    farm.enqueue(plate["id"])
                    b.sync()
                    self.assertEqual(len(b.queue.rows), 1)
                self.assertEqual(len(farm.store.jobs()), 1)
                reopened = self.launch(host, first)
                self.assertIs(reopened.farm, farm)
                self.assert_no_dispatch(farm)
                self.wait_for(b.can_close)
                self.assertTrue(ext.close_page(second))
                self.wait_for(reopened.can_close)
                self.assertTrue(ext.close_page(first))
                self.assertTrue(farm.stop.is_set())
                self.assertFalse(ext.services)

    def test_prediction_button_imports_exact_plate_and_duplicate_keeps_quantity(self):
        host = self.host(ORDERS, QUEUE)
        ext = host.extensions
        view = host.prediction
        view.path = package(host.root, numbers=(2, 15))
        view.data = {"synthetic": True}
        view.plates.addItem("第 15 盘", 15)
        ext.update_prediction()
        self.assertEqual(set(ext.actions), {ORDERS})
        action = ext.actions[ORDERS]
        self.assertEqual(action.text(), "用这盘下单")
        self.assertFalse(action.isHidden())
        action.click()
        panel = ext.opened[ORDERS]
        self.wait_for(lambda: not panel.runner.active)
        [row] = panel.cart.values()
        self.assertEqual(row.plate["plate"], 15)
        self.assertEqual({plate["plate"] for plate in panel.farm.library.list_plates()}, {2, 15})
        row.step.count.setValue(4)
        ext.leave()
        host.pages.setCurrentWidget(view)
        action.click()
        self.wait_for(lambda: not panel.runner.active)
        self.assertEqual(list(panel.cart.values()), [row])
        self.assertEqual(row.step.count.value(), 4)
        self.assertEqual(panel.farm.store.jobs(), [])
        self.assert_no_dispatch(panel.farm)

    def test_multi_plate_settings_submit_fail_atomically_then_navigate_to_queue(self):
        host = self.host(ORDERS, QUEUE)
        panel = self.launch(host, ORDERS)
        lab = Lab(host.root / "合成设备")
        lab.farm = panel.farm
        farm = panel.farm
        farm.context.profiles = lab.profiles
        farm.gateway = lab
        farm.customize(lab.keys[0], group="东区")
        farm.customize(lab.keys[1], group="西区")
        first, second = self.fixture(host, panel)
        self.pick_from_catalog(panel, [2, 15])
        panel.name.setText("装配配套")
        panel.owner.setText("测试组")
        panel.note.setText("零件分别装袋")
        panel.due.setText("2028-02-29")
        self.choose(panel.target, "g:东区")
        self.choose(panel.cart[second["id"]].target, "d:" + lab.keys[1])
        panel.cart[first["id"]].step.count.setValue(2)
        panel.cart[second["id"]].step.count.setValue(5)
        panel.level.setChecked(True)
        panel.flow.setChecked(False)
        writes = []
        insert_job = farm.store._insert_job

        def fail_after_write(*args):
            result = insert_job(*args)
            writes.append(result)
            if len(writes) == 2:
                raise sqlite3.IntegrityError("synthetic transaction failure")
            return result

        with patch.object(farm.store, "_insert_job", side_effect=fail_after_write):
            self.submit(panel)
        self.assertEqual(len(writes), 2)
        self.assertEqual(farm.store.jobs(history=True), [])
        with farm.store.db(False) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM orders").fetchone()[0], 0)
        self.assertTrue(panel.draft.exists())
        self.assertSetEqual(set(panel.cart), {first["id"], second["id"]})
        self.assertIn("未完成", panel.message.text())

        self.submit(panel)
        jobs = {job["plate"]: job for job in farm.store.jobs()}
        a, b = jobs[first["id"]], jobs[second["id"]]
        self.assertEqual((a["copies"], a["team"], a["targets"]), (2, "东区", []))
        self.assertEqual((b["copies"], b["team"], b["targets"]), (5, "", [lab.keys[1]]))
        self.assertTrue(a["order_id"])
        self.assertEqual(a["order_id"], b["order_id"])
        for job in jobs.values():
            self.assertEqual(
                (job["order_name"], job["owner"], job["note"], job["due"]),
                ("装配配套", "测试组", "零件分别装袋", "2028-02-29"),
            )
            self.assertTrue(job["options"]["bed_leveling"])
            self.assertFalse(job["options"]["flow_cali"])
        self.assertFalse(panel.cart)
        self.assertFalse(panel.draft.exists())
        self.assertTrue(panel.jump.isVisible())
        panel.jump.click()
        queue = host.extensions.opened[QUEUE]
        self.assertIs(queue.farm, farm)
        self.assertIs(host.pages.currentWidget(), host.extensions.containers[QUEUE])
        self.assertEqual(queue.stack.currentWidget(), queue.queue)
        self.assertEqual(set(queue.queue.rows), {a["id"], b["id"]})
        self.assertEqual(queue.queue.current()["id"], panel.last_keys[0])
        self.assertEqual(list(queue.queue.rows), [a["id"], b["id"]])
        self.assertEqual(queue.queue.grid.item(0, 0).text().splitlines()[0].count("盘"), 1)
        queue.queue.grid.selectRow(list(queue.queue.rows).index(b["id"]))
        queue.queue.locate.click()
        self.assertIs(queue.stack.currentWidget(), queue.dashboard)
        self.assertEqual([d["id"] for d in queue.dashboard.chosen()], [lab.keys[1]])
        queue.page(2)
        queue.queue.grid.selectRow(list(queue.queue.rows).index(a["id"]))
        queue.queue.locate.click()
        self.assertEqual(queue.dashboard.group.currentData(), "东区")
        self.assertEqual(queue.dashboard.visible_ids, [lab.keys[0]])
        self.assertFalse(queue.dashboard.chosen())
        queue.page(2)
        queue.queue.scopes["ready"].click()
        self.assertEqual(queue.queue.grid.rowCount(), 0)
        queue.queue.scopes["pending"].click()
        self.assertEqual(queue.queue.grid.rowCount(), 2)
        self.assertEqual(lab.calls, 0)
        self.assert_no_dispatch(farm)

    def test_repeating_a_past_order_only_populates_a_fresh_draft(self):
        host = self.host(ORDERS, QUEUE)
        panel = self.launch(host, ORDERS)
        first, second = self.fixture(host, panel)
        ids = panel.farm.store.add_many(
            [
                {"plate": first, "copies": 2, "settings": {"bed_leveling": False, "flow_cali": False}},
                {"plate": second, "copies": 4, "settings": {"bed_leveling": False}},
            ],
            owner="申请人甲",
            order_name="旧订单",
            note="保留备注",
            due="2028-02-29",
            hold=True,
        )
        panel.sync()

        def repeat(dialog):
            self.assertEqual(dialog.grid.rowCount(), 1)
            self.assertTrue(dialog.again.isEnabled())
            dialog.again.click()

        self.modal(panel.history.click, "订单记录", repeat)
        self.assertEqual(
            {key: row.step.count.value() for key, row in panel.cart.items()},
            {first["id"]: 2, second["id"]: 4},
        )
        self.assertEqual(
            (panel.name.text(), panel.owner.text(), panel.note.text()), ("旧订单", "申请人甲", "保留备注")
        )
        self.assertFalse(panel.due.text())
        self.assertTrue(panel.level.isChecked())
        self.assertTrue(panel.flow.isChecked())
        self.assertFalse(panel.hold.isChecked())
        self.assertEqual([job["id"] for job in panel.farm.store.jobs()], ids)
        panel.save_draft()
        self.assertTrue(panel.draft.exists())
        self.assert_no_dispatch(panel.farm)

    def test_queue_reorder_navigates_to_an_unsent_order_draft(self):
        host = self.host(ORDERS, QUEUE)
        queue = self.launch(host, QUEUE)
        [plate] = self.fixture(host, queue, (15,))
        [key] = queue.farm.store.add_many(
            [{"plate": plate, "copies": 4}],
            order_name="队列历史",
            note="合成备注",
            hold=True,
        )
        queue.farm.store.edit(key, state="cancelled")
        queue.queue.focus_jobs([key])
        self.assertTrue(queue.queue.repeat.isEnabled())
        queue.queue.repeat.click()
        panel = host.extensions.opened[ORDERS]
        self.assertIs(host.pages.currentWidget(), host.extensions.containers[ORDERS])
        self.assertEqual(panel.cart[plate["id"]].step.count.value(), 4)
        self.assertEqual(panel.name.text(), "队列历史")
        self.assertEqual(panel.note.text(), "合成备注")
        self.assertEqual(queue.farm.store.jobs(), [])
        self.assertEqual([job["id"] for job in queue.farm.store.jobs(history=True)], [key])
        self.assert_no_dispatch(panel.farm)

    def test_uninstall_removes_package_and_keeps_shared_store_and_draft(self):
        host = self.host(ORDERS, QUEUE)
        ext = host.extensions
        panel = self.launch(host, ORDERS)
        [plate] = self.fixture(host, panel, (15,))
        panel.add_ids([plate["id"]])
        panel.cart[plate["id"]].step.count.setValue(2)
        self.submit(panel)
        panel.add_ids([plate["id"]])
        panel.cart[plate["id"]].step.count.setValue(4)
        panel.name.setText("卸载前草稿")
        farm = panel.farm
        draft = panel.draft
        queue = self.launch(host, QUEUE)
        with patch("a1risk.plugin_ui.question", return_value=False) as confirm:
            ext.remove(ORDERS)
            confirm.assert_not_called()
        self.assertEqual(ext.registry.keys(), [QUEUE])
        self.assertNotIn(ORDERS, ext.opened)
        self.assertFalse(list(ext.registry.root.glob(ORDERS + ".*.a1plugin")))
        self.assertIs(ext.opened[QUEUE], queue)
        self.assertFalse(farm.stop.is_set())
        self.assertTrue(draft.is_file())
        self.assertEqual(farm.store.jobs()[0]["copies"], 2)
        self.assertTrue(farm.library.verify(plate["id"]).is_file())

        self.wait_for(queue.can_close)
        with patch("a1risk.plugin_ui.question", return_value=False) as confirm:
            ext.remove(QUEUE)
            confirm.assert_not_called()
        self.assertFalse(ext.registry.keys())
        self.assertFalse(ext.services)
        self.assertTrue(farm.store.path.is_file())
        self.assertTrue(draft.is_file())
        self.assert_no_dispatch(farm)

        ext.registry.install(*self.packages[ORDERS])
        ext.reload()
        recovered = self.launch(host, ORDERS)
        self.assertEqual(recovered.name.text(), "卸载前草稿")
        self.assertEqual(recovered.cart[plate["id"]].step.count.value(), 4)
        self.assertEqual(recovered.farm.store.jobs()[0]["copies"], 2)

    def ai_result(self, module, page, tool, before):
        self.assertEqual(before["status"], "accepted")
        query = tool.split(".", 1)[0] + ".operation"
        key = {"operation_id": before["operation_id"]}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.app.processEvents()
            result = module.ai_call(page, query, key)
            if result["status"] in {"completed", "failed", "cancelled"}:
                return result
            time.sleep(0.01)
        self.fail(f"{tool} 未完成，状态 {result['status']}，后台 {list(page.runner.active)}")

    def test_ai_order_and_queue_share_real_draft_and_store(self):
        host = self.host(ORDERS, QUEUE)
        order = self.launch(host, ORDERS)
        queue = self.launch(host, QUEUE)
        ordering = self.packages[ORDERS][0].module()
        scheduling = self.packages[QUEUE][0].module()
        [plate] = self.fixture(host, order, (15,))
        for module, plugin, prefix in (
            (ordering, ORDERS, "orders."), (scheduling, QUEUE, "queue.")
        ):
            specs = module.ai_tools(plugin)
            self.assertTrue(specs)
            self.assertTrue(all(t["name"].startswith(prefix) and
                                t["inputSchema"]["additionalProperties"] is False for t in specs))
            self.assertEqual(len(specs), len({t["name"] for t in specs}))
        self.assertEqual(scheduling.ai_call(queue, "orders.draft", {}), {"status": "not_found"})

        draft = ordering.ai_call(order, "orders.draft", {})
        old = draft["revision"]
        args = {"revision": old, "lines": [{"plate_id": plate["id"], "copies": 4}]}
        bad = ordering.ai_call(order, "orders.draft_lines", {**args, "extra": True})
        self.assertEqual(bad["status"], "failed")
        result = self.ai_result(ordering, order, "orders.draft_lines",
                                ordering.ai_call(order, "orders.draft_lines", args))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(order.cart[plate["id"]].step.count.value(), 4)
        self.assertEqual(ordering.ai_call(order, "orders.submit", {"revision": old})["status"], "failed")

        order.owner.setText("合成私有申请人")
        order.note.setText("合成私有备注")
        draft = ordering.ai_call(order, "orders.draft", {})
        receipt = self.ai_result(ordering, order, "orders.submit",
                                 ordering.ai_call(order, "orders.submit", {"revision": draft["revision"]}))
        self.assertEqual(receipt["status"], "completed", receipt)
        [job] = receipt["result"]["job_ids"]
        read = self.ai_result(scheduling, queue, "queue.jobs",
                              scheduling.ai_call(queue, "queue.jobs", {"job_id": job}))
        self.assertEqual(read["status"], "completed", read)
        self.assertEqual(read["result"]["items"][0]["copies"], 4)
        self.assertNotIn("合成私有", json.dumps(read, ensure_ascii=False))
        self.assert_no_dispatch(queue.farm)

    def simulated_queue(self):
        host = self.host(QUEUE)
        queue = self.launch(host, QUEUE)
        module = self.packages[QUEUE][0].module()
        lab = Lab(host.root / "模拟设备", count=1)
        lab.root.mkdir(parents=True, exist_ok=True)
        lab.ready()
        queue.farm = lab.farm
        return module, queue, lab, lab.import_plate()

    def test_ai_direct_print_sends_once_and_leaves_no_deferred_work(self):
        module, queue, lab, plate = self.simulated_queue()
        arg = {"plate_id": plate["id"], "device_id": lab.nodes[0].key}
        pending = module.ai_call(queue, "queue.direct_print", arg)
        result = self.ai_result(module, queue, "queue.direct_print", pending)
        self.assertIsNone(self.app.activeModalWidget())
        self.assertEqual(result["result"][0]["status"], "accepted", result)
        self.assertEqual(len(lab.nodes[0].requests), 1)
        second = module.ai_call(queue, "queue.direct_print", arg)
        self.assertEqual(self.ai_result(module, queue, "queue.direct_print", second)["status"], "failed")
        self.assertFalse(any(j["remaining"] for j in lab.farm.store.jobs()))
        self.assertEqual(len(lab.nodes[0].requests), 1)

    def test_ai_dispatch_sends_explicit_ids_without_modal(self):
        module, queue, lab, plate = self.simulated_queue()
        tools = {tool["name"]: tool for tool in module.ai_tools(QUEUE)}
        self.assertNotIn("queue.plan", tools)
        for key in ("queue.dispatch", "queue.direct_print"):
            self.assertEqual(tools[key]["mode"], "write")
            self.assertTrue(tools[key]["external"])
            self.assertFalse(tools[key].get("ui"))
        job = lab.farm.enqueue(plate["id"])
        args = {"job_ids": [job]}
        for invalid in ({}, {"job_ids": []}, {"job_ids": [job, job]}):
            self.assertEqual(module.ai_call(queue, "queue.dispatch", invalid)["status"], "failed")
        self.assertFalse(lab.nodes[0].requests)
        pending = module.ai_call(queue, "queue.dispatch", args)
        self.assertEqual(pending["status"], "accepted", pending)
        self.assertEqual(module.ai_call(queue, "queue.dispatch", args)["status"], "failed")
        result = self.ai_result(module, queue, "queue.dispatch", pending)
        self.assertIsNone(self.app.activeModalWidget())
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(len(lab.nodes[0].requests), 1)
        self.assertEqual(result["result"][0]["status"], "accepted")
        self.assertNotIn(lab.nodes[0].serial, json.dumps(result))
        self.assertNotIn(lab.nodes[0].info["host"], json.dumps(result))
        runs = self.ai_result(module, queue, "queue.runs", module.ai_call(queue, "queue.runs", {
            "device_id": lab.nodes[0].key, "job_id": job, "offset": 1, "limit": 1,
        }))
        self.assertEqual(runs["result"], {"items": [], "total": 1, "limit": 1, "offset": 1})

    def test_ai_backup_and_exports_use_confirmed_local_paths(self):
        host = self.host(QUEUE)
        queue = self.launch(host, QUEUE)
        module = self.packages[QUEUE][0].module()
        queue.farm.store.log("测试导出", "合成隐藏说明", actor="合成劳务姓名")
        path = self.work / "已验证操作.csv"
        payload = {"path": str(path)}
        result = self.ai_result(module, queue, "queue.export_audit",
                                module.ai_call(queue, "queue.export_audit", payload))
        self.assertEqual(result["status"], "completed", result)
        original = path.read_text(encoding="utf-8-sig")
        self.assertIn("测试导出", original)
        self.assertNotIn("合成", original)
        result = self.ai_result(module, queue, "queue.export_audit",
                                module.ai_call(queue, "queue.export_audit", payload))
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(path.read_text(encoding="utf-8-sig"), original)
        self.assertFalse(list(self.work.glob(".a1-export-*")))

        saved = self.work / "已验证备份.zip"
        self.wait_for(queue.can_close)
        result = self.ai_result(module, queue, "queue.backup",
                                module.ai_call(queue, "queue.backup", {"path": str(saved)}))
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(saved.is_file())
        self.assertNotIn(str(saved), json.dumps(result, ensure_ascii=False))
        self.assertFalse(queue.session.exclusive)


if __name__ == "__main__":
    unittest.main()

"""Exercise the public queue AI interface offscreen, using only Lab devices."""

import os
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError:
    QtWidgets = None

from support import Lab

if QtWidgets is not None:
    from farm.legacy_v2 import QUEUE, ai_call, ai_tools
    from farm.ai_queue import tools
    from farm.window import Window


@unittest.skipIf(QtWidgets is None, "PySide6 未安装")
class DirectFarmAITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        for name in ("farm.devices.Gateway.connect", "farm.devices.Gateway._auth"):
            guard = self.enterContext(patch(name, side_effect=AssertionError("Use Lab only")))
            self.addCleanup(guard.assert_not_called)
        self.lab = Lab(self.enterContext(TemporaryDirectory()))
        self.farm = self.lab.farm
        self.a, self.b = self.lab.keys
        context = SimpleNamespace(key=QUEUE, badge=lambda _count: None, available=lambda _key: False)
        self.window = Window(self.farm, context=context)
        self.window.tick.stop()
        self.window.monitor.stop()
        self.addCleanup(tools.operation_sets.pop, self.farm.root, None)
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.library._preview_timer.stop()
        deadline = monotonic() + 3
        while (self.window.runner.active or self.window.library._jobs) and monotonic() < deadline:
            self.app.processEvents()
            sleep(0.01)
        self.assertTrue(self.window.close())
        self.window.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def invoke(self, name, **args):
        result = ai_call(self.window, "queue." + name, args)
        if not isinstance(result, dict):
            return result
        operation_id = result.get("operation_id")
        if operation_id is None:
            return result
        deadline = monotonic() + 3
        while monotonic() < deadline:
            self.app.processEvents()
            result = ai_call(self.window, "queue.operation", {"operation_id": operation_id})
            if result["status"] in ("completed", "failed", "cancelled"):
                return result.get("result", result)
            self.assertIn(result["status"], ("accepted", "running"), result)
            sleep(0.01)
        self.fail(f"queue.{name} did not finish: {result}")

    def forbid_confirmation(self):
        for name in ("farm.dashboard.confirm", "farm.dashboard.notice", "farm.ai_queue.confirm"):
            dialog = self.enterContext(patch(name, return_value=False))
            self.addCleanup(dialog.assert_not_called)
        for method in ("exec", "open"):
            dialog = self.enterContext(patch.object(QtWidgets.QDialog, method, return_value=0))
            self.addCleanup(dialog.assert_not_called)

    def test_descriptors_offer_writes_and_explicit_clear_targets(self):
        descriptors = {tool["name"]: tool for tool in ai_tools(QUEUE)}
        for name in ("authorize", "clear_beds", "camera", "control", "remove_device", "share_stop"):
            with self.subTest(tool=name):
                self.assertEqual(descriptors["queue." + name]["mode"], "write")
        clear = descriptors["queue.clear_beds"]["inputSchema"]
        self.assertEqual(set(clear["properties"]), {"device_ids"})
        self.assertEqual(set(clear["required"]), {"device_ids"})

    def test_dashboard_toggles_only_selected_controls_without_a_second_dialog(self):
        self.forbid_confirmation()
        dash = self.window.dashboard
        self.assertFalse(dash.authorize([]))
        self.assertTrue(dash.authorize([self.farm.get(self.a)]))
        self.assertTrue(self.farm.get(self.a)["controllable"])
        self.assertFalse(self.farm.get(self.b)["controllable"])
        self.assertTrue(dash.authorize([self.farm.get(self.a)]))
        self.assertFalse(self.farm.get(self.a)["controllable"])
        self.assertFalse(self.farm.get(self.b)["controllable"])
        self.assertEqual(self.lab.calls, 0)

    def test_direct_removal_only_targets_the_named_independent_profile(self):
        self.forbid_confirmation()
        with (patch.object(self.farm, "remove_device") as remove,
              patch("farm.ai_queue._devices", return_value=[{"id": self.a, "bound": "plugin"}])):
            self.assertEqual(self.invoke("remove_device", device_id=self.a), {"device_id": self.a})
        remove.assert_called_once_with(self.a)
        self.assertEqual(self.lab.calls, 0)

    def test_authorize_grants_and_revokes_only_the_selected_device(self):
        self.forbid_confirmation()
        self.farm.authorize([self.b], True)
        self.invoke("authorize", device_ids=[self.a], enabled=True)
        self.assertTrue(self.farm.get(self.a)["controllable"])
        self.assertTrue(self.farm.get(self.b)["controllable"])
        self.invoke("authorize", device_ids=[self.a], enabled=False)
        self.assertFalse(self.farm.get(self.a)["controllable"])
        self.assertTrue(self.farm.get(self.b)["controllable"])
        self.assertEqual(self.lab.calls, 0)

    def test_clear_only_releases_selected_device_after_direct_refresh(self):
        self.forbid_confirmation()
        self.farm.authorize([self.a, self.b], True)
        self.assertFalse(self.farm.get(self.a)["fresh"])
        with patch.object(self.lab, "connect", wraps=self.lab.connect) as connect:
            self.invoke("clear_beds", device_ids=[self.a])
        self.assertTrue(connect.called)
        self.assertEqual({call.args[0]["id"] for call in connect.call_args_list}, {self.a})
        self.assertTrue(self.farm.get(self.a)["clear"])
        self.assertFalse(self.farm.get(self.b)["clear"])

    def test_clear_rechecks_cached_state_and_rejects_offline_busy_or_error(self):
        self.forbid_confirmation()
        self.farm.authorize([self.a], True)
        device = self.lab.nodes[0]
        for failure, state, error in (("status", "IDLE", 0), (None, "RUNNING", 0), (None, "IDLE", 1)):
            with self.subTest(failure=failure, state=state, error=error):
                device.fail = None
                device.report.update(gcode_state="IDLE", print_error=0)
                self.assertTrue(self.farm.refresh(self.a)["fresh"])
                device.fail = failure
                device.report.update(gcode_state=state, print_error=error)
                calls = self.lab.calls
                self.invoke("clear_beds", device_ids=[self.a])
                self.assertGreater(self.lab.calls, calls)
                self.assertFalse(self.farm.get(self.a)["clear"])

    def test_clear_preserves_unknown_open_run(self):
        self.forbid_confirmation()
        self.farm.authorize([self.a], True)
        self.farm.refresh(self.a)
        job = self.farm.enqueue(self.lab.import_plate()["id"], targets=[self.a])
        store = self.farm.store
        store.reserve(store.get(job), self.farm.get(self.a), "test-run", "test", "test.gcode.3mf")
        store.prepare_send("test-run", store.get(job))
        store.update_run("test-run", state="unknown")
        self.assertEqual(
            self.invoke("clear_beds", device_ids=[self.a], resolution="completed")["status"], "failed"
        )
        self.invoke("clear_beds", device_ids=[self.a])
        run = store.active()[self.a]
        self.assertEqual((run["id"], run["state"]), ("test-run", "unknown"))
        self.assertFalse(self.farm.get(self.a)["clear"])
        self.assertEqual(self.lab.nodes[0].requests, [])

    def test_camera_opens_one_idle_stream_without_confirming_or_sending_commands(self):
        self.forbid_confirmation()
        self.farm.refresh(self.a)
        with patch.object(self.lab, "open_idle_camera", create=True, return_value={"preview_open": True}) as open_stream:
            result = self.invoke("camera", device_id=self.a)
        open_stream.assert_called_once_with(self.a)
        self.assertEqual(result["status"], "opened")
        self.assertEqual(result["arguments"], {"queue_device_id": self.a})
        self.assertEqual([node.commands for node in self.lab.nodes], [[], []])

    def test_control_requires_valid_parameters_fresh_status_and_authorization(self):
        self.forbid_confirmation()
        light = {"device_ids": [self.a], "action": "light", "params": {"on": True}}
        self.farm.refresh(self.a)
        self.assertEqual(self.invoke("control", **light)["status"], "failed")
        self.farm.authorize([self.a], True)
        self.assertEqual(self.invoke("control", **{**light, "params": {"on": "true"}})["status"], "failed")
        self.assertEqual(
            self.invoke("control", device_ids=[self.a], action="bed_temp", params={"temp": 101})["status"],
            "failed",
        )
        self.lab.clock.wait(600)
        self.assertFalse(self.farm.get(self.a)["fresh"])
        self.assertEqual(self.invoke("control", **light)["status"], "failed")
        self.assertEqual(self.lab.nodes[0].commands, [])
        self.farm.refresh(self.a)
        self.invoke("control", **light)
        self.assertEqual(self.lab.nodes[0].commands, [("light", {"on": True})])
        self.assertEqual(self.lab.nodes[1].commands, [])

    def test_control_blocks_publication_if_authorization_is_revoked_during_handshake(self):
        self.forbid_confirmation()
        device = self.lab.nodes[0]
        self.farm.authorize([self.a], True)
        self.farm.refresh(self.a)

        def revoke():
            self.farm.authorize([self.a], False)

        with patch.object(device, "before_publish", side_effect=revoke) as before_publish:
            self.invoke("control", device_ids=[self.a], action="light", params={"on": True})
        before_publish.assert_called_once_with()
        self.assertFalse(self.farm.get(self.a)["controllable"])
        self.assertEqual(device.commands, [])

    def test_manual_clear_still_asks_for_confirmation_before_releasing(self):
        self.farm.authorize([self.a], True)
        device = self.farm.refresh(self.a)
        with patch("farm.dashboard.confirm", return_value=False) as confirm:
            self.window.dashboard.clear_beds([device])
        confirm.assert_called_once()
        self.assertFalse(self.farm.get(self.a)["clear"])


if __name__ == "__main__":
    unittest.main()

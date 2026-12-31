"""Offline tests of routing, compact queries and real Qt delivery with synthetic A1 devices."""
import json
import os
import time
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from support import Lab

try:
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None

from farm.lan import _reply_result
from farm.matching import VALIDATION_HMS, camera_route


class ReceiptTests(unittest.TestCase):
    def test_numeric_codes_only(self):
        reply = _reply_result({"result": "fail", "err_code": "-17", "reason": "fake secret"})
        self.assertEqual(reply["error_code"], -17)
        self.assertNotIn("secret", str(reply))
        for code in (None, "fake secret", 99999999999, True, {}):
            row = _reply_result({"result": "fail", "err_code": code})
            self.assertNotIn("error_code", row)
            self.assertEqual(row["status"], "rejected")

    def test_camera_route_requires_fresh_state(self):
        d = {"id": "device", "state": "idle", "bound": "host", "profile": "a", "fresh": False}
        self.assertEqual(camera_route(d)["mode"], "refresh")
        self.assertEqual(camera_route(dict(d, fresh=True, state="unknown"))["mode"], "refresh")
        self.assertEqual(camera_route(dict(d, fresh=True, bound="plugin"))["mode"], "unpaired")
        for state in ("finished", "idle", "failed"):
            self.assertEqual(camera_route(dict(d, fresh=True, state=state))["mode"], "idle_stream")
        for state in ("printing", "preparing", "paused"):
            self.assertEqual(camera_route(dict(d, fresh=True, state=state))["mode"], "recorded_preview")


@unittest.skipIf(QApplication is None, "PySide6 未安装")
class CameraFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        from farm.ai_queue import tools
        from farm.window import Window

        self.tools = tools
        root = self.enterContext(TemporaryDirectory())
        self.lab = Lab(root)
        self.k, self.other = self.lab.keys
        self.farm = self.lab.farm
        self.p = self.lab.import_plate()
        self.lab.picture = Mock(side_effect=AssertionError("No automatic snapshot"))
        self.lab.open_idle_camera = Mock(return_value={"preview_open": True, "frame_ready": False,
                                                      "stream_state": "connecting", "frame_age_ms": None})
        self.lab.preview = Mock(return_value=None)
        for name in ("farm.devices.Gateway.connect", "farm.devices.Gateway._auth", "farm.devices.passive_discovery"):
            guard = self.enterContext(patch(name, side_effect=AssertionError("No real network")))
            self.addCleanup(guard.assert_not_called)
        self.w = Window(self.farm)
        self.w.tick.stop()
        self.w.monitor.stop()
        self.addCleanup(self.close_window)
        self.w.show()
        self.app.processEvents()

    def wait(self, done):
        end = time.monotonic() + 8
        while not done() and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(done())

    def close_window(self):
        self.w.library._preview_timer.stop()
        self.wait(lambda: not self.w.runner.active and not self.w.library._jobs)
        self.w.close()
        self.w.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.lab.picture.assert_not_called()

    def invoke(self, name, **args):
        accepted = self.tools.call(self.w, "queue." + name, args)
        if not accepted.get("operation_id"):
            return accepted
        def receipt():
            return self.tools.call(self.w, "queue.operation", {"operation_id":accepted["operation_id"]})
        self.wait(lambda: receipt()["status"] not in ("running", "accepted", "awaiting_user"))
        return receipt()

    def test_selected_idle_stream_does_not_fetch_jpeg(self):
        data = self.invoke("camera", device_id=self.k)
        self.assertEqual(data["status"], "completed", data)
        self.assertEqual(data["result"]["mode"], "idle_stream")
        self.assertEqual(data["result"]["arguments"], {"queue_device_id":self.k})
        self.lab.open_idle_camera.assert_called_once_with(self.k)
        self.lab.preview.assert_not_called()
        self.assertEqual(self.lab.calls, 1)
        self.assertNotIn(self.other, str(data))

    def test_wall_mirrors_existing_idle_stream_only(self):
        self.farm.refresh_all(self.lab.keys)
        self.lab.paint_idle_camera = Mock(return_value=False)
        dashboard = self.w.dashboard
        self.w.page(0)
        dashboard.reload(self.farm.devices())
        dashboard.wall.setChecked(True)
        dashboard.toggle_wall()
        dashboard.snaps.setChecked(True)
        dashboard.capture()
        self.assertTrue(self.lab.paint_idle_camera.called)
        self.assertIn("空闲串流", dashboard.nodes[self.k][3].text())
        self.lab.open_idle_camera.assert_not_called()
        self.lab.preview.assert_not_called()

    def test_printing_cannot_open_an_idle_stream(self):
        node = self.lab.nodes[0]
        node.report.update(gcode_state="RUNNING")
        data = self.invoke("camera", device_id=self.k)
        self.assertEqual(data["status"], "failed", data)
        self.assertIn("跟拍", data["message"])
        self.lab.open_idle_camera.assert_not_called()
        self.lab.preview.assert_called_once()
        self.lab.preview.return_value = {"jpeg":b"local-only"}
        with patch.object(self.w.dashboard, "show_picture") as shown:
            result = self.invoke("camera", device_id=self.k)
            self.wait(lambda: shown.called)
            self.assertEqual(result["result"]["mode"], "recorded_preview")
            self.assertNotIn("local-only", str(result))

    def test_stale_or_unreachable_never_opens(self):
        self.lab.nodes[0].fail = "status"
        result = self.invoke("camera", device_id=self.k)
        self.assertEqual(result["status"], "failed")
        self.assertIn("刷新", result["message"])
        self.lab.open_idle_camera.assert_not_called()

    def test_ui_recheck_and_error_boundary(self):
        self.farm.refresh(self.k)
        self.farm.snapshots[self.k]["state"] = "printing"
        with self.assertRaises(ValueError):
            self.farm.open_idle_camera(self.k)
        self.lab.open_idle_camera.assert_not_called()
        self.farm.refresh(self.k)
        self.lab.open_idle_camera.side_effect = ValueError("192.168.0.1 fake secret")
        result = self.invoke("camera", device_id=self.k)
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("secret", str(result))

    def test_preflight_scoped_no_reservation(self):
        job = self.farm.enqueue(self.p["id"], targets=[self.k])
        self.farm.store.edit(job, state="held")
        result = self.invoke("preflight", refresh=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.lab.calls, 0)
        response = self.invoke("preflight", device_ids=[self.k], refresh=True, job_ids=[job])
        self.assertEqual(response["status"], "completed", response)
        report = response["result"]
        self.assertEqual(self.lab.calls, 1)
        self.assertEqual(report["devices"][0]["camera"], "idle_stream")
        row = report["jobs"][0]
        self.assertEqual(row["state"], "held")
        self.assertTrue(row["bed_leveling"] and row["flow_cali"])
        self.assertIn("需确认清盘", row["matches"][0]["blocks"])
        self.assertEqual(self.farm.store.active(), {})
        self.assertNotIn(self.other, str(report))
        self.assertNotIn("192.168", json.dumps(report))
        self.assertFalse(self.lab.nodes[0].requests)
        self.assertFalse(self.lab.nodes[0].commands)
        self.assertEqual(self.farm.store.get(job)["remaining"], 1)

    def test_stale_clear_refreshes_then_rechecks_without_a_dialog(self):
        self.lab.ready()
        self.lab.clock.wait(50)
        calls = self.lab.calls
        with patch("farm.dashboard.confirm", side_effect=AssertionError("no modal")) as confirm:
            answer = self.invoke("clear_beds", device_ids=[self.k])
        self.assertEqual(answer["status"], "completed", answer)
        self.assertEqual(answer["result"][0]["status"], "cleared")
        self.assertTrue(self.farm.get(self.k)["clear"])
        self.assertEqual(self.lab.calls - calls, 2)
        confirm.assert_not_called()

    def test_task_change_before_fresh_readback_blocks_clear(self):
        self.farm.refresh(self.k)
        # The UI cache still refers to the previous task during the direct command.
        self.lab.nodes[0].report["subtask_name"] = "someone else"
        with patch("farm.dashboard.confirm") as confirm:
            answer = self.invoke("clear_beds", device_ids=[self.k])
        self.assertEqual(answer["result"][0]["status"], "rejected")
        self.assertFalse(self.farm.get(self.k)["clear"])
        confirm.assert_not_called()

    def test_stale_clear_busy_finishes_once_without_prompt(self):
        self.lab.nodes[0].report.update(gcode_state="RUNNING")
        self.lab.clock.wait(50)
        with patch("farm.dashboard.confirm") as confirm:
            result = self.invoke("clear_beds", device_ids=[self.k])
            self.assertEqual(result["result"][0]["status"], "rejected", result)
            confirm.assert_not_called()
        self.assertFalse(self.farm.get(self.k)["clear"])

    def test_rejection_readback_is_read_only_and_safe(self):
        from farm.dispatch_info import receipt
        self.lab.ready()
        job = self.farm.enqueue(self.p["id"], targets=[self.k])
        node = self.lab.nodes[0]
        node.answer = "rejected"
        node.before_publish = lambda: node.report.update(hms=[{"attr":0x05000500, "code":0x00010007}])
        row, = self.farm.dispatch_jobs([job])
        self.assertEqual(row["status"], "rejected", row)
        self.assertEqual(len(node.requests), 1)
        self.assertIn(VALIDATION_HMS, row["message"])
        self.assertEqual(receipt(row)["phase"], "reply")
        self.assertIn("Studio", receipt(row)["action"])
        self.assertNotIn("secret", str(receipt(dict(row, message="secret", error_code="secret"))))
        run = self.invoke("runs", job_id=job)["result"]["items"][0]
        self.assertIn("Studio", run["action"])
        self.assertNotIn("note", run)
        self.assertEqual(self.farm.store.get(job)["remaining"], 1)

    def test_conflicting_reply_remains_reserved(self):
        self.lab.ready()
        job = self.farm.enqueue(self.p["id"], targets=[self.k])
        node = self.lab.nodes[0]
        node.answer = "rejected"
        node.before_publish = lambda: node.report.update(gcode_state="PREPARE")
        row, = self.farm.dispatch_jobs([job])
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(self.farm.store.get(job)["remaining"], 0)
        self.assertIn(self.k, self.farm.store.active())
        self.assertEqual(len(node.requests), 1)

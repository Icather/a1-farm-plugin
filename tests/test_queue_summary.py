import tempfile
import unittest
from unittest.mock import patch

from farm.queue_summary import summarize
from support import Lab


class QueueSummaryTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.lab = Lab(root)
        self.farm = self.lab.farm
        self.store = self.farm.store
        self.plate = self.lab.import_plate()
        self.a, self.b = self.lab.keys

    def enqueue(self, count=1, **options):
        return self.farm.enqueue(self.plate["id"], count, **options)

    def read(self):
        return summarize(self.farm, self.store.jobs(history=True), self.farm.devices())

    def reserve(self, job, run):
        self.store.reserve(self.store.get(job), self.farm.get(self.a), run, "marker", run + ".gcode.3mf")

    def publish(self, job, run):
        self.reserve(job, run)
        self.store.prepare_send(run, self.store.get(job))

    def test_plan_counts_names_and_remaining_estimates_without_contacting_devices(self):
        self.lab.ready()
        self.store.configure(heating=1)
        first = self.enqueue(3, targets=[self.a])
        second = self.enqueue(1, targets=[self.b])
        calls = self.lab.calls
        with patch.object(self.farm, "plan", wraps=self.farm.plan) as plan:
            rows = self.read()
        plan.assert_called_once()
        self.assertEqual(self.lab.calls, calls)
        self.assertEqual(rows[first]["state"], "ready")
        self.assertEqual(rows[first]["ready"], 1)
        self.assertEqual(rows[first]["devices"], [self.farm.get(self.a)["name"]])
        self.assertEqual(rows[first]["remaining_seconds"], 3 * self.plate["seconds"])
        self.assertAlmostEqual(rows[first]["remaining_grams"], 3 * self.plate["grams"])
        self.assertEqual(rows[second]["state"], "queued")
        self.assertIn("预热名额", rows[second]["reason"])

    def test_wait_reasons_distinguish_refresh_authorization_clear_and_compatibility(self):
        job = self.enqueue(targets=[self.a])
        self.assertIn("刷新", self.read()[job]["reason"])
        self.farm.refresh(self.a)
        self.assertIn("授权", self.read()[job]["reason"])
        self.farm.authorize([self.a], True)
        self.assertIn("清盘", self.read()[job]["reason"])
        device = self.lab.nodes[0]
        device.report["nozzle_diameter"] = "0.6"
        self.farm.refresh(self.a)
        self.assertIn("喷嘴", self.read()[job]["reason"])
        device.report["nozzle_diameter"] = "0.4"
        self.farm.refresh(self.a)
        self.farm.customize(self.a, bed="another")
        self.assertIn("打印板", self.read()[job]["reason"])
        self.farm.customize(self.a, bed=self.plate["bed"])
        device.report["ams"] = {}
        self.farm.refresh(self.a)
        self.assertIn("耗材", self.read()[job]["reason"])
        device.report["gcode_state"] = "RUNNING"
        self.farm.refresh(self.a)
        self.assertIn("空闲", self.read()[job]["reason"])

    def test_distinguishes_device_priority_and_transfer_cap(self):
        self.lab.ready()
        self.store.configure(heating=3, wifi=1)
        first = self.enqueue(targets=[self.a])
        next_on_same_device = self.enqueue(targets=[self.a])
        next_on_other_device = self.enqueue(targets=[self.b])
        rows = self.read()
        self.assertEqual(rows[first]["ready"], 1)
        self.assertIn("优先分给", rows[next_on_same_device]["reason"])
        self.assertIn("传输名额", rows[next_on_other_device]["reason"])

    def test_open_runs_override_the_queue_label_and_protect_failures_until_clear(self):
        self.lab.ready()
        job = self.enqueue(2)
        self.reserve(job, "active")
        self.assertEqual(self.read()[job]["state"], "active")
        self.store.prepare_send("active", self.store.get(job))
        self.assertEqual(self.read()[job]["state"], "attention")
        self.store.update_run("active", state="paused")
        self.assertIn("暂停", self.read()[job]["reason"])
        self.store.update_run("active", state="finished")
        self.assertEqual(self.read()[job]["state"], "clear")
        self.store.update_run("active", state="failed")
        row = self.read()[job]
        self.assertEqual(row["state"], "attention")
        self.assertEqual(row["failed"], 0)
        self.store.update_run("active", state="failed", open=0, heating=0, cleared=self.lab.clock())
        self.assertEqual(self.read()[job]["failed"], 1)

    def test_counts_only_published_failed_or_interrupted_runs_with_clearance(self):
        self.lab.ready()
        job = self.enqueue(3)
        self.reserve(job, "not-sent")
        self.store.fail_before_start("not-sent", "aborted", state="interrupted")
        self.store.edit(job, state="queued")
        self.publish(job, "rejected")
        self.store.fail_before_start("rejected", "rejected")
        self.store.edit(job, state="queued")
        self.publish(job, "not-cleared")
        self.store.update_run("not-cleared", state="interrupted", open=0)
        self.publish(job, "cleared")
        self.store.update_run("cleared", state="interrupted", open=0, cleared=self.lab.clock())
        self.assertEqual(self.read()[job]["failed"], 1)

    def test_checks_stale_accepted_run_without_treating_a_long_upload_as_stale(self):
        self.lab.ready()
        job = self.enqueue()
        self.reserve(job, "long")
        self.lab.clock.wait(600)
        self.assertEqual(self.read()[job]["state"], "active")
        self.store.prepare_send("long", self.store.get(job))
        self.store.update_run("long", state="accepted")
        row = self.read()[job]
        self.assertEqual(row["state"], "attention")
        self.assertIn("刷新", row["reason"])

    def test_old_history_with_removed_slice_and_no_printers(self):
        pending = self.enqueue()
        held = self.farm.submit("成员", self.plate["id"], 1, "")
        removed = self.enqueue()
        self.store.edit(removed, state="cancelled")
        rows = self.store.jobs(history=True)
        legacy = {**rows[-1], "id": "legacy", "plate": "removed", "state": "queued"}
        legacy.pop("transferring", None)
        cancelled_history = {**legacy, "id": "cancelled", "state": "cancelled"}
        rows = summarize(self.farm, [*rows, legacy, cancelled_history], [])
        self.assertIn("打印机", rows[pending]["reason"])
        self.assertEqual(rows[held]["state"], "held")
        self.assertEqual(rows[removed]["state"], "cancelled")
        self.assertEqual(rows["legacy"]["state"], "done")
        self.assertEqual(rows["cancelled"]["remaining_grams"], 0)
        missing = {**legacy, "remaining": 1}
        row = summarize(self.farm, [missing], [])["legacy"]
        self.assertEqual(row["state"], "attention")
        self.assertIsNone(row["remaining_seconds"])
        self.assertIsNone(row["remaining_grams"])


if __name__ == "__main__":
    unittest.main()

from importlib.util import module_from_spec, spec_from_file_location
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from farm import library as library_module
from farm.queue_summary import summarize
from support import Lab, package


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

    def test_batch_reads_share_one_connection_with_the_actual_plan(self):
        self.lab.ready()
        library = self.farm.library
        plate_id = self.plate["id"]
        other_id = library.import_file(package(self.lab.root, numbers=(12,), name="第二片"))[0]["id"]
        first = self.enqueue(targets=[self.a])
        self.enqueue(targets=[self.a])
        other = self.farm.enqueue(other_id, targets=[self.b])
        jobs = self.store.jobs(history=True)
        missing = {**self.store.get(first), "id": "missing", "plate": "removed"}
        history = {**missing, "id": "history", "plate": "old", "remaining": 0}
        jobs.extend([missing, {**missing, "id": "missing-copy"}, history])

        with (
            patch.object(library, "_connect", wraps=library._connect) as connect,
            patch.object(library, "_get", wraps=library._get) as get,
        ):
            rows = summarize(self.farm, jobs, self.farm.devices())
            connect.assert_called_once()
            looked_up = [call.args[1] for call in get.call_args_list]
            self.assertCountEqual(looked_up, [plate_id, other_id, "removed", plate_id, plate_id, other_id])
            library.get(plate_id)
            self.assertEqual(connect.call_count, 2)

        self.assertEqual(rows[first]["state"], "ready")
        self.assertEqual(rows[other]["state"], "ready")
        self.assertEqual(rows["missing"]["state"], "attention")
        self.assertIn("重新导入", rows["missing-copy"]["reason"])
        self.assertEqual(rows["history"]["remaining_seconds"], 0)

    def test_legacy_library_uses_single_plate_reader_and_keeps_database_errors(self):
        key = self.enqueue()
        job = self.store.get(key)
        missing = {**job, "id": "missing", "plate": "removed"}
        library = SimpleNamespace(get=self.farm.library.get)
        with (
            patch.object(self.farm, "library", library),
            patch.object(library, "get", wraps=library.get) as get,
        ):
            rows = summarize(self.farm, [job, missing, {**missing, "id": "missing-copy"}], [])
            self.assertCountEqual([call.args[0] for call in get.call_args_list], [self.plate["id"], "removed"])
            self.assertIsNone(rows["missing"]["remaining_grams"])
            self.assertEqual(rows[key]["remaining_seconds"], self.plate["seconds"])
            get.side_effect = sqlite3.OperationalError("database unavailable")
            with self.assertRaisesRegex(sqlite3.OperationalError, "database unavailable"):
                summarize(self.farm, [job], [])
            get.side_effect = ValueError("invalid plate metadata")
            with self.assertRaisesRegex(ValueError, "invalid plate metadata"):
                summarize(self.farm, [job], [])

    def test_missing_plate_in_library_owned_by_another_plugin(self):
        job = self.store.get(self.enqueue())
        missing = {**job, "id": "missing", "plate": "removed"}
        spec = spec_from_file_location("_a1ext_other_fixture.library", library_module.__file__)
        module = module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
            library = module.Library(self.farm.library.root)
            self.assertIsNot(module.LibraryError, library_module.LibraryError)
            with patch.object(self.farm, "library", library):
                row = summarize(self.farm, [missing], [])["missing"]
            with patch.object(self.farm, "library", library), patch.object(library, "read_session", None):
                legacy_row = summarize(self.farm, [missing], [])["missing"]
            self.assertEqual(row, legacy_row)
            self.assertEqual(row["state"], "attention")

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

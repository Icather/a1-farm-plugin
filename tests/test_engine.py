import concurrent.futures
import itertools
import tempfile
import unittest
from unittest.mock import patch

from farm.engine import Blocked
from farm.matching import match, options
from support import Lab


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab(self.enterContext(tempfile.TemporaryDirectory()))
        self.farm = self.lab.farm
        self.plate = self.lab.import_plate()
        self.pid = self.plate["id"]
        self.k, self.k2 = self.lab.keys
        self.d, self.d2 = self.lab.nodes
        self.store = self.farm.store

    def add(self, count=1, **kw):
        return self.farm.enqueue(self.pid, count, **kw)

    def go(self):
        return self.farm.dispatch(self.farm.plan(keys=[self.k])[0])

    def test_explicit_firmware_inventory_is_session_only_and_read_only(self):
        self.d.firmware = lambda: "01.02.03.04"
        self.d2.firmware = lambda: (_ for _ in ()).throw(TimeoutError())
        self.assertEqual(len(self.farm.firmware([self.k, self.k, self.k2])), 2)
        self.assertEqual(self.farm.get(self.k)["firmware"], "01.02.03.04")
        self.assertFalse(self.farm.get(self.k2).get("firmware"))
        self.assertFalse(self.farm.authorized)
        self.assertFalse(self.d.commands)
        self.assertFalse(self.farm.snapshots)
        self.lab.restart()
        self.assertFalse(self.lab.farm.get(self.k).get("firmware"))

    def test_never_start_on_boot_inspection_authorization_or_enqueue(self):
        self.add()
        self.assertEqual(self.lab.calls, 0)
        self.assertTrue(all(d["state"] == "unknown" for d in self.farm.devices()))
        self.farm.refresh_all()
        self.assertFalse(self.farm.plan())
        self.farm.authorize([self.k], True)
        self.assertFalse(self.farm.plan())
        self.farm.clear(self.k, confirmed=True)
        plan = self.farm.plan()
        self.assertEqual(len(plan), 1)
        self.assertFalse(self.d.requests)
        self.assertFalse(self.store.active())
        self.lab.clock.wait(60)
        self.assertFalse(self.farm.plan())
        self.farm.refresh(self.k)
        self.assertTrue(self.farm.plan())
        self.lab.clock.wait(600)
        self.farm.refresh(self.k)
        self.assertFalse(self.farm.plan())
        self.assertFalse(self.d.uploads)
        self.assertFalse(self.d.requests)

    def test_explicit_dispatch_scoped_by_job_and_no_replay(self):
        first, other = self.add(1), self.add(2)
        self.assertEqual(self.farm.dispatch_jobs([first]), [])
        self.assertEqual(self.store.get(first)["remaining"], 1)
        self.lab.ready()
        self.assertEqual(self.farm.dispatch_jobs([]), [])
        self.assertFalse(self.store.active())
        results = self.farm.dispatch_jobs([first, first])
        self.assertEqual([row["status"] for row in results], ["accepted"])
        self.assertEqual(self.farm.dispatch_jobs([first]), [])
        self.assertEqual(self.store.get(other)["remaining"], 2)
        self.assertEqual(sum(len(device.requests) for device in self.lab.nodes), 1)

    def test_direct_print_without_available_machine_does_not_queue_for_later(self):
        self.assertEqual(self.farm.print_once(self.pid, self.k), [])
        self.assertFalse(self.store.jobs())
        self.lab.ready()
        self.assertFalse(self.farm.plan())
        self.assertFalse(self.d.requests)

    def test_calibrations_are_independent_real_plate_is_preserved(self):
        for a, b in itertools.product([True, False], repeat=2):
            with self.subTest(bed=a, flow=b):
                self.lab.ready()
                job = self.add(settings={"bed_leveling": a, "flow_cali": b}, targets=[self.k])
                self.assertEqual(self.go()["status"], "accepted")
                request = self.d.requests[-1][1]
                self.assertEqual(request["bed_leveling"], a)
                self.assertEqual(request["flow_cali"], b)
                self.assertEqual(request["ams_mapping"], [2, 0])
                self.assertTrue(request["use_ams"])
                self.assertEqual(request["param"], "Metadata/plate_15.gcode")
                self.assertEqual(self.store.get(job)["remaining"], 0)
                self.d.report.update(
                    gcode_state="RUNNING",
                    subtask_name=request["subtask_name"],
                    bed_temper=69,
                    bed_target_temper=70,
                )
                self.farm.refresh(self.k)
                self.assertEqual(self.store.active()[self.k]["heating"], 0)
                self.d.report["gcode_state"] = "FINISH"
                self.farm.refresh(self.k)
                self.assertTrue(self.store.in_use(self.pid))
                self.farm.clear(self.k, confirmed=True)
                self.assertFalse(self.store.in_use(self.pid))
                self.assertEqual(self.farm.reports.search(device=self.k)[0]["state"], "completed")
        self.assertEqual(len(self.d.requests), 4)

    def test_revoking_after_preview_cannot_send(self):
        self.lab.ready()
        self.add()
        offer = self.farm.plan(keys=[self.k])[0]
        self.farm.authorize([self.k], False)
        with self.assertRaises(Blocked):
            self.farm.dispatch(offer)
        self.assertFalse(self.d.requests)

    def test_changed_plate_or_printer_blocks_after_upload(self):
        self.lab.ready()
        job = self.add()
        self.d.on_upload = lambda: self.d.report.update(gcode_state="RUNNING", subtask_name="别的任务")
        self.assertEqual(self.go()["status"], "rejected")
        self.assertEqual(len(self.d.uploads), 1)
        self.assertFalse(self.d.requests)
        self.assertEqual(self.store.get(job)["state"], "held")
        self.assertEqual(self.store.get(job)["remaining"], 1)

    def test_ambiguous_no_replay_after_restart(self):
        self.lab.ready()
        job = self.add(2, targets=[self.k])
        self.d.fail = "send"
        self.assertEqual(self.go()["status"], "unknown")
        self.assertEqual(self.store.get(job)["remaining"], 1)
        self.lab.restart()
        farm = self.lab.farm
        farm.authorize([self.k], True)
        farm.refresh(self.k)
        self.assertFalse(farm.plan())
        with self.assertRaises(Blocked):
            farm.clear(self.k, confirmed=True)
        farm.clear(self.k, confirmed=True, resolution="interrupted")
        self.assertEqual(len(self.d.requests), 1)
        self.assertEqual(len(farm.plan()), 1)

    def test_progress_reconciles_when_ack_lost(self):
        self.lab.ready()
        self.d.answer = "unknown"
        self.add()
        self.go()
        self.d.report.update(gcode_state="RUNNING", gcode_file=self.d.uploads[0][1])
        self.farm.refresh(self.k)
        self.assertEqual(self.store.active()[self.k]["state"], "printing")
        self.d.report.update(gcode_state="FINISH", gcode_file="another.gcode.3mf")
        self.farm.refresh(self.k)
        self.assertEqual(self.store.active()[self.k]["state"], "unknown")
        self.assertEqual(len(self.d.requests), 1)

    def test_conflicting_dispatch_cannot_duplicate(self):
        self.lab.ready()
        self.add(2)
        offer = self.farm.plan(keys=[self.k])[0]

        def attempt(_):
            try:
                return self.farm.dispatch(offer)["status"]
            except ValueError:
                return "blocked"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt, range(2)), ["accepted", "blocked"])
        self.assertEqual(len(self.d.requests), 1)

    def test_cancel_pending_only_does_not_stop_device(self):
        self.lab.ready()
        job = self.add(2)
        self.go()
        self.store.edit(job, state="cancelled")
        self.assertIn(self.k, self.store.active())
        self.assertEqual(self.store.get(job)["remaining"], 0)
        self.assertFalse(self.d.commands)
        with self.assertRaises(ValueError):
            self.farm.remove(self.pid)

    def test_pre_send_cancel_and_no_automatic_retry(self):
        self.lab.ready()
        job = self.add(2)
        self.d.on_upload = lambda: self.store.edit(job, state="cancelled")
        self.assertEqual(self.go()["status"], "rejected")
        self.assertEqual(self.store.get(job)["remaining"], 0)
        self.assertFalse(self.d.requests)

    def test_upload_interruption_and_process_death(self):
        self.lab.ready()
        job = self.add()
        self.d.fail = "upload"
        self.assertEqual(self.go()["status"], "rejected")
        self.assertEqual(self.store.get(job)["remaining"], 1)
        self.store.edit(job, state="queued")
        self.store.reserve(self.store.get(job), self.farm.get(self.k), "r", "m", "r.3mf")
        self.lab.restart()
        self.assertEqual(self.store.get(job)["state"], "held")
        self.assertFalse(self.store.active())
        self.assertFalse(self.d.requests)

    def test_stagger_and_limit(self):
        self.lab.ready()
        self.store.configure(heating=1, stagger=9)
        self.add(3)
        self.assertEqual(len(self.farm.plan()), 1)
        self.store.configure(heating=2, wifi=1)
        self.assertEqual(len(self.farm.plan()), 1)
        self.store.configure(wifi=2)
        offers = self.farm.plan()
        with self.assertRaises(Blocked):
            self.farm.dispatch_batch([offers[0]] * 2)
        results = self.farm.dispatch_batch(offers)
        self.assertEqual([r["status"] for r in results], ["accepted", "accepted"])
        self.assertGreaterEqual(abs(self.d.requests[0][0] - self.d2.requests[0][0]), 9)

    def test_priority_group_and_changes(self):
        self.farm.customize(self.k, group="一组")
        self.lab.ready()
        j1 = self.add()
        j2 = self.add(team="一组")
        self.store.move(j2, 0)
        self.assertEqual([o["job"] for o in self.farm.plan()], [j2, j1])
        self.store.edit(j2, remaining=20, state="held")
        self.assertEqual(self.store.get(j2)["copies"], 20)
        self.assertEqual(len(self.farm.plan()), 1)

    def test_remote_request_cannot_start(self):
        self.lab.ready()
        key = self.farm.submit("小组甲", self.pid, 2, "")
        self.assertEqual(self.store.get(key)["state"], "held")
        self.assertFalse(self.farm.plan())
        self.assertFalse(self.d.requests)

    def test_nozzle_ams_diameter_rfid_colors_and_identity(self):
        self.lab.ready()
        d = self.farm.get(self.k)
        self.assertTrue(match(self.plate, d, {}).ok)
        for val in (
            {"nozzle": 0.6},
            {"model": "P1S"},
            {"errors": ["HMS"]},
            {"clear": False},
            {"fresh": False},
            {"controllable": False},
            {"state": "paused"},
            {"sdcard": False},
        ):
            self.assertFalse(match(self.plate, {**d, **val}, {}).ok, val)
        self.assertFalse(match(self.plate, d, {"source": "external"}).ok)
        self.assertFalse(match(self.plate, d, {"source": "ams", "mapping": {"0": 1}}).ok)
        self.assertTrue(match(self.plate, d, {"source": "ams", "mapping": {"0": 2}}).ok)
        d["slots"][2]["color"] = "111111"
        self.assertFalse(match(self.plate, d, {}).ok)
        self.assertTrue(match(self.plate, d, {"allow_color": True}).ok)
        d["slots"][2]["grams"] = 5
        self.assertFalse(match(self.plate, d, {"allow_color": True}).ok)
        for bad in ({"flow_cali": 1}, {"extra": "no"}, {"source": "ams", "mapping": {"2": 4}}):
            with self.assertRaises(ValueError):
                options(bad)

    def test_control_state_and_disconnected_device(self):
        self.lab.ready()
        with self.assertRaises(Blocked):
            self.farm.control(self.k, "pause", {}, confirmed=True)
        self.d.report.update(gcode_state="RUNNING", subtask_name="first")
        self.farm.refresh(self.k)
        self.farm.control(self.k, "pause", {}, confirmed=True)
        self.d.report["subtask_name"] = "another"
        with self.assertRaises(Blocked):
            self.farm.control(self.k, "stop", {}, confirmed=True)
        self.assertEqual(self.d.commands, [("pause", {})])
        self.d.fail = "status"
        self.assertEqual(self.farm.refresh(self.k)["state"], "offline")
        self.assertFalse(self.farm.get(self.k)["clear"])

    def test_revoke_inside_handshake_prevents_publication(self):
        self.lab.ready()
        self.add()
        self.d.before_publish = lambda: self.farm.authorize([self.k], False)
        self.assertEqual(self.go()["status"], "rejected")
        self.assertFalse(self.d.requests)
        self.farm.authorize([self.k], True)
        with self.assertRaises(Blocked):
            self.farm.control(self.k, "light", {"on": True}, confirmed=True)
        self.assertFalse(self.d.commands)

    def test_regrant_does_not_restore_old_ui_or_handshake_approval(self):
        self.lab.ready()
        old = self.farm.get(self.k)

        def rotate():
            self.farm.authorize([self.k], False)
            self.farm.authorize([self.k], True)

        self.d.before_publish = rotate
        with self.assertRaises(Blocked):
            self.farm.control(self.k, "light", {"on": True}, confirmed=True)
        self.d.before_publish = None
        result = self.farm.batch_control([old], "light", {"on": True}, confirmed=True)
        self.assertEqual(result[0]["status"], "rejected")
        self.assertFalse(self.d.commands)
        self.assertFalse(self.farm.get(self.k)["clear"])

    def test_stale_file_and_task_substrings_do_not_finish_another_run(self):
        self.lab.ready()
        self.add()
        self.go()
        run = self.store.active()[self.k]
        for task, file in (
            ("another", run["remote"]),
            ("old " + run["marker"], ""),
            (run["marker"] + "suffix", ""),
            ("", "old" + run["remote"]),
            (run["marker"], "file:///sdcard/other.gcode.3mf"),
            (run["marker"], "Metadata/plate_2.gcode"),
        ):
            self.d.report.update(gcode_state="FINISH", subtask_name=task, gcode_file=file)
            self.farm.refresh(self.k)
            self.assertEqual(self.store.active()[self.k]["state"], "unknown")
            self.assertIn(self.k, self.store.heating())
        self.d.report.update(subtask_name=run["marker"] + " 样件", gcode_file="Metadata/plate_15.gcode")
        self.farm.refresh(self.k)
        self.assertEqual(self.store.active()[self.k]["state"], "finished")
        self.farm.clear(self.k, confirmed=True)
        self.assertFalse(self.farm.reports.search(device=self.k)[0]["error"])
        self.assertFalse(self.store.heating())

    def test_acknowledged_heat_off_still_requires_zero_target(self):
        self.lab.ready()
        self.farm.control(self.k, "bed_temp", {"temp": 70}, confirmed=True)
        self.farm.control(self.k, "bed_temp", {"temp": 0}, confirmed=True)
        self.assertEqual(self.store.heating(), {self.k})
        self.d.report["bed_target_temper"] = 65
        self.farm.refresh(self.k)
        self.assertEqual(self.store.heating(), {self.k})
        self.d.report["bed_target_temper"] = 0
        self.farm.refresh(self.k)
        self.assertFalse(self.store.heating())

    def test_missing_device_can_only_be_resolved_on_site(self):
        self.lab.ready()
        self.farm.control(self.k2, "bed_temp", {"temp": 70}, confirmed=True)
        self.add(targets=[self.k])
        self.go()
        self.assertFalse(self.farm.missing_holds())
        self.lab.nodes.clear()
        holds = self.farm.missing_holds()
        self.assertEqual(set(holds), {self.k, self.k2})
        for key in holds:
            with self.assertRaises(Blocked):
                self.farm.resolve_missing(key, holds[key])
            with self.assertRaises(Blocked):
                self.farm.resolve_missing(key, [("stale",)], confirmed=True)
            self.farm.resolve_missing(key, holds[key], confirmed=True)
        self.assertFalse(self.store.heating())
        self.assertFalse(self.store.active())
        self.assertFalse(self.farm.authorized)
        self.assertEqual(self.farm.reports.search(device=self.k)[0]["state"], "interrupted")
        self.assertEqual(len(self.d.requests), 1)

    def test_single_copy_transfer_can_be_cancelled_before_publish(self):
        self.lab.ready()
        job = self.add()
        self.d.before_publish = lambda: self.store.edit(job, state="cancelled")
        self.assertEqual(self.go()["status"], "rejected")
        self.assertEqual(self.store.get(job)["state"], "cancelled")
        self.assertFalse(self.d.requests)
        self.assertFalse(self.store.active())

    def test_single_copy_transfer_can_be_held_and_reenabled(self):
        self.lab.ready()
        job = self.add()
        self.d.on_upload = lambda: self.store.edit(job, state="held")
        self.assertEqual(self.go()["status"], "rejected")
        self.assertEqual(self.store.get(job)["remaining"], 1)
        self.assertFalse(self.d.requests)
        self.store.edit(job, state="queued")
        self.assertTrue(self.farm.plan())

    def test_clear_for_another_print_is_rejected(self):
        self.lab.ready()
        old = self.farm.clear_signature(self.farm.get(self.k))
        self.d.report.update(gcode_state="FINISH", subtask_name="external")
        with self.assertRaises(Blocked):
            self.farm.clear(self.k, confirmed=True, expected=old)
        self.assertFalse(self.farm.get(self.k)["clear"])

    def test_all_heat_sources_share_limit_and_persist(self):
        self.lab.ready()
        self.store.configure(heating=1)
        self.add(targets=[self.k2])
        self.farm.control(self.k, "bed_temp", {"temp": 70}, confirmed=True)
        self.assertEqual(self.store.heating(), {self.k})
        self.assertFalse(self.farm.plan())
        self.lab.restart()
        self.farm = self.lab.farm
        self.assertEqual(self.farm.store.heating(), {self.k})
        self.farm.authorize([self.k2], True)
        self.farm.clear(self.k2, confirmed=True)
        with self.assertRaises(Blocked):
            self.farm.control(self.k2, "nozzle_temp", {"temp": 180}, confirmed=True)
        self.assertFalse(self.d2.commands)
        self.d.report.update(bed_target_temper=70, bed_temper=69)
        self.farm.refresh(self.k)
        self.assertTrue(self.farm.plan())
        self.assertFalse(self.store.heating())

    def test_failed_report_write_is_replayed(self):
        import sqlite3

        self.lab.ready()
        self.add()
        self.go()
        self.d.report.update(gcode_state="FINISH", gcode_file=self.d.uploads[0][1])
        with patch.object(self.farm.reports, "record", side_effect=sqlite3.OperationalError("busy")):
            self.assertEqual(self.farm.refresh(self.k)["state"], "finished")
            self.farm.clear(self.k, confirmed=True)
            self.assertTrue(self.farm.report_pending)
        self.lab.restart()
        self.assertFalse(self.lab.farm.report_pending)
        saved = self.lab.farm.reports.search(device=self.k)[0]
        self.assertTrue(saved["cleared"])
        self.assertEqual(saved["state"], "completed")

    def test_feasible_color_match_beats_smaller_sum_violation(self):
        self.lab.ready()
        d = self.farm.get(self.k)
        specs = [{"slot": i, "type": "PLA", "color": c} for i, c in enumerate(["000000", "003200"])]
        d["slots"] = [
            {"slot": i, "present": True, "type": "PLA", "color": c}
            for i, c in enumerate(["000000", "320000"])
        ]
        result = match({**self.plate, "filaments": specs}, d, {})
        self.assertTrue(result.ok)
        self.assertEqual(result.mapping, (1, 0))

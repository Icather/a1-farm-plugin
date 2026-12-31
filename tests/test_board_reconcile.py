from hashlib import sha256
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from farm.board_store import Ledger, BoardError
from farm.board_sync import initial_counts, reconcile


NOW = 1_800_000_100
TOOL_A = b"; test fixture A\nG0 X1\n"
TOOL_B = b"; test fixture B\nG0 X2\n"


class BoardReconcileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.ledger = Ledger(self.root / "看板", clock=lambda: NOW - 10)
        self.requests = count()
        self.project = self.write("project", name="测试项目")["id"]

    def write(self, verb, **args):
        return self.ledger.write(verb, {"request_id": str(next(self.requests)), **args}, who="人工")

    def sliced(self, name, plates=None, *, tag="fixture"):
        path = self.root / name
        with ZipFile(path, "w") as archive:
            archive.writestr("Metadata/fixture.txt", tag)
            for plate, contents in (plates or {1: TOOL_A}).items():
                archive.writestr(f"Metadata/plate_{plate}.gcode", contents)
        return path

    def add(self, title, path=None, *, plate=1, quantity=1, **options):
        attachment = {"path": str(path), "plate": plate} if path else {}
        return self.write("add", project_id=self.project, title=title, stage="ready", quantity=quantity,
                          **attachment, **options)["id"]

    def move(self, task, source, target, *, quantity=1, **options):
        return self.write("move", task_id=task, revision=self.card(task)["revision"],
                          from_stage=source, to_stage=target, quantity=quantity, **options)

    def card(self, task):
        return self.ledger.detail(task)

    def assert_counts(self, task, **expected):
        card = self.card(task)
        self.assertEqual({stage: qty for stage, qty in card["counts"].items() if qty}, expected)
        self.assertEqual(card["total"], sum(expected.values()))

    def event(self, path, *, key="run-1", plate=1, tool=TOOL_A, state="printing", **overrides):
        return {
            "key": key, "device": "测试设备", "started": NOW - 5,
            "ended": 0 if state in ("printing", "paused") else NOW,
            "state": state, "package": sha256(path.read_bytes()).hexdigest() if path else "",
            "plate": plate, "toolpath": sha256(tool).hexdigest() if tool else "",
            "layer": 15, "layers": 100, "percent": 15, "seen": NOW,
            "fresh": state in ("printing", "paused"), **overrides,
        }

    def test_hand_started_repacked_slice_matches_its_exact_toolpath(self):
        planned = self.sliced("计划盘.3mf")
        actual = self.sliced("手动盘.3mf", tag="different package metadata")
        task = self.add("合 A", planned)
        event = self.event(actual)
        self.assertNotEqual(self.card(task)["meta"]["file"]["package"], event["package"])
        self.assertEqual(reconcile(self.ledger, [event]), [])
        self.assert_counts(task, printing=1)
        self.assertEqual(self.card(task)["runs"][0]["matched"], "toolpath")

    def test_same_package_requires_the_selected_plate(self):
        path = self.sliced("双盘.3mf", {1: TOOL_A, 2: TOOL_B})
        task = self.add("第二盘", path, plate=2)
        self.assertEqual(reconcile(self.ledger, [self.event(path, key="wrong-plate")]), [])
        self.assert_counts(task, ready=1)
        self.assertEqual(reconcile(self.ledger, [self.event(path, key="right-plate", plate=2, tool=None)]), [])
        self.assert_counts(task, printing=1)
        self.assertEqual(self.card(task)["runs"][0]["matched"], "package")

    def test_same_filename_and_task_name_do_not_create_an_association(self):
        planned = self.sliced("同名.3mf")
        other = self.root / "送打副本"
        other.mkdir()
        actual = self.sliced(other / planned.name, {1: TOOL_B})
        task = self.add("同名", planned)
        before = self.card(task)
        self.assertEqual(reconcile(self.ledger, [self.event(actual, tool=TOOL_B, name="同名")]), [])
        self.assertEqual(self.card(task), before)

    def test_older_or_stale_active_events_do_not_count_as_new_prints(self):
        path = self.sliced("旧任务.3mf")
        task = self.add("新任务", path)
        before = self.card(task)
        self.assertEqual(reconcile(self.ledger, [
            self.event(path, key="old-print", started=NOW - 500),
            self.event(path, key="old-terminal", started=NOW - 500, state="completed"),
        ]), [])
        warnings = reconcile(self.ledger, [self.event(path, key="stale", fresh=False)])
        self.assertTrue(any("过期" in warning for warning in warnings))
        self.assertEqual(self.card(task), before)

    def test_ambiguous_toolpath_leaves_both_candidates_untouched(self):
        first = self.sliced("任务一.3mf", tag="one")
        second = self.sliced("任务二.3mf", tag="two")
        incoming = self.sliced("实打.3mf", tag="three")
        a = self.add("候选一", first)
        b = self.add("候选二", second, allow_duplicate=True)
        before = self.ledger.snapshot()
        warnings = reconcile(self.ledger, [self.event(incoming)])
        self.assertTrue(any("多项任务" in warning for warning in warnings))
        self.assertEqual(self.ledger.snapshot(), before)
        self.assert_counts(a, ready=1)
        self.assert_counts(b, ready=1)

    def test_exact_package_and_plate_resolve_a_competing_toolpath(self):
        exact = self.sliced("实打同包.3mf", tag="exact")
        alternative = self.sliced("仅同刀路.3mf", tag="alternative")
        a = self.add("包和盘都相同", exact)
        b = self.add("刀路相同", alternative, allow_duplicate=True)
        self.assertEqual(reconcile(self.ledger, [self.event(exact)]), [])
        self.assert_counts(a, printing=1)
        self.assert_counts(b, ready=1)

    def test_existing_reservation_and_finished_legacy_copies_keep_original_total(self):
        counts = initial_counts(dict(copies=4, remaining=2, state="queued", inflight=1, finished=1))
        self.assertEqual({stage: qty for stage, qty in counts.items() if qty},
                         {"ready": 2, "printing": 1, "review": 1})
        path = self.sliced("有预占的盘.3mf")
        task = self.add("原队列", path, quantity=4)
        self.move(task, "ready", "printing", quantity=counts["printing"])
        self.move(task, "ready", "review", quantity=counts["review"])
        event = self.event(path)
        self.assertEqual(reconcile(self.ledger, [event, event]), [])
        self.assert_counts(task, ready=2, printing=1, review=1)
        self.assertEqual(len(self.card(task)["runs"]), 1)

    def test_four_copies_survive_partial_prints_and_replaying_collector_batches(self):
        path = self.sliced("四份.3mf")
        task = self.add("合 C", path, quantity=4)
        first = self.event(path, key="first")
        self.assertEqual(reconcile(self.ledger, [first]), [])
        self.assert_counts(task, ready=3, printing=1)
        ended = self.event(path, key="first", state="completed")
        paused = self.event(path, key="second", state="paused")
        batch = [ended, paused, paused]
        self.assertEqual(reconcile(self.ledger, batch), [])
        before = self.ledger.snapshot()
        self.assertEqual(reconcile(self.ledger, batch), [])
        self.assertEqual(self.ledger.snapshot(), before)
        self.assert_counts(task, ready=2, printing=1, review=1)
        self.assertEqual({run["key"]: run["bucket"] for run in self.card(task)["runs"]},
                         {"first": "review", "second": "printing"})
        self.assertEqual(reconcile(self.ledger, []), [])
        self.assert_counts(task, ready=2, printing=1, review=1)
        self.assertFalse(self.ledger.snapshot()["tasks"][0]["runs"][0]["fresh"])

    def test_failed_and_interrupted_attempts_go_to_hold_and_stay_there_on_replay(self):
        path = self.sliced("故障盘.3mf")
        task = self.add("待核对原因", path, quantity=3)
        batch = [self.event(path, key="failed", state="failed"),
                 self.event(path, key="interrupted", state="interrupted")]
        self.assertEqual(reconcile(self.ledger, batch), [])
        before = self.card(task)
        self.assertEqual(reconcile(self.ledger, batch), [])
        self.assertEqual(self.card(task), before)
        self.assert_counts(task, ready=1, hold=2)
        self.assertEqual({run["bucket"] for run in self.card(task)["runs"]}, {"hold"})

    def test_manual_correction_is_not_overwritten_by_an_old_late_receipt(self):
        path = self.sliced("需人工纠正.3mf")
        task = self.add("现场清点", path, quantity=2)
        printing = self.event(path)
        self.assertEqual(reconcile(self.ledger, [printing]), [])
        self.move(task, "printing", "hold", progress="实物有缺失，等待现场核对")
        before = self.card(task)
        old_end = self.event(path, state="completed")
        self.assertEqual(reconcile(self.ledger, [old_end, printing]), [])
        self.assertEqual(self.card(task), before)
        self.assert_counts(task, ready=1, hold=1)

    def test_independent_devices_manual_correction_targets_the_selected_run(self):
        path = self.sliced("合盘.3mf")
        task = self.add("并行两份", path, quantity=3)
        first = self.event(path, key="first", device="甲")
        second = self.event(path, key="second", device="乙")
        self.assertEqual(reconcile(self.ledger, [first, second]), [])
        self.assert_counts(task, ready=1, printing=2)
        with self.assertRaises(BoardError) as caught:
            self.move(task, "printing", "hold")
        self.assertEqual(caught.exception.code, "select_run")
        self.move(task, "printing", "hold", run_key="second")
        self.assertEqual(reconcile(self.ledger, [first, second]), [])
        self.assert_counts(task, ready=1, printing=1, hold=1)
        self.assertEqual([r["device"] for r in self.ledger.snapshot()["tasks"][0]["runs"]], ["甲"])


if __name__ == "__main__":
    unittest.main()

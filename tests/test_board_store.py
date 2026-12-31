from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from zipfile import ZipFile

from farm.board_store import BoardError, Ledger


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ledger = Ledger(self.root / "共享账本")
        self.project = self.ledger.write("project", {"request_id": "project", "name": "车架"})

    def add(self, quantity=5, *, request_id="add", **fields):
        args = {"request_id": request_id, "project_id": self.project["id"], "title": "前梁", "quantity": quantity}
        return self.ledger.write("add", {**args, **fields})

    def move(self, card, source, target, quantity, request_id, **fields):
        return self.ledger.write("move", {
            "request_id": request_id, "task_id": card["id"], "revision": card["revision"],
            "from_stage": source, "to_stage": target, "quantity": quantity, **fields,
        })

    def update(self, card, request_id, **fields):
        return self.ledger.write("update", {
            "request_id": request_id, "task_id": card["id"], "revision": card["revision"], **fields,
        }, who="人工")

    def assert_error(self, code, call, *args, **kwargs):
        with self.assertRaises(BoardError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def attachments(self, filename, *, marker):
        path = self.root / filename
        with ZipFile(path, "w") as archive:
            archive.writestr("Metadata/plate_2.gcode", "G90\nG1 X10\n")
            archive.writestr("Metadata/plate_3.gcode", "G90\nG1 X20\n")
            archive.writestr("Metadata/fixture.txt", marker)
        return path

    def both_write(self, fn):
        barrier = Barrier(2)

        def worker():
            local = Ledger(self.ledger.root)
            barrier.wait(timeout=8)
            return fn(local)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            return [future.result(timeout=10) for future in futures]

    def test_shared_across_windows_and_process_restart(self):
        card = self.add(progress="已确认五盘", next_step="核对切片", session="会话甲")
        second_window = Ledger(self.ledger.root)
        self.assertEqual(second_window.detail(card["id"])["next_step"], "核对切片")
        result = subprocess.run([
            sys.executable, "-B", "-X", "utf8", "-c",
            "import json,sys; from farm.board_store import Ledger; "
            "db=Ledger(sys.argv[1]); print(json.dumps(db.detail(sys.argv[2])))",
            str(self.ledger.root), card["id"],
        ], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, encoding="utf-8", check=True, timeout=10)
        restored = json.loads(result.stdout)
        self.assertEqual(restored["progress"], "已确认五盘")
        self.assertEqual(restored["counts"]["plan"], 5)
        self.assertEqual(restored["history"][0]["ref"], "会话甲")

    def test_distinct_data_directories_isolate_receipts_and_tasks(self):
        card = self.add()
        other = Ledger(self.root / "第二份账本")
        self.assertFalse(other.snapshot()["projects"])
        independent = other.write("project", {"request_id": "project", "name": "另一项目"})
        self.assertNotEqual(independent["id"], self.project["id"])
        self.assert_error("task_not_found", other.detail, card["id"])
        self.assertEqual(len(self.ledger.snapshot()["projects"]), 1)

    def test_concurrent_moves_cannot_reserve_more_than_available(self):
        card = self.add()

        def move(local):
            try:
                return local.write("move", {
                    "request_id": f"move-{id(local)}", "task_id": card["id"], "revision": card["revision"],
                    "from_stage": "plan", "to_stage": "ready", "quantity": 4,
                })
            except BoardError as error:
                return error.response()

        results = self.both_write(move)
        self.assertEqual(sorted(result.get("error", "ok") for result in results), ["ok", "revision_conflict"])
        current = self.ledger.detail(card["id"])
        self.assertEqual((current["counts"]["plan"], current["counts"]["ready"], current["total"]), (1, 4, 5))
        self.assert_error("quantity_conflict", self.move, current, "plan", "ready", 4, "stale-quantity")
        latest = self.move(current, "plan", "ready", 1, "last-copy")
        self.assertEqual(latest["counts"]["ready"], 5)

    def test_concurrent_replay_creates_one_task_and_one_event(self):
        args = {"request_id": "same", "project_id": self.project["id"], "title": "前梁", "session": "原会话"}
        a, b = self.both_write(lambda local: local.write("add", args))
        self.assertEqual(a["id"], b["id"])
        self.assertNotEqual(a["replayed"], b["replayed"])
        self.assertEqual(len(self.ledger.snapshot()["tasks"]), 1)
        self.assertEqual(len(self.ledger.history(task_id=a["id"])), 1)
        self.update(a, "refresh", title="前舱梁")
        replay = Ledger(self.ledger.root).write("add", args)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["revision"], a["revision"])
        self.assertEqual(self.ledger.detail(a["id"])["title"], "前舱梁")

    def test_idempotency_key_conflicts_with_different_payload(self):
        card = self.add()
        self.assert_error("request_id_conflict", self.add, 3)
        self.assertEqual(self.ledger.detail(card["id"])["counts"]["plan"], 5)

    def test_project_revision_and_duplicate_name(self):
        renamed = self.ledger.write("project", {
            "request_id": "rename", "project_id": self.project["id"], "revision": self.project["revision"],
            "name": "底盘", "goal": "试装", "next_step": "复核孔距",
        })
        error = self.assert_error("revision_conflict", self.ledger.write, "project", {
            "request_id": "old-name", "project_id": self.project["id"], "revision": self.project["revision"],
            "name": "旧名称",
        })
        self.assertEqual(error.info["current_revision"], renamed["revision"])
        self.assert_error("duplicate_project", self.ledger.write, "project", {"request_id": "duplicate", "name": "底盘"})
        self.assertEqual(self.ledger.snapshot()["projects"][0]["next_step"], "复核孔距")

    def test_active_same_name_and_version_requires_explicit_override(self):
        first = self.add(version="A")
        error = self.assert_error("possible_duplicate", self.add, request_id="second", version="A")
        self.assertEqual(error.info["existing_id"], first["id"])
        newer = self.add(request_id="third", version="B")
        override = self.add(request_id="fourth", version="A", allow_duplicate=True)
        self.assertEqual(len({first["id"], newer["id"], override["id"]}), 3)

    def test_split_quantities_keep_total_and_completion_needs_evidence(self):
        card = self.add()
        card = self.move(card, "plan", "ready", 4, "slice")
        card = self.move(card, "ready", "printing", 3, "start")
        card = self.move(card, "printing", "review", 2, "finished")
        self.assert_error("acceptance_required", self.move, card, "review", "done", 1, "accept", progress="   ")
        self.assertEqual(self.ledger.detail(card["id"])["revision"], card["revision"])
        card = self.move(card, "review", "done", 1, "accept", progress="实收一盘并完成试配")
        detail = self.ledger.detail(card["id"])
        self.assertEqual({k: v for k, v in detail["counts"].items() if v}, {
            "plan": 1, "ready": 1, "printing": 1, "review": 1, "done": 1,
        })
        self.assertEqual(detail["total"], 5)
        self.assertEqual(detail["progress"], "实收一盘并完成试配")
        self.assertIn("实收一盘并完成试配", detail["history"][0]["text"])

    def test_withdrawal_and_archive_keep_quantity_and_history(self):
        card = self.add(2, stage="ready")
        started = self.move(card, "ready", "printing", 1, "started")
        withdrawn = self.move(started, "printing", "ready", 1, "withdrawn", progress="现场确认本次未开机")
        archived = self.move(withdrawn, "ready", "archived", 2, "archive", progress="旧版整批归档")
        detail = self.ledger.detail(archived["id"])
        self.assertEqual((detail["total"], detail["pending"], detail["stage"]), (2, 0, "archived"))
        self.assertEqual(detail["counts"]["archived"], 2)
        self.assertEqual(len(detail["history"]), 4)
        self.assertIn("现场确认本次未开机", detail["history"][1]["text"])

    def test_cross_project_transfer_updates_details_and_both_histories(self):
        card = self.add()
        destination = self.ledger.write("project", {"request_id": "dest", "name": "备件区"})
        cursor = self.ledger.snapshot()["cursor"]
        self.update(card, "transfer", project_id=destination["id"], title="转入前梁", note="保留首件",
                    version="B", material="PETG", next_step="检查首层", session="核对记录")
        row = self.ledger.detail(card["id"])
        self.assertEqual((row["project"], row["title"], row["next_step"]), ("备件区", "转入前梁", "检查首层"))
        self.assertEqual([row["meta"][k] for k in ("note", "version", "material")], ["保留首件", "B", "PETG"])
        a, b = self.ledger.history(since=cursor, actor="人工")
        self.assertEqual((a["kind"], a["project_id"], b["kind"], b["project_id"]),
                         ("transfer", self.project["id"], "update", destination["id"]))
        self.assertEqual(a["ref"], "核对记录")
        self.assertEqual([p["counts"]["plan"] for p in self.ledger.snapshot()["projects"]], [0, 5])

    def test_quantity_adjusts_only_unstarted_stage(self):
        card = self.add(5, stage="ready")
        card = self.move(card, "ready", "printing", 3, "print")
        self.assert_error("invalid_request", self.update, card, "too-low", quantity=2, adjust_stage="ready")
        self.assert_error("invalid_request", self.update, card, "on-going", quantity=4, adjust_stage="printing")
        updated = self.update(card, "correct-plan", quantity=4, adjust_stage="ready")
        self.assertEqual((updated["counts"]["ready"], updated["counts"]["printing"]), (1, 3))

    def test_attachment_requires_local_file_and_explicit_plate_then_locks(self):
        card = self.add(1, stage="ready")
        multi = self.attachments("多盘.3mf", marker="one")
        for fields in ({"path": "relative.3mf"}, {"path": str(multi)}, {"path": str(multi), "plate": 1}, {"plate": 2}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.update(card, "attach", **fields)
        linked = self.update(card, "attach", path=str(multi), plate=3)
        attached = self.ledger.detail(card["id"])["meta"]["file"]
        self.assertEqual((attached["plate"], attached["path"]), (3, str(multi)))
        self.assertTrue(attached["toolpath"])
        printing = self.move(linked, "ready", "printing", 1, "print")
        self.assert_error("invalid_request", self.update, printing, "remove", path="")
        self.assert_error("invalid_request", self.update, printing, "swap", path=str(multi), plate=2)
        self.assertEqual(self.ledger.detail(card["id"])["meta"]["file"], attached)

    def test_distinct_packages_with_same_toolpath_trigger_duplicate_check(self):
        first = self.attachments("包装甲.3mf", marker="one")
        second = self.attachments("包装乙.3mf", marker="two")
        original = self.add(path=str(first), plate=2)
        error = self.assert_error("possible_duplicate", self.add, request_id="another", title="不同名称",
                                  path=str(second), plate=2)
        self.assertEqual(error.info["existing_id"], original["id"])
        distinct = self.add(request_id="another", title="不同盘", path=str(second), plate=3)
        self.assertNotEqual(distinct["id"], original["id"])


if __name__ == "__main__":
    unittest.main()

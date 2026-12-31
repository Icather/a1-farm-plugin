"""Verify atomic local orders and archive compatibility with synthetic slices."""

import concurrent.futures
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from farm.backup import BackupError, backup, restore
from farm.library import Library
from farm.matching import options
from farm.reports import Reports
from farm.store import SCHEMA_V1, Store
from support import package


_ORDER_FIELDS = ("order_id", "order_name", "note", "due")


class StoreOrderTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.workspace / "农场"
        self.store = Store(self.root)
        self.library = Library(self.root / "library")
        Reports(self.root)
        self.file = package(self.workspace, numbers=(2, 15))
        self.first, self.second = self.library.import_file(self.file)

    def test_assign_project_and_reorder_without_touching_other_slots(self):
        s = self.store
        red = s.save_project("红")
        blue = s.save_project("蓝")
        a, b = s.add_many([dict(plate=self.first, copies=3), dict(plate=self.second, copies=1)], project_id=red)
        c = s.add(self.first, 4, (), "", {}, project_id=blue)
        s.move(c, 1)
        s.move(b, 0, project_id=red)
        s.save_project("改名", red)
        self.assertEqual([(j["id"], j["project"]) for j in s.jobs()], [(b,"改名"), (c,"蓝"), (a,"改名")])
        with self.assertRaises(ValueError):
            s.remove_project(red)
        s.assign_project(b, blue, whole_order=True)
        s.remove_project(red)
        self.assertEqual([j["project_id"] for j in s.jobs()], [blue]*3)
        s.assign_project(a, "")
        self.assertEqual(s.get(a)["project"], "")
        self.assertEqual(s.get(b)["project"], "蓝")
        self.assertEqual(sum(j["remaining"] for j in s.jobs()), 8)

    def test_invalid_project_does_not_create_an_order(self):
        with self.assertRaises(ValueError):
            self.store.add_many([dict(plate=self.first, copies=2)], project_id="gone")
        with self.store.db(False) as db:
            self.assertEqual(db.execute("select count(*) from orders").fetchone()[0], 0)
        self.assertEqual(self.store.jobs(), [])
        for name in ("未分项目", "全部项目", "", "a"*49):
            with self.assertRaises(ValueError):
                self.store.save_project(name)

    def test_v2_order_database_upgrades_without_losing_jobs(self):
        old = self.store.add(self.first, 1, (), "", {})
        with self.store.db() as db:
            db.execute("DROP TABLE job_projects")
            db.execute("DROP TABLE projects")
        archive = self.workspace / "旧订单.zip"
        backup(self.root, archive)
        self.assertEqual(Store(self.root).get(old)["project_id"], "")
        restore(self.root, archive)
        self.assertEqual(self.store.get(old)["project_id"], "")

    def test_batch_preserves_input_order_and_independent_job_fields(self):
        legacy = self.store.add(self.first, 1, (), "", {}, name="单项")
        ids = self.store.add_many(
            [
                {
                    "plate": self.second,
                    "copies": 2,
                    "name": "远端盘",
                    "targets": ["a", "a", "b"],
                    "settings": {"bed_leveling": False, "flow_cali": True},
                },
                {
                    "plate": self.first,
                    "copies": 4,
                    "team": "左侧",
                    "settings": {"bed_leveling": True, "flow_cali": False},
                },
            ],
            owner="申请人甲",
            order_name="车架试件",
            note="分开交付\r\n先上线左侧",
            due="2028-02-29",
            hold=True,
        )
        self.assertEqual(len(set(ids)), 2)
        old, first, second = self.store.jobs()
        self.assertEqual([job["id"] for job in (old, first, second)], [legacy, *ids])
        self.assertEqual([job["position"] for job in (old, first, second)], [1, 2, 3])
        self.assertEqual([old[field] for field in _ORDER_FIELDS], [""] * 4)
        for job in (first, second):
            self.assertRegex(job["order_id"], r"^[0-9a-f]{32}$")
            self.assertEqual(job["order_id"], first["order_id"])
            self.assertEqual(job["order_name"], "车架试件")
            self.assertEqual(job["owner"], "申请人甲")
            self.assertEqual(job["note"], "分开交付\n先上线左侧")
            self.assertEqual(job["due"], "2028-02-29")
            self.assertEqual(job["state"], "held")
        self.assertEqual([first["plate"], second["plate"]], [self.second["id"], self.first["id"]])
        self.assertEqual([first["remaining"], second["remaining"]], [2, 4])
        self.assertEqual([first["name"], second["name"]], ["远端盘", self.first["name"]])
        self.assertEqual(first["targets"], ["a", "b"])
        self.assertEqual(second["team"], "左侧")
        self.assertEqual([first["options"]["bed_leveling"], first["options"]["flow_cali"]], [False, True])
        self.assertEqual([second["options"]["bed_leveling"], second["options"]["flow_cali"]], [True, False])

        self.store.edit(ids[0], state="cancelled")
        reopened = Store(self.root)
        cancelled = reopened.get(ids[0])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["order_id"], second["order_id"])
        self.assertEqual(reopened.get(legacy)["order_id"], "")
        self.assertEqual([j["id"] for j in reopened.jobs()], [legacy, ids[1]])
        self.assertEqual([j["id"] for j in reopened.jobs(history=True)], [legacy, *ids])

    def test_rejects_invalid_order_and_any_invalid_member_atomically(self):
        valid = {"plate": self.first, "copies": 1}
        invalid_rows = [
            {},
            {"plate": self.first, "copies": True},
            {"plate": self.first, "copies": 10000},
            {"plate": {"id": ""}, "copies": 1},
            {**valid, "targets": "a"},
            {**valid, "targets": ["a", 4]},
            {**valid, "team": 2},
            {**valid, "name": 9},
            {**valid, "settings": []},
            {**valid, "settings": {"flow_cali": "on"}},
            {**valid, "extra": "unknown"},
        ]
        for invalid in invalid_rows:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.add_many([valid, invalid])
        for kwargs in (
            {"due": "2027-02-29"},
            {"due": "20271229"},
            {"due": "2027-1-1"},
            {"due": None},
            {"owner": ""},
            {"order_name": "x" * 181},
            {"note": "\x00"},
            {"note": "x" * 1001},
            {"hold": 1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.store.add_many([valid], **kwargs)
        with self.assertRaises(ValueError):
            self.store.add_many([])
        self.assertEqual(self.store.jobs(history=True), [])
        self.assertEqual(self.store.events(), [])
        with self.store.db(False) as database:
            self.assertEqual(database.execute("SELECT count(*) FROM orders").fetchone()[0], 0)

    def test_failure_during_write_rolls_back_jobs_metadata_and_audit(self):
        real = self.store._insert_job
        calls = 0

        def fail_second(*args):
            nonlocal calls
            calls += 1
            key = real(*args)
            if calls == 2:
                raise sqlite3.IntegrityError("synthetic write failure")
            return key

        rows = [{"plate": self.first, "copies": 1}, {"plate": self.second, "copies": 2}]
        with (
            patch.object(self.store, "_insert_job", side_effect=fail_second),
            self.assertRaises(sqlite3.IntegrityError),
        ):
            self.store.add_many(rows)
        self.assertEqual(calls, 2)
        self.assertEqual(self.store.jobs(history=True), [])
        self.assertEqual(self.store.events(), [])
        with self.store.db(False) as database:
            for table in ("orders", "order_jobs"):
                self.assertEqual(database.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_separate_store_connections_keep_orders_contiguous(self):
        peers = self.store, Store(self.root)
        entries = [{"plate": self.first, "copies": 1}, {"plate": self.second, "copies": 2}]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            submissions = [
                pool.submit(store.add_many, entries, order_name=name)
                for store, name in zip(peers, ("订单甲", "订单乙"))
            ]
            batches = [submission.result(timeout=3) for submission in submissions]
        jobs = self.store.jobs()
        ids = [job["id"] for job in jobs]
        self.assertIn(ids, [batches[0] + batches[1], batches[1] + batches[0]])
        self.assertEqual(len({job["order_id"] for job in jobs}), 2)
        self.assertEqual([job["position"] for job in jobs], [1, 2, 3, 4])

    def make_legacy_db(self, root):
        root.mkdir()
        library = Library(root / "library")
        plate = library.import_file(self.file)[0]
        Reports(root)
        with closing(sqlite3.connect(root / "farm.sqlite3")) as database, database:
            database.executescript(SCHEMA_V1)
            database.execute(
                "INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "v1-job",
                    plate["id"],
                    "旧待打",
                    2,
                    2,
                    7,
                    "[]",
                    "",
                    json.dumps(options()),
                    "queued",
                    1800000000,
                    "旧申请人",
                ),
            )
        return plate

    def test_opens_existing_v1_database_without_changing_existing_queue(self):
        legacy_root = self.workspace / "旧版现场库"
        plate = self.make_legacy_db(legacy_root)
        reopened = Store(legacy_root)
        old = reopened.get("v1-job")
        self.assertEqual([old[field] for field in _ORDER_FIELDS], [""] * 4)
        self.assertEqual(old["state"], "queued")
        self.assertEqual(old["remaining"], 2)
        [new] = reopened.add_many([{"plate": plate, "copies": 1}])
        self.assertEqual([job["id"] for job in reopened.jobs()], ["v1-job", new])
        self.assertNotEqual(reopened.get(new)["order_id"], "")

    def test_restores_v1_archive_and_upgrades_before_store_reopen(self):
        legacy_root = self.workspace / "旧版归档源"
        plate = self.make_legacy_db(legacy_root)
        archive = self.workspace / "旧版备份.zip"
        backup(legacy_root, archive)
        with zipfile.ZipFile(archive) as zipped:
            snapshot = self.workspace / "旧版快照.sqlite3"
            snapshot.write_bytes(zipped.read("farm.sqlite3"))
        with closing(sqlite3.connect(snapshot)) as database:
            self.assertIsNone(
                database.execute("SELECT name FROM sqlite_schema WHERE name='orders'").fetchone()
            )

        result = restore(self.root, archive)
        self.assertEqual(result["held_jobs"], 1)
        # This Store instance was created before the restore. It must work immediately.
        old = self.store.get("v1-job")
        self.assertEqual(old["state"], "held")
        self.assertEqual([old[field] for field in _ORDER_FIELDS], [""] * 4)
        [new] = self.store.add_many([{"plate": plate, "copies": 1}], order_name="迁移后")
        self.assertEqual(self.store.get(new)["order_name"], "迁移后")
        self.assertTrue(self.library.verify(plate["id"]).is_file())

    def test_new_backup_preserves_shared_order_details_and_puts_jobs_on_hold(self):
        ids = self.store.add_many(
            [{"plate": self.first, "copies": 2}, {"plate": self.second, "copies": 3}],
            owner="申请人乙",
            order_name="板件",
            note="包装分开",
            project_id=self.store.save_project("项目备份"),
            due="2027-12-29",
        )
        expected = self.store.jobs()
        archive = self.workspace / "新备份.zip"
        backup(self.root, archive, include_files=False)
        target = self.workspace / "恢复库"
        restored_store = Store(target)
        Library(target / "library").import_file(self.file)
        Reports(target)

        result = restore(target, archive)
        self.assertEqual(result["held_jobs"], 2)
        restored = restored_store.jobs()
        self.assertEqual([job["id"] for job in restored], ids)
        for old, new in zip(expected, restored):
            self.assertEqual(new["state"], "held")
            self.assertEqual(new["project"], "项目备份")
            self.assertEqual(new["owner"], old["owner"])
            self.assertEqual(
                {field: new[field] for field in _ORDER_FIELDS}, {field: old[field] for field in _ORDER_FIELDS}
            )

    def test_restore_rejects_invalid_order_even_with_recomputed_manifest_hash(self):
        self.store.add_many([{"plate": self.first, "copies": 2}], due="2027-12-29")
        archive = self.workspace / "有效.zip"
        backup(self.root, archive)
        broken = self.workspace / "重算哈希的无效归档.zip"
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(broken, "w") as target:
            manifest = json.loads(source.read("manifest.json"))
            for info in source.infolist():
                if info.filename == "manifest.json":
                    continue
                block = source.read(info)
                if info.filename == "farm.sqlite3":
                    path = self.workspace / "损坏测试.sqlite3"
                    path.write_bytes(block)
                    with closing(sqlite3.connect(path)) as database, database:
                        database.execute("UPDATE orders SET due='2027-02-29'")
                    block = path.read_bytes()
                    manifest["members"][info.filename] = {
                        "size": len(block),
                        "sha256": hashlib.sha256(block).hexdigest(),
                    }
                target.writestr(info, block)
            target.writestr("manifest.json", json.dumps(manifest))
        with self.assertRaisesRegex(BackupError, "订单资料"):
            restore(self.root, broken)
        self.assertEqual(self.store.jobs()[0]["due"], "2027-12-29")
        self.assertFalse(list(self.workspace.glob("*.恢复前备份-*.zip")))


if __name__ == "__main__":
    unittest.main()

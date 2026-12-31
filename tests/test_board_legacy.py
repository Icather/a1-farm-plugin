from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from farm.board_legacy import read_legacy


PACKAGE = "a" * 64
PLATE = PACKAGE + ":3"


class LegacyBoardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "旧农场 #1"
        self.root.mkdir()
        self.queue = self.root / "farm.sqlite3"
        self.library = self.root / "library" / "library.sqlite3"
        self.blobs = self.library.parent / "blobs"

    def seed_queue(self, *, groups=False):
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.executescript("""
                CREATE TABLE jobs(id TEXT, plate TEXT, name TEXT, copies INTEGER, remaining INTEGER,
                                  position INTEGER, state TEXT, created REAL, targets TEXT);
                CREATE TABLE runs(job TEXT, state TEXT, open INTEGER, device TEXT);
            """)
            db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       ("one", PLATE, "组件", 7, 2, 1, "held", 1700000000.25, "private-device"))
            db.executemany("INSERT INTO runs VALUES ('one', ?, ?, 'private-device')", (
                ("printing", 1), ("unknown", 1), ("finished", 1), ("completed", 0), ("failed", 1),
                ("rejected", 0), ("interrupted", 0),
            ))
            if groups:
                db.executescript("""
                    CREATE TABLE projects(id TEXT, name TEXT);
                    CREATE TABLE job_projects(job_id TEXT, project_id TEXT);
                    CREATE TABLE orders(id TEXT, name TEXT, note TEXT);
                    CREATE TABLE order_jobs(job_id TEXT, order_id TEXT);
                    INSERT INTO projects VALUES ('rear', '后舱');
                    INSERT INTO job_projects VALUES ('one', 'rear');
                    INSERT INTO orders VALUES ('order-1', '机架', '需要核对');
                    INSERT INTO order_jobs VALUES ('one', 'order-1');
                """)

    def seed_library(self, *, details=None, payload=True):
        self.blobs.mkdir(parents=True)
        if details is None:
            details = json.dumps({
                "grams": 16.25, "seconds": 360, "model": "A1",
                "filaments": [{"type": "PLA"}, {"type": "PETG"}, {"type": "PLA"}],
                "credentials": "private-access-code", "path": "outside.3mf",
            })
        with closing(sqlite3.connect(self.library)) as db, db:
            db.execute("CREATE TABLE plates(id TEXT, sha256 TEXT, plate INTEGER, details TEXT)")
            db.execute("INSERT INTO plates VALUES (?, ?, ?, ?)", (PLATE, PACKAGE, 3, details))
        if payload:
            (self.blobs / (PACKAGE + ".gcode.3mf")).write_bytes(b"fixture")

    def test_current_schema_and_counts_are_read_only(self):
        self.seed_queue(groups=True)
        self.seed_library()
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

        projects, jobs, warnings = read_legacy(self.root)

        self.assertEqual(warnings, [])
        self.assertEqual(projects, [{"id": "rear", "name": "后舱"}])
        self.assertEqual(jobs, [{
            "id": "one", "project_id": "rear", "project": "后舱", "order_id": "order-1", "order_name": "机架",
            "note": "需要核对", "title": "组件", "created": 1700000000.25, "copies": 7, "remaining": 2,
            "state": "held", "plate": 3, "package": PACKAGE,
            "path": str(self.blobs / (PACKAGE + ".gcode.3mf")), "grams": 16.25, "seconds": 360,
            "material": "PLA / PETG", "model": "A1", "inflight": 2, "finished": 2, "failed": 3,
        }])
        after = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_missing_databases_keep_old_task_identity_when_available(self):
        self.assertEqual(read_legacy(self.root), ([], [], []))
        self.assertEqual(list(self.root.iterdir()), [])
        self.seed_queue()
        projects, jobs, warnings = read_legacy(self.root)
        self.assertEqual(projects, [])
        for name in ("project_id", "project", "order_id", "order_name", "note", "path", "model", "material"):
            with self.subTest(name=name):
                self.assertEqual(jobs[0][name], "")
        self.assertEqual((jobs[0]["package"], jobs[0]["plate"]), (PACKAGE, 3))
        self.assertTrue(warnings)
        self.assertFalse(self.library.exists())

    def test_unavailable_payload_and_corrupt_details_keep_metadata_identity(self):
        self.seed_queue()
        self.seed_library(details="{", payload=False)
        _, jobs, warnings = read_legacy(self.root)
        self.assertEqual((jobs[0]["package"], jobs[0]["plate"], jobs[0]["path"]), (PACKAGE, 3, ""))
        self.assertEqual(len(warnings), 2)

    def test_payload_resolving_outside_blobs_is_rejected(self):
        self.seed_queue()
        self.seed_library(payload=False)
        outside = self.root / "outside.3mf"
        outside.write_bytes(b"fixture")
        candidate = self.blobs / (PACKAGE + ".gcode.3mf")
        real_resolve = Path.resolve

        def resolve(path, *, strict=False):
            return outside if path == candidate else real_resolve(path, strict=strict)

        with patch.object(Path, "resolve", resolve):
            _, jobs, warnings = read_legacy(self.root)
        self.assertEqual(jobs[0]["path"], "")
        self.assertTrue(warnings)

    def test_incompatible_queue_warns_without_leaking_raw_exception(self):
        self.queue.write_bytes(b"not a SQLite db")
        self.assertEqual(read_legacy(self.root), ([], [], ["旧农场数据库无法读取或版本不兼容。"]))


if __name__ == "__main__":
    unittest.main()

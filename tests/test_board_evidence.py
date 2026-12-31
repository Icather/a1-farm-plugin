from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from farm.board_evidence import scan


NOW = 1_800_000_100
PACKAGE = "a" * 64
TOOLPATH = "b" * 64
SOURCE = "internal-source"
SCHEMA = """
CREATE TABLE runs (source TEXT, run INTEGER, archive INTEGER, chosen_plate INTEGER,
                   state TEXT, started TEXT, ended TEXT, PRIMARY KEY(source, run));
CREATE TABLE archives (source TEXT, archive INTEGER, package TEXT, parse_error TEXT);
CREATE TABLE plates (package TEXT, plate INTEGER, toolpath TEXT, features TEXT);
CREATE TABLE layer_events (id INTEGER PRIMARY KEY, source TEXT, run INTEGER,
                           received_ms INTEGER, layer INTEGER, state TEXT, progress_pct INTEGER);
"""


class BoardEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def index(self, root, runs=(), layers=(), plates=None):
        root.mkdir(parents=True, exist_ok=True)
        path = root / "index.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(SCHEMA)
            db.executemany("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)", runs)
            db.execute("INSERT INTO archives VALUES (?, 7, ?, NULL)", (SOURCE, PACKAGE))
            db.executemany("INSERT INTO plates VALUES (?, ?, ?, ?)", plates if plates is not None else [
                (PACKAGE, 2, TOOLPATH.upper(), '{"layer_count": 121}'),
            ])
            db.executemany("INSERT INTO layer_events VALUES (?, ?, ?, ?, ?, ?, ?)", layers)
        return path

    def snapshot(self, root=None, **overrides):
        return {
            "path": self.root if root is None else root,
            "alias": "工作台 A1", "host": "192.0.2.22", "source": SOURCE,
            "stage": "printing", "run": 11, "updated": NOW - 1,
            "report": {"gcode_state": "PAUSE", "mc_percent": "70", "layer_num": 76,
                       "total_layer_num": 120, "subtask_name": "private task"},
            **overrides,
        }

    def test_live_run_requires_its_own_recent_layer_sample(self):
        self.index(self.root, [(SOURCE, 11, 7, None, "printing", NOW - 300, None)],
                   [(1, SOURCE, 11, (NOW - 3) * 1000, 74, "RUNNING", 68)])
        rows, warnings = scan([self.snapshot()], since=NOW - 60, now=NOW)
        self.assertEqual(warnings, [])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual({k: v for k, v in row.items() if k != "key"}, {
            "device": "工作台 A1", "started": NOW - 300, "ended": 0, "state": "paused",
            "package": PACKAGE, "plate": 2, "toolpath": TOOLPATH,
            "layer": 76, "layers": 120, "percent": 70, "fresh": True, "seen": NOW - 3,
        })
        for profile, instant in [
            (self.snapshot(run=12), NOW),
            (self.snapshot(source="other-source"), NOW),
            (self.snapshot(updated=NOW - 45), NOW),
            (self.snapshot(updated=NOW + 60), NOW + 60),
        ]:
            with self.subTest(profile=profile, instant=instant):
                fallback, _ = scan([profile], now=instant)
                self.assertEqual(fallback[0]["key"], row["key"])
                self.assertFalse(fallback[0]["fresh"])
                self.assertEqual(fallback[0]["layer"], 74)
                self.assertEqual(fallback[0]["layers"], 121)
                self.assertEqual(fallback[0]["state"], "printing")

    def test_terminal_states_and_multi_plate_ambiguity_keep_real_runs(self):
        self.index(self.root, [
            (SOURCE, 12, None, None, "failed", "2027-01-15T16:00:50+08:00", NOW - 1),
            (SOURCE, 11, 7, None, "completed", NOW - 200, NOW - 11),
            (SOURCE, 10, None, None, "cancelled", NOW - 230, NOW - 200),
            (SOURCE, 13, 7, 3, "firmware_changed", NOW - 12, None),
        ], plates=[(PACKAGE, 2, "bad", "invalid"), (PACKAGE, 3, TOOLPATH, '{}')])
        rows, warnings = scan([self.snapshot()], since=NOW - 20, now=NOW)
        self.assertEqual(warnings, [])
        self.assertEqual([r["state"] for r in rows], ["completed", "failed", "unknown"])
        completed, failed, unknown = rows
        self.assertEqual((completed["package"], completed["plate"], completed["toolpath"]), (PACKAGE, 0, ""))
        self.assertEqual((failed["package"], failed["plate"], failed["percent"]), ("", 0, -1))
        self.assertEqual(failed["started"], 1_800_000_050)
        self.assertFalse(any(r["fresh"] for r in rows))
        self.assertEqual((unknown["plate"], unknown["toolpath"]), (3, TOOLPATH))

    def test_runs_without_optional_history_tables_remain_visible(self):
        database = self.index(self.root, [(SOURCE, 11, None, None, "printing", NOW - 10, None)])
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript("DROP TABLE layer_events; DROP TABLE archives; DROP TABLE plates;")
        rows, warnings = scan([self.snapshot()], now=NOW)
        self.assertEqual(warnings, [])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["state"], row["package"], row["plate"], row["toolpath"]), ("printing", "", 0, ""))
        self.assertEqual((row["layer"], row["layers"], row["percent"], row["seen"]), (-1, -1, -1, 0))
        self.assertFalse(row["fresh"])

    def test_relative_profile_identity_and_safe_labels(self):
        roots = [self.root, self.root / "多机" / "A1-192.0.2.22"]
        for root in roots:
            self.index(root, [(SOURCE, 11, None, None, "printing", NOW - 10, None)])
        profiles = [self.snapshot(root, alias="A1-192.0.2.22") for root in roots]
        rows, warnings = scan([*profiles, profiles[0]], now=NOW)
        self.assertEqual(warnings, [])
        self.assertEqual(len({row["key"] for row in rows}), 2)
        self.assertEqual({row["device"] for row in rows}, {"默认设备", "设备 2"})
        self.assertTrue(all(not row["fresh"] for row in rows))
        self.assertNotIn("192.0.2.22", repr(rows))
        self.assertNotIn(SOURCE, repr(rows))
        self.assertEqual([row["key"] for row in rows],
                         [row["key"] for row in scan(reversed(profiles), now=NOW)[0]])

    def test_missing_corrupt_and_locked_indexes_do_not_create_or_reveal_paths(self):
        missing = self.root / "多机" / "A1-192.0.2.40"
        corrupt = self.root / "多机" / "A1-192.0.2.41"
        corrupt.mkdir(parents=True)
        corrupt_path = corrupt / "index.sqlite3"
        corrupt_path.write_bytes(b"not sqlite")
        database = self.index(self.root)
        with closing(sqlite3.connect(database)) as db:
            db.execute("BEGIN EXCLUSIVE")
            rows, warnings = scan([self.snapshot(root) for root in (self.root, missing, corrupt)], now=NOW)
        self.assertEqual(rows, [])
        self.assertEqual(warnings, ["工作台 A1的采集索引暂时被占用", "工作台 A1缺少采集索引", "工作台 A1的采集索引读取失败"])
        self.assertFalse(missing.exists())
        self.assertEqual(corrupt_path.read_bytes(), b"not sqlite")


if __name__ == "__main__":
    unittest.main()

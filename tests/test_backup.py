import hashlib
import json
import sqlite3
import stat
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from farm.backup import BackupError, backup, restore
from farm.library import Library
from farm.reports import Reports
from farm.store import Store


class BackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.source = self.workspace / "源库"
        self.target = self.workspace / "目标库"
        self.archived = self.workspace / "备份.zip"
        self.store, self.library, self.reports = self.initialize(self.source)
        self.local_store, self.local_library, self.local_reports = self.initialize(self.target)

    @staticmethod
    def initialize(root):
        return Store(root), Library(root / "library"), Reports(root)

    def plate(self, library=None):
        path = self.workspace / "合成切片.gcode.3mf"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
            # The fixture must have byte-identical ZIP timestamps on separate imports.
            archive.writestr(
                zipfile.ZipInfo("[Content_Types].xml"),
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            )
            archive.writestr(
                zipfile.ZipInfo("Metadata/plate_1.gcode"),
                (
                    "; HEADER_BLOCK_START\n; BambuStudio\n; HEADER_BLOCK_END\n"
                    "; CONFIG_BLOCK_START\n; printer_model = Bambu Lab A1\n"
                    "; nozzle_diameter = 0.4\n; curr_bed_type = Textured PEI Plate\n"
                    "; filament_type = PLA\n; CONFIG_BLOCK_END\nG1 X1 Y1 E0.1\n"
                ),
            )
        return (library or self.library).import_file(path)[0]

    def add_job(self, store, plate):
        return store.add(plate, 2, ["fake-a1"], "打样", {}, name="合成任务")

    def open_run(self, store, job):
        store.reserve(store.get(job), {"id": "fake-a1", "link": "wifi"}, "fake-run", "marker", "part.3mf")

    def rewrite_archive(self, *, change=None, extra=None):
        rewritten = self.workspace / "修改后的归档.zip"
        with zipfile.ZipFile(self.archived) as source:
            manifest = json.loads(source.read("manifest.json"))
            with zipfile.ZipFile(rewritten, "w") as target:
                for item in source.infolist():
                    if item.filename == "manifest.json":
                        continue
                    content = source.read(item)
                    if change is not None:
                        content = change(item.filename, content, manifest)
                    target.writestr(item, content)
                if extra is not None:
                    target.writestr(*extra)
                target.writestr("manifest.json", json.dumps(manifest))
        return rewritten

    def test_full_roundtrip_with_wal_and_held_queue(self):
        plate = self.plate()
        job = self.add_job(self.store, plate)
        self.open_run(self.store, job)
        self.store.configure(heating=4)
        self.store.save_device(
            "fake-a1",
            {
                "id": "fake-a1",
                "name": "合成 A1",
                "bound": "plugin",
                "ca": "example-private-cert.pem",
                "host": "192.0.2.20",
                "serial": "FAKE-1",
                "access_code": "synthetic-private-code",
            },
        )
        with self.store.db() as db:
            db.execute("INSERT INTO settings VALUES ('credential', '\"synthetic-legacy-secret\"')")
        (self.source / "ignored.key").write_text("synthetic-key", encoding="utf-8")
        (self.target / "keep.txt").write_text("保留", encoding="utf-8")
        self.local_store.configure(heating=9)
        self.local_reports.record({"id": "previous"})

        with closing(sqlite3.connect(self.reports.path)) as database:
            database.execute("BEGIN")
            database.execute("SELECT count(*) FROM print_jobs").fetchone()
            self.reports.record({"id": "from-wal", "material": "PLA", "grams": 2})
            self.assertTrue(Path(str(self.reports.path) + "-wal").exists())
            result = backup(self.source, self.archived)
        self.assertEqual(result["files"], 4)
        with zipfile.ZipFile(self.archived) as archive:
            self.assertNotIn("ignored.key", archive.namelist())
            self.assertNotIn("farm.sqlite3-wal", archive.namelist())
            database_bytes = archive.read("farm.sqlite3")
            for excluded in (b"synthetic-private-code", b"example-private-cert", b"synthetic-legacy-secret"):
                self.assertNotIn(excluded, database_bytes)

        restored = restore(self.target, self.archived)
        self.assertEqual(restored["held_jobs"], 1)
        self.assertEqual(restored["unknown_runs"], 1)
        self.assertEqual(self.local_store.settings()["heating"], 4)
        self.assertEqual(self.local_store.get(job)["state"], "held")
        self.assertEqual(self.local_store.get(job)["remaining"], 1)
        self.assertEqual(self.local_store.active()["fake-a1"]["state"], "unknown")
        self.assertEqual(self.local_store.active()["fake-a1"]["heating"], 0)
        self.assertNotIn("ca", self.local_store.configs()["fake-a1"])
        self.assertTrue(self.local_library.verify(plate["id"]).is_file())
        self.assertEqual(self.local_reports.search()[0]["id"], "from-wal")
        self.assertEqual((self.target / "keep.txt").read_text(encoding="utf-8"), "保留")

        rollback = Path(restored["rollback"])
        self.assertEqual(rollback.parent, self.target.parent)
        third = self.workspace / "回滚验证库"
        prior, _, prior_reports = self.initialize(third)
        restore(third, rollback)
        self.assertEqual(prior.settings()["heating"], 9)
        self.assertEqual(prior_reports.search()[0]["id"], "previous")

    def test_metadata_only_requires_identical_local_blob(self):
        plate = self.plate()
        self.add_job(self.store, plate)
        self.local_store.configure(heating=9)
        result = backup(self.source, self.archived, include_files=False)
        self.assertEqual(result["files"], 3)
        with self.assertRaises(BackupError):
            restore(self.target, self.archived)
        self.assertEqual(self.local_store.settings()["heating"], 9)
        local_plate = self.plate(self.local_library)
        self.assertEqual(local_plate["sha256"], plate["sha256"])
        result = restore(self.target, self.archived)
        self.assertFalse(result["include_files"])
        self.assertTrue(self.local_library.verify(plate["id"]).is_file())

    def test_current_open_run_blocks_restore_without_creating_rollback(self):
        local_job = self.add_job(self.local_store, self.plate(self.local_library))
        self.open_run(self.local_store, local_job)
        backup(self.source, self.archived)
        with self.assertRaisesRegex(BackupError, "占用"):
            restore(self.target, self.archived)
        self.assertEqual(self.local_store.active()["fake-a1"]["state"], "uploading")
        self.assertEqual(list(self.workspace.glob("*.恢复前备份-*.zip")), [])

    def test_rejects_manifest_hash_and_version_without_touching_data(self):
        self.local_store.configure(heating=6)
        backup(self.source, self.archived)

        def corrupt(name, content, manifest):
            if name == "farm.sqlite3":
                return content[:-1] + bytes([content[-1] ^ 1])
            return content

        with self.assertRaisesRegex(BackupError, "SHA-256"):
            restore(self.target, self.rewrite_archive(change=corrupt))

        def new_version(name, content, manifest):
            manifest["version"] = 99
            return content

        with self.assertRaisesRegex(BackupError, "版本"):
            restore(self.target, self.rewrite_archive(change=new_version))
        self.assertEqual(self.local_store.settings()["heating"], 6)
        self.assertEqual(list(self.workspace.glob("*.恢复前备份-*.zip")), [])

    def test_rejects_traversal_and_nonregular_archive_members(self):
        backup(self.source, self.archived)
        with self.assertRaisesRegex(BackupError, "路径"):
            restore(self.target, self.rewrite_archive(extra=("../穿越.txt", b"test")))
        self.assertFalse((self.target / "穿越.txt").exists())
        self.assertFalse((self.workspace / "穿越.txt").exists())
        for kind in (stat.S_IFLNK, stat.S_IFCHR):
            with self.subTest(kind=kind):
                entry = zipfile.ZipInfo("library/blobs/" + "2" * 64 + ".gcode.3mf")
                entry.create_system = 3
                entry.external_attr = (kind | 0o600) << 16
                with self.assertRaisesRegex(BackupError, "非普通文件"):
                    restore(self.target, self.rewrite_archive(extra=(entry, b"test")))

    def test_rejects_wrong_database_schema_even_if_hash_is_recomputed(self):
        backup(self.source, self.archived)

        def add_unexpected_trigger(name, content, manifest):
            if name != "farm.sqlite3":
                return content
            path = self.workspace / "额外数据库.sqlite3"
            path.write_bytes(content)
            with closing(sqlite3.connect(path)) as database, database:
                database.execute("CREATE TRIGGER unexpected AFTER UPDATE ON jobs BEGIN SELECT 1; END")
            updated = path.read_bytes()
            manifest["members"][name] = {"size": len(updated), "sha256": hashlib.sha256(updated).hexdigest()}
            return updated

        with self.assertRaisesRegex(BackupError, "数据库结构"):
            restore(self.target, self.rewrite_archive(change=add_unexpected_trigger))

    def test_rejects_dangling_jobs_or_changed_blob(self):
        plate = self.plate()
        self.add_job(self.store, plate)
        content = Path(plate["path"]).read_bytes()
        Path(plate["path"]).write_bytes(b"different")
        with self.assertRaisesRegex(BackupError, "哈希"):
            backup(self.source, self.archived)
        self.assertFalse(self.archived.exists())
        Path(plate["path"]).write_bytes(content)
        with self.store.db() as database:
            database.execute("UPDATE jobs SET plate='missing'")
        with self.assertRaisesRegex(BackupError, "引用"):
            backup(self.source, self.archived)
        self.assertFalse(self.archived.exists())

    def test_failed_publication_restores_original_files(self):
        self.store.configure(heating=4)
        plate = self.plate()
        self.local_store.configure(heating=9)
        self.local_reports.record({"id": "previous"})
        backup(self.source, self.archived)
        original_replace = Path.replace

        def replace(source, destination):
            if (
                source.name == "reports.sqlite3"
                and Path(destination) == self.local_reports.path
                and "previous" not in source.parts
            ):
                raise PermissionError("synthetic replacement error")
            return original_replace(source, destination)

        with patch.object(Path, "replace", replace), self.assertRaisesRegex(BackupError, "replacement error"):
            restore(self.target, self.archived)
        self.assertEqual(self.local_store.settings()["heating"], 9)
        self.assertEqual(self.local_reports.search()[0]["id"], "previous")
        self.assertFalse((self.local_library.blobs / Path(plate["path"]).name).exists())
        self.assertEqual(len(list(self.workspace.glob("*.恢复前备份-*.zip"))), 1)
        self.assertEqual(list(self.workspace.glob(".农场恢复-*")), [])

    def test_backup_location_must_be_outside_and_never_overwrite_existing_archive(self):
        with self.assertRaisesRegex(BackupError, "目录外"):
            backup(self.source, self.source / "不允许.zip")
        self.archived.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(BackupError, "已存在"):
            backup(self.source, self.archived)
        self.assertEqual(self.archived.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()

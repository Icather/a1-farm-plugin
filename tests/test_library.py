import concurrent.futures
import hashlib
import json
from pathlib import Path
import stat
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
import zipfile
import zlib

from farm.library import Library, LibraryError, PNG_SIGNATURE


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


PNG = (
    PNG_SIGNATURE
    + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
    + png_chunk(b"IDAT", zlib.compress(b"\x00\x7f"))
    + png_chunk(b"IEND", b"")
)
CONTENT_TYPES = b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
GCODE = b"""; HEADER_BLOCK_START
; BambuStudio 02.09.02.62
; model printing time: 1d 2h 0m 1s; total estimated time: 1d 2h 1m 2s
; total filament weight [g] : 10.00, 3.25, 0
; HEADER_BLOCK_END
; CONFIG_BLOCK_START
; printer_model = Bambu Lab A1
; nozzle_diameter = 0.4
; nozzle_volume_type = Standard
; curr_bed_type = Textured PEI Plate
; filament_type = PETG;PLA;PETG
; filament_colour = #AABBCC;#010203;#000000
; CONFIG_BLOCK_END
; EXECUTABLE_BLOCK_START
G1 X1 Y1 E0.1
; EXECUTABLE_BLOCK_END
"""


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.lib = Library(self.root / "库存")

    def test_read_session_is_thread_local_and_closes_after_error(self):
        # Both libraries need the same bytes. Rebuilding the ZIP across a
        # timestamp boundary changes its plate ID and aborts the session early.
        source = self.package()
        plate = self.lib.import_file(source)[0]
        key = plate["id"]
        other = Library(self.root / "另一库存")
        self.assertEqual(other.import_file(source)[0]["id"], key)
        with patch.object(self.lib, "_connect", wraps=self.lib._connect) as connect:
            with self.assertRaisesRegex(LibraryError, "找不到指定的切片盘"):
                with self.lib.read_session():
                    self.assertEqual(self.lib.get(key), plate)
                    with self.lib.read_session():
                        self.assertEqual(self.lib.get(key), plate)
                    self.assertNotEqual(other.get(key)["path"], plate["path"])
                    connect.assert_called_once()
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        self.assertEqual(pool.submit(self.lib.get, key).result(), plate)
                    self.assertEqual(connect.call_count, 2)
                    self.lib.get("missing")
            self.assertEqual(self.lib.get(key), plate)
            self.assertEqual(connect.call_count, 3)

    def package(
        self, plate_numbers=(1,), *, source_name="试件", metadata=True, file_updates=None, extra=None
    ):
        path = self.root / (source_name + ".gcode.3mf")
        settings = ElementTree.Element("config")
        model = ElementTree.Element("config")
        files = {"[Content_Types].xml": CONTENT_TYPES}
        for number in plate_numbers:
            plate = ElementTree.SubElement(settings, "plate")
            for key, value in {
                "index": str(number),
                "printer_model_id": "N2S",
                "nozzle_diameters": "0.4",
                "prediction": "93700",
                "weight": "13.25",
                "outside": "false",
            }.items():
                ElementTree.SubElement(plate, "metadata", {"key": key, "value": value})
            ElementTree.SubElement(
                plate, "nozzle", {"id": "0", "volume_type": "Standard", "nozzle_diameter": "0.4"}
            )
            for slot, type_, color, grams in [(1, "PETG", "#AABBCC", "10.0"), (2, "PLA", "#010203", "3.25")]:
                ElementTree.SubElement(
                    plate,
                    "filament",
                    {
                        "id": str(slot),
                        "type": type_,
                        "color": color,
                        "used_g": grams,
                    },
                )
            model_plate = ElementTree.SubElement(model, "plate")
            gcode_name = f"Metadata/plate_{number}.gcode"
            for key, value in [("plater_id", str(number)), ("gcode_file", gcode_name)]:
                ElementTree.SubElement(model_plate, "metadata", {"key": key, "value": value})
            files[gcode_name] = GCODE
            files[gcode_name + ".md5"] = (
                hashlib.md5(GCODE, usedforsecurity=False).hexdigest().upper().encode()
            )

        if metadata:
            files.update(
                {
                    "Metadata/slice_info.config": ElementTree.tostring(settings),
                    "Metadata/model_settings.config": ElementTree.tostring(model),
                    "Metadata/project_settings.config": json.dumps(
                        {
                            "printer_model": "Bambu Lab A1",
                            "curr_bed_type": "Smooth PEI Plate",
                        }
                    ).encode(),
                }
            )
        if file_updates:
            for key, data in file_updates.items():
                if data is None:
                    files.pop(key, None)
                else:
                    files[key] = data

        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for key, data in files.items():
                archive.writestr(key, data)
            for key, data in extra or []:
                archive.writestr(key, data)
        return path

    def test_real_plate_numbers_layout_and_preview(self):
        source = self.package(
            (15, 3),
            file_updates={
                "Metadata/plate_1.png": PNG,
                "Metadata/plate_3.png": PNG,
            },
        )
        plates = self.lib.import_file(source, "项目/打样")
        self.assertEqual([plate["plate"] for plate in plates], [3, 15])
        self.assertEqual(plates[0]["name"], "试件 · 第3盘")
        self.assertEqual(plates[0]["folder"], "项目/打样")
        self.assertEqual(plates[0]["model"], "A1")
        self.assertEqual(plates[0]["nozzle"], 0.4)
        self.assertEqual(plates[0]["nozzle_type"], "Standard")
        self.assertEqual(plates[0]["bed"], "Textured PEI Plate")
        self.assertEqual(plates[0]["seconds"], 93700)
        self.assertEqual(plates[0]["grams"], 13.25)
        self.assertEqual(
            plates[0]["filaments"],
            [
                {"slot": 0, "type": "PETG", "color": "AABBCC", "grams": 10.0},
                {"slot": 1, "type": "PLA", "color": "010203", "grams": 3.25},
            ],
        )
        self.assertEqual(plates[0]["path"], plates[1]["path"])
        self.assertEqual(plates[0]["sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        self.assertEqual(Path(plates[0]["path"]).read_bytes(), source.read_bytes())
        self.assertEqual(self.lib.preview(plates[0]["id"]), PNG)
        self.assertIsNone(self.lib.preview(plates[1]["id"]))

    def test_actual_package_can_contain_only_a_nonfirst_plate(self):
        plates = self.lib.import_file(self.package((15,), file_updates={"Metadata/plate_1.png": PNG}))
        self.assertEqual([plate["plate"] for plate in plates], [15])
        self.assertEqual(plates[0]["name"], "试件")
        self.assertIsNone(self.lib.preview(plates[0]["id"]))

    def test_management_and_reimport_preserve_per_plate_edits(self):
        source = self.package((1, 2))
        first, second = self.lib.import_file(source)
        one, two = first["id"], second["id"]
        self.lib.rename(two, "左壳")
        self.lib.move(two, "定稿\\左侧")
        self.lib.pin(two, True)
        self.assertEqual(self.lib.list_plates(folder=""), [first])
        self.assertEqual([item["id"] for item in self.lib.list_plates()], [two, one])
        self.assertEqual(self.lib.list_plates("左壳 petg A1", "定稿/左侧"), [self.lib.get(two)])
        self.assertEqual(self.lib.list_plates("别的"), [])
        self.assertEqual(self.lib.import_file(source, "其他"), [first, self.lib.get(two)])
        self.assertEqual(Library(self.root / "库存").get(two)["name"], "左壳")
        with self.assertRaisesRegex(LibraryError, "两级"):
            self.lib.move(two, "一/二/三")
        with self.assertRaisesRegex(LibraryError, "路径无效"):
            self.lib.move(two, "../一")

    def test_verify_detects_changed_or_missing_payload(self):
        source = self.package()
        plate = self.lib.import_file(source)[0]
        payload = self.lib.verify(plate["id"])
        self.assertTrue(payload.is_absolute())
        payload.write_bytes(b"damaged")
        with self.assertRaisesRegex(LibraryError, "校验失败"):
            self.lib.verify(plate["id"])
        self.lib.import_file(source)
        self.assertEqual(self.lib.verify(plate["id"]), payload)
        payload.unlink()
        with self.assertRaisesRegex(LibraryError, "丢失"):
            self.lib.verify(plate["id"])

    def test_delete_protects_references_and_shared_payload(self):
        first, second = self.lib.import_file(self.package((1, 2)))
        with self.assertRaisesRegex(LibraryError, "仍被引用"):
            self.lib.remove(first["id"], in_use=True)
        payload = self.lib.verify(first["id"])
        self.lib.remove(first["id"], in_use=False)
        with self.assertRaisesRegex(LibraryError, "找不到"):
            self.lib.get(first["id"])
        self.assertEqual(self.lib.verify(second["id"]), payload)
        self.lib.remove(second["id"], in_use=False)
        self.assertFalse(payload.exists())

    def test_fallback_gcode_metadata_and_sparse_material_slots(self):
        gcode_name = "Metadata/plate_1.gcode"
        gcode = GCODE.replace(b"10.00, 3.25, 0", b"0, 3.25, 10.00").replace(b"Standard", b"HighFlow")
        source = self.package(metadata=False, file_updates={gcode_name: gcode, gcode_name + ".md5": None})
        plate = self.lib.import_file(source)[0]
        self.assertEqual(plate["seconds"], 93662)
        self.assertEqual(plate["grams"], 13.25)
        self.assertEqual(plate["nozzle_type"], "High Flow")
        self.assertEqual([item["slot"] for item in plate["filaments"]], [1, 2])

    def test_unknown_fields_remain_empty(self):
        gcode_name = "Metadata/plate_1.gcode"
        gcode = b"; BambuStudio 02.09.02.62\nG1 X1 Y1\n"
        source = self.package(metadata=False, file_updates={gcode_name: gcode, gcode_name + ".md5": None})
        plate = self.lib.import_file(source)[0]
        for key in ("model", "nozzle_type", "bed"):
            self.assertEqual(plate[key], "")
        for key in ("nozzle", "seconds", "grams"):
            self.assertIsNone(plate[key])
        self.assertEqual(plate["filaments"], [])

    def test_sliced_3mf_is_accepted_by_content_with_short_extension(self):
        project = self.root / "已切片的多盘.3mf"
        project.write_bytes(self.package((2, 15), source_name="多盘").read_bytes())
        self.assertEqual([p["plate"] for p in self.lib.import_file(project)], [2, 15])

    def test_rejects_unsliced_mislabeled_and_bad_checksums(self):
        source = self.package(())
        with self.assertRaisesRegex(LibraryError, "找不到已切片"):
            self.lib.import_file(source)
        project = source.with_name("普通工程.3mf")
        project.write_bytes(source.read_bytes())
        with self.assertRaisesRegex(LibraryError, "找不到已切片"):
            self.lib.import_file(project)
        with self.assertRaisesRegex(LibraryError, "只接受"):
            self.lib.import_file(self.root / "裸刀路.gcode")
        source.write_bytes(b"not a zip")
        with self.assertRaisesRegex(LibraryError, "损坏"):
            self.lib.import_file(source)
        source = self.package(file_updates={"Metadata/plate_1.gcode.md5": b"ab" * 16})
        with self.assertRaisesRegex(LibraryError, "不符"):
            self.lib.import_file(source)
        self.assertEqual(self.lib.list_plates(), [])
        self.assertEqual(list(self.lib.blobs.iterdir()), [])

    def test_rejects_incomplete_multiplate_import_atomically(self):
        name = "Metadata/plate_2.gcode"
        source = self.package(
            (1, 2),
            file_updates={
                name: GCODE.replace(b"EXECUTABLE_BLOCK_END", b""),
                name + ".md5": None,
            },
        )
        with self.assertRaisesRegex(LibraryError, "未完整结束"):
            self.lib.import_file(source)
        self.assertEqual(self.lib.list_plates(), [])
        self.assertEqual(list(self.lib.blobs.iterdir()), [])

    def test_rejects_traversal_duplicates_symlinks_and_external_reference(self):
        symlink = zipfile.ZipInfo("Metadata/link")
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        for key in ("../漏出", "C:/漏出", "Metadata\\..\\漏出", "/绝对位置", "Metadata/aux", symlink):
            with self.subTest(key=key):
                path = self.package(extra=[(key, b"unclear")])
                with self.assertRaisesRegex(LibraryError, "不安全"):
                    self.lib.import_file(path)
        path = self.package(extra=[("metadata/PLATE_1.GCODE", b"collision")])
        with self.assertRaisesRegex(LibraryError, "重复"):
            self.lib.import_file(path)
        path = self.package(
            extra=[
                (
                    "_rels/.rels",
                    b'<Relationships><Relationship Target="https://example.invalid"/></Relationships>',
                )
            ]
        )
        with self.assertRaisesRegex(LibraryError, "不安全的文件引用"):
            self.lib.import_file(path)

    def test_rejects_archive_bomb_unsafe_xml_and_bad_png(self):
        source = self.package(extra=[("wide", b"x" * (128 * 1024))])
        with self.assertRaisesRegex(LibraryError, "压缩比"):
            self.lib.import_file(source)
        source = self.package(
            file_updates={
                "Metadata/slice_info.config": b'<!DOCTYPE config [<!ENTITY expansion "blocked">]><config/>',
            }
        )
        with self.assertRaisesRegex(LibraryError, "XML 声明"):
            self.lib.import_file(source)
        source = self.package(file_updates={"Metadata/plate_1.png": b"bogus"})
        with self.assertRaisesRegex(LibraryError, "PNG"):
            self.lib.import_file(source)

    def test_rejects_crc_failure_in_nonprinting_archive_entry(self):
        source = self.package()
        with zipfile.ZipFile(source, "a", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("untouched.part", b"original bytes")
        source.write_bytes(source.read_bytes().replace(b"original bytes", b"modified bytes"))
        with self.assertRaisesRegex(LibraryError, "损坏"):
            self.lib.import_file(source)

    def test_startup_recovers_uncommitted_and_staged_payload(self):
        with patch.object(self.lib, "_get", side_effect=RuntimeError("模拟事务提交前中断")):
            with self.assertRaisesRegex(RuntimeError, "模拟"):
                self.lib.import_file(self.package())
        (self.lib.blobs / "import-abcdefgh.tmp").write_bytes(b"unfinished")
        self.assertEqual(len(list(self.lib.blobs.iterdir())), 2)
        reopened = Library(self.root / "库存")
        self.assertEqual(reopened.list_plates(), [])
        self.assertEqual(list(reopened.blobs.iterdir()), [])

    def test_concurrent_import_shares_original(self):
        source = self.package((1, 5))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.lib.import_file(source), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.lib.list_plates()), 2)
        self.assertEqual(len(list(self.lib.blobs.iterdir())), 1)


if __name__ == "__main__":
    unittest.main()

"""Package checks that use project sources and temporary output only."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

import build_plugin

try:
    from a1risk.plugins import inspect_package
except ModuleNotFoundError as error:
    if error.name not in ("a1risk", "a1risk.plugins"):
        raise
    inspect_package = None


_COMMON = {
    "__init__",
    "ai_common",
    "session",
    "devices",
    "engine",
    "lan",
    "library",
    "matching",
    "reports",
    "store",
    "widgets",
}
_MODULES = {
    "a1_print_queue": _COMMON
    | {
        "ai_queue",
        "dispatch_info",
        "backup",
        "dashboard",
        "jobs_ui",
        "library_ui",
        "maintenance",
        "network_ui",
        "project_board",
        "queue_summary",
        "report_ui",
        "share",
        "share_ui",
        "window",
    },
    "a1_print_orders": _COMMON | {"ai_orders", "orders_ui", "order_widgets"},
}
_MANIFESTS = {
    "queue": {
        "api": 2,
        "id": "a1_print_queue",
        "name": "队列管理",
        "version": "2.6.1",
        "description": "按设备状态和耗材匹配任务，集中查看进度、清盘提醒与打印记录。",
        "ui": {"icon": "layers", "order": 10},
    },
    "orders": {
        "api": 2,
        "id": "a1_print_orders",
        "name": "打印下单",
        "version": "2.6.1",
        "description": "从切片库或预测结果选盘，设置份数、目标设备和打印前校准。",
        "ui": {"icon": "send", "order": 20, "prediction": "用这盘下单", "formats": [".3mf"]},
    },
}
_BY_ID = {manifest["id"]: manifest for manifest in _MANIFESTS.values()}


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = Path(build_plugin.__file__).resolve().parent

    def local_source(self):
        root = self.work / "合成源"
        farm = root / "farm"
        farm.mkdir(parents=True)
        for name in set.union(*_MODULES.values()):
            text = 'VERSION = "2.6.1"\n' if name == "__init__" else f"MODULE = {name!r}\n"
            (farm / f"{name}.py").write_text(text, encoding="utf-8")
        manifests = root / "manifests"
        manifests.mkdir()
        for stem in _MANIFESTS:
            (manifests / f"{stem}.json").write_bytes((self.repo / "manifests" / f"{stem}.json").read_bytes())
        (farm / "合成本机数据.sqlite3").write_bytes(b"SYNTHETIC PRIVATE")
        (root / "README.md").write_text("Unpackaged fixture", encoding="utf-8")
        return root

    def assert_packages(self, packages, output):
        self.assertEqual(set(packages), set(_MODULES))
        expected_files = set()
        for key, (path, checksum) in packages.items():
            with self.subTest(plugin=key):
                manifest = _BY_ID[key]
                self.assertEqual(path, output / f"{manifest['name']}_v2.6.1.a1plugin")
                self.assertEqual(checksum, hashlib.sha256(path.read_bytes()).hexdigest())
                sidecar = path.with_suffix(".sha256")
                self.assertEqual(sidecar.read_text(encoding="utf-8"), f"{checksum}  {path.name}\n")
                expected_files.update((path, sidecar))
                names = {"plugin.json"} | {f"plugin/{module}.py" for module in _MODULES[key]}
                with zipfile.ZipFile(path) as archive:
                    self.assertEqual(archive.namelist(), sorted(names))
                    self.assertIsNone(archive.testzip())
                    self.assertEqual(json.loads(archive.read("plugin.json")), manifest)
                    for item in archive.infolist():
                        self.assertEqual(item.date_time, (2026, 1, 1, 0, 0, 0))
                        self.assertEqual(item.create_system, 3)
                        self.assertEqual(item.external_attr >> 16, 0o100644)
                if inspect_package is not None:
                    validated = inspect_package(path)
                    self.assertEqual(validated.manifest, manifest)
                    self.assertEqual(validated.key, key)
                    self.assertEqual(validated.digest, checksum)
                    self.assertEqual(set(validated.sources), _MODULES[key])
        self.assertEqual(set(output.iterdir()), expected_files)

    def test_manifest_ids_commands_and_navigation(self):
        self.assertFalse((self.repo / "plugin.json").exists())
        for stem, manifest in _MANIFESTS.items():
            target = self.repo / "manifests" / f"{stem}.json"
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), manifest)

    def test_deterministic_whitelist_build_with_synthetic_modules(self):
        source = self.local_source()
        first_output, second_output = self.work / "构建甲", self.work / "构建乙"
        with patch.object(build_plugin, "BASE", source):
            first = build_plugin.build(first_output)
            for file in (source / "farm").glob("*.py"):
                os.utime(file, (1700000000, 1700000000))
            second = build_plugin.build(second_output)
        self.assert_packages(first, first_output)
        self.assert_packages(second, second_output)
        for key in first:
            self.assertEqual(first[key][1], second[key][1])
            self.assertEqual(first[key][0].read_bytes(), second[key][0].read_bytes())

    def test_unlisted_python_and_version_mismatch_stop_before_output(self):
        source = self.local_source()
        output = self.work / "不应生成"
        with patch.object(build_plugin, "BASE", source):
            unlisted = source / "farm" / "unreviewed.py"
            unlisted.write_text("PAYLOAD = 1\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "未列入 unreviewed"):
                build_plugin.build(output)
            unlisted.unlink()
            (source / "farm" / "__init__.py").write_text('VERSION = "99.0.0"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "版本与源码不一致"):
                build_plugin.build(output)
        self.assertFalse(output.exists())

    def test_second_package_failure_leaves_no_half_build(self):
        source = self.local_source()
        output = self.work / "失败输出"
        write_package = build_plugin._write_package

        def fail_second(archive, files):
            if archive.name.startswith("打印下单"):
                raise ValueError("合成打包故障")
            return write_package(archive, files)

        with (
            patch.object(build_plugin, "BASE", source),
            patch.object(
                build_plugin,
                "_write_package",
                side_effect=fail_second,
            ),
            self.assertRaisesRegex(ValueError, "合成打包故障"),
        ):
            build_plugin.build(output)
        self.assertEqual(list(output.iterdir()), [])

    def test_repository_sources_build_and_validate_in_host(self):
        output = self.work / "发布候选"
        self.assert_packages(build_plugin.build(output), output)


if __name__ == "__main__":
    unittest.main()

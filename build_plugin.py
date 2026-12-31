"""Build the project board from a reviewed allowlist. No device or dispatch modules."""

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import zipfile


BASE = Path(__file__).resolve().parent
BOARD_MODULES = ('__init__', 'board_store', 'board_sync', 'board_files', 'board_legacy', 'board_evidence', 'board_api', 'board_ui', 'board_widgets', 'board_dialogs')
# Kept only for regression checks and rollback, never included in a board package.
V2_SOURCE_ONLY = ('ai_common', 'ai_orders', 'ai_queue', 'backup', 'dashboard', 'devices', 'dispatch_info', 'engine', 'jobs_ui', 'lan', 'legacy_v2', 'library', 'library_ui', 'maintenance', 'matching', 'network_ui', 'order_widgets', 'orders_ui', 'project_board', 'queue_summary', 'report_ui', 'reports', 'session', 'share', 'share_ui', 'store', 'widgets', 'window')
_PACKAGES = (("board", "a1_print_board", "打印看板", BOARD_MODULES),)
_MANIFEST_KEYS = {"api", "id", "name", "version", "description", "ui"}
_PACKAGE_MAX = 8 * 1024 * 1024


def _read_local(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"打包源文件缺失或不在本项目内（{path.name}）")
    return path.read_text(encoding="utf-8")


def _load_manifest(stem, key, name, version):
    manifest = json.loads(_read_local(BASE / "manifests" / (stem + ".json")))
    if (
        not isinstance(manifest, dict)
        or set(manifest) != _MANIFEST_KEYS
        or type(manifest["api"]) is not int
        or manifest["api"] != 2
        or manifest["id"] != key
        or manifest["name"] != name
        or not isinstance(manifest["ui"], dict)
    ):
        raise ValueError(f"插件清单无效（{stem}）")
    if manifest["version"] != version:
        raise ValueError(f"插件版本与源码不一致（{stem}）")
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _source_files():
    expected = set(BOARD_MODULES)
    source = BASE / "farm"
    actual = {path.stem for path in source.glob("*.py")} - set(V2_SOURCE_ONLY)
    if actual != expected:
        missing = "、".join(sorted(expected - actual)) or "无"
        unlisted = "、".join(sorted(actual - expected)) or "无"
        raise ValueError(f"模块清单有变动。缺少 {missing}，未列入 {unlisted}")
    files = {}
    version = None
    for key in sorted(expected):
        path = source / (key + ".py")
        code = _read_local(path)
        tree = ast.parse(code, filename=path.name, feature_version=(3, 11))
        if key == "__init__":
            values = [
                ast.literal_eval(node.value)
                for node in tree.body
                if isinstance(node, ast.Assign)
                and any(getattr(t, "id", None) == "VERSION" for t in node.targets)
            ]
            if (
                len(values) != 1
                or not isinstance(values[0], str)
                or not re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", values[0])
            ):
                raise ValueError("入口源码需声明一个有效的 VERSION")
            version = values[0]
        files[key] = code.encode("utf-8")
    return files, version


def _write_package(archive, files):
    if sum(map(len, files.values())) > _PACKAGE_MAX:
        raise ValueError("插件包超过解压大小限制")
    with zipfile.ZipFile(archive, "w") as zipped:
        for name, data in sorted(files.items()):
            entry = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            zipped.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    if archive.stat().st_size > _PACKAGE_MAX:
        raise ValueError("插件包超过归档大小限制")
    with zipfile.ZipFile(archive) as zipped:
        if (
            zipped.testzip()
            or zipped.namelist() != sorted(files)
            or any(zipped.read(k) != v for k, v in files.items())
        ):
            raise ValueError("插件归档复核失败")
    return hashlib.sha256(archive.read_bytes()).hexdigest()


def build(output=None):
    """Return {plugin_id: (package_path, sha256)} for the board."""
    sources, version = _source_files()
    manifests = {key: _load_manifest(stem, key, name, version) for stem, key, name, _ in _PACKAGES}
    output = Path(output) if output is not None else BASE / "dist"
    output.mkdir(parents=True, exist_ok=True)
    results = {}
    with tempfile.TemporaryDirectory(prefix=".插件打包-", dir=output) as stage:
        stage = Path(stage)
        for _, key, name, modules in _PACKAGES:
            result = output / f"{name}_v{version}.a1plugin"
            files = {"plugin.json": manifests[key]}
            files.update((f"plugin/{module}.py", sources[module]) for module in modules)
            archive = stage / result.name
            digest = _write_package(archive, files)
            archive.with_suffix(".sha256").write_bytes(f"{digest}  {result.name}\n".encode("utf-8"))
            results[key] = result, digest

        for result, _ in results.values():
            os.replace(stage / result.name, result)
            checksum = result.with_suffix(".sha256")
            os.replace(stage / checksum.name, checksum)
    return results


if __name__ == "__main__":
    for key, (path, digest) in build().items():
        print(key, path, digest)

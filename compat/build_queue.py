"""Build the isolated legacy queue package from the pinned release and the current sources."""

import argparse
import ast
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from build_plugin import _write_package

BASE_DIGEST = "7fa8b780a38f034549b96084627b2a54b0d7ed25327e0e6698b8844e02ae9397"
OUTPUT = "队列管理_v2.6.4.a1plugin"
DASHBOARD = "plugin/dashboard.py"
AI_QUEUE = "plugin/ai_queue.py"
ENTRY = "plugin/__init__.py"
MANIFEST = "plugin.json"


def read_release(path):
    expected, name = path.with_suffix(".sha256").read_text(encoding="utf-8").split()
    if name != path.name or sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f"校验失败 {path.name}")
    with ZipFile(path) as archive:
        names = archive.namelist()
        if names != sorted(set(names)) or archive.testzip() is not None:
            raise ValueError(f"归档无效 {path.name}")
        return {name: archive.read(name) for name in names}


def replace_once(source, before, after):
    if source.count(before) != 1:
        raise ValueError(f"源文件中未找到唯一替换内容 {before[:80]!r}")
    return source.replace(before, after, 1)


def declaration(source, name):
    lines = source.splitlines(keepends=True)
    matches = [node for node in ast.parse(source).body
               if isinstance(node, ast.FunctionDef) and node.name == name]
    if len(matches) != 1 or len(matches[0].decorator_list) != 1:
        raise ValueError("队列接口没有唯一的装饰器和函数体")
    [function] = matches
    return b"".join(lines[function.decorator_list[0].lineno - 1:function.end_lineno])


def build(baseline, output_dir):
    """Use the direct-action baseline, preserving all shared session modules."""
    base = read_release(baseline)
    if sha256(baseline.read_bytes()).hexdigest() != BASE_DIGEST:
        raise ValueError("需要原版队列管理 2.6.1")
    output_dir.mkdir(parents=True, exist_ok=True)
    files = dict(base)
    manifest = json.loads(base[MANIFEST])
    manifest["version"] = "2.6.4"
    files[MANIFEST] = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8")
    files[ENTRY] = replace_once(base[ENTRY], b'VERSION = "2.6.1"', b'VERSION = "2.6.4"')
    source = HERE.parent / "farm"
    files[DASHBOARD] = (source / "dashboard.py").read_text(encoding="utf-8").encode()
    source_code = (source / "ai_queue.py").read_text(encoding="utf-8").encode()
    for name in ("authorize", "share_stop", "remove_device", "camera", "control", "clear_beds", "cancel_job"):
        direct = declaration(source_code, name)
        if b'mode="write", external=True' not in direct or any(
            term in direct for term in (b'ui=True', b'confirm(', b'_defer(')
        ):
            raise ValueError(f"{name} 应直接执行")
        files[AI_QUEUE] = replace_once(files[AI_QUEUE], declaration(base[AI_QUEUE], name), direct)
    # Never publish older UI paths when the checked-in handler already runs directly.
    if files[AI_QUEUE] != source_code:
        raise ValueError("成品队列接口与受测源码不同，请核对基线和接口差异")
    for name in files.keys() - {MANIFEST}:
        ast.parse(files[name], filename=name, feature_version=(3, 11))
    with TemporaryDirectory(prefix=".插件打包-", dir=output_dir) as stage:
        staged = Path(stage) / OUTPUT
        digest = _write_package(staged, files)
        checksum = staged.with_suffix(".sha256")
        checksum.write_bytes(f"{digest}  {staged.name}\n".encode("utf-8"))
        if read_release(staged) != files:
            raise ValueError("插件归档复核失败")
        staged.replace(output_dir / staged.name)
        checksum.replace(output_dir / checksum.name)
    print(f"{digest}  {OUTPUT}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=HERE.parent / "dist")
    args = parser.parse_args()
    build(args.baseline, args.output_dir)

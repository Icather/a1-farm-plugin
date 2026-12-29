"""Build a deterministic source-only package. Local data and configuration are never traversed."""

import ast
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
MODULES = (
    "__init__",
    "backup",
    "dashboard",
    "devices",
    "engine",
    "jobs_ui",
    "lan",
    "library",
    "library_ui",
    "maintenance",
    "matching",
    "network_ui",
    "report_ui",
    "reports",
    "share",
    "share_ui",
    "store",
    "widgets",
    "window",
)


def build(output=None):
    manifest = json.loads((BASE / "plugin.json").read_text(encoding="utf-8"))
    files = {"plugin.json": json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8")}
    if {f.stem for f in (BASE / "farm").glob("*.py")} != set(MODULES):
        raise ValueError("模块清单有变动，请先审核")
    for key in MODULES:
        path = BASE / "farm" / (key + ".py")
        if path.resolve() != path:
            raise ValueError("不可打包外部路径")
        code = path.read_text(encoding="utf-8")
        tree = ast.parse(code, filename=path.name, feature_version=(3, 11))
        if key == "__init__":
            version = next(
                ast.literal_eval(node.value)
                for node in tree.body
                if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "VERSION"
            )
            if version != manifest["version"]:
                raise ValueError("版本不一致")
        files["plugin/" + path.name] = code.encode("utf-8")
    output = Path(output or BASE / "dist")
    output.mkdir(parents=True, exist_ok=True)
    result = output / ("打印农场_v" + manifest["version"] + ".a1plugin")
    with tempfile.TemporaryDirectory(dir=output) as stage:
        archive = Path(stage) / result.name
        with zipfile.ZipFile(archive, "w") as z:
            for name, data in sorted(files.items()):
                info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
                info.external_attr = 0o100644 << 16
                z.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        with zipfile.ZipFile(archive) as z:
            if (
                z.testzip()
                or set(z.namelist()) != set(files)
                or any(z.read(k) != v for k, v in files.items())
            ):
                raise ValueError("插件归档复核失败")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        checksum = archive.with_suffix(".sha256")
        checksum.write_text(f"{digest}  {result.name}\n", encoding="utf-8")
        os.replace(archive, result)
        os.replace(checksum, result.with_suffix(".sha256"))
    return result, digest


if __name__ == "__main__":
    print(*build())

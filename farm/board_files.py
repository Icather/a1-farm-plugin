"""Read only the selected slice in a local 3MF. Never extract a file or contact a printer."""
from __future__ import annotations

from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import re
import zipfile

MAX_FILE = 512 * 1024 * 1024
MAX_GCODE = 512 * 1024 * 1024


def digest(stream, limit):
    measured = 0
    h = sha256()
    while data := stream.read(1024 * 512):
        measured += len(data)
        if measured > limit:
            raise ValueError("文件超过看板读入上限")
        h.update(data)
    return h.hexdigest()


def _local(path):
    if not path or not isinstance(path, (str, Path)):
        raise ValueError("请指定本机文件")
    p = Path(path)
    if not p.is_absolute() or p.drive.startswith(("\\", "/")) or str(p).startswith(("\\", "//")):
        raise ValueError("只支持本机绝对路径")
    if p.suffix.lower() not in (".3mf", ".gcode", ".stl", ".step", ".stp", ".sldprt", ".sldasm"):
        raise ValueError("可关联 3MF、G-code、STL、STEP 或 SolidWorks 工程")
    p = p.resolve(strict=True)
    if p.drive.startswith(("\\", "/")) or not p.is_file() or p.stat().st_size > MAX_FILE:
        raise ValueError("文件不可用或大于 512 MB")
    return p


def _entry(z, name, limit):
    entries = [e for e in z.infolist() if e.filename == name]
    if len(entries) != 1 or entries[0].file_size > limit or entries[0].flag_bits & 1:
        raise ValueError("切片成员缺失、受保护或大小异常")
    return entries[0]


@lru_cache(192)
def _facts(file, size, stamp, plate):
    p = Path(file)
    with p.open("rb") as f:
        package = digest(f, MAX_FILE)
    toolpath = ""
    if p.suffix.lower() == ".3mf":
        with zipfile.ZipFile(p) as z:
            if len(z.filelist) > 16000:
                raise ValueError("3MF 成员过多")
            plates = {int(m[1]) for n in z.namelist()
                      if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n))}
            if plates:
                if not plate and len(plates) == 1:
                    plate = next(iter(plates))
                if plate not in plates:
                    raise ValueError("请指定文件内的盘号，可选 " + "、".join(map(str, sorted(plates)[:50])))
                info = _entry(z, f"Metadata/plate_{plate}.gcode", MAX_GCODE)
                with z.open(info) as f:
                    toolpath = digest(f, MAX_GCODE)
            elif not any(n.lower().endswith(".model") for n in z.namelist()):
                raise ValueError("未找到模型或切片")
    elif p.suffix.lower() == ".gcode":
        if plate not in (0, 1):
            raise ValueError("独立 G-code 只有一盘")
        toolpath, plate = package, 1
    stat = p.stat()
    if (stat.st_size, stat.st_mtime_ns) != (size, stamp):
        raise ValueError("文件正在变化，请稍后刷新")
    return dict(path=file, package=package, plate=plate or 1, toolpath=toolpath, size=size, stamp=stamp)


def inspect_file(path, plate=0):
    if type(plate) is not int or not 0 <= plate <= 9999:
        raise ValueError("盘号不正确")
    try:
        p = _local(path)
        stat = p.stat()
        return dict(_facts(str(p), stat.st_size, stat.st_mtime_ns, plate))
    except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError):
        raise ValueError("本机文件无法读取，请核对路径和文件内容") from None


@lru_cache(100)
def _thumb(path, plate, stamp):
    with zipfile.ZipFile(path) as z:
        for name in (f"Metadata/plate_{plate}_small.png", f"Metadata/plate_{plate}.png",
                     f"Metadata/top_{plate}.png"):
            if name not in z.namelist():
                continue
            raw = z.read(_entry(z, name, 1024 * 1024))
            if (raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) > 24
                    and 0 < int.from_bytes(raw[16:20], "big") <= 1024
                    and 0 < int.from_bytes(raw[20:24], "big") <= 1024):
                return raw
    return b""


def preview(file):
    if not file.get("path", "").lower().endswith(".3mf"):
        return b""
    try:
        p = _local(file["path"])
        ts = p.stat().st_mtime_ns
        if file.get("stamp") and file["stamp"] != ts:
            return b""
        return _thumb(str(p), file.get("plate") or 1, ts)
    except (ValueError, OSError, zipfile.BadZipFile, RuntimeError, EOFError):
        return b""

"""Read an existing farm's projects and plate counts without opening a device session."""

from contextlib import closing
import json
import math
from pathlib import Path
import re
import sqlite3


_PACKAGE = re.compile(r"[0-9a-f]{64}")
_PLATE_ID = re.compile(r"([0-9a-f]{64}):([1-9][0-9]{0,8})")


def _open(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def _warn(warnings, message):
    if message not in warnings:
        warnings.append(message)


def _read_queue(path, warnings):
    with closing(_open(path)) as db:
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        fields = ["j.id", "j.name AS title", "j.plate AS old_plate", "j.created", "j.copies", "j.remaining", "j.state"]
        joins = []
        projects = []
        if "projects" in tables:
            projects = [dict(row) for row in db.execute("SELECT id, name FROM projects ORDER BY name, id")]
        if {"projects", "job_projects"} <= tables:
            fields.extend(["coalesce(p.id, '') AS project_id", "coalesce(p.name, '') AS project"])
            joins.append("LEFT JOIN job_projects jp ON jp.job_id=j.id LEFT JOIN projects p ON p.id=jp.project_id")
        else:
            fields.extend(["'' AS project_id", "'' AS project"])
            if {"projects", "job_projects"} & tables:
                _warn(warnings, "旧项目关联表不完整。")
        if {"orders", "order_jobs"} <= tables:
            fields.extend(["coalesce(o.id, '') AS order_id", "coalesce(o.name, '') AS order_name", "coalesce(o.note, '') AS note"])
            joins.append("LEFT JOIN order_jobs oj ON oj.job_id=j.id LEFT JOIN orders o ON o.id=oj.order_id")
        else:
            fields.extend(["'' AS order_id", "'' AS order_name", "'' AS note"])
            if {"orders", "order_jobs"} & tables:
                _warn(warnings, "旧订单关联表不完整。")

        counts = """
            SELECT job,
                   sum(CASE WHEN open=1 AND state NOT IN
                        ('finished','completed','failed','rejected','interrupted') THEN 1 ELSE 0 END) AS inflight,
                   sum(CASE WHEN state IN ('finished','completed') THEN 1 ELSE 0 END) AS finished,
                   sum(CASE WHEN state IN ('failed','rejected','interrupted') THEN 1 ELSE 0 END) AS failed
            FROM runs GROUP BY job
        """
        joins.append(f"LEFT JOIN ({counts}) stats ON stats.job=j.id")
        fields.extend(f"coalesce(stats.{name}, 0) AS {name}" for name in ("inflight", "finished", "failed"))
        query = f"SELECT {', '.join(fields)} FROM jobs j {' '.join(joins)} ORDER BY j.position, j.created, j.id"
        return projects, [dict(row) for row in db.execute(query)]


def _read_plates(path, wanted):
    with closing(_open(path)) as db:
        return {
            row["id"]: row
            for row in db.execute("SELECT id, sha256, plate, details FROM plates")
            if row["id"] in wanted
        }


def _payload_path(blobs, package):
    candidate = blobs / (package + ".gcode.3mf")
    try:
        target = candidate.resolve(strict=True)
        if target.is_relative_to(blobs) and target.is_file() and target.suffix.lower() == ".3mf":
            return str(target)
    except (OSError, RuntimeError):
        pass
    return ""


def _nonnegative_number(value):
    if type(value) in (int, float) and value >= 0:
        try:
            if math.isfinite(value):
                return value
        except OverflowError:
            pass
    return 0


def _details(row, warnings):
    try:
        details = json.loads(row["details"])
        if not isinstance(details, dict):
            raise ValueError
    except (ValueError, TypeError):
        _warn(warnings, "部分旧切片的预估信息无法读取。")
        details = {}
    filaments = details.get("filaments")
    if not isinstance(filaments, list):
        filaments = []
    materials = dict.fromkeys(
        filament["type"].strip() for filament in filaments
        if isinstance(filament, dict) and isinstance(filament.get("type"), str) and filament["type"].strip()
    )
    model = details.get("model")
    return {
        "grams": float(_nonnegative_number(details.get("grams"))),
        "seconds": int(_nonnegative_number(details.get("seconds"))),
        "material": " / ".join(materials),
        "model": model.strip() if isinstance(model, str) else "",
    }


def _attach_plate(job, row, blobs, warnings):
    old_plate = job.pop("old_plate")
    match = _PLATE_ID.fullmatch(old_plate) if isinstance(old_plate, str) else None
    package = match.group(1) if match else ""
    plate = int(match.group(2)) if match else 0
    job.update(package=package, plate=plate, path="", grams=0.0, seconds=0, material="", model="")
    if row is None:
        _warn(warnings, "部分任务缺少旧切片索引。")
        return
    digest, number = row["sha256"], row["plate"]
    if (
        not isinstance(digest, str) or not _PACKAGE.fullmatch(digest)
        or type(number) is not int or number < 1 or (match and (digest, number) != (package, plate))
    ):
        _warn(warnings, "部分旧切片索引的盘号或摘要无效。")
        return
    path = _payload_path(blobs, digest)
    if not path:
        _warn(warnings, "部分旧切片原件缺失或位于库外。")
    job.update(package=digest, plate=number, path=path, **_details(row, warnings))


def read_legacy(directory):
    """Return project rows, historical job rows and concise warnings from a local farm directory."""
    projects, jobs, warnings = [], [], []
    directory = Path(directory).resolve()
    queue = directory / "farm.sqlite3"
    if not queue.is_file():
        return projects, jobs, warnings
    try:
        projects, jobs = _read_queue(queue, warnings)
    except (sqlite3.Error, OSError):
        _warn(warnings, "旧农场数据库无法读取或版本不兼容。")
        return projects, jobs, warnings
    if not jobs:
        return projects, jobs, warnings

    library = directory / "library" / "library.sqlite3"
    plates = {}
    try:
        if library.is_file():
            plates = _read_plates(library, {job["old_plate"] for job in jobs})
    except (sqlite3.Error, OSError):
        _warn(warnings, "旧切片库无法读取或版本不兼容。")
    for job in jobs:
        _attach_plate(job, plates.get(job["old_plate"]), library.parent / "blobs", warnings)
    return projects, jobs, warnings

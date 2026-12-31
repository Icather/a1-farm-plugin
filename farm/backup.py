"""Local farm archives. Hold the application lock and stop all writers during restore.

Archives are private, unencrypted ZIP files containing device identities, print
history, and optionally slices. Keep them under the user's private filesystem ACL.
Structured credentials, certificate paths and external files are excluded. Free
text fields are retained, so avoid putting secrets in names, notes or task labels.
SHA-256 verifies content consistency, not the identity of the archive creator.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import uuid
import zipfile
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from .library import LibraryError, MAX_ARCHIVE_BYTES, PAYLOAD_FILE, SUFFIX, _ArchiveReader, _parse_archive
from .matching import options as print_options
from .reports import _SCHEMA as REPORT_SCHEMA
from .store import DEFAULTS, LIMITS, ORDER_SCHEMA, SCHEMA as FARM_SCHEMA, SCHEMA_V1, SCHEMA_V2, PROJECT_SCHEMA, project_name, _order_details


_FARM = "farm.sqlite3"
_REPORTS = "reports.sqlite3"
_LIBRARY = "library/library.sqlite3"
_DATABASES = (_FARM, _REPORTS, _LIBRARY)
_BLOBS = "library/blobs/"
_MANIFEST = "manifest.json"
_FORMAT = "a1-farm-backup"
_VERSION = 1
_CHUNK = 1024 * 1024
_MAX_MANIFEST = 4 * _CHUNK
_MAX_MEMBERS = 20000
_MAX_DATABASE = 8 * 1024 * _CHUNK
_HASH = re.compile(r"[0-9a-f]{64}")
_ORDER_ID = re.compile(r"[0-9a-f]{32}")
_SIDECARS = ("-wal", "-shm", "-journal")
_DEVICE_FIELDS = {
    key: str for key in ("id", "host", "model", "serial", "bound", "name", "group", "link", "bed", "notes")
} | {"high_flow": bool}
_LIBRARY_SCHEMA = """
CREATE TABLE IF NOT EXISTS plates (
    id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, plate INTEGER NOT NULL,
    name TEXT NOT NULL, folder TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0,
    details TEXT NOT NULL, preview BLOB
);
CREATE INDEX IF NOT EXISTS plates_hash ON plates (sha256);
"""


class BackupError(ValueError):
    """A backup or restore could not be completed safely."""


class _RollbackError(BackupError):
    pass


def _kind(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise BackupError(f"路径包含重解析点（{path.name}）")
    return stat.S_IFMT(info.st_mode)


def _require(path: Path, kind: int) -> Path:
    if _kind(path) != kind:
        raise BackupError(f"缺少或无法使用路径（{path.name}）")
    return path


def _root(path: Path) -> Path:
    path = _require(Path(path), stat.S_IFDIR).resolve()
    _require(path / "library", stat.S_IFDIR)
    _require(path / "library" / "blobs", stat.S_IFDIR)
    for name in _DATABASES:
        _require(path / name, stat.S_IFREG)
        for ending in _SIDECARS:
            sidecar = path / (name + ending)
            if _kind(sidecar) not in (None, stat.S_IFREG):
                raise BackupError(f"数据库日志路径不可用（{sidecar.name}）")
    return path


def _outside(root: Path, path: Path) -> Path:
    path = Path(path)
    path = _require(path.parent, stat.S_IFDIR).resolve() / path.name
    if path.is_relative_to(root):
        raise BackupError("备份归档必须放在数据目录外")
    if _kind(path) not in (None, stat.S_IFREG):
        raise BackupError(f"归档路径不可用（{path.name}）")
    return path


def _connect(path: Path, *, snapshot: bool = False) -> sqlite3.Connection:
    mode = "mode=ro&immutable=1" if snapshot else "mode=ro"
    database = sqlite3.connect(f"{path.as_uri()}?{mode}", uri=True, timeout=10)
    database.execute("PRAGMA trusted_schema=OFF")
    return database


def _schema(database: sqlite3.Connection) -> set[tuple]:
    rows = database.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE sql IS NOT NULL",
    )
    return {(kind, name, table, " ".join(sql.split())) for kind, name, table, sql in rows}


@lru_cache(maxsize=4)
def _expected_schema(name: str, *, legacy: bool = False, v2: bool = False) -> set[tuple]:
    definition = {
        _FARM: SCHEMA_V1 if legacy else SCHEMA_V2 if v2 else FARM_SCHEMA,
        _REPORTS: REPORT_SCHEMA,
        _LIBRARY: _LIBRARY_SCHEMA,
    }[name]
    with closing(sqlite3.connect(":memory:")) as database:
        database.executescript(definition)
        return _schema(database)


def _check_database(database: sqlite3.Connection, name: str, *, integrity: bool = True) -> bool:
    """Validate exactly the supported schemas. Return False for a legacy farm database."""
    observed = _schema(database)
    current = observed == _expected_schema(name) or (name == _FARM and observed == _expected_schema(name, v2=True))
    legacy = name == _FARM and not current and observed == _expected_schema(name, legacy=True)
    if database.execute("PRAGMA user_version").fetchone()[0] != 0 or not (current or legacy):
        raise BackupError(f"数据库结构或版本不受支持（{name}）")
    if integrity and (
        database.execute("PRAGMA quick_check(1)").fetchone() != ("ok",)
        or database.execute("PRAGMA foreign_key_check").fetchone() is not None
    ):
        raise BackupError(f"数据库一致性检查失败（{name}）")
    return current


def _copy_database(source: Path, target: Path, name: str) -> None:
    busy_deadline = time.monotonic() + 10

    def progress(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > busy_deadline:
            raise BackupError(f"数据库仍被占用（{name}）")

    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(_connect(source)) as original, closing(sqlite3.connect(target)) as copy:
        _check_database(original, name, integrity=False)
        original.backup(copy, pages=256, progress=progress, sleep=0.1)
        copy.execute("PRAGMA journal_mode=DELETE").fetchone()
        copy.execute("PRAGMA trusted_schema=OFF")
        _check_database(copy, name)


def _json_dict(value: str) -> dict:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise BackupError("数据库中的 JSON 对象无效")
    return parsed


def _safe_device(value: str) -> dict:
    details = _json_dict(value)
    return {
        key: item
        for key, item in details.items()
        if key in _DEVICE_FIELDS and type(item) is _DEVICE_FIELDS[key]
    }


def _sanitize_farm(path: Path) -> None:
    with closing(sqlite3.connect(path)) as database:
        database.execute("PRAGMA trusted_schema=OFF")
        database.execute("PRAGMA secure_delete=ON")
        with database:
            binds = ",".join("?" for _ in DEFAULTS)
            database.execute(f"DELETE FROM settings WHERE k NOT IN ({binds})", tuple(DEFAULTS))
            records = database.execute("SELECT id, details FROM devices").fetchall()
            database.executemany(
                "UPDATE devices SET details = ? WHERE id = ?",
                (
                    (json.dumps(_safe_device(details), ensure_ascii=False), device)
                    for device, details in records
                ),
            )
        database.execute("VACUUM")


def _blob_name(digest: str) -> str:
    return _BLOBS + digest + SUFFIX


def _validate_orders(farm: sqlite3.Connection) -> None:
    for order_id, owner, name, note, due, linked in farm.execute(
        """SELECT o.id, o.owner, o.name, o.note, o.due,
                  EXISTS (SELECT 1 FROM order_jobs oj WHERE oj.order_id=o.id) FROM orders o"""
    ):
        if not linked or not isinstance(order_id, str) or not _ORDER_ID.fullmatch(order_id):
            raise BackupError("归档的订单编号或引用无效")
        try:
            if _order_details(owner, name, note, due) != (owner, name, note, due):
                raise ValueError()
        except ValueError as error:
            raise BackupError("归档的订单资料无效") from error
    if farm.execute(
        """SELECT 1 FROM order_jobs oj JOIN jobs j ON j.id=oj.job_id
            JOIN orders o ON o.id=oj.order_id WHERE j.owner <> o.owner LIMIT 1"""
    ).fetchone():
        raise BackupError("归档的订单和任务申请人不一致")


def _references(stage: Path) -> dict[str, dict[int, tuple[dict, str | None]]]:
    """Validate archived DBs and return the distinct file/plate references."""
    with closing(_connect(stage / _LIBRARY, snapshot=True)) as library:
        _check_database(library, _LIBRARY)
        files = {}
        plate_ids = set()
        for key, digest, number, details, preview in library.execute(
            "SELECT id, sha256, plate, details, preview FROM plates"
        ):
            if (
                not isinstance(digest, str)
                or not _HASH.fullmatch(digest)
                or not isinstance(number, int)
                or not 1 <= number <= 9999
                or key != f"{digest}:{number}"
            ):
                raise BackupError("切片盘索引的哈希或编号无效")
            metadata = _json_dict(details)
            if (
                not isinstance(metadata.get("model"), str)
                or not isinstance(metadata.get("bed"), str)
                or not isinstance(metadata.get("filaments"), list)
                or any(
                    not isinstance(item, dict) or not isinstance(item.get("type"), str)
                    for item in metadata["filaments"]
                )
            ):
                raise BackupError("切片盘索引缺少应用所需的元数据")
            preview_digest = hashlib.sha256(preview).hexdigest() if preview is not None else None
            files.setdefault(_blob_name(digest), {})[number] = metadata, preview_digest
            plate_ids.add(key)

    with closing(_connect(stage / _FARM, snapshot=True)) as farm:
        if _check_database(farm, _FARM):
            _validate_orders(farm)
            if _schema(farm) == _expected_schema(_FARM):
                for key, name in farm.execute("SELECT id,name FROM projects"):
                    try:
                        if not isinstance(key, str) or len(key) != 32 or not key.isalnum() or project_name(name) != name:
                            raise ValueError
                    except ValueError:
                        raise BackupError("项目记录无效") from None
        for key, data in farm.execute("SELECT k, v FROM settings"):
            value = json.loads(data)
            if (
                key not in DEFAULTS
                or type(value) is not type(DEFAULTS[key])
                or (key in LIMITS and not LIMITS[key][0] <= value <= LIMITS[key][1])
            ):
                raise BackupError("归档的农场配置不受支持")
            if key == "columns" and (len(value) > 40 or any(not isinstance(item, str) for item in value)):
                raise BackupError("归档的栏位配置无效")
        for key, data in farm.execute("SELECT id, details FROM devices"):
            device = _json_dict(data)
            if (
                device != _safe_device(data)
                or device.get("id", key) != key
                or device.get("bound", "host") not in ("host", "plugin")
            ):
                raise BackupError("归档中的设备档案含非备份字段")
        for plate, targets, options, state, remaining, open_run in farm.execute(
            """SELECT plate, targets, options, state, remaining,
                      EXISTS (SELECT 1 FROM runs WHERE runs.job=jobs.id AND open=1)
               FROM jobs""",
        ):
            selected = json.loads(targets)
            if (
                not isinstance(selected, list)
                or any(not isinstance(key, str) for key in selected)
                or remaining < 0
                or state not in ("queued", "held", "cancelled")
            ):
                raise BackupError("归档的打印队列无效")
            try:
                print_options(_json_dict(options))
            except ValueError as error:
                raise BackupError("归档的打印选项无效") from error
            if (remaining > 0 or open_run) and plate not in plate_ids:
                raise BackupError("待派或活动任务引用了库中缺失的切片盘")
        if farm.execute("SELECT 1 FROM runs WHERE open NOT IN (0, 1) LIMIT 1").fetchone():
            raise BackupError("归档的活动任务标记无效")

    with closing(_connect(stage / _REPORTS, snapshot=True)) as reports:
        _check_database(reports, _REPORTS)
        for material, grams in reports.execute("SELECT material, grams FROM print_jobs"):
            if material is not None:
                names = json.loads(material)
                if not isinstance(names, str) and (
                    not isinstance(names, list) or any(not isinstance(item, str) for item in names)
                ):
                    raise BackupError("归档的打印流水耗材无效")
            if grams is not None:
                json.loads(grams)
    return files


def _stream(source, destination=None, limit: int = _MAX_DATABASE) -> dict:
    digest = hashlib.sha256()
    size = 0
    for block in iter(lambda: source.read(_CHUNK), b""):
        size += len(block)
        if size > limit:
            raise BackupError("归档成员体积超限")
        digest.update(block)
        if destination is not None:
            destination.write(block)
    return {"size": size, "sha256": digest.hexdigest()}


def _validate_blobs(
    root: Path,
    references: dict[str, dict[int, tuple[dict, str | None]]],
    *,
    hashed: bool = False,
) -> None:
    for name, indexed in references.items():
        path = _require(root / name, stat.S_IFREG)
        if not hashed:
            with path.open("rb") as stream:
                item = _stream(stream, limit=MAX_ARCHIVE_BYTES)
            if item["sha256"] != path.name.removesuffix(SUFFIX):
                raise BackupError(f"切片文件哈希不一致（{path.name}）")
        try:
            parsed = _parse_archive(path, "来自备份的切片")
        except LibraryError as error:
            raise BackupError(f"索引引用的切片文件无效（{path.name}）") from error
        available = {}
        for plate in parsed:
            number = plate.pop("plate")
            plate.pop("name")
            preview = plate.pop("preview")
            preview_digest = hashlib.sha256(preview).hexdigest() if preview is not None else None
            available[number] = plate, preview_digest
        if any(available.get(number) != metadata for number, metadata in indexed.items()):
            raise BackupError(f"切片文件与其打印盘索引不一致（{path.name}）")


def _entry(name: str) -> zipfile.ZipInfo:
    item = zipfile.ZipInfo(name)
    item.create_system = 3
    item.external_attr = (stat.S_IFREG | 0o600) << 16
    return item


def _write_archive(
    temporary: Path, snapshots: Path, root: Path, references: dict, include_files: bool
) -> dict:
    if len(references) + len(_DATABASES) + 1 > _MAX_MEMBERS:
        raise BackupError("切片文件数量超过归档格式上限")
    members = {}
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED) as archive:
        for name in (*_DATABASES, *(sorted(references) if include_files else ())):
            is_database = name in _DATABASES
            path = _require((snapshots if is_database else root) / name, stat.S_IFREG)
            with path.open("rb") as source, archive.open(_entry(name), "w", force_zip64=True) as target:
                members[name] = _stream(source, target, _MAX_DATABASE if is_database else MAX_ARCHIVE_BYTES)
            if not is_database and members[name]["sha256"] != path.name.removesuffix(SUFFIX):
                raise BackupError(f"切片文件在备份期间发生变化（{path.name}）")
        manifest = {
            "format": _FORMAT,
            "version": _VERSION,
            "include_files": include_files,
            "members": members,
        }
        metadata = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8")
        if len(metadata) > _MAX_MANIFEST:
            raise BackupError("归档清单体积超限")
        archive.writestr(_entry(_MANIFEST), metadata)
    return manifest


def backup(root: Path, target: Path, *, include_files: bool = True) -> dict:
    """Create a new backup outside the initialized data root; an existing archive is preserved."""
    try:
        root = _root(root)
        target = _outside(root, target)
        if type(include_files) is not bool:
            raise BackupError("include_files 必须是布尔值")
        if target.exists():
            raise BackupError("备份目标已存在，请指定新的文件名")
        with tempfile.TemporaryDirectory(prefix=".农场备份-", dir=target.parent) as directory:
            stage = Path(directory)
            for name in _DATABASES:
                _copy_database(root / name, stage / name, name)
            _sanitize_farm(stage / _FARM)
            references = _references(stage)
            _validate_blobs(root, references)
            # Stage the publication on the same volume and under a private directory.
            temporary = stage / "archive.zip"
            os.close(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            manifest = _write_archive(temporary, stage, root, references, include_files)
            with temporary.open("rb+") as stream:
                os.fsync(stream.fileno())
            if target.exists():
                raise BackupError("备份目标已存在，请指定新的文件名")
            temporary.replace(target)
        return {
            "path": str(target),
            "include_files": include_files,
            "files": len(manifest["members"]),
            "bytes": target.stat().st_size,
        }
    except (OSError, sqlite3.Error, zipfile.BadZipFile, TypeError, ValueError, RecursionError) as error:
        if isinstance(error, BackupError):
            raise
        raise BackupError(f"无法生成备份（{error}）") from error


def _unique_json(pairs) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise BackupError("归档清单包含重复字段")
        obj[key] = value
    return obj


def _manifest(archive: zipfile.ZipFile) -> dict:
    entries = archive.infolist()
    if len(entries) > _MAX_MEMBERS:
        raise BackupError("归档成员数超限")
    seen = set()
    for item in entries:
        name = item.filename
        limit = _MAX_MANIFEST if name == _MANIFEST else _MAX_DATABASE
        if name not in (*_DATABASES, _MANIFEST):
            if not name.startswith(_BLOBS) or not PAYLOAD_FILE.fullmatch(name[len(_BLOBS) :]):
                raise BackupError("归档包含未授权的路径")
            limit = MAX_ARCHIVE_BYTES
        kind = stat.S_IFMT(item.external_attr >> 16)
        if (
            item.orig_filename != name
            or item.is_dir()
            or kind not in (0, stat.S_IFREG)
            or item.external_attr & 0x410
            or item.flag_bits & 1
            or name in seen
            or item.compress_type != zipfile.ZIP_STORED
            or item.file_size > limit
            or item.compress_size != item.file_size
        ):
            raise BackupError("归档包含无效、非普通文件或重复的成员")
        seen.add(name)
    if _MANIFEST not in seen:
        raise BackupError("归档缺少校验清单")
    with archive.open(_MANIFEST) as stream:
        metadata = json.loads(stream.read(_MAX_MANIFEST + 1), object_pairs_hook=_unique_json)
    if (
        not isinstance(metadata, dict)
        or set(metadata) != {"format", "version", "include_files", "members"}
        or metadata["format"] != _FORMAT
        or type(metadata["version"]) is not int
        or metadata["version"] != _VERSION
        or type(metadata["include_files"]) is not bool
    ):
        raise BackupError("归档类型或版本不受支持")
    members = metadata["members"]
    if not isinstance(members, dict) or set(members) != seen - {_MANIFEST} or not set(_DATABASES) <= seen:
        raise BackupError("归档文件与清单不一致，或缺少数据库")
    for name, item in members.items():
        if (
            not isinstance(item, dict)
            or set(item) != {"size", "sha256"}
            or type(item["size"]) is not int
            or item["size"] != archive.getinfo(name).file_size
            or not isinstance(item["sha256"], str)
            or not _HASH.fullmatch(item["sha256"])
        ):
            raise BackupError("归档清单中的文件大小或哈希无效")
        if name not in _DATABASES and (not metadata["include_files"] or name != _blob_name(item["sha256"])):
            raise BackupError("切片文件与归档清单不一致")
    return metadata


def _unpack(archive_path: Path, stage: Path) -> dict:
    with archive_path.open("rb", buffering=0) as stream, _ArchiveReader(stream) as reader:
        with zipfile.ZipFile(reader) as archive:
            manifest = _manifest(archive)
            if sum(record["size"] for record in manifest["members"].values()) > shutil.disk_usage(stage).free:
                raise BackupError("恢复暂存空间不足")
            for name, expected in manifest["members"].items():
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as source, path.open("xb") as target:
                    observed = _stream(source, target, expected["size"])
                if observed != expected:
                    raise BackupError(f"归档成员未通过 SHA-256 校验（{name}）")
    return manifest


def _open_runs(root: Path) -> bool:
    with closing(_connect(root / _FARM)) as database:
        _check_database(database, _FARM, integrity=False)
        return bool(
            database.execute("SELECT 1 FROM runs WHERE open=1 LIMIT 1").fetchone()
            or database.execute("SELECT 1 FROM heat LIMIT 1").fetchone()
        )


def _hold_restored_tasks(path: Path) -> tuple[int, int]:
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("PRAGMA trusted_schema=OFF")
        database.executescript("BEGIN IMMEDIATE;\n" + ORDER_SCHEMA + PROJECT_SCHEMA)
        held = database.execute("UPDATE jobs SET state='held' WHERE state='queued'").rowcount
        unknown = database.execute(
            """UPDATE runs SET state='unknown', heating=0, updated=?,
                               note='从备份恢复的占用，需现场核对'
               WHERE open=1""",
            (time.time(),),
        ).rowcount
        _check_database(database, _FARM)
    return held, unknown


def _publish(root: Path, stage: Path, names: list[str], rollback: Path) -> None:
    previous = stage / "previous"
    moved: list[tuple[Path, Path]] = []
    installed: list[tuple[Path, Path]] = []
    try:
        for name in names:
            logs = [name + ending for ending in _SIDECARS] if name in _DATABASES else []
            for relative in (*logs, name):
                original = root / relative
                kind = _kind(original)
                if kind is None:
                    continue
                if kind != stat.S_IFREG:
                    raise BackupError(f"恢复目标不是普通文件（{relative}）")
                saved = previous / relative
                saved.parent.mkdir(parents=True, exist_ok=True)
                original.replace(saved)
                moved.append((original, saved))
            incoming = stage / name
            target = root / name
            incoming.replace(target)
            installed.append((incoming, target))
    except BaseException:
        try:
            for incoming, target in reversed(installed):
                target.replace(incoming)
            for original, saved in reversed(moved):
                saved.replace(original)
        except OSError as error:
            raise _RollbackError(f"文件替换与自动回退未完成，回滚备份 {rollback}，暂存 {stage}") from error
        raise


def restore(root: Path, archive: Path) -> dict:
    """Restore into an initialized, quiescent farm; return a sibling rollback archive."""
    stage = None
    preserve = False
    try:
        root = _root(root)
        archive = _require(_outside(root, archive), stat.S_IFREG)
        if _open_runs(root):
            raise BackupError("当前农场有未结束或未核对的设备占用，无法恢复")
        stage = Path(tempfile.mkdtemp(prefix=".农场恢复-", dir=root.parent)).resolve()
        manifest = _unpack(archive, stage)
        references = _references(stage)
        included = set(manifest["members"]) - set(_DATABASES)
        if manifest["include_files"] and included != set(references):
            raise BackupError("归档中的切片文件与索引引用不一致")
        _validate_blobs(
            stage if manifest["include_files"] else root, references, hashed=manifest["include_files"]
        )
        held, unknown = _hold_restored_tasks(stage / _FARM)
        if _open_runs(root):
            raise BackupError("当前农场有未结束或未核对的设备占用，无法恢复")
        rollback = (
            root.parent
            / f"{root.name}.恢复前备份-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.zip"
        )
        backup(root, rollback, include_files=True)
        _publish(root, stage, [*sorted(included), *_DATABASES], rollback)
        return {
            "path": str(root),
            "rollback": str(rollback),
            "include_files": manifest["include_files"],
            "files": len(manifest["members"]),
            "held_jobs": held,
            "unknown_runs": unknown,
        }
    except _RollbackError:
        preserve = True
        raise
    except (OSError, sqlite3.Error, zipfile.BadZipFile, TypeError, ValueError, RecursionError) as error:
        if isinstance(error, BackupError):
            raise
        raise BackupError(f"无法恢复备份（{error}）") from error
    finally:
        if (
            stage is not None
            and not preserve
            and stage.parent == root.parent
            and stage.name.startswith(".农场恢复-")
        ):
            shutil.rmtree(stage)

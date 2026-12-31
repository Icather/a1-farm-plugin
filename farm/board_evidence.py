"""Read the suite's local print history and correlate its cached progress."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time


# The collector writes snapshots even without new device reports. Layer samples
# normally arrive at least every 15 seconds once layer telemetry is available.
_SNAPSHOT_AGE = 15
_LAYER_AGE = 45
_ACTIVE = {"printing", "paused"}
_STATES = {
    "printing": "printing", "running": "printing", "prepare": "printing",
    "slicing": "printing", "pause": "paused", "paused": "paused",
    "completed": "completed", "finish": "completed", "finished": "completed",
    "failed": "failed", "interrupted": "interrupted", "aborted": "interrupted",
    "cancelled": "interrupted", "canceled": "interrupted",
}
_DIGEST = re.compile(r"[a-fA-F0-9]{64}")
_ADDRESS = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}|(?:[a-fA-F0-9]*:){2,}[a-fA-F0-9]*")


def _timestamp(value):
    if isinstance(value, bool) or value is None:
        return 0
    try:
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                date = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                value = date.timestamp()
        number = int(value)
        return number if number > 0 else 0
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def _integer(value, maximum=50_000, fallback=-1, minimum=0):
    if isinstance(value, bool):
        return fallback
    try:
        number = int(value)
        if isinstance(value, float) and number != value:
            return fallback
    except (TypeError, ValueError, OverflowError):
        return fallback
    return number if minimum <= number <= maximum else fallback


def _digest(value):
    return value.lower() if isinstance(value, str) and _DIGEST.fullmatch(value) else ""


def _state(value):
    return _STATES.get(str(value).lower(), "unknown")


def _device(profile, index, relative):
    fallback = "默认设备" if relative == "." else f"设备 {index + 1}"
    alias = profile.get("alias")
    host = profile.get("host")
    if not isinstance(alias, str):
        return fallback
    alias = alias.strip()
    if (not alias or not alias.isprintable() or _ADDRESS.search(alias)
            or "/" in alias or "\\" in alias
            or (isinstance(host, str) and host and host.casefold() in alias.casefold())):
        return fallback
    return alias[:24]


def _read_index(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
        db.row_factory = sqlite3.Row
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        fields = "r.source,r.run,r.started,r.ended,r.state,r.chosen_plate"
        joins = ""
        if "archives" in tables:
            fields += ",a.package"
            joins += " LEFT JOIN archives a USING (source,archive)"
        else:
            fields += ",NULL AS package"
        if {"archives", "plates"} <= tables:
            fields += ",p.plate,p.toolpath,p.features"
            joins += """ LEFT JOIN plates p ON p.package=a.package AND a.parse_error IS NULL
                AND p.plate=COALESCE(NULLIF(r.chosen_plate,0),
                    (SELECT MIN(plate) FROM plates WHERE package=a.package HAVING COUNT(*)=1))"""
        else:
            fields += ",NULL AS plate,NULL AS toolpath,NULL AS features"
        if "layer_events" in tables:
            fields += ",l.received_ms,l.layer,l.state AS layer_state,l.progress_pct"
            joins += """ LEFT JOIN layer_events l ON l.id=(
                SELECT id FROM layer_events WHERE source=r.source AND run=r.run ORDER BY id DESC LIMIT 1)"""
        else:
            fields += ",NULL AS received_ms,NULL AS layer,NULL AS layer_state,NULL AS progress_pct"
        return db.execute(f"SELECT {fields} FROM runs r{joins}").fetchall()


def _layers(features):
    try:
        details = json.loads(features) if features else {}
    except (ValueError, TypeError):
        return -1
    return _integer(details.get("layer_count"), minimum=1) if isinstance(details, dict) else -1


def _recent(stamp, current, max_age):
    return bool(stamp and 0 <= current - stamp <= max_age)


def _row(raw, profile, relative, device, current):
    started, ended = _timestamp(raw["started"]), _timestamp(raw["ended"])
    state = _state(raw["state"])
    seen = _timestamp(raw["received_ms"]) // 1000
    layer = _integer(raw["layer"])
    layers = _layers(raw["features"])
    percent = _integer(raw["progress_pct"], maximum=100)
    fresh = False
    if not ended and state in _ACTIVE:
        sample_state = _state(raw["layer_state"])
        if sample_state in _ACTIVE:
            state = sample_state
        report = profile.get("report")
        if (isinstance(report, dict) and profile.get("stage") == "printing"
                and profile.get("source") == raw["source"] and str(profile.get("run")) == str(raw["run"])
                and _recent(_timestamp(profile.get("updated")), current, _SNAPSHOT_AGE)
                and _recent(seen, current, _LAYER_AGE)):
            report_state = _state(report.get("gcode_state"))
            if report_state in _ACTIVE:
                fresh = True
                state = report_state
                layers = _integer(report.get("total_layer_num"), fallback=layers, minimum=1)
                layer = _integer(report.get("layer_num"), fallback=layer)
                percent = _integer(report.get("mc_percent"), maximum=100, fallback=percent)
    elif state in ("completed", "failed"):
        seen = max(seen, ended)

    identity = json.dumps((relative, str(raw["source"]), str(raw["run"])), ensure_ascii=False)
    return {
        "key": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        "device": device,
        "started": started,
        "ended": ended,
        "state": state,
        "package": _digest(raw["package"]),
        "plate": _integer(raw["plate"] or raw["chosen_plate"], fallback=0, minimum=1),
        "toolpath": _digest(raw["toolpath"]),
        "layer": layer,
        "layers": layers,
        "percent": percent,
        "fresh": fresh,
        "seen": seen,
    }


def scan(profiles, since=0, now=None):
    """Read recent runs and all still-open active runs without changing either store."""
    current = time.time() if now is None else now
    rows, warnings = [], []
    visited = set()
    for index, profile in enumerate(profiles):
        try:
            root = Path(profile["path"]).absolute()
        except (KeyError, TypeError, ValueError, OSError):
            warnings.append(f"设备 {index + 1} 的采集目录不可用")
            continue
        if root in visited:
            continue
        visited.add(root)
        # Suite fleet profiles live directly under the main profile's 多机 directory.
        relative = f"多机/{root.name}" if root.parent.name == "多机" else "."
        device = _device(profile, index, relative)
        db_path = root / "index.sqlite3"
        try:
            if not db_path.is_file():
                warnings.append(f"{device}缺少采集索引")
                continue
            records = _read_index(db_path)
        except (sqlite3.Error, OSError) as error:
            if isinstance(error, sqlite3.OperationalError) and "locked" in str(error).lower():
                warnings.append(f"{device}的采集索引暂时被占用")
            else:
                warnings.append(f"{device}的采集索引读取失败")
            continue
        for raw in records:
            row = _row(raw, profile, relative, device, current)
            if max(row["started"], row["ended"]) >= since or (not row["ended"] and row["state"] in _ACTIVE):
                rows.append(row)
    rows.sort(key=lambda row: (row["started"], row["key"]))
    return rows, warnings

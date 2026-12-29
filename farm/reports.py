"""SQLite history and time-weighted utilization for full farm snapshots."""

from __future__ import annotations

import csv
import json
import math
import sqlite3
import time
import unicodedata
from bisect import bisect_right
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


_DAY = 24 * 60 * 60
_RETENTION = 30 * _DAY
_PERIODS = {"24h": (24, 3600), "7d": (7, _DAY), "30d": (30, _DAY)}
_STATES = frozenset(
    {
        "offline",
        "idle",
        "printing",
        "preparing",
        "paused",
        "failed",
        "finished",
        "clearing",
        "unknown",
    }
)
_JOB_COLUMNS = (
    "id",
    "device",
    "name",
    "group",
    "model",
    "serial",
    "job",
    "state",
    "start",
    "end",
    "cleared",
    "material",
    "grams",
    "bed_leveling",
    "flow_cali",
    "error",
)
_JOB_COLUMN_SQL = ", ".join(f'"{name}"' for name in _JOB_COLUMNS)
_CALIBRATIONS = ("bed_leveling", "flow_cali")
_EXACT_FILTERS = ("device", "group", "state", "model")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    sampled_at REAL PRIMARY KEY,
    devices INTEGER NOT NULL,
    printing INTEGER NOT NULL,
    offline INTEGER NOT NULL,
    unknown INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS snapshot_groups (
    sampled_at REAL NOT NULL REFERENCES snapshots(sampled_at) ON DELETE CASCADE,
    group_name TEXT NOT NULL,
    devices INTEGER NOT NULL,
    printing INTEGER NOT NULL,
    offline INTEGER NOT NULL,
    unknown INTEGER NOT NULL,
    PRIMARY KEY (sampled_at, group_name)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS print_jobs (
    id TEXT PRIMARY KEY NOT NULL,
    device TEXT,
    name TEXT,
    "group" TEXT,
    model TEXT,
    serial TEXT,
    job TEXT,
    state TEXT,
    start REAL,
    end REAL,
    cleared REAL,
    material TEXT,
    grams TEXT,
    bed_leveling INTEGER,
    flow_cali INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS print_jobs_start ON print_jobs(start DESC, id);
CREATE INDEX IF NOT EXISTS print_jobs_device_start ON print_jobs(device, start DESC);
"""


def _seconds(value: int | float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("time must be a finite Unix timestamp in seconds")
    return float(value)


def _positive_seconds(value: int | float) -> float:
    value = _seconds(value)
    if value <= 0:
        raise ValueError("sampling thresholds must be positive seconds")
    return value


def _percent(numerator: float, denominator: float) -> float | None:
    if denominator > 0:
        return min(100.0, 100.0 * numerator / denominator)
    return None


@dataclass
class _Counts:
    devices: int = 0
    printing: int = 0
    offline: int = 0
    unknown: int = 0

    @property
    def online(self) -> int:
        return self.devices - self.offline - self.unknown

    def add(self, state: str) -> None:
        self.devices += 1
        self.printing += state == "printing"
        self.offline += state == "offline"
        self.unknown += state == "unknown"

    def values(self) -> tuple[int, int, int, int]:
        return self.devices, self.printing, self.offline, self.unknown


@dataclass
class _DeviceTime:
    expected: float = 0.0
    printing: float = 0.0
    online: float = 0.0
    offline: float = 0.0
    unknown: float = 0.0

    def add(self, counts: _Counts, elapsed: float, covered: float) -> None:
        self.expected += counts.devices * elapsed
        self.printing += counts.printing * covered
        self.online += counts.online * covered
        self.offline += counts.offline * covered
        self.unknown += counts.unknown * covered

    def result(self) -> dict:
        observed = self.online + self.offline + self.unknown
        return {
            "utilization": _percent(self.printing, self.online),
            "coverage": _percent(observed, self.expected) or 0.0,
            "expected_seconds": self.expected,
            "observed_seconds": observed,
            "printing_seconds": self.printing,
            "online_seconds": self.online,
            "offline_seconds": self.offline,
            "unknown_seconds": self.unknown,
            "uncovered_seconds": max(0.0, self.expected - observed),
        }


def _integrate(
    buckets: list[_DeviceTime],
    edges: list[float],
    left: float,
    right: float,
    covered_until: float,
    counts: _Counts,
) -> None:
    left = max(edges[0], left)
    while left < right:
        index = bisect_right(edges, left) - 1
        stop = min(right, edges[index + 1])
        bucket = buckets[index]
        bucket.add(counts, stop - left, max(0.0, min(stop, covered_until) - left))
        left = stop


def _material_names(value: str | Iterable[str]) -> set[str]:
    names = (value,) if isinstance(value, str) else tuple(value)
    if any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError("materials must be nonempty strings")
    return {name.strip().casefold() for name in names}


def _encode_job_value(key: str, value: object) -> object:
    if value is None:
        return None
    if key in ("start", "end", "cleared"):
        return _seconds(value)
    if key in _CALIBRATIONS:
        if not isinstance(value, (bool, int)) or value not in (0, 1):
            raise ValueError(f"{key} must be a boolean, 0, 1, or None")
        return int(value)
    if key == "material":
        if not isinstance(value, (str, list, tuple)):
            raise ValueError("material must be a name or a sequence of names")
        _material_names(value)
        return json.dumps(value, ensure_ascii=False)
    if key == "grams":
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string or None")
    return value


def _decode_job(row: sqlite3.Row) -> dict:
    job = dict(row)
    for column in ("material", "grams"):
        if job[column] is not None:
            job[column] = json.loads(job[column])
    for column in _CALIBRATIONS:
        if job[column] is not None:
            job[column] = bool(job[column])
    return job


def _csv_cell(value: object) -> object:
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        for character in value:
            if character in "=+-@＝＋－＠\t\r\n":
                return "'" + value
            if character.isspace() or unicodedata.category(character) in ("Cc", "Cf"):
                continue
            break
    return value


class Reports:
    """Reports rooted in a writable local directory. Timestamps are Unix seconds.

    Each sample is a full roster. Send explicit offline/unknown states for
    registered devices. The roster defines expected device time until the next
    sample. Before the first sample in a window, that first roster is used to
    measure uncovered time. Utilization divides printing by known online time.
    The sampling and live freshness thresholds are in seconds.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_gap_seconds: float = 300,
        live_stale_seconds: float | None = None,
    ) -> None:
        self.max_gap_seconds = _positive_seconds(max_gap_seconds)
        self.live_stale_seconds = (
            self.max_gap_seconds if live_stale_seconds is None else _positive_seconds(live_stale_seconds)
        )
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        self.path = (root / "reports.sqlite3").resolve()
        with closing(self._connect()) as database:
            database.execute("PRAGMA journal_mode=WAL").fetchone()
            database.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        database = sqlite3.connect(self.path, timeout=30)
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA foreign_keys=ON")
        return database

    def sample(self, devices: list[dict], now: float | None = None) -> None:
        """Write or replace a complete fleet snapshot and prune the sample history."""
        now = _seconds(time.time() if now is None else now)
        totals = _Counts()
        groups: dict[str, _Counts] = {}
        seen: set[str] = set()
        for device in devices:
            device_id = device["id"]
            if not isinstance(device_id, str) or not device_id or device_id in seen:
                raise ValueError("every device must have a unique nonempty string id")
            seen.add(device_id)
            state = device.get("state", "unknown")
            if state not in _STATES:
                raise ValueError(f"invalid device state: {state!r}")
            group = device.get("group")
            if group is None:
                group = ""
            if not isinstance(group, str):
                raise ValueError("device group must be a string or None")
            if group not in groups:
                groups[group] = _Counts()
            groups[group].add(state)
            totals.add(state)

        with closing(self._connect()) as database, database:
            database.execute("DELETE FROM snapshots WHERE sampled_at = ?", (now,))
            database.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?, ?)", (now, *totals.values()))
            database.executemany(
                "INSERT INTO snapshot_groups VALUES (?, ?, ?, ?, ?, ?)",
                ((now, group, *counts.values()) for group, counts in groups.items()),
            )
            latest = database.execute("SELECT max(sampled_at) FROM snapshots").fetchone()[0]
            # Keep one predecessor to integrate intervals crossing the retention edge.
            database.execute(
                """DELETE FROM snapshots WHERE sampled_at < (
                    SELECT max(sampled_at) FROM snapshots WHERE sampled_at < ?
                )""",
                (latest - _RETENTION,),
            )

    def _observations(
        self,
        database: sqlite3.Connection,
        start: float,
        end: float,
        group: str | None,
    ) -> Iterable[tuple[float, _Counts]]:
        anchor = database.execute(
            "SELECT max(sampled_at) FROM snapshots WHERE sampled_at <= ?",
            (start,),
        ).fetchone()[0]
        earliest = start if anchor is None else anchor
        if group is None:
            rows = database.execute(
                """SELECT sampled_at, devices, printing, offline, unknown
                   FROM snapshots WHERE sampled_at BETWEEN ? AND ? ORDER BY sampled_at""",
                (earliest, end),
            )
        else:
            rows = database.execute(
                """SELECT s.sampled_at, g.devices, g.printing, g.offline, g.unknown
                   FROM snapshots s LEFT JOIN snapshot_groups g
                   ON s.sampled_at = g.sampled_at AND g.group_name = ?
                   WHERE s.sampled_at BETWEEN ? AND ? ORDER BY s.sampled_at""",
                (group, earliest, end),
            )
        for at, devices, printing, offline, unknown in rows:
            yield at, _Counts(devices, printing, offline, unknown) if devices is not None else _Counts()

    def trend(self, period: str = "24h", group: str | None = None, now: float | None = None) -> dict:
        """Calculate rolling UTC buckets and live utilization as of the given time."""
        if period not in _PERIODS:
            raise ValueError("period must be 24h, 7d, or 30d")
        end = _seconds(time.time() if now is None else now)
        count, width = _PERIODS[period]
        start = end - count * width
        edges = [end - index * width for index in range(count, -1, -1)]
        buckets = [_DeviceTime() for _ in range(count)]
        previous_at = None
        previous = _Counts()
        with closing(self._connect()) as database, database:
            database.execute("BEGIN")
            for at, counts in self._observations(database, start, end, group):
                if previous_at is None:
                    _integrate(buckets, edges, start, at, start, counts)
                else:
                    _integrate(buckets, edges, previous_at, at, previous_at + self.max_gap_seconds, previous)
                previous_at, previous = at, counts

        live = None
        if previous_at is not None:
            _integrate(buckets, edges, previous_at, end, previous_at + self.max_gap_seconds, previous)
            if end - previous_at <= self.live_stale_seconds:
                live = _percent(previous.printing, previous.online)

        total = _DeviceTime(
            expected=math.fsum(bucket.expected for bucket in buckets),
            printing=math.fsum(bucket.printing for bucket in buckets),
            online=math.fsum(bucket.online for bucket in buckets),
            offline=math.fsum(bucket.offline for bucket in buckets),
            unknown=math.fsum(bucket.unknown for bucket in buckets),
        )
        points = [{"time": edge, **bucket.result()} for edge, bucket in zip(edges, buckets)]
        return {
            "period": period,
            "group": group,
            "start": start,
            "end": end,
            "points": points,
            "live": live,
            **total.result(),
        }

    def record(self, row: dict) -> None:
        """Patch a job by string id. Omitted fields stay intact and None clears a field."""
        if not isinstance(row.get("id"), str) or not row["id"]:
            raise ValueError("job records require a nonempty string id")
        unknown = row.keys() - set(_JOB_COLUMNS)
        if unknown:
            raise ValueError(f"unknown job fields: {', '.join(sorted(unknown))}")
        keys = [column for column in _JOB_COLUMNS if column in row]
        values = [_encode_job_value(key, row[key]) for key in keys]
        names = ", ".join(f'"{key}"' for key in keys)
        placeholders = ", ".join("?" for _ in keys)
        updates = ", ".join(f'"{key}" = excluded."{key}"' for key in keys if key != "id")
        conflict = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
        with closing(self._connect()) as database, database:
            database.execute(
                f"INSERT INTO print_jobs ({names}) VALUES ({placeholders}) ON CONFLICT (id) {conflict}",
                values,
            )

    def search(
        self,
        *,
        after: float | None = None,
        before: float | None = None,
        device: str | None = None,
        group: str | None = None,
        job: str | None = None,
        state: str | None = None,
        model: str | None = None,
        material: str | Iterable[str] | None = None,
    ) -> list[dict]:
        """Return latest start first. Time is [after, before), filtered on job start.

        Job text is a case-insensitive substring. Material names match all the
        requested names, case insensitively. Other filters match exact values.
        """
        sql = f"SELECT {_JOB_COLUMN_SQL} FROM print_jobs"
        clauses = []
        values = []
        for operator, bound in ((">=", after), ("<", before)):
            if bound is not None:
                clauses.append(f"start {operator} ?")
                values.append(_seconds(bound))
        for column, value in zip(_EXACT_FILTERS, (device, group, state, model)):
            if value is not None:
                clauses.append(f'"{column}" = ?')
                values.append(value)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY start DESC, id"

        job_query = job.casefold() if job is not None else None
        material_query = _material_names(material) if material is not None else set()
        results = []
        with closing(self._connect()) as database:
            for row in database.execute(sql, values):
                if job_query is not None and job_query not in (row["job"] or "").casefold():
                    continue
                result = _decode_job(row)
                if material_query and not material_query <= _material_names(result["material"] or ()):
                    continue
                results.append(result)
        return results

    def export(self, path: Path, **filters) -> int:
        """Atomically export the filtered jobs as a UTF-8 BOM CSV for Excel."""
        path = Path(path).resolve()
        if path in {self.path, Path(f"{self.path}-wal"), Path(f"{self.path}-shm")}:
            raise ValueError("export destination must differ from the SQLite files")
        jobs = self.search(**filters)
        temporary = None
        try:
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8-sig",
                newline="",
                dir=path.parent,
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
                writer.writerow(_JOB_COLUMNS)
                writer.writerows((_csv_cell(job[key]) for key in _JOB_COLUMNS) for job in jobs)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return len(jobs)

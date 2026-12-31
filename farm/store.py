"""Transactional reservations and a persistent queue. There is no automatic printing on boot."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager, closing
from datetime import date
from pathlib import Path

from .matching import clean, options

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
 id TEXT PRIMARY KEY, plate TEXT NOT NULL, name TEXT NOT NULL, copies INTEGER NOT NULL,
 remaining INTEGER NOT NULL CHECK(remaining>=0), position INTEGER NOT NULL, targets TEXT NOT NULL,
 team TEXT NOT NULL, options TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, owner TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id), device TEXT NOT NULL,
 state TEXT NOT NULL, open INTEGER NOT NULL, heating INTEGER NOT NULL, link TEXT NOT NULL,
 started REAL NOT NULL, ended REAL, cleared REAL, sent REAL, seen REAL,
 marker TEXT NOT NULL, remote TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', updated REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS occupied ON runs(device) WHERE open=1;
CREATE INDEX IF NOT EXISTS by_job ON runs(job);
CREATE TABLE IF NOT EXISTS heat(
 device TEXT NOT NULL, kind TEXT NOT NULL, target REAL NOT NULL, at REAL NOT NULL, seen INTEGER NOT NULL,
 PRIMARY KEY(device,kind));
CREATE TABLE IF NOT EXISTS report_queue(
 id TEXT PRIMARY KEY, revision TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
 seq INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL, device TEXT NOT NULL,
 what TEXT NOT NULL, outcome TEXT NOT NULL);
"""
ORDER_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders(
 id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL, name TEXT NOT NULL,
 note TEXT NOT NULL, due TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_jobs(
 job_id TEXT PRIMARY KEY NOT NULL REFERENCES jobs(id), order_id TEXT NOT NULL REFERENCES orders(id));
CREATE INDEX IF NOT EXISTS by_order ON order_jobs(order_id);
"""
PROJECT_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY NOT NULL, name TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS job_projects(
 job_id TEXT PRIMARY KEY NOT NULL REFERENCES jobs(id), project_id TEXT NOT NULL REFERENCES projects(id));
CREATE INDEX IF NOT EXISTS by_project ON job_projects(project_id);
"""
SCHEMA_V2 = SCHEMA_V1 + ORDER_SCHEMA
SCHEMA = SCHEMA_V2 + PROJECT_SCHEMA
_ORDER_COLUMNS = """coalesce(p.id, '') AS project_id, coalesce(p.name, '') AS project,
                    coalesce(o.id, '') AS order_id, coalesce(o.name, '') AS order_name,
                    coalesce(o.note, '') AS note, coalesce(o.due, '') AS due"""
_ORDER_JOIN = """LEFT JOIN order_jobs oj ON oj.job_id=j.id LEFT JOIN orders o ON o.id=oj.order_id
                 LEFT JOIN job_projects jp ON jp.job_id=j.id LEFT JOIN projects p ON p.id=jp.project_id"""
_RUNS_JOIN = "SELECT r.*,j.name FROM runs r JOIN jobs j ON r.job=j.id"
DEFAULTS = {
    "heating": 2,
    "wifi": 2,
    "wired": 4,
    "stagger": 15,
    "interval": 15,
    "sound": False,
    "snapshots": False,
    "speak_background": False,
    "columns": [],
}
LIMITS = {"heating": (1, 50), "wifi": (1, 24), "wired": (1, 24), "stagger": (0, 900), "interval": (8, 120)}


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def token():
    return uuid.uuid4().hex


def title(value, length=64):
    text = clean(value, length)
    if not text or text != str(value).strip():
        raise ValueError(f"名称需为 1 至 {length} 个可显示字符")
    return text


def project_name(value):
    if not isinstance(value, str) or value.strip() in ("全部项目", "未分项目"):
        raise ValueError("请换一个项目名称")
    return title(value, 48)


def _order_details(owner, name, note, due):
    if not isinstance(owner, str):
        raise ValueError("申请人名称无效")
    owner = title(owner.strip())
    if not isinstance(name, str):
        raise ValueError("订单名称无效")
    name = title(name.strip(), 180) if name.strip() else ""
    if not isinstance(note, str):
        raise ValueError("订单备注无效")
    note = note.replace("\r\n", "\n").replace("\r", "\n")
    if len(note) > 1000 or any(not char.isprintable() and char not in "\n\t" for char in note):
        raise ValueError("订单备注最多 1000 字，且须为可显示文本")
    if not isinstance(due, str):
        raise ValueError("交期须为 YYYY-MM-DD")
    if due:
        try:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", due):
                raise ValueError()
            date.fromisoformat(due)
        except ValueError:
            raise ValueError("交期须为有效的 YYYY-MM-DD 日期") from None
    return owner, name, note, due


def _copies(value):
    if type(value) is not int or not 1 <= value <= 9999:
        raise ValueError("数量需要在 1 至 9999 之间")
    return value


def _order_entry(entry):
    if not isinstance(entry, dict) or set(entry) - {"plate", "copies", "targets", "team", "settings", "name"}:
        raise ValueError("订单明细含未知字段")
    plate = entry.get("plate")
    if (
        not isinstance(plate, dict)
        or not isinstance(plate.get("id"), str)
        or not isinstance(plate.get("name"), str)
    ):
        raise ValueError("请选择文件库中的切片盘")
    plate_id = title(plate["id"], 180)
    copies = _copies(entry.get("copies"))
    name = entry.get("name")
    if name is not None and not isinstance(name, str):
        raise ValueError("任务名称无效")
    name = title(name or plate["name"], 255)
    targets = entry.get("targets", [])
    if not isinstance(targets, list) or any(
        not isinstance(key, str) or not 1 <= len(key) <= 180 or key != key.strip() or not key.isprintable()
        for key in targets
    ):
        raise ValueError("设备范围须为设备 ID 列表")
    team = entry.get("team", "")
    if not isinstance(team, str):
        raise ValueError("设备分组无效")
    settings = entry.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ValueError("打印选项无效")
    return (
        plate_id,
        name,
        copies,
        list(dict.fromkeys(targets)),
        title(team.strip()) if team.strip() else "",
        options(settings),
    )


def _job(row):
    obj = dict(row)
    for k in ("targets", "options"):
        obj[k] = json.loads(obj[k])
    return obj


class Store:
    def __init__(self, directory, clock=time.time):
        self.path = Path(directory) / "farm.sqlite3"
        self.clock = clock
        self.lock = threading.RLock()
        self._panel = threading.local()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db(write=False) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "COMMIT;")

    @contextmanager
    def panel_reads(self):
        """Share a short read-only handle within this UI refresh, never across threads."""
        if getattr(self._panel, "connection", None) is not None:
            yield
            return
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            self._panel.connection = conn
            try:
                yield
            finally:
                del self._panel.connection

    @contextmanager
    def db(self, write=True):
        panel = getattr(self._panel, "connection", None) if not write else None
        if panel is not None:
            with self.lock:
                yield panel
            return
        with self.lock, closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn

    def _log(self, db, what, outcome="", device="", actor="本机"):
        db.execute(
            "INSERT INTO audit(at,actor,device,what,outcome) VALUES(?,?,?,?,?)",
            (self.clock(), clean(actor), device, clean(what, 128), clean(outcome, 240)),
        )
        db.execute("DELETE FROM audit WHERE seq < (SELECT max(seq)-20000 FROM audit)")

    def log(self, *args, **kw):
        with self.db() as db:
            self._log(db, *args, **kw)

    def events(self, limit=250):
        with self.db(False) as db:
            return [dict(r) for r in db.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,))]

    def settings(self):
        with self.db(False) as db:
            return {**DEFAULTS, **{k: json.loads(v) for k, v in db.execute("SELECT k,v FROM settings")}}

    def configure(self, **values):
        for k, v in values.items():
            if k not in DEFAULTS or type(v) is not type(DEFAULTS[k]):
                raise ValueError("未知配置项或类型")
            if k in LIMITS and not LIMITS[k][0] <= v <= LIMITS[k][1]:
                raise ValueError("配置数值越界")
            if k == "columns" and (len(v) > 40 or any(type(s) is not str for s in v)):
                raise ValueError("字段配置无效")
        with self.db() as db:
            db.executemany(
                "INSERT OR REPLACE INTO settings VALUES(?,?)", [(k, dump(v)) for k, v in values.items()]
            )
            self._log(db, "修改调度设置", "、".join(values))

    def configs(self):
        with self.db(False) as db:
            return {key: json.loads(value) for key, value in db.execute("SELECT id,details FROM devices")}

    def save_device(self, key, profile):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO devices VALUES(?,?)", (key, dump(profile)))
            self._log(db, "更新设备档案", profile.get("name", ""), key)

    def remove_device(self, key):
        with self.db() as db:
            if (
                db.execute("SELECT 1 FROM runs WHERE device=? AND open=1", (key,)).fetchone()
                or db.execute("SELECT 1 FROM heat WHERE device=?", (key,)).fetchone()
            ):
                raise ValueError("该设备有未结束或未核对的任务")
            db.execute("DELETE FROM devices WHERE id=?", (key,))
            self._log(db, "移除插件设备档案", "", key)

    def projects(self):
        with self.db(False) as db:
            return [dict(r) for r in db.execute("SELECT id,name FROM projects ORDER BY rowid")]

    def save_project(self, name, key=None):
        name = project_name(name)
        with self.db() as db:
            if db.execute("SELECT 1 FROM projects WHERE name=? AND id<>?", (name, key or "")).fetchone():
                raise ValueError("已有同名项目")
            if key is None:
                key = token()
                db.execute("INSERT INTO projects VALUES(?,?)", (key, name))
            elif not db.execute("UPDATE projects SET name=? WHERE id=?", (name, key)).rowcount:
                raise ValueError("项目已不存在，请刷新后重试")
            self._log(db, "保存项目", name)
            return key

    def remove_project(self, key):
        with self.db() as db:
            if db.execute("SELECT 1 FROM job_projects WHERE project_id=?", (key,)).fetchone():
                raise ValueError("请先移出项目内的任务，包括历史任务")
            if not db.execute("DELETE FROM projects WHERE id=?", (key,)).rowcount:
                raise ValueError("项目已不存在")
            self._log(db, "移除空项目", key[:8])

    @staticmethod
    def _group(db, keys, project_id):
        if project_id:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ValueError("项目已不存在，请重新选择")
            db.executemany("INSERT OR REPLACE INTO job_projects VALUES(?,?)", [(k, project_id) for k in keys])
        else:
            db.executemany("DELETE FROM job_projects WHERE job_id=?", [(k,) for k in keys])

    def assign_project(self, key, project_id, *, whole_order=False):
        with self.db() as db:
            job = self._one(db, key)
            keys = [key]
            if whole_order and job["order_id"]:
                keys = [r[0] for r in db.execute("SELECT job_id FROM order_jobs WHERE order_id=?", (job["order_id"],))]
            self._group(db, keys, project_id)
            self._log(db, "调整所属项目", f"{job['name']} 等 {len(keys)} 项 → {project_id or '未分项目'}")

    def add(self, plate, copies, targets, team, settings, owner="本机", name=None, hold=False, *, project_id=""):
        copies = _copies(copies)
        item = (
            plate["id"],
            title(name or plate["name"], 180),
            copies,
            list(dict.fromkeys(targets)),
            title(team) if team else "",
            options(settings),
        )
        with self.db() as db:
            key = self._insert_job(db, self._next_position(db), item, title(owner), hold, self.clock())
            self._group(db, [key], project_id)
            return key

    def add_many(self, entries, *, owner="本机", order_name="", note="", due="", hold=False, project_id=""):
        """Validate and enqueue one order atomically, retaining the input order of its jobs."""
        if not isinstance(entries, list) or not entries:
            raise ValueError("订单至少需要一项切片")
        if type(hold) is not bool:
            raise ValueError("待核准状态须为布尔值")
        order = _order_details(owner, order_name, note, due)
        items = [_order_entry(entry) for entry in entries]
        order_id = token()
        with self.db() as db:
            db.execute("INSERT INTO orders(id,owner,name,note,due) VALUES(?,?,?,?,?)", (order_id, *order))
            start = self._next_position(db)
            now = self.clock()
            jobs = [
                self._insert_job(db, pos, item, order[0], hold, now) for pos, item in enumerate(items, start)
            ]
            db.executemany(
                "INSERT INTO order_jobs(job_id,order_id) VALUES(?,?)", ((job, order_id) for job in jobs)
            )
            self._group(db, jobs, project_id)
        return jobs

    @staticmethod
    def _next_position(db):
        return db.execute("SELECT coalesce(max(position),0)+1 FROM jobs").fetchone()[0]

    def _insert_job(self, db, position, item, owner, hold, created):
        plate, name, copies, targets, team, settings = item
        key = token()
        db.execute(
            "INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                plate,
                name,
                copies,
                copies,
                position,
                dump(targets),
                team,
                dump(settings),
                "held" if hold else "queued",
                created,
                owner,
            ),
        )
        self._log(db, "加入队列", f"{name} × {copies}", actor=owner)
        return key

    def jobs(self, history=False):
        with self.db(False) as db:
            rows = db.execute(
                f"""SELECT j.*, {_ORDER_COLUMNS}, (SELECT count(*) FROM runs WHERE job=j.id AND open=1) AS running,
                (SELECT count(*) FROM runs WHERE job=j.id AND open=1 AND state='uploading' AND note='') AS transferring,
                (SELECT count(*) FROM runs WHERE job=j.id AND state='completed') AS completed,
                (SELECT count(*) FROM runs WHERE job=j.id AND state IN ('failed','rejected','interrupted')) AS failed
                FROM jobs j {_ORDER_JOIN} WHERE ? OR j.remaining>0 OR EXISTS
                (SELECT 1 FROM runs WHERE job=j.id AND open=1) ORDER BY j.position,j.created""",
                (bool(history),),
            )
            return [_job(r) for r in rows]

    @staticmethod
    def _one(db, key):
        row = db.execute(
            f"SELECT j.*, {_ORDER_COLUMNS} FROM jobs j {_ORDER_JOIN} WHERE j.id=?", (key,)
        ).fetchone()
        if not row:
            raise ValueError("任务不存在")
        return _job(row)

    def get(self, key):
        with self.db(False) as db:
            return self._one(db, key)

    def in_use(self, plate):
        with self.db(False) as db:
            return bool(
                db.execute(
                    """SELECT 1 FROM jobs WHERE plate=? AND (remaining>0 OR
                EXISTS(SELECT 1 FROM runs WHERE job=jobs.id AND open=1))""",
                    (plate,),
                ).fetchone()
            )

    def move(self, key, index, *, project_id=None):
        with self.db() as db:
            keys = [
                r[0] for r in db.execute("SELECT id FROM jobs WHERE remaining>0 ORDER BY position,created")
            ]
            positions = range(1, len(keys) + 1)
            if project_id is not None:
                members = {r[0] for r in db.execute(
                    "SELECT j.id FROM jobs j LEFT JOIN job_projects p ON p.job_id=j.id "
                    "WHERE coalesce(p.project_id,'')=?", (project_id,))}
                positions = [i for i, k in enumerate(keys, 1) if k in members]
                previous = keys
                keys = [k for k in keys if k in members]
            if key not in keys:
                raise ValueError("这项任务没有剩余次数")
            keys.remove(key)
            keys.insert(max(0, int(index)), key)
            if project_id is not None:
                for pos, member in zip(positions, keys):
                    previous[pos - 1] = member
                keys = previous
            db.executemany("UPDATE jobs SET position=? WHERE id=?", enumerate(keys, 1))
            self._log(db, "调整队列顺序", key[:8])

    def edit(self, key, *, remaining=None, state=None, settings=None, targets=None, team=None):
        with self.db() as db:
            job = self._one(db, key)
            transferring = db.execute(
                "SELECT 1 FROM runs WHERE job=? AND open=1 AND state='uploading' AND note=''", (key,)
            ).fetchone()
            can_stop = (
                transferring
                and state in ("cancelled", "held")
                and all(v is None for v in (settings, targets, team, remaining))
            )
            if (not job["remaining"] and not can_stop) or job["state"] == "cancelled":
                raise ValueError("此任务没有待派次数")
            if can_stop:
                db.execute(
                    "UPDATE runs SET note='已撤销派发' WHERE job=? AND state='uploading' AND open=1", (key,)
                )
            count = job["remaining"] if remaining is None else remaining
            new_state = state or job["state"]
            if (
                new_state not in ("queued", "held", "cancelled")
                or type(count) is not int
                or not (1 <= count <= 9999 or (can_stop and count == 0))
            ):
                raise ValueError("无效队列操作")
            total = job["copies"] - job["remaining"] + count
            db.execute(
                """UPDATE jobs SET remaining=?, copies=?,state=?,options=?,targets=?,team=? WHERE id=?""",
                (
                    0 if new_state == "cancelled" else count,
                    total,
                    new_state,
                    dump(options(job["options"] if settings is None else settings)),
                    dump(job["targets"] if targets is None else list(dict.fromkeys(targets))),
                    job["team"] if team is None else (title(team) if team else ""),
                    key,
                ),
            )
            self._log(db, "修改队列", key[:8] + "  " + new_state)

    def active(self):
        with self.db(False) as db:
            return {row["device"]: dict(row) for row in db.execute("SELECT * FROM runs WHERE open=1")}

    def runs(self, limit=300):
        with self.db(False) as db:
            return [
                dict(row)
                for row in db.execute(
                    _RUNS_JOIN + " ORDER BY r.started DESC LIMIT ?",
                    (limit,),
                )
            ]

    def runs_page(self, *, job=None, device=None, limit=100, offset=0):
        conditions, values = [], []
        for column, value in (("job", job), ("device", device)):
            if value is not None:
                conditions.append(f"r.{column}=?")
                values.append(value)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self.db(False) as db:
            db.execute("BEGIN")
            total = db.execute("SELECT count(*) FROM runs r" + where, values).fetchone()[0]
            rows = db.execute(_RUNS_JOIN + where + " ORDER BY r.started DESC,r.id LIMIT ? OFFSET ?",
                              [*values, limit, offset])
            return [dict(row) for row in rows], total

    def reserve(self, job, device, run, marker, remote, *, report=None):
        """The count and printer are claimed together under a transaction."""
        now = self.clock()
        key = device["id"]
        with self.db() as db:
            before = self._one(db, job["id"])
            if any(before[k] != job[k] for k in ("plate", "options", "targets", "team", "state")):
                raise ValueError("队列已变化，本次未派发")
            if before["state"] != "queued" or before["remaining"] < 1:
                raise ValueError("已暂缓或没有剩余次数")
            if db.execute("SELECT 1 FROM runs WHERE device=? AND open=1", (key,)).fetchone():
                raise ValueError("设备已有任务，不能重复派单")
            link = device["link"]
            limits = {**DEFAULTS, **{k: json.loads(v) for k, v in db.execute("SELECT k,v FROM settings")}}
            occupied = self._heating(db)
            if key in occupied or len(occupied) >= limits["heating"]:
                raise ValueError("同时加热名额已满")
            if (
                db.execute(
                    "SELECT count(*) FROM runs WHERE state='uploading' AND link=?", (link,)
                ).fetchone()[0]
                >= limits[link]
            ):
                raise ValueError("并发传输名额已满")
            db.execute(
                "INSERT INTO runs(id,job,device,state,open,heating,link,started,marker,remote,updated) "
                "VALUES(?,?,?,'uploading',1,1,?,?,?,?,?)",
                (run, job["id"], key, link, now, marker, remote, now),
            )
            db.execute("UPDATE jobs SET remaining=remaining-1 WHERE id=?", (job["id"],))
            if report:
                self._queue_report(db, run, **report)
            self._log(db, "锁定设备与盘次", marker, key)

    def prepare_send(self, run, expected):
        """Commit uncertainty *before* publication, so a crash can never trigger a replay."""
        with self.db() as db:
            active = db.execute(
                "SELECT * FROM runs WHERE id=? AND state='uploading' AND open=1", (run,)
            ).fetchone()
            if not active or active["note"]:
                raise ValueError("任务已不在上传阶段")
            job = self._one(db, active["job"])
            if job["state"] != "queued" or any(job[k] != expected[k] for k in ("options", "targets", "team")):
                raise ValueError("上传期间队列已修改，未开打")
            now = self.clock()
            db.execute("UPDATE runs SET sent=?,updated=?,state='unknown' WHERE id=?", (now, now, run))
            self._queue_report(db, run, state="unknown")
            self._log(db, "即将请求打印，不自动重发", active["marker"], active["device"])

    def fail_before_start(self, run, note, state="rejected"):
        with self.db() as db:
            row = db.execute("SELECT * FROM runs WHERE id=? AND open=1", (run,)).fetchone()
            if not row or row["state"] not in ("uploading", "unknown"):
                return
            now = self.clock()
            db.execute(
                "UPDATE runs SET open=0,heating=0,state=?,note=?,ended=?,updated=? WHERE id=?",
                (state, note, now, now, run),
            )
            db.execute(
                """UPDATE jobs SET remaining=remaining+1,state='held'
                        WHERE id=? AND state<>'cancelled'""",
                (row["job"],),
            )
            self._queue_report(db, run, state=state, end=now, error=note)
            self._log(db, "派单未开始", note, row["device"])

    def update_run(self, run, **values):
        if not values or set(values) - {"state", "heating", "open", "ended", "cleared", "note", "seen"}:
            raise ValueError("无效的流水更新")
        with self.db() as db:
            values["updated"] = self.clock()
            clause = ",".join(f"{k}=?" for k in values)
            changed = db.execute(f"UPDATE runs SET {clause} WHERE id=? AND open=1", (*values.values(), run))
            if changed.rowcount:
                report = {k: values[k] for k in ("state", "cleared") if k in values}
                if values.get("ended"):
                    report["end"] = values["ended"]
                if values.get("note") and values.get("state") in ("unknown", "failed", "rejected"):
                    report["error"] = values["note"]
                elif values.get("state") in ("printing", "preparing", "paused", "finished", "completed"):
                    report["error"] = None
                if report:
                    self._queue_report(db, run, **report)

    def interrupted(self):
        for r in self.active().values():
            if r["state"] == "uploading" and r["sent"] is None:
                self.fail_before_start(r["id"], "上次传输未完成，须手动恢复", "interrupted")
            elif r["state"] == "unknown":
                self.log("上次接单结果未知", "已锁定，需核对现场", r["device"])

    @staticmethod
    def _heating(db):
        return {
            row[0]
            for row in db.execute(
                "SELECT device FROM heat UNION SELECT device FROM runs WHERE open=1 AND heating=1"
            )
        }

    def heating(self):
        with self.db(False) as conn:
            return self._heating(conn)

    def manual(self):
        with self.db(False) as db:
            return {r[0] for r in db.execute("SELECT DISTINCT device FROM heat")}

    def hold_heat(self, key, kind, target):
        with self.db() as db:
            occupied = self._heating(db)
            row = db.execute("SELECT v FROM settings WHERE k='heating'").fetchone()
            limit = json.loads(row[0]) if row else DEFAULTS["heating"]
            if key not in occupied and len(occupied) >= limit:
                raise ValueError("同时加热名额已满")
            previous = db.execute("SELECT * FROM heat WHERE device=? AND kind=?", (key, kind)).fetchone()
            db.execute("INSERT OR REPLACE INTO heat VALUES(?,?,?,?,0)", (key, kind, target, self.clock()))
            return tuple(previous) if previous else None

    def undo_heat(self, key, kind, previous):
        with self.db() as db:
            db.execute("DELETE FROM heat WHERE device=? AND kind=?", (key, kind))
            if previous:
                db.execute("INSERT INTO heat VALUES(?,?,?,?,?)", previous)

    def mark_cooling(self, key, kind):
        """Off was acknowledged. Require a subsequent observation of target zero."""
        if kind not in ("bed_temp", "nozzle_temp"):
            raise ValueError("未知加热对象")
        with self.db() as db:
            db.execute("UPDATE heat SET seen=1 WHERE device=? AND kind=?", (key, kind))

    @staticmethod
    def _holds(db):
        entries = {}
        for row in db.execute("SELECT device, kind, target, at FROM heat ORDER BY device, kind"):
            entries.setdefault(row["device"], []).append(tuple(row)[1:])
        for row in db.execute("SELECT device, id, marker, updated FROM runs WHERE open=1"):
            entries.setdefault(row["device"], []).append(tuple(row)[1:])
        return entries

    def offline_holds(self):
        with self.db(False) as db:
            return self._holds(db)

    def close_offline(self, key, expected):
        with self.db() as db:
            if not expected or self._holds(db).get(key) != expected:
                raise ValueError("设备占用已经改变，请重新核对")
            run = db.execute("SELECT * FROM runs WHERE device=? AND open=1", (key,)).fetchone()
            if run:
                if run["state"] == "uploading":
                    raise ValueError("传输中不能解除占用")
                end = run["ended"] or self.clock()
                note = "设备档案缺失，经现场核实已停机。未自动补打"
                state = run["state"] if run["state"] in ("failed", "finished") else "interrupted"
                db.execute(
                    "UPDATE runs SET state=?,open=0,heating=0,ended=?,note=?,updated=? WHERE id=?",
                    (state, end, note, self.clock(), run["id"]),
                )
                self._queue_report(db, run["id"], state=state, end=end)
            db.execute("DELETE FROM heat WHERE device=?", (key,))
            self._log(db, "人工解除已移除设备的占用", "现场确认停机。无清盘许可", key)

    def observe_heat(self, key, data, *, manual_clear=False):
        with self.db() as db:
            for row in db.execute("SELECT * FROM heat WHERE device=?", (key,)).fetchall():
                kind = row["kind"]
                done = False
                seen = False
                if kind in ("nozzle_temp", "bed_temp"):
                    target = data.get(kind.replace("_temp", "_target"))
                    temp = data.get(kind)
                    reached = temp is not None and temp >= row["target"] - 1
                    seen = target == row["target"]
                    done = (seen and reached) or (target == 0 and (manual_clear or row["seen"]))
                else:
                    seen = data.get("state") in ("preparing", "printing", "paused")
                    done = data.get("state") in ("idle", "finished") and (manual_clear or row["seen"])
                if done:
                    db.execute("DELETE FROM heat WHERE device=? AND kind=?", (key, kind))
                elif seen:
                    db.execute("UPDATE heat SET seen=1 WHERE device=? AND kind=?", (key, kind))

    @staticmethod
    def _queue_report(db, run, **changes):
        old = db.execute("SELECT payload FROM report_queue WHERE id=?", (run,)).fetchone()
        payload = json.loads(old[0]) if old else {"id": run}
        payload.update(changes)
        db.execute("INSERT OR REPLACE INTO report_queue VALUES(?,?,?)", (run, token(), dump(payload)))

    def flush(self, reports):
        """Persist each patch with its run, acknowledge only after the second DB commits."""
        with self.lock:
            with self.db(False) as db:
                rows = db.execute("SELECT id,revision,payload FROM report_queue").fetchall()
            for run, revision, payload in rows:
                try:
                    reports.record(json.loads(payload))
                except (OSError, sqlite3.Error, ValueError):
                    return False
                with self.db() as db:
                    db.execute("DELETE FROM report_queue WHERE id=? AND revision=?", (run, revision))
        return True

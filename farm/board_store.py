"""A shared, revisioned ledger for print plans. There is no spooler in this database."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .board_files import inspect_file

STAGES = {"plan": "计划中", "ready": "待打印", "printing": "打印中", "review": "待验收",
          "done": "已完成", "hold": "已暂缓", "archived": "已归档"}
CORE = tuple(STAGES)[:5]
ACTIVE = ("printing", "ready", "plan", "review", "hold", "done", "archived")
EMPTY = {k: 0 for k in STAGES}
SQL = """
CREATE TABLE IF NOT EXISTS projects(
 id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, goal TEXT NOT NULL, next_step TEXT NOT NULL,
 revision INTEGER NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), title TEXT NOT NULL,
 counts TEXT NOT NULL, progress TEXT NOT NULL, next_step TEXT NOT NULL, meta TEXT NOT NULL,
 created REAL NOT NULL, updated REAL NOT NULL, revision INTEGER NOT NULL, actor TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_project ON tasks(project_id,updated DESC);
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, actor TEXT NOT NULL, project_id TEXT NOT NULL,
 task_id TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, next_step TEXT NOT NULL, ref TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_task ON events(task_id,seq);
CREATE TABLE IF NOT EXISTS receipts(
 id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observations(
 key TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), bucket TEXT NOT NULL,
 status TEXT NOT NULL, payload TEXT NOT NULL, matched TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS run_by_task ON observations(task_id);
CREATE TABLE IF NOT EXISTS imported(
 job TEXT PRIMARY KEY, task_id TEXT NOT NULL, fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
PRAGMA user_version=1;
"""


class BoardError(ValueError):
    def __init__(self, message, code="invalid_request", **info):
        super().__init__(message)
        self.code, self.info = code, info

    def response(self):
        return {"error": self.code, "message": str(self), **self.info}


def pack(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def clean(value, limit=500, required=False):
    if not isinstance(value, str):
        raise BoardError("请填写文字")
    value = value.strip()
    if (required and not value) or len(value) > limit or any(not c.isprintable() and c != "\n" for c in value):
        raise BoardError(f"文字为空、含不可显示字符或超过 {limit} 字")
    return value


def integer(n, limit=9999, minimum=1):
    if type(n) is not int or not minimum <= n <= limit:
        raise BoardError(f"请使用 {minimum} 到 {limit} 的整数")
    return n


def bucket(counts):
    return next((k for k in ACTIVE if counts.get(k)), "archived")


def unpack(r):
    d = dict(r)
    for k in ("meta", "counts"):
        if k in d:
            d[k] = json.loads(d[k])
    if "counts" in d:
        d["total"] = sum(d["counts"].values())
        d["stage"] = bucket(d["counts"])
        d["pending"] = d["counts"]["plan"] + d["counts"]["ready"]
    return d


def totals(rows):
    t = dict(EMPTY)
    for card in rows:
        for k, v in card["counts"].items():
            t[k] += v
    return t


def checked_state(state):
    if state not in STAGES:
        raise BoardError("未知的进度阶段")
    return state


class Ledger:
    def __init__(self, directory, clock=time.time):
        self.root = Path(directory).absolute()
        self.root.mkdir(exist_ok=True, parents=True)
        self.path = self.root / "board.sqlite3"
        self.clock = clock
        if self.root.resolve() != self.root or self.path.resolve() != self.path:
            raise BoardError("看板路径异常")
        with self.db() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise BoardError("看板由更高版本创建，请升级插件")
            db.commit()
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SQL)

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=1.5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _event(self, db, who, project, task, kind, summary, next_step="", ref=""):
        db.execute("INSERT INTO events(at,actor,project_id,task_id,kind,text,next_step,ref) VALUES(?,?,?,?,?,?,?,?)",
                   (self.clock(), who, project, task, kind, summary, next_step, ref))
        return db.execute("SELECT last_insert_rowid()").fetchone()[0]

    def _get(self, db, tid):
        r = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not r:
            raise BoardError("未找到这条任务", "task_not_found")
        return unpack(r)

    def _project(self, db, pid):
        r = db.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        if not r:
            raise BoardError("未找到项目", "project_not_found")
        return dict(r)

    @staticmethod
    def _check(old, rev):
        if type(rev) is not int or old["revision"] != rev:
            raise BoardError("另一会话已更新，请读取最新记录后再修改", "revision_conflict",
                             current_revision=old["revision"], id=old["id"])

    def _save(self, db, card, who, kind, summary, ref=""):
        counts = card["counts"]
        if set(counts) != set(STAGES) or any(type(v) is not int or v < 0 for v in counts.values()):
            raise BoardError("各阶段数量不一致")
        integer(sum(counts.values()))
        db.execute("""UPDATE tasks SET project_id=?,title=?,counts=?,progress=?,next_step=?,meta=?,
                     updated=?,revision=revision+1,actor=? WHERE id=?""",
                   (card["project_id"], card["title"], pack(counts), card["progress"], card["next_step"],
                    pack(card["meta"]), self.clock(), who, card["id"]))
        self._event(db, who, card["project_id"], card["id"], kind, summary, card["next_step"], ref)
        return self._get(db, card["id"])

    def _insert(self, db, tid, pid, title, counts, progress, next_step, meta, created, actor, ref=""):
        db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (tid, pid, title, pack(counts), progress, next_step, pack(meta), created, created, 1, actor))
        self._event(db, actor, pid, tid, "create", progress or "添加任务", next_step, ref)
        return self._get(db, tid)

    def write(self, verb, args, who="AI"):
        if who not in ("AI", "人工"):
            raise BoardError("来源无效")
        a = dict(args)
        key = clean(a.pop("request_id", ""), 128, True)
        fingerprint = sha256(pack([verb, a, who]).encode()).hexdigest()
        if verb not in ("project", "add", "update", "move"):
            raise BoardError("没有此操作", "unknown_tool")
        with self.db() as db:
            old = self._receipt(db, key, fingerprint)
            if old is not None:
                return old
        attachment = None
        if "path" in a and verb in ("add", "update", "move"):
            path = clean(a["path"], 1500)
            attachment = inspect_file(path, a.get("plate", 0)) if path else {}
        elif "plate" in a:
            raise BoardError("指定盘号时请同时提供切片文件")
        with self.db(True) as db:
            old = self._receipt(db, key, fingerprint)
            if old is not None:
                return old
            ref = clean(a.get("session", ""), 120)
            if verb == "project":
                data = self._edit_project(db, a, who, ref)
            elif verb == "add":
                data = self._add(db, a, who, ref, attachment)
            else:
                data = self._edit(db, verb, a, who, ref, attachment)
            result = {"id": data["id"], "revision": data["revision"], "request_id": key,
                      "saved": True, "replayed": False}
            if "counts" in data:
                result.update(counts=data["counts"], project_id=data["project_id"])
            db.execute("INSERT INTO receipts VALUES(?,?,?)", (key, fingerprint, pack(result)))
            return result

    @staticmethod
    def _receipt(db, rid, fingerprint):
        old = db.execute("SELECT digest,result FROM receipts WHERE id=?", (rid,)).fetchone()
        if old:
            if old["digest"] != fingerprint:
                raise BoardError("这个请求编号已用于另一项更改", "request_id_conflict")
            return {**json.loads(old["result"]), "replayed": True}

    def _edit_project(self, db, a, who, ref):
        pid = a.get("project_id")
        existing = self._project(db, pid) if pid else None
        if existing:
            self._check(existing, a.get("revision"))
        old = existing or {"name": "", "goal": "", "next_step": ""}
        name = clean(a.get("name", old["name"]), 60, True)
        if "\n" in name or name == "全部项目":
            raise BoardError("请使用单行项目名")
        goal = clean(a.get("goal", old["goal"]), 1000)
        step = clean(a.get("next_step", old["next_step"]), 500)
        pid = pid or uuid4().hex
        try:
            if existing:
                db.execute("UPDATE projects SET name=?,goal=?,next_step=?,updated=?,revision=revision+1 WHERE id=?",
                           (name, goal, step, self.clock(), pid))
            else:
                db.execute("INSERT INTO projects VALUES(?,?,?,?,1,?)", (pid, name, goal, step, self.clock()))
        except sqlite3.IntegrityError:
            raise BoardError("已有同名项目", "duplicate_project") from None
        self._event(db, who, pid, "", "project", ("更新项目 · " if existing else "新建项目 · ") + name, step, ref)
        return self._project(db, pid)


    def _duplicate(self, db, pid, title, meta, a, omit=""):
        attachment = meta.get("file")
        if not a.get("allow_duplicate", False):
            for r in db.execute("SELECT * FROM tasks WHERE project_id=? AND id<>?", (pid, omit)):
                old = unpack(r)
                if sum(old["counts"][k] for k in ("done", "archived")) == old["total"]:
                    continue
                prev = old["meta"].get("file", {})
                same_path = attachment and attachment.get("toolpath") and attachment["toolpath"] == prev.get("toolpath")
                if same_path or (old["title"] == title and old["meta"].get("version", "") == meta["version"]):
                    raise BoardError("本项目已有同名同版或同刀路未结任务，请先核对原任务",
                                     "possible_duplicate", existing_id=old["id"])

    def _add(self, db, a, who, ref, attachment):
        pid = self._project(db, a.get("project_id"))["id"]
        title = clean(a.get("title", ""), 180, True)
        stage = checked_state(a.get("stage", "plan"))
        if stage not in ("plan", "ready", "hold"):
            raise BoardError("新任务可以先列入计划、待打印或暂缓")
        counts = {**EMPTY, stage: integer(a.get("quantity", 1))}
        meta = {"file": attachment or {}, "authored": True, "note": clean(a.get("note", ""), 2000),
                "version": clean(a.get("version", ""), 64), "material": clean(a.get("material", ""), 100)}
        self._duplicate(db, pid, title, meta, a)
        progress = clean(a.get("progress", ""), 800) or f"已列入{STAGES[stage]}，共 {counts[stage]} 盘"
        step = clean(a.get("next_step", ""), 500)
        return self._insert(db, uuid4().hex, pid, title, counts, progress, step, meta, self.clock(), who, ref)

    def _edit(self, db, verb, a, who, ref, attachment):
        card = self._get(db, a.get("task_id"))
        self._check(card, a.get("revision"))
        counts = card["counts"]
        old_signature = (card["project_id"], card["title"], card["meta"].get("version",""),
                         card["meta"].get("file",{}).get("toolpath",""))
        if any(counts[k] for k in ("printing","review","done")):
            card["meta"]["file_locked"] = True
        desc = []
        if verb == "move":
            src, dst = checked_state(a.get("from_stage")), checked_state(a.get("to_stage"))
            amount = integer(a.get("quantity", 1))
            if src == dst or amount > counts[src]:
                raise BoardError("转移数量超过当前阶段的盘数或阶段相同", "quantity_conflict")
            if dst == "done" and not clean(a.get("progress", ""), 800):
                raise BoardError("请记录验收依据或实际收件情况", "acceptance_required")
            counts[src] -= amount
            counts[dst] += amount
            desc.append(f"{STAGES[src]} → {STAGES[dst]} · {amount} 盘")
            # If a person corrects an observed stage, the same receipt cannot move it back.
            observed = db.execute("SELECT key FROM observations WHERE task_id=? AND bucket=? ORDER BY rowid",
                                  (card["id"], src)).fetchall()
            keys = [r[0] for r in observed]
            run = a.get("run_key")
            if run:
                if amount != 1 or run not in keys:
                    raise BoardError("本次只能更改指定的一次实打，请刷新任务", "invalid_run")
                chosen = [run]
            elif keys and counts[src] and src == "printing":
                raise BoardError("同一任务有多盘在打，请先选择具体的实打记录", "select_run",
                                 run_keys=keys)
            else:
                chosen = keys[:max(0, len(keys) - counts[src])]
            for key in chosen:
                db.execute("UPDATE observations SET bucket='manual' WHERE key=?", (key,))
        # The desktop can save edits and a stage change as one revision.
        if verb == "update" or a.get("edit_details"):
            if "title" in a:
                card["title"] = clean(a["title"], 180, True)
            if "project_id" in a and a["project_id"] != card["project_id"]:
                new = self._project(db, a["project_id"])
                old = self._project(db, card["project_id"])
                self._event(db, who, old["id"], card["id"], "transfer", "移至 " + new["name"], "", ref)
                card["project_id"] = new["id"]
                desc.append("从 " + old["name"] + " 转入")
            for name, maximum in (("note", 2000), ("material", 100), ("version", 64)):
                if name in a:
                    card["meta"][name] = clean(a[name], maximum)
            if attachment is not None and attachment != card["meta"].get("file"):
                if card["meta"].get("file_locked") or db.execute("SELECT 1 FROM observations WHERE task_id=?", (card["id"],)).fetchone():
                    raise BoardError("已有在打或收件记录，换版请另建任务")
                card["meta"]["file"] = attachment
                desc.append("已更新关联文件" if attachment else "已解除文件关联")
            field = "total_quantity" if verb == "move" else "quantity"
            if field in a:
                delta = integer(a[field]) - sum(counts.values())
                if delta:
                    k = checked_state(a.get("adjust_stage", "plan"))
                    if k not in ("ready", "plan", "hold") or counts[k] + delta < 0:
                        raise BoardError("只可从计划中、待打印或暂缓的余量调整盘数")
                    counts[k] += delta
                    desc.append(f"{STAGES[k]}调整 {delta:+} 盘")
        if "next_step" in a:
            card["next_step"] = clean(a["next_step"], 500)
        if "progress" in a and clean(a["progress"], 800):
            card["progress"] = clean(a["progress"], 800)
            desc.append(card["progress"])
        elif desc:
            card["progress"] = " · ".join(desc)
        elif "progress" in a:
            card["progress"] = ""
        new_signature = (card["project_id"], card["title"], card["meta"].get("version",""),
                         card["meta"].get("file",{}).get("toolpath",""))
        if old_signature != new_signature and sum(counts[k] for k in ("plan","ready","printing","review","hold")):
            self._duplicate(db, card["project_id"], card["title"], card["meta"], a, omit=card["id"])
        if any(counts[k] for k in ("printing", "review", "done")):
            card["meta"]["file_locked"] = True
        card["meta"]["authored"] = True
        return self._save(db, card, who, verb, " · ".join(desc) or "更新任务资料", ref)

    def snapshot(self):
        with self.db() as db:
            projects = [dict(r) for r in db.execute("SELECT * FROM projects ORDER BY rowid")]
            tasks = [unpack(r) for r in db.execute("SELECT * FROM tasks ORDER BY updated DESC,rowid DESC")]
            index = {c["id"]: c for c in tasks}
            for card in tasks:
                card["runs"] = []
            for r in db.execute("SELECT * FROM observations WHERE bucket='printing' ORDER BY rowid"):
                data = json.loads(r["payload"])
                index[r["task_id"]]["runs"].append({**data, "matched": r["matched"]})
            last = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            for p in projects:
                p["counts"] = totals(t for t in tasks if t["project_id"] == p["id"])
            return {"projects": projects, "tasks": tasks, "counts": totals(tasks), "cursor": last}

    def history(self, project_id="", task_id="", since=0, limit=30, *, actor=""):
        clauses, params = ["e.seq>?"], [since]
        for field, val in (("project_id", project_id), ("task_id", task_id), ("actor", actor)):
            if val:
                clauses.append("e." + field + "=?")
                params.append(val)
        order = "ASC" if since else "DESC"
        sql = ("SELECT e.*,coalesce(t.title,'') AS title,p.name AS project FROM events e "
               "LEFT JOIN tasks t ON e.task_id=t.id LEFT JOIN projects p ON e.project_id=p.id WHERE "
               + " AND ".join(clauses) + " ORDER BY seq " + order + " LIMIT ?")
        with self.db() as db:
            return [dict(r) for r in db.execute(sql, [*params, limit])]

    def detail(self, tid):
        with self.db() as db:
            card = self._get(db, tid)
            card["project"] = self._project(db, card["project_id"])["name"]
            card["runs"] = [{**json.loads(r["payload"]), "matched": r["matched"], "bucket": r["bucket"]}
                            for r in db.execute("SELECT * FROM observations WHERE task_id=? ORDER BY rowid DESC LIMIT 40",
                                                (tid,))]
        card["history"] = self.history(task_id=tid, limit=15)
        return card

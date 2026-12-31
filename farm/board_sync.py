"""One-way import and evidence reconciliation. No legacy engine or device session."""
from __future__ import annotations

import json
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

from .board_legacy import read_legacy
from .board_evidence import scan
from .board_files import inspect_file
from .board_store import EMPTY, STAGES, pack, unpack


def initial_counts(j):
    caps = dict(EMPTY)
    qty = max(1, int(j["copies"]))
    # A reservation already reduced the legacy remaining field.
    caps["printing"] = min(qty, j["inflight"])
    caps["review"] = min(qty - caps["printing"], j["finished"])
    left = qty - caps["printing"] - caps["review"]
    if j["state"] == "cancelled":
        caps["archived"] = left
    else:
        caps["ready" if j["state"] == "queued" else "hold"] = min(j["remaining"], left)
        caps["hold"] += left - min(j["remaining"], left)
    return caps


def legacy_import(store, directory):
    """Each old id is brought across once. Board edits always win on subsequent synchronizations."""
    projects, jobs, warnings = read_legacy(directory)
    with store.db() as db:
        known = {r[0] for r in db.execute("SELECT job FROM imported")}
    prepared = []
    for j in jobs:
        if j["id"] in known:
            continue
        file = {k: j[k] for k in ("plate", "path", "package")}
        if j["path"]:
            try:
                data = inspect_file(j["path"], j["plate"])
                if j["package"] != data["package"]:
                    raise ValueError("切片内容已变化")
                file = data
            except (ValueError, OSError):
                file = {}
                warnings.append("部分旧切片内容发生变化，已保留任务并断开文件关联")
        counts = initial_counts(j)
        meta = {k: j[k] for k in ("note", "model", "seconds", "grams", "material", "order_name", "order_id")}
        meta.update(file=file, origin="legacy", legacy_state=j["state"], version="")
        state = next(k for k in ("printing", "review", "ready", "hold", "archived") if counts[k])
        summary = {"printing": "原任务已预占，等待本地实打记录核对", "review": "机器已结束，请核实收件",
                   "ready": "切片已准备，尚未开打", "hold": "旧任务暂缓，未加入待打",
                   "archived": "原任务已撤销"}[state]
        step = {"printing": "核对机身记录", "ready": "核对切片与可用设备", "hold": "核实是否仍需这版",
                "review": "清点实物并验收", "archived": ""}[state]
        prepared.append((j, counts, meta, summary, step))

    with store.db(True) as db:
        if any(not j["project_id"] for j in jobs):
            projects.append({"id": "unassigned", "name": "未分项目"})
        for p in projects:
            pid = p["id"]
            if db.execute("SELECT 1 FROM projects WHERE id=?", (pid,)).fetchone():
                continue
            name = p["name"]
            if db.execute("SELECT 1 FROM projects WHERE name=?", (name,)).fetchone():
                name += " · 原项目 " + pid[:6]
            db.execute("INSERT INTO projects VALUES(?,?,?,?,?,?)", (pid, name, "", "", 1, store.clock()))
        for j, counts, meta, summary, step in prepared:
            tid, pid = j["id"], j["project_id"] or "unassigned"
            if db.execute("SELECT 1 FROM imported WHERE job=?", (tid,)).fetchone():
                continue
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (pid,)).fetchone():
                warnings.append("部分旧任务的项目缺失，未合并")
                continue
            store._insert(db, tid, pid, j["title"], counts, summary, step, meta, j["created"], "旧队列")
            db.execute("INSERT INTO imported VALUES(?,?,?)", (tid, tid, sha256(pack(j).encode()).hexdigest()))
    return warnings


def _matches(tasks, event):
    exact, tool = [], []
    for card in tasks:
        f = card["meta"].get("file") or {}
        if not event["started"] or event["started"] < card["created"] - 1:
            continue
        if card["counts"]["archived"] == card["total"]:
            continue
        if event["package"] and f.get("package") == event["package"] and f.get("plate") == event["plate"]:
            exact.append(card)
        elif event["toolpath"] and f.get("toolpath") == event["toolpath"]:
            tool.append(card)
    return (exact, "package") if exact else (tool, "toolpath")


def _target(event):
    state = event["state"]
    if state in ("printing", "paused"):
        return "printing"
    if state == "completed":
        return "review"
    if state in ("failed", "interrupted"):
        return "hold"
    return None


def _apply(store, db, tasks, event, link, matched, warnings):
    target = _target(event)
    if not target:
        return
    card = tasks[link["task_id"]]
    prev, tid = link["bucket"], card["id"]
    counts = card["counts"]
    if prev == "manual":
        return
    if prev and prev != "printing":
        return  # Terminal evidence is immutable. A fresh attempt gets a distinct key.
    if not prev:
        occupied = db.execute("SELECT count(*) FROM observations WHERE task_id=? AND bucket='printing'",
                              (tid,)).fetchone()[0]
        # Recover a reserved print or one explicitly marked as started without charging it twice.
        if counts["printing"] > occupied:
            src = "printing"
        elif target == "review" and counts["review"] > db.execute(
                "SELECT count(*) FROM observations WHERE task_id=? AND bucket='review'", (tid,)).fetchone()[0]:
            src = "review"
        else:
            src = next((k for k in ("ready", "hold", "plan") if counts[k]), "")
        if not src:
            return
    else:
        src = prev
        if not counts[src]:
            return
    if not prev and target == "printing" and not event["fresh"]:
        warnings.append(card["title"] + " 有过期的实打记录，需核对")
        return
    payload = pack(event)
    if prev and link["status"] == event["state"] and prev == target:
        if link["payload"] != payload:
            db.execute("UPDATE observations SET payload=? WHERE key=?", (payload, event["key"]))
        return
    counts[src] -= 1
    counts[target] += 1
    action = {"printing": "已开打", "paused": "已暂停", "completed": "设备报完成，待验收",
              "interrupted": "采集中断，待核实", "failed": "设备报失败，已暂缓"}[event["state"]]
    text = f'{event["device"]} · {action}'
    if not prev:
        text += "（" + ("切片包及盘号一致" if matched == "package" else "盘内刀路一致") + "）"
    db.execute("""INSERT INTO observations VALUES(?,?,?,?,?,?)
                  ON CONFLICT(key) DO UPDATE SET bucket=excluded.bucket,status=excluded.status,payload=excluded.payload""",
               (event["key"], tid, target, event["state"], payload, matched))
    # Preserve instructions and human/AI notes when a printer changes phase.
    if not card["meta"].get("authored"):
        card["progress"] = text
        card["next_step"] = {"printing": "等机身结束后清点实物", "review": "核对完整性和实际收件",
                             "hold": "先核实失败原因和可用件数"}[target]
    tasks[tid] = store._save(db, card, "本机记录", "evidence", text, event["key"])


def reconcile(store, events):
    warnings = []
    with store.db(True) as db:
        tasks = {r["id"]: unpack(r) for r in db.execute("SELECT * FROM tasks")}
        links = {r["key"]: dict(r) for r in db.execute("SELECT * FROM observations")}
        seen = set()
        for event in events:
            k = event["key"]
            if k in seen:
                continue
            seen.add(k)
            link = links.get(k)
            if link:
                matched = link["matched"]
            else:
                matches, matched = _matches(tasks.values(), event)
                if not matches:
                    continue
                if len(matches) > 1:
                    warnings.append("同一刀路对应多项任务，未自动扣减 · " + matches[0]["title"][:40])
                    continue
                link = {"task_id": matches[0]["id"], "bucket": ""}
            _apply(store, db, tasks, event, link, matched, warnings)
        # If the collector disappeared, never keep an old percent labelled live.
        for key, r in links.items():
            if key not in seen and r["bucket"] == "printing":
                event = json.loads(r["payload"])
                if event.get("fresh"):
                    db.execute("UPDATE observations SET payload=? WHERE key=?", (pack({**event, "fresh": False}), key))
    return list(dict.fromkeys(warnings))


def sync(store, profiles):
    warnings = legacy_import(store, store.root.parent / "a1_local_farm")
    with store.db() as db:
        start = db.execute("SELECT min(created) FROM tasks").fetchone()[0]
    if start is not None:
        events, messages = scan(profiles, start-1, store.clock())
        warnings += messages + reconcile(store, events)
    return {"at": store.clock(), "warnings": list(dict.fromkeys(warnings))[:20]}

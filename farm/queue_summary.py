"""Read-only queue summaries built from the current device allocation."""

from collections import Counter, defaultdict
from contextlib import nullcontext
import sys

from .library import LibraryError
from .matching import ACTIVE, END, match, number


LABELS = {
    "ready": "可派发",
    "queued": "排队中",
    "held": "待核准 / 暂缓",
    "active": "在途",
    "clear": "待清盘",
    "attention": "需处理",
    "done": "已结束",
    "cancelled": "已撤销",
}


def _failed(store):
    # Rejected and pre-publication interruptions already return a copy to the queue.
    with store.db(False) as db:
        return dict(
            db.execute(
                """SELECT job, count(*) FROM runs
               WHERE state IN ('failed', 'interrupted') AND open=0
                 AND sent IS NOT NULL AND cleared IS NOT NULL
               GROUP BY job"""
            ).fetchall()
        )


def _in_flight(runs, devices):
    states = Counter(run["state"] for run in runs)
    if states["failed"]:
        return "attention", "先处理打印故障，再核实结果并清盘"
    if states["unknown"]:
        return "attention", "核对设备上的实际接单和打印结果"
    if states["paused"]:
        return "attention", "检查暂停原因，再继续或终止"
    if any(run["device"] not in devices or devices[run["device"]].get("state") == "offline" for run in runs):
        return "attention", "恢复设备连接后核对在途任务"
    if any(run["state"] != "uploading" and not devices[run["device"]].get("fresh") for run in runs):
        return "attention", "刷新设备状态后核对在途任务"
    if states["finished"]:
        return "clear", "现场取件并确认清盘"
    if states["uploading"]:
        return "active", "正在传输切片，等待设备接单"
    if states["accepted"]:
        return "active", "已接单，等待设备上报打印状态"
    return "active", "设备正在处理本单"


def _device_blocker(plate, device, settings):
    if device.get("origin") != "lan" or not device.get("fresh"):
        return 2, "直连刷新设备状态"
    reserved = device.get("reserved") or {}
    state = device.get("state")
    if state == "failed" or device.get("errors"):
        return 3, "到设备上检查并处理故障"
    if reserved.get("state") == "finished":
        return 0, "取件后确认清盘"
    if state in ACTIVE or reserved or device.get("manual_heat"):
        return 3, "等待设备空闲，或处理占用"
    if state not in END:
        return 2, "刷新设备并核对运行状态"
    if not device.get("controllable"):
        return 1, "开启本次设备控制授权"
    check = match(plate, device, settings, require_clear=False)
    if check.ok:
        if not device.get("clear"):
            return 0, "到设备旁确认清盘"
        return None
    for error in check.errors:
        if "机型" in error:
            return 4, "换用适配机型或重新切片"
        if "喷嘴" in error:
            return 4, "核对喷嘴规格或重新切片"
        if "打印板" in error:
            return 4, "核对打印板类型或重新切片"
        if "存储卡" in error:
            return 4, "检查设备存储卡"
    return 4, "核对耗材类型、颜色、余量或槽位"


def _waiting(plate, candidates, settings, assigned, heat_left, link_left):
    if not candidates:
        return "检查任务范围内是否有已添加的设备"
    blockers = []
    available = []
    for device in candidates:
        blocker = _device_blocker(plate, device, settings)
        if blocker is None:
            available.append(device)
        else:
            blockers.append(blocker)
    if not available:
        return min(blockers, key=lambda blocker: blocker[0])[1]
    free = [device for device in available if device["id"] not in assigned]
    if not free:
        return "匹配的设备已优先分给其他任务"
    if heat_left <= 0:
        return "本批预热名额已满，待名额释放"
    if all(link_left.get(device.get("link", "wifi"), 0) <= 0 for device in free):
        return "本批传输名额已满，待传输结束"
    return "等待下一批派单"


def _remaining(plate, field, copies):
    if not copies:
        return 0
    value = number(plate.get(field)) if plate else None
    if value is None or value < 0:
        return None
    total = number(value * copies)
    return round(total) if total is not None and field == "seconds" else total


def summarize(farm, jobs, devices):
    """Summarize Store.jobs(history=True) using one full-batch allocation."""
    jobs = list(jobs)
    devices = {device["id"]: device for device in devices}
    if not jobs:
        return {}
    groups = defaultdict(list)
    for device in devices.values():
        groups[device["group"]].append(device)

    plate_ids = dict.fromkeys(job["plate"] for job in jobs if job["remaining"])
    library = farm.library if plate_ids else None
    # The shared farm can still belong to an older plugin instance.
    read_session = getattr(library, "read_session", None)
    # Each installed package loads its own copy of LibraryError.
    owner_module = sys.modules.get(type(library).__module__)
    shared_error = getattr(owner_module, "LibraryError", LibraryError)
    library_errors = (LibraryError, shared_error)
    plates = {}
    with read_session() if callable(read_session) else nullcontext():
        for plate_id in plate_ids:
            try:
                plates[plate_id] = library.get(plate_id)
            except library_errors:
                plates[plate_id] = None
        eligible = {
            job["id"]
            for job in jobs
            if job["state"] == "queued" and job["remaining"] and plates.get(job["plate"]) is not None
        }
        offers = farm.plan(keys=devices, jobs=eligible) if devices and eligible else []
    assigned = {offer["device"] for offer in offers}
    allocation = defaultdict(list)
    allocations_by_id = defaultdict(list)
    for offer in offers:
        allocation[offer["job"]].append(offer["printer"])
        allocations_by_id[offer["job"]].append(offer["device"])

    runs = defaultdict(list)
    active = farm.store.active()
    for run in active.values():
        runs[run["job"]].append(run)
    failed = _failed(farm.store)
    limits = farm.store.settings()
    heat_left = limits["heating"] - len(farm.store.heating()) - len(offers)
    transfers = Counter(run["link"] for run in active.values() if run["state"] == "uploading")
    transfers.update(devices[key]["link"] for key in assigned if key in devices)
    link_left = {link: limits[link] - transfers[link] for link in ("wifi", "wired")}

    summary = {}
    for job in jobs:
        key, copies = job["id"], job["remaining"]
        plate = plates.get(job["plate"])
        ready_devices = allocation[key]
        if runs[key]:
            state, reason = _in_flight(runs[key], devices)
        elif job.get("running"):
            state, reason = "attention", "刷新任务以核对在途记录"
        elif job["state"] == "cancelled":
            state, reason = "cancelled", "剩余打印已撤销"
        elif not copies:
            state = "done"
            reason = f"有 {failed[key]} 盘可人工补打" if failed.get(key) else "无剩余打印"
        elif plate is None:
            state, reason = "attention", "切片不在文件库，请重新导入"
        elif job["state"] == "held":
            state, reason = "held", "核准申请或恢复排队后再派单"
        elif ready_devices:
            state, reason = "ready", f"本批可派发 {len(ready_devices)} 盘"
        elif not devices:
            state, reason = "queued", "先添加打印机"
        else:
            targets = job.get("targets") or ()
            team = job.get("team")
            if targets:
                candidates = [devices[device_id] for device_id in targets if device_id in devices]
                if team:
                    candidates = [device for device in candidates if device["group"] == team]
            else:
                candidates = groups[team] if team else devices.values()
            state = "queued"
            reason = _waiting(plate, candidates, job.get("options"), assigned, heat_left, link_left)
        summary[key] = {
            "state": state,
            "label": LABELS[state],
            "reason": reason,
            "ready": len(ready_devices),
            "devices": ready_devices,
            "devices_in_use": [run["device"] for run in runs[key]],
            "proposed_ids": allocations_by_id[key],
            "remaining_seconds": _remaining(plate, "seconds", copies),
            "remaining_grams": _remaining(plate, "grams", copies),
            "failed": failed.get(key, 0),
        }
    return summary

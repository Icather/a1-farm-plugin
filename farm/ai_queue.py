"""AI capabilities for the native print farm queue and its local equipment."""

import csv
import os
from pathlib import Path
import tempfile

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from .ai_common import (
    BOOL, COPIES, ID, IDS, NONEMPTY_IDS, PATH, PRINT_OPTIONS, WINDOW, JOB_FIELDS,
    InputError, Tools, accepted, array, choice, device_data, fields, integer, local_path,
    obj, page_data, plate_data, present, read_local_file, run, string, sync,
)
from .backup import backup, restore
from .dashboard import ACTIONS
from .dispatch_info import overview, public_history, receipt
from .engine import Blocked
from .lan import build_control
from .maintenance import voice
from .network_ui import (
    _COLUMNS, _PairDialog, _discovered_candidates, _display, _group_devices,
    _pair_devices, _read_roster, _select_ca,
)
from .queue_summary import summarize
from .reports import _csv_cell
from .store import LIMITS
from .widgets import confirm


tools = Tools("queue")
SCOPE = {"targets": IDS, "team": string(64)}
SETTINGS = {
    **PRINT_OPTIONS,
    "allow_color": BOOL,
    "mapping": obj({str(index): integer(0, 3) for index in range(16)}),
}
SCHEDULE = {k: integer(*bounds) for k, bounds in LIMITS.items()} | {
    "sound": BOOL, "speak_background": BOOL,
}
DEVICE_KEYS = {"device_ids": NONEMPTY_IDS}
RUN_FIELDS = "id job device state open heating link started ended sent seen cleared updated name".split()
REPORT_FIELDS = "id device name group model job state start end cleared material grams bed_leveling flow_cali".split()
TIMESTAMP = {"type": "number", "minimum": 0, "maximum": 253402300799}
REPORT_FILTERS = {
    "after": TIMESTAMP, "before": TIMESTAMP, "device": ID, "group": string(64),
    "job": string(180), "state": string(40), "model": string(40), "material": array(string(40, 1), 16),
}


def _devices(page, keys):
    available = {d["id"]: d for d in page.farm.devices()}
    if keys is None:
        return list(available.values())
    if not set(keys) <= available.keys():
        raise InputError("设备已移除，请重新选择")
    return [available[key] for key in keys]


def _scope(page, args):
    devices = _devices(page, args.get("targets") or None)
    if args.get("team") and not any(d["group"] == args["team"] for d in devices):
        raise InputError("没有对应分组设备，请重新选择目标范围")
    return fields(args, ("targets", "team"))


def _sync_result(page, result):
    sync(page)
    # The library can be hidden when the AI makes changes.
    if page.stack.currentWidget() is not page.library:
        page.library.reload()
    return result


def _receipts(page, rows):
    page.status.setText("请核对实际设备状态。接单回执不代表打印已完成。")
    sync(page)
    return [fields(row, ("device", "status", "run")) for row in rows]


@tools.tool("jobs", "查询待打、在途及可选历史任务，可按项目或任务 ID 筛选，支持调度摘要", {
    **WINDOW, "history": BOOL, "project_id": string(180), "job_id": ID, "summary": BOOL,
})
def jobs(page, args):
    def work():
        farm = page.farm
        rows = farm.store.jobs(history=args.get("history", False))
        summary = summarize(farm, rows, farm.devices()) if args.get("summary") else {}
        if "project_id" in args:
            rows = [j for j in rows if j["project_id"] == args["project_id"]]
        if "job_id" in args:
            rows = [j for j in rows if j["id"] == args["job_id"]]
        data = page_data([fields(j, JOB_FIELDS) for j in rows], args)
        for job in data["items"]:
            if job["id"] in summary:
                job["summary"] = summary[job["id"]]
        return data

    return run(tools, page, "ai-jobs", work)


@tools.tool("enqueue", "将本机切片加入待打队列，或暂缓等待核准", {
    "plate_id": ID, "copies": COPIES, "project_id": string(180), "name": string(180),
    "hold": BOOL, "settings": obj(SETTINGS), **SCOPE,
}, ("plate_id",), mode="write")
def enqueue(page, args):
    scope = _scope(page, args)

    def work():
        farm = page.farm
        with farm.store.lock:
            plate = farm.library.get(args["plate_id"])
            key = farm.store.add(plate, args.get("copies", 1), scope.get("targets", []),
                                 scope.get("team", ""), args.get("settings", {}),
                                 name=args.get("name"), hold=args.get("hold", False),
                                 project_id=args.get("project_id", ""))
            return fields(farm.store.get(key), JOB_FIELDS)

    return run(tools, page, "ai-enqueue", work, effect=lambda data: _sync_result(page, data))


@tools.tool("edit_job", "更新待打数量、暂停或恢复本机排队，修改范围或打印选项", {
    "job_id": ID, "remaining": COPIES, "state": choice("held", "queued"),
    "settings": obj(SETTINGS), **SCOPE,
}, ("job_id",), mode="write")
def edit_job(page, args):
    key = args["job_id"]
    edits = fields(args, ("remaining", "state")) | _scope(page, args)
    with page.farm.store.lock:
        old = page.farm.store.get(key)
        if "settings" in args:
            edits["settings"] = old["options"] | args["settings"]
        if not edits:
            raise InputError("请指定要编辑的字段")
        page.farm.store.edit(key, **edits)
    return _sync_result(page, fields(page.farm.store.get(key), JOB_FIELDS))


@tools.tool("cancel_job", "撤销尚未派出的次数并尝试撤销传输中的派单，已接单任务继续", {
    "job_id": ID,
}, ("job_id",), mode="write", external=True)
def cancel_job(page, args):
    page.farm.store.edit(args["job_id"], state="cancelled")
    return _sync_result(page, fields(page.farm.store.get(args["job_id"]), JOB_FIELDS))


@tools.tool("move_job", "调整队列优先级，从位置 0 开始，可仅在指定项目内移动", {
    "job_id": ID, "index": integer(0, 1000000), "project_id": string(180),
}, ("job_id", "index"), mode="write")
def move_job(page, args):
    page.farm.store.move(args["job_id"], args["index"], project_id=args.get("project_id"))
    return _sync_result(page, fields(page.farm.store.get(args["job_id"]), JOB_FIELDS))


@tools.tool("projects", "列出本机队列的项目")
def projects(page, _):
    return page.farm.store.projects()


@tools.tool("save_project", "新建项目或按项目 ID 重命名", {"name": string(48, 1), "project_id": ID},
            ("name",), mode="write")
def save_project(page, args):
    key = page.farm.store.save_project(args["name"], args.get("project_id"))
    return _sync_result(page, {"project_id": key})


@tools.tool("assign_project", "移动任务或整单到项目，项目 ID 为空则移出项目", {
    "job_id": ID, "project_id": string(180), "whole_order": BOOL,
}, ("job_id", "project_id"), mode="write")
def assign_project(page, args):
    page.farm.store.assign_project(args["job_id"], args["project_id"],
                                   whole_order=args.get("whole_order", False))
    return _sync_result(page, fields(page.farm.store.get(args["job_id"]), JOB_FIELDS))


@tools.tool("delete_project", "删除指定空项目", {"project_id": ID}, ("project_id",), mode="confirm")
def delete_project(page, args):
    page.farm.store.remove_project(args["project_id"])
    return _sync_result(page, {"status": "completed"})


@tools.tool("library", "查询切片库、文件夹、置顶状态和估算参数，可按盘 ID 精确查找", {
    **WINDOW, "query": string(120), "folder": string(240), "plate_id": ID,
})
def library(page, args):
    def work():
        catalog = page.farm.library
        rows = [catalog.get(args["plate_id"])] if "plate_id" in args else catalog.list_plates(
            args.get("query", ""), args.get("folder"))
        return page_data([plate_data(p) for p in rows], args)

    return run(tools, page, "ai-library-list", work)


@tools.tool("import", "把本机绝对路径上的 3MF 导入本机切片库", {
    "paths": array(PATH, 20, 1, unique=True), "folder": string(240),
}, ("paths",), mode="write")
def import_library(page, args):
    def work():
        paths = [read_local_file(path, ".3mf") for path in args["paths"]]
        rows, failures = {}, []
        for i, path in enumerate(paths):
            try:
                rows.update({p["id"]: plate_data(p) for p in page.farm.library.import_file(
                    path, args.get("folder", ""))})
            except (ValueError, OSError):
                failures.append(i)
        return {"plates": list(rows.values()), "failed_input_indices": failures}

    return run(tools, page, "ai-library-import", work, effect=lambda data: _sync_result(page, data))


@tools.tool("edit_plate", "修改切片的名称、文件夹或置顶状态", {
    "plate_id": ID, "name": string(180, 1), "folder": string(240), "pinned": BOOL,
}, ("plate_id",), mode="write")
def edit_plate(page, args):
    key = args["plate_id"]
    catalog = page.farm.library
    updates = fields(args, ("name", "folder", "pinned"))
    if not updates:
        raise InputError("请指定要编辑的字段")
    result = catalog.update(key, **updates)
    return _sync_result(page, plate_data(result))


@tools.tool("delete_plate", "删除指定切片盘，正在排队或在途的切片会由文件库拒绝删除", {
    "plate_id": ID,
}, ("plate_id",), mode="confirm")
def delete_plate(page, args):
    def work():
        page.farm.remove(args["plate_id"])
        return {"plate_id": args["plate_id"]}

    return run(tools, page, "ai-library-remove", work, effect=lambda data: _sync_result(page, data))


@tools.tool("prediction", "打开指定切片盘的本机炸单预测视图", {"plate_id": ID}, ("plate_id",), ui=True)
def prediction(page, args):
    p = page.farm.library.get(args["plate_id"])
    page.farm.context.show_prediction(Path(p["path"]), plate=p["plate"])
    return {"status": "opened", "plate_id": p["id"]}


def _send(page, action):
    if page.locked:
        raise InputError("本机队列正在维护")

    def done(rows):
        sync(page)
        page.dispatch_result(rows)
        if not rows:
            raise InputError("本次未发送。请用 queue.jobs 查询任务状态和可用设备。")
        return [receipt(r) for r in rows]

    return run(tools, page, "dispatch", action, effect=done)


@tools.tool("dispatch", "立即派发指定任务到可用打印机并请求开打。无确认弹窗，按任务总份数分配。"
            "用 queue.operation 查询回执，勿重复提交。", {"job_ids": NONEMPTY_IDS},
            ("job_ids",), mode="write", external=True)
def dispatch(page, args):
    farm, keys = page.farm, tuple(args["job_ids"])
    return _send(page, lambda: farm.dispatch_jobs(keys))


@tools.tool("direct_print", "立即向指定设备发送这盘切片并请求打印一份。无确认弹窗。"
            "用 queue.operation 查询回执，勿重复提交。", {
    "plate_id": ID, "device_id": ID, "settings": obj(SETTINGS),
}, ("plate_id", "device_id"), mode="write", external=True)
def direct_print(page, args):
    _devices(page, [args["device_id"]])
    farm = page.farm
    return _send(page, lambda: farm.print_once(args["plate_id"], args["device_id"], args.get("settings")))


@tools.tool("settings", "读取加热、网络并发上限、错峰间隔和提醒设置")
def settings(page, _):
    return fields(page.farm.store.settings(), SCHEDULE)


@tools.tool("configure", "保存加热配额、错峰、网络并发、刷新与语音提醒设置",
            SCHEDULE, mode="write")
def configure(page, args):
    if not args:
        raise InputError("请指定要更新的设置")
    page.farm.store.configure(**args)
    current = settings(page, {})
    for key, control in page.settings.inputs.items():
        control.setValue(current[key])
    page.settings.sound.setChecked(current["sound"])
    page.settings.background.setChecked(current["speak_background"])
    page.monitor.setInterval(current["interval"] * 1000)
    return _sync_result(page, current)


@tools.tool("test_alert", "在这台电脑上试播一次打印提醒", mode="write")
def test_alert(page, _):
    return run(tools, page, "sound", lambda: voice(1, 1))


@tools.tool("preflight", "只读查机和选盘。按时长降序返回项目任务、耗材、校准、相机模式、派单阻碍与回执。"
            "refresh=true 必须列明设备。匹配不表示可发，暂缓和调度限制仍有效。", {
    **DEVICE_KEYS, "job_ids": NONEMPTY_IDS, "project_id": string(180),
    "refresh": BOOL, "offset": WINDOW["offset"], "limit": integer(1, 50),
})
def preflight(page, args):
    keys = args.get("device_ids")
    refresh = args.get("refresh", False)
    if refresh and not keys:
        raise InputError("直连刷新须指定设备列表")

    def work():
        selected = _devices(page, keys)
        if refresh:
            page.farm.refresh_all(keys)
            selected = _devices(page, keys)
        jobs = page.farm.store.jobs()
        if "project_id" in args:
            jobs = [j for j in jobs if j["project_id"] == args["project_id"]]
        if "job_ids" in args:
            jobs = [j for j in jobs if j["id"] in args["job_ids"]]
            if len(jobs) != len(args["job_ids"]):
                raise InputError("任务已结束或超出所选项目，请核对历史记录")
        return overview(page.farm, jobs, selected, args.get("offset", 0), args.get("limit", 20))

    def done(result):
        if refresh:
            page.refreshed(_devices(page, keys))
            sync(page)
        return result

    return run(tools, page, "refresh" if refresh else "ai-preflight", work, effect=done)


@tools.tool("devices", "读取设备状态、耗材和相机入口。空闲或待取件用空闲串流，状态过期先按设备刷新。", {
    **WINDOW, "device_ids": NONEMPTY_IDS, "group": string(64),
})
def devices(page, args):
    def work():
        rows = _devices(page, args.get("device_ids"))
        return page_data([device_data(d) for d in rows if d["group"] == args.get("group", d["group"])], args)

    return run(tools, page, "ai-devices", work)


@tools.tool("refresh_devices", "刷新指定设备或已登记车间，返回 camera 路径。空闲或待取件看盘用 camera.status → camera.open 或 queue.camera 串流。", DEVICE_KEYS)
def refresh_devices(page, args):
    keys = [d["id"] for d in _devices(page, args.get("device_ids"))]
    if not keys:
        return {"items": []}

    def done(rows):
        page.refreshed(rows)
        sync(page)
        return {"items": [device_data(d) for d in rows]}

    return run(tools, page, "refresh", lambda: page.farm.refresh_all(keys), effect=done)


@tools.tool("firmware", "读取指定设备的固件版本，需已登记设备", DEVICE_KEYS, ("device_ids",))
def firmware(page, args):
    selected = _devices(page, args["device_ids"])
    keys = [d["id"] for d in selected]

    def done(_):
        sync(page)
        current = _devices(page, keys)
        return [fields(d, ("id", "firmware")) for d in current]

    return run(tools, page, "network-page", lambda: page.farm.firmware(keys), effect=done)


@tools.tool("edit_device", "更新指定设备的名称、放置分组、连线登记、打印板和高流量喷嘴登记", {
    "device_id": ID, "name": string(64, 1), "group": string(64, 1), "link": choice("wifi", "wired"),
    "high_flow": BOOL, "bed": string(96),
}, ("device_id",), mode="write")
def edit_device(page, args):
    changes = {k: v for k, v in args.items() if k != "device_id"}
    if not changes:
        raise InputError("请指定要编辑的设备属性")
    return run(tools, page, "network-page",
               lambda: page.farm.customize(args["device_id"], **changes),
               effect=lambda _: _sync_result(page, device_data(page.farm.get(args["device_id"]))))


@tools.tool("group_devices", "批量修改指定设备的分组", {
    **DEVICE_KEYS, "group": string(64, 1),
}, ("device_ids", "group"), mode="write")
def group_devices(page, args):
    keys = [d["id"] for d in _devices(page, args["device_ids"])]
    return run(tools, page, "network-page", lambda: _group_devices(page.farm, keys, args["group"]),
               effect=lambda v: _sync_result(page, {"updated": v[0], "failed": len(v[1])}))


def _defer(page, fn):
    operation = tools.start(page, "awaiting_user")

    def action():
        if page.closing or page.locked or QApplication.activeModalWidget() is not None:
            operation.fail(InputError("请先结束当前窗口操作"))
            return
        try:
            fn(operation)
        except Exception as error:
            operation.fail(error)

    QTimer.singleShot(0, page, action)
    return accepted(operation)


@tools.tool("authorize", "仅为指定设备开启或撤回本次会话的局域网控制。直接生效，不启动打印。",
            {**DEVICE_KEYS, "enabled": BOOL}, ("device_ids", "enabled"), mode="write", external=True)
def authorize(page, args):
    if page.locked:
        raise InputError("本机队列正在维护")
    keys = [d["id"] for d in _devices(page, args["device_ids"])]
    page.farm.authorize(keys, args["enabled"])
    sync(page)
    return {"device_ids": keys, "enabled": args["enabled"]}


def _clear_selected(farm, devices):
    """An explicit clear request attests to the empty beds. Never infer a missing run result."""
    keys = [d["id"] for d in devices]
    stale = [d["id"] for d in devices if not d.get("fresh") or d.get("origin") != "lan"]
    if stale:
        farm.refresh_all(stale)
    current = {d["id"]: d for d in farm.devices()}

    def reject(message):
        return [{"device": key, "status": "rejected", "action": message} for key in keys]

    # Keep the submitted identity and, when available, the original task signature.
    for before in devices:
        d = current.get(before["id"])
        if not d or not d.get("fresh") or d.get("origin") != "lan":
            return reject("所选设备未全部直连，请刷新后核实")
        if (d.get("host"), d.get("grant")) != (before.get("host"), before.get("grant")):
            return reject("设备或控制权限已改变")
        if before["id"] not in stale and farm.clear_signature(before) != farm.clear_signature(d):
            return reject("设备或任务状态已改变")
        if d["state"] not in ("idle", "finished") or d.get("errors"):
            return reject("所选设备须全部空闲且无报错")
        if d.get("reserved") and d["reserved"]["state"] not in ("finished", "failed"):
            return reject("存在未结束或结果未核实的任务，请核对上次回执")
    rows = []
    for key in keys:
        try:
            # Farm.clear re-reads the machine under the device lock before granting a ticket.
            farm.clear(key, confirmed=True, expected=farm.clear_signature(current[key]))
        except Exception:
            rows.append({"device": key, "status": "rejected", "action": "直连复查未通过，请核对设备和任务状态"})
        else:
            rows.append({"device": key, "status": "cleared"})
    return rows


@tools.tool("clear_beds", "已核实取件、清洁和放板后，仅放行指定设备。直连复查任务，运行中或结果不明不放行。",
            DEVICE_KEYS, ("device_ids",), mode="write", external=True)
def clear_beds(page, args):
    if page.locked or "dispatch" in page.runner.active:
        raise InputError("队列正在维护或派单，请稍后核对")
    chosen = _devices(page, args["device_ids"])
    farm = page.farm

    def done(rows):
        sync(page)
        return rows

    return run(tools, page, "clear", lambda: _clear_selected(farm, chosen), effect=done)


CONTROL_PARAMS = {
    "on": BOOL, "enabled": BOOL, "level": integer(1, 4), "temp": integer(0, 300),
    "slot": integer(-1, 3), "bed_leveling": BOOL, "vibration": BOOL, "motor_noise": BOOL,
    "material": string(30, 1), "color": {**string(8, 6), "pattern": r"[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?"},
    "filament_id": string(80, 1), "setting_id": string(80),
    "nozzle_temp_min": integer(1, 300), "nozzle_temp_max": integer(1, 300),
}


@tools.tool("control", "请求对指定打印机暂停、恢复、停止、照明、速度、温度、进退料、校准或耗材配置，"
            "仅对本次已授权且直连状态有效的设备执行，直接返回逐机回执。slot 0 至 3 对应 A1 至 A4，设置耗材时 -1 表示外挂。",
            {**DEVICE_KEYS, "action": choice(*ACTIONS), "params": obj(CONTROL_PARAMS)},
            ("device_ids", "action", "params"), mode="write", external=True)
def control(page, args):
    action = args["action"]
    params = dict(args["params"])
    if action == "filament_set" and params.get("slot") == -1:
        params["slot"] = None
    try:
        build_control(action, params)
    except ValueError:
        raise InputError("设备动作与参数不符，请核对选项和数值") from None
    chosen = _devices(page, args["device_ids"])
    if any(not d["controllable"] or not d["fresh"] for d in chosen):
        raise InputError("设备未授权或状态已过期，请刷新后现场核对")
    if "command" in page.runner.active:
        raise InputError("已有设备控制正在处理")
    if page.locked:
        raise InputError("本机队列正在维护")
    farm = page.farm
    return run(tools, page, "command", lambda: farm.batch_control(
        chosen, action, params, confirmed=True), effect=lambda rows: _receipts(page, rows))


@tools.tool("device_details", "打开本机设备与耗材详情，现场人员可按界面查看快照", {
    "device_id": ID,
}, ("device_id",), ui=True)
def device_details(page, args):
    _devices(page, [args["device_id"]])

    def open_details():
        if not page.closing:
            page.refresh_view()
            page.dashboard.details(args["device_id"])

    QTimer.singleShot(0, page, open_details)
    return {"status": "opened", "device_id": args["device_id"]}


@tools.tool("live_refresh", "设置状态刷新或看板快照墙。空闲看盘请用 camera.open 或 queue.camera 串流。", {
    "enabled": BOOL, "snapshots": BOOL,
}, ("enabled",), mode="write", ui=True)
def live_refresh(page, args):
    page.page(0)
    page.dashboard.live.setChecked(args["enabled"])
    if "snapshots" in args:
        page.dashboard.snaps.setChecked(args["snapshots"])
    return {"enabled": page.dashboard.live.isChecked(), "snapshots": page.dashboard.snaps.isChecked()}


def _show_pairing(page, operation, candidates=(), discovered=False):
    dialog = _PairDialog(page.network, candidates, discovered)

    def pair(checked):
        requests = checked.requests
        checked.requests = ()
        run(tools, page, "network-page", lambda: _pair_devices(page.farm, requests),
            operation=operation,
            effect=lambda counts: _sync_result(page, {"paired": counts[0], "failed": len(counts[1])}))

    return present(dialog, operation, pair)


@tools.tool("pair", "打开原生配对表，由人在本机填写访问码、选择证书并逐台确认", mode="confirm", ui=True)
def pair(page, _):
    if "network-page" in page.runner.active:
        raise InputError("设备资料操作正在处理")
    return _show_pairing(page, tools.start(page))


@tools.tool("discover", "被动监听局域网广播，若发现 A1 则在本机显示候选配对表供人工选择",
            mode="confirm", ui=True)
def discover(page, _):
    return _candidate_flow(page, _discovered_candidates, discovered=True)


@tools.tool("pair_roster", "读取本机无访问码 CSV 名册，由人在配对表填写访问码和选择证书", {
    "path": PATH,
}, ("path",), mode="confirm", ui=True)
def pair_roster(page, args):
    return _candidate_flow(page, lambda: _read_roster(read_local_file(args["path"], ".csv")))


def _candidate_flow(page, load, discovered=False):
    if "network-page" in page.runner.active:
        raise InputError("设备资料操作正在处理")
    operation = tools.start(page, "running")

    def done(rows):
        try:
            if rows:
                _show_pairing(page, operation, rows, discovered)
            else:
                operation.complete({"candidates": 0})
        except Exception as error:
            operation.fail(error)

    page.runner.start("network-page", load, done, operation.fail)
    return accepted(operation)


@tools.tool("replace_ca", "打开本机证书选择器，验证新 CA 与指定已配对设备的身份", {
    "device_id": ID,
}, ("device_id",), mode="confirm", ui=True)
def replace_ca(page, args):
    [device] = _devices(page, [args["device_id"]])
    if device["bound"] != "plugin":
        raise InputError("请在主程序多机管理中维护此设备")

    def act(operation):
        path = _select_ca(page)
        if path is None:
            operation.set("cancelled")
            return
        source = read_local_file(str(path), path.suffix.lower())
        run(tools, page, "network-page", lambda: page.farm.replace_ca(device["id"], source),
            operation=operation, effect=lambda _: _sync_result(page, {"device_id": device["id"]}))

    return _defer(page, act)


@tools.tool("remove_device", "移除插件独立配对的打印机，存在未结束任务时会被拒绝", {
    "device_id": ID,
}, ("device_id",), mode="confirm", ui=True)
def remove_device(page, args):
    [device] = _devices(page, [args["device_id"]])
    if device["bound"] != "plugin":
        raise InputError("请在主程序多机管理中维护此设备")

    def act(operation):
        if not confirm(page, "移除独立设备", f"移除「{device['name']}」及其本机独立配对？", "移除设备", True):
            operation.set("cancelled")
            return
        run(tools, page, "network-page", lambda: page.farm.remove_device(device["id"]),
            operation=operation, effect=lambda _: _sync_result(page, {"device_id": device["id"]}))

    return _defer(page, act)


@tools.tool("manage_host_devices", "打开主程序多机管理界面", ui=True)
def manage_host_devices(page, _):
    page.farm.context.manage_devices()
    return {"status": "opened"}


@tools.tool("camera", "按设备状态选择本机相机。空闲或待取件打开空闲串流，用 camera.status 核实新帧，用完 camera.close。打印中只看已有跟拍。", {
    "device_id": ID,
}, ("device_id",), mode="write", external=True)
def camera(page, args):
    [device] = _devices(page, [args["device_id"]])

    key = device["id"]

    def done(result):
        mode, info = result
        if mode == "idle_stream":
            try:
                status = page.farm.open_idle_camera(key)
            except Blocked as exc:
                raise InputError(str(exc)) from None
            except ValueError:
                raise InputError("无法打开串流，请核对本机配对、相机占用和采集状态。") from None
            return {"status": "opened" if status["preview_open"] else "unavailable", "device_id": key,
                    "mode": mode, **status, "next_tool": "camera.status", "arguments": {"queue_device_id": key}}
        if not info or not info.get("jpeg"):
            raise InputError("当前任务尚无可用跟拍帧")
        # Keep image bytes entirely in the native viewer.
        QTimer.singleShot(0, page, lambda: page.dashboard.show_picture(device, info))
        return {"status": "opened", "device_id": key, "mode": mode}

    def prepare():
        try:
            return page.farm.prepare_camera(key)
        except Blocked as exc:
            raise InputError(str(exc)) from None
        except InterruptedError:
            raise InputError("本机已关闭跟拍。") from None

    return run(tools, page, "camera-" + key, prepare, effect=done)


@tools.tool("network", "查询去除地址、无线标识、序列号和证书路径后的本机网络概况", {
    **WINDOW, "device_ids": NONEMPTY_IDS,
})
def network(page, args):
    return page_data([
        fields(d, ("id", "name", "group", "link", "fresh", "origin", "state", "channel", "wifi",
                   "latency", "drops", "firmware", "high_flow"))
        for d in _devices(page, args.get("device_ids"))
    ], args)


@tools.tool("runs", "查看派单回执和设备占用记录，可按任务或设备过滤", {
    **WINDOW, "job_id": ID, "device_id": ID,
})
def runs(page, args):
    def work():
        limit = args.get("limit", 100)
        offset = args.get("offset", 0)
        rows, total = page.farm.store.runs_page(job=args.get("job_id"), device=args.get("device_id"),
                                               limit=limit, offset=offset)
        return {"items": [public_history(row, RUN_FIELDS) for row in rows], "total": total,
                "limit": limit, "offset": offset}

    return run(tools, page, "ai-runs", work)


@tools.tool("audit", "读取近期本机操作类型和时间", WINDOW)
def audit(page, args):
    def work():
        rows = page.farm.store.events(min(2000, args.get("limit", 100) + args.get("offset", 0)))
        return page_data([
            {"time": row["at"], "action": row["what"].split(" · ", 1)[0], "device": row["device"]}
            for row in rows
        ], args)

    return run(tools, page, "ai-audit", work)


@tools.tool("missing_holds", "列出已移除设备仍保留的任务、加热或维护占用")
def missing_holds(page, _):
    return {key: [{"kind": kind, "at": time} for kind, _, time in records]
            for key, records in page.farm.missing_holds().items()}


@tools.tool("resolve_missing_hold", "由人现场核对指定已移除设备确已停机、停止加热和结束任务后解除占用",
            {"device_id": ID}, ("device_id",), mode="confirm", ui=True)
def resolve_missing_hold(page, args):
    key = args["device_id"]
    expected = page.farm.missing_holds().get(key)
    if not expected:
        raise InputError("该设备没有待核对占用")

    def act(operation):
        if not confirm(page, "现场核实设备已停机", key + "\n\n请确认已结束任务并停止加热。",
                       "已到现场核实", True):
            operation.set("cancelled")
            return
        run(tools, page, "missing-hold", lambda: page.farm.resolve_missing(key, expected, confirmed=True),
            operation=operation, effect=lambda _: _sync_result(page, {"device_id": key}))

    return _defer(page, act)


@tools.tool("trend", "计算车间设备占用率、数据覆盖率和时段趋势", {
    "period": choice("24h", "7d", "30d"), "group": string(64),
})
def trend(page, args):
    return run(tools, page, "ai-trend", lambda: page.farm.reports.trend(**args))


@tools.tool("reports", "按时间、设备、分组、任务、状态和耗材查询打印流水", {**WINDOW, **REPORT_FILTERS})
def reports(page, args):
    filters = fields(args, REPORT_FILTERS)
    return run(tools, page, "ai-report-search", lambda: page_data([
        fields(row, REPORT_FIELDS) for row in page.farm.reports.search(**filters)
    ], args))


def _output_path(value, suffix):
    path = local_path(value, suffix)
    if path.parent != path.parent.resolve(strict=True) or path.exists() or path.is_symlink():
        raise InputError("请选择本机现有目录下尚不存在的文件名")
    return path


def _export_csv(path, headers, rows):
    stage = None
    count = 0
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".a1-export-", mode="w",
                                         encoding="utf-8-sig", newline="", delete=False) as stream:
            stage = Path(stream.name)
            writer = csv.writer(stream)
            writer.writerow(headers)
            for row in rows:
                writer.writerow([_csv_cell(value) for value in row])
                count += 1
            stream.flush()
            os.fsync(stream.fileno())
        # Linking publishes atomically and fails if the destination appeared meanwhile.
        os.link(stage, path)
    finally:
        if stage:
            stage.unlink(missing_ok=True)
    return {"rows": count}


@tools.tool("export_reports", "把筛选后的打印流水导出到本机新建 CSV", {
    "path": PATH, **REPORT_FILTERS,
}, ("path",), mode="write")
def export_reports(page, args):
    def work():
        path = _output_path(args["path"], ".csv")
        rows = page.farm.reports.search(**fields(args, REPORT_FILTERS))
        return _export_csv(path, REPORT_FIELDS, ([row.get(k) for k in REPORT_FIELDS] for row in rows))

    return run(tools, page, "ai-export-reports", work)


NETWORK_EXPORT = {"name", "group", "link", "state", "wifi", "channel", "latency", "drops",
                  "firmware", "origin", "bed", "high_flow"}


@tools.tool("export_network", "把隐去地址、无线标识、序列号和证书的网络概况导出到本机新建 CSV", {
    "path": PATH, "columns": array(choice(*sorted(NETWORK_EXPORT)), 12, 1, unique=True), **DEVICE_KEYS,
}, ("path",), mode="write")
def export_network(page, args):
    columns = [entry for entry in _COLUMNS if entry[0] in args.get("columns", NETWORK_EXPORT)]

    def work():
        path = _output_path(args["path"], ".csv")
        rows = _devices(page, args.get("device_ids"))
        return _export_csv(path, [caption for _, caption, _ in columns],
                           ([_display(row, key) for key, _, _ in columns] for row in rows))

    return run(tools, page, "ai-export-network", work)


@tools.tool("export_audit", "把近期操作类型、设备和时间导出到本机新建 CSV", {
    "path": PATH, "limit": integer(1, 2000),
}, ("path",), mode="write")
def export_audit(page, args):
    def work():
        path = _output_path(args["path"], ".csv")
        rows = page.farm.store.events(args.get("limit", 250))
        return _export_csv(path, ("时间", "操作", "设备"), (
            (row["at"], row["what"].split(" · ", 1)[0], row["device"]) for row in rows
        ))

    return run(tools, page, "ai-export-audit", work)


@tools.tool("share_status", "查询局域网共享是否启动及已启用账号数")
def share_status(page, _):
    dialog = page.sharing
    if dialog is None or dialog.service is None:
        return {"running": False, "available": dialog is not None and dialog.service is not None}
    entries = dialog.service.accounts.list()
    return {"running": dialog.is_running(), "available": True, "account_count": len(entries),
            "enabled_accounts": sum(row["enabled"] for row in entries)}


@tools.tool("share_manage", "打开本机共享管理，由人在界面配置监听、账号口令、权限和会话",
            mode="confirm", ui=True)
def share_manage(page, _):
    page.show_shared()
    return {"status": "opened"}


@tools.tool("share_stop", "停止当前这个农场会话开启的本机局域网共享", mode="confirm", ui=True)
def share_stop(page, _):
    if not page.shared_running():
        return {"running": False}
    service = page.sharing.service

    def act(operation):
        if not confirm(page, "停止局域网共享", "此操作将终止成员会话。", "停止共享"):
            operation.set("cancelled")
            return

        def done(_):
            page.sharing._status()
            return {"running": page.shared_running()}

        run(tools, page, "ai-stop-share", service.stop, operation=operation, effect=done)

    return _defer(page, act)


@tools.tool("backup", "生成本机私有 ZIP 备份，可选包含已入库切片原件", {
    "path": PATH, "include_files": BOOL,
}, ("path",), mode="confirm")
def save_backup(page, args):
    operation = tools.start(page, "running")

    def work():
        target = _output_path(args["path"], ".zip")
        return backup(page.farm.root, target, include_files=args.get("include_files", True))

    page.exclusive("正在验证并备份本机数据…", work,
                   lambda data: operation.complete(fields(data, ("include_files", "files", "bytes"))),
                   operation.fail)
    return accepted(operation)


@tools.tool("restore", "从本机可信 ZIP 恢复插件数据，覆盖队列和切片库并关闭工作页", {
    "path": PATH,
}, ("path",), mode="confirm", ui=True)
def restore_backup(page, args):
    local_path(args["path"], ".zip")

    def act(operation):
        if not confirm(page, "恢复插件数据",
                       "核对备份来源可信。恢复将覆盖本机插件数据库和切片库，完成后关闭插件。",
                       "确认恢复", True):
            operation.set("cancelled")
            return

        def work():
            return restore(page.farm.root, read_local_file(args["path"], ".zip"))

        def done(data):
            page.farm.authorized.clear()
            page.farm.release.clear()
            operation.complete(fields(data, ("include_files", "files", "held_jobs", "unknown_runs")))
            if page.session:
                page.session.after_restore(page)
            else:
                page.close()

        operation.set("running")
        page.exclusive("正在验证本机备份与回滚文件…", work, done, operation.fail)

    return _defer(page, act)

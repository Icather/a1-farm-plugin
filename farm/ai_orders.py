"""AI capabilities for the native order page, its draft and local queue intake."""

from datetime import date
from hashlib import sha256
import json
from pathlib import Path

from .ai_common import (
    BOOL, COPIES, ID, PATH, PRINT_OPTIONS, WINDOW, JOB_FIELDS, Tools, InputError,
    accepted, array, fields, obj, page_data, plate_data, read_local_file, run, string, sync,
)
from .matching import match
from .order_widgets import estimate, target_choices, targets
from .orders_ui import load_plates
from .widgets import choose


tools = Tools("orders")
REVISION = {**string(64, 64), "pattern": "[a-f0-9]{64}"}
TARGET = string(182)
LINE = obj({"plate_id": ID, "copies": COPIES, "target": TARGET}, ("plate_id", "copies"))
ORDER_FIELDS = {
    "order_name": string(180),
    "project_id": string(180),
    "due": {**string(10), "pattern": r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2})?"},
    "hold": BOOL,
    "target": TARGET,
    "settings": obj(PRINT_OPTIONS),
}


def _snapshot(page):
    return {
        **page.fields(),
        "target": page.target.currentData() or "",
        "settings": page.settings(),
        "lines": [
            {"plate_id": pid, "copies": row.step.count.value(), "target": row.target.currentData() or ""}
            for pid, row in page.cart.items()
        ],
    }


def _revision(page):
    return sha256(json.dumps(_snapshot(page), sort_keys=True).encode()).hexdigest()


def _current(page, args, *, allow_empty=False):
    if page.runner.active:
        raise InputError("订单页面正在处理导入或提交")
    if args.get("revision") and args["revision"] != _revision(page):
        raise InputError("草稿已变动，请先重新读取")
    if not allow_empty and not page.cart:
        raise InputError("草稿没有切片")


def _groups(farm):
    groups = {}
    rows = sorted(farm.store.jobs(history=True), key=lambda row: row["created"], reverse=True)
    for row in rows:
        groups.setdefault(row["order_id"] or row["id"], []).append(row)
    return groups


@tools.tool("catalog", "查询本机切片库，返回切片盘 ID 和公开切片参数", {
    **WINDOW, "query": string(120), "folder": string(240),
})
def catalog(page, args):
    return run(tools, page, "ai-catalog", lambda: page_data([
        plate_data(p) for p in page.farm.library.list_plates(args.get("query", ""), args.get("folder"))
    ], args))


@tools.tool("targets", "列出订单可选范围、项目和目标 ID")
def target_list(page, _):
    return {
        "targets": [{"id": key, "label": label} for key, label in target_choices(page.farm.devices())],
        "projects": page.farm.store.projects(),
    }


@tools.tool("draft", "读取当前草稿的份数、范围、打印选项、当前匹配与修改版本")
def draft(page, _):
    result = fields(_snapshot(page), (*ORDER_FIELDS, "lines"))
    seconds, grams = estimate([(row.plate, row.step.count.value()) for row in page.cart.values()])
    result.update(revision=_revision(page), seconds=seconds, grams=grams)
    devices = page.farm.devices()
    for line in result["lines"]:
        plate = page.cart[line["plate_id"]].plate
        scope = result["target"] if line["target"] == "-" else line["target"]
        ids, group = targets(scope)
        line["currently_matching"] = [
            d["id"] for d in devices
            if (not ids or d["id"] in ids) and (not group or d["group"] == group)
            and match(plate, d, page.settings()).ok
        ]
    return result


@tools.tool("draft_settings", "更新草稿订单设置，交期用 YYYY-MM-DD，目标 ID 从 orders.targets 获取", {
    "revision": REVISION, "owner": string(64), "note": string(1000), **ORDER_FIELDS,
}, ("revision",), mode="write")
def draft_settings(page, args):
    _current(page, args, allow_empty=True)
    project = args.get("project_id")
    target = args.get("target")
    if project and project not in {p["id"] for p in page.farm.store.projects()}:
        raise InputError("请选择当前项目")
    if target is not None and target not in dict(target_choices(page.farm.devices())):
        raise InputError("请选择当前设备或分组")
    if args.get("due"):
        try:
            date.fromisoformat(args["due"])
        except ValueError:
            raise InputError("请填有效的交期") from None
    page.sync()
    if project is not None:
        choose(page.project, project)
    if target is not None:
        choose(page.target, target)
    if "order_name" in args:
        page.name.setText(args["order_name"])
    if "due" in args:
        page.due.setText(args["due"])
    if "owner" in args:
        page.owner.setText(args["owner"])
    if "note" in args:
        page.note.setText(args["note"])
    if "hold" in args:
        page.hold.setChecked(args["hold"])
    opts = args.get("settings", {})
    for key, ctl in (("bed_leveling", page.level), ("flow_cali", page.flow), ("timelapse", page.lapse)):
        if key in opts:
            ctl.setChecked(opts[key])
    if "source" in opts:
        choose(page.source, opts["source"])
    page.recalculate()
    page.save_draft()
    return draft(page, {})


def _loaded(farm, ids):
    return [(farm.library.get(pid), farm.library.preview(pid)) for pid in ids]


@tools.tool("draft_lines", "新增或更新草稿切片份数和单盘分配范围。目标 '-' 表示跟随订单", {
    "revision": REVISION, "lines": array(LINE, maximum=40, minimum=1),
}, ("revision", "lines"), mode="write")
def draft_lines(page, args):
    _current(page, args, allow_empty=True)
    lines = {row["plate_id"]: row for row in args["lines"]}
    if len(lines) != len(args["lines"]):
        raise InputError("同一切片只能填写一次")
    choices = set(dict(target_choices(page.farm.devices()))) | {"-"}
    if any(line.get("target", "-") not in choices for line in lines.values()):
        raise InputError("请选择当前设备或分组")
    additions = [pid for pid in lines if pid not in page.cart]

    def done(data):
        _current(page, args, allow_empty=True)
        page.sync()
        page.add_plates(data)
        for pid, line in lines.items():
            row = page.cart[pid]
            row.step.count.setValue(line["copies"])
            if "target" in line:
                choose(row.target, line["target"])
        page.recalculate()
        page.save_draft()
        return draft(page, {})

    return run(tools, page, "ai-draft-lines", lambda: _loaded(page.farm, additions), effect=done)


@tools.tool("draft_remove", "移除一项草稿切片", {
    "revision": REVISION, "plate_id": ID,
}, ("revision", "plate_id"), mode="write")
def draft_remove(page, args):
    _current(page, args)
    if args["plate_id"] not in page.cart:
        raise InputError("草稿中没有这盘切片")
    page.remove(args["plate_id"])
    page.save_draft()
    return draft(page, {})


@tools.tool("draft_clear", "清空指定版本的本机草稿", {
    "revision": REVISION,
}, ("revision",), mode="write", external=True)
def draft_clear(page, args):
    _current(page, args, allow_empty=True)
    page.reset()
    page.receipt.hide()
    page.save_draft()
    return draft(page, {})


@tools.tool("import", "从本机绝对路径导入 3MF 并加入草稿，可指定其中一个盘号", {
    "paths": array(PATH, 20, 1, unique=True), "plate_number": {"type": "integer", "minimum": 1, "maximum": 9999}
}, ("paths",), mode="write")
def import_files(page, args):
    _current(page, {}, allow_empty=True)
    before = _revision(page)

    def work():
        paths = [read_local_file(path, ".3mf") for path in args["paths"]]
        plates, errors = load_plates(page.farm.library, paths, args.get("plate_number"))
        return _loaded(page.farm, [p["id"] for p in plates]), len(errors)

    def done(data):
        items, failed = data
        sync(page)
        unchanged = before == _revision(page)
        added = page.add_plates(items) if unchanged else 0
        page.save_draft()
        return {"plates": [plate_data(p) for p, _ in items], "failed_files": failed,
                "draft_changed": not unchanged, "added": added, "revision": _revision(page)}

    return run(tools, page, "import", work, effect=done)


@tools.tool("history", "查询本机订单及各盘进度，可指定订单或项目", {
    **WINDOW, "order_id": ID, "project_id": string(180),
})
def history(page, args):
    def work():
        result = []
        for key, group in _groups(page.farm).items():
            if args.get("order_id", key) != key:
                continue
            if "project_id" in args and not any(j["project_id"] == args["project_id"] for j in group):
                continue
            first = group[0]
            result.append({"id": key, "name": first["order_name"] or first["name"],
                           "due": first["due"], "created": first["created"],
                           "jobs": [fields(j, JOB_FIELDS) for j in group]})
        return page_data(result, args)

    return run(tools, page, "ai-order-history", work)


@tools.tool("draft_repeat", "由订单的切片与份数建立新草稿，覆盖指定版本的草稿", {
    "revision": REVISION, "order_id": ID, "copies_per_line": COPIES,
}, ("revision", "order_id"), mode="write", external=True)
def repeat(page, args):
    _current(page, args, allow_empty=True)

    def work():
        group = _groups(page.farm).get(args["order_id"])
        if not group or any(j["running"] for j in group):
            raise InputError("订单未找到，或仍有在途任务")
        counts = {}
        for job in group:
            pid = job["plate"]
            counts[pid] = counts.get(pid, 0) + args.get("copies_per_line", job["copies"])
        if any(n > 9999 for n in counts.values()):
            raise InputError("单盘份数超过 9999")
        return group, counts, _loaded(page.farm, counts)

    def done(values):
        group, counts, plates = values
        _current(page, args, allow_empty=True)
        page.sync()
        page.reset()
        page.add_plates(plates, counts=counts)
        project_ids = {job["project_id"] for job in group}
        if len(project_ids) == 1:
            choose(page.project, project_ids.pop())
        page.name.setText(group[0]["order_name"] or group[0]["name"])
        page.owner.setText(group[0]["owner"])
        page.note.setText(group[0]["note"])
        page.save_draft()
        return draft(page, {})

    return run(tools, page, "ai-repeat", work, effect=done)


@tools.tool("submit", "校验切片原始数据并提交指定草稿到本机队列，仅入队，开打请另调 queue.dispatch", {
    "revision": REVISION,
}, ("revision",), mode="write")
def submit(page, args):
    _current(page, args)
    operation = tools.start(page, "running")
    if not page.submit(on_done=lambda keys: operation.complete({"job_ids": keys}), on_error=operation.fail):
        operation.fail()
    return accepted(operation)


@tools.tool("prediction", "打开指定切片盘的本机炸单预测视图", {
    "plate_id": ID,
}, ("plate_id",), ui=True)
def prediction(page, args):
    p = page.farm.library.get(args["plate_id"])
    page.context.show_prediction(Path(p["path"]), plate=p["plate"])
    return {"status": "opened", "plate_id": p["id"]}

"""Validated local tools shared by the independently installable farm plugins."""

from collections import OrderedDict
from copy import deepcopy
import ctypes
import json
import math
from pathlib import Path
import re
import sys
from uuid import uuid4

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication, QDialog

from .matching import camera_route


def obj(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def string(maximum, minimum=0):
    return {"type": "string", "maxLength": maximum, "minLength": minimum}


def choice(*values):
    return {**string(max(map(len, values))), "enum": list(values)}


def integer(minimum, maximum):
    return {"type": "integer", "minimum": minimum, "maximum": maximum}


def array(items, maximum=100, minimum=0, unique=False):
    return {"type": "array", "items": items, "maxItems": maximum, "minItems": minimum,
            "uniqueItems": unique}


BOOL = {"type": "boolean"}
ID = string(180, 1)
IDS = array(ID, unique=True)
NONEMPTY_IDS = array(ID, minimum=1, unique=True)
COPIES = integer(1, 9999)
PATH = string(1000, 1)
WINDOW = {"limit": integer(1, 250), "offset": integer(0, 1000000)}
PRINT_OPTIONS = {
    "bed_leveling": BOOL,
    "flow_cali": BOOL,
    "timelapse": BOOL,
    "source": choice("auto", "external", "ams"),
}
PLATE_FIELDS = "id name plate folder pinned model nozzle bed nozzle_type grams seconds".split()
JOB_FIELDS = ("id plate name copies remaining position targets team options state created "
              "project_id project order_id order_name due running transferring completed failed").split()
DEVICE_FIELDS = (
    "id name group link model bound state fresh updated firmware nozzle nozzle_type "
    "progress remaining current_layer layers bed_temp bed_target nozzle_temp nozzle_target "
    "high_flow speed auto_switch controllable clear manual_heat origin"
).split()


class InputError(ValueError):
    """An error with a deliberately public description."""


def _validate(schema, value, label):
    kind = schema["type"]
    valid = {
        "object": type(value) is dict,
        "array": type(value) is list,
        "string": type(value) is str,
        "integer": type(value) is int,
        "number": type(value) in (float, int),
        "boolean": type(value) is bool,
    }
    if not valid[kind]:
        raise InputError(f"字段 {label} 类型不符")
    if kind == "object":
        props = schema["properties"]
        if value.keys() - props.keys() or not set(schema["required"]) <= value.keys():
            raise InputError(f"字段 {label} 包含未知字段或缺少必填字段")
        for field, item in value.items():
            _validate(props[field], item, field)
    elif kind == "array":
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise InputError(f"字段 {label} 数量超出范围")
        for item in value:
            _validate(schema["items"], item, label)
        if schema["uniqueItems"] and len(value) != len({json.dumps(v, sort_keys=True) for v in value}):
            raise InputError(f"字段 {label} 包含重复值")
    elif kind == "string":
        if (
            not schema["minLength"] <= len(value) <= schema["maxLength"]
            or any(not c.isprintable() and c not in "\n\t" for c in value)
            or "enum" in schema and value not in schema["enum"]
            or "pattern" in schema and not re.fullmatch(schema["pattern"], value)
        ):
            raise InputError(f"字段 {label} 内容超出范围")
    elif kind in ("integer", "number"):
        if not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf):
            raise InputError(f"字段 {label} 数值超出范围")
        if type(value) is float and not math.isfinite(value):
            raise InputError(f"字段 {label} 数值超出范围")


def fields(row, keys):
    return {key: row[key] for key in keys if key in row}


def plate_data(row):
    info = fields(row, PLATE_FIELDS)
    info["filaments"] = [
        fields(f, ("type", "color", "grams", "index", "id")) for f in row.get("filaments", [])
    ]
    return info


def device_data(row):
    info = fields(row, DEVICE_FIELDS)
    info["camera"] = camera_route(row)
    if isinstance(row.get("bed"), str):
        info["print_bed"] = row["bed"]
    info["slots"] = [
        fields(s, ("slot", "type", "color", "present", "remain", "grams", "rfid")) for s in row.get("slots", [])
    ]
    if row.get("reserved"):
        info["reservation"] = fields(row["reserved"], ("id", "job", "state", "started", "updated"))
    return info


def page_data(rows, args):
    offset = args.get("offset", 0)
    limit = args.get("limit", 100)
    return {"items": rows[offset:offset + limit], "total": len(rows), "offset": offset, "limit": limit}


def local_path(value, suffix):
    """Use explicitly named local fixed-drive files only."""
    path = Path(value)
    if (
        not path.is_absolute() or ".." in path.parts or path.suffix.lower() != suffix
        or value.startswith(("\\\\", "//")) or ":" in value[2:]
    ):
        raise InputError(f"请选择本机绝对路径下的 {suffix} 文件")
    if sys.platform == "win32" and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3:
        raise InputError("文件必须保存在本机固定磁盘")
    return path


def read_local_file(value, suffix):
    path = local_path(value, suffix)
    if not path.is_file() or path != path.resolve(strict=True):
        raise InputError("本机文件不可用，或路径经过重解析点")
    return path


class Operation:
    def __init__(self, items, operation_id):
        self.items, self.id = items, operation_id

    def set(self, status, **details):
        result = {"operation_id": self.id, "status": status, **details}
        # Confirm each reply contains plain, finite JSON data before retaining it.
        json.dumps(result, allow_nan=False, ensure_ascii=False)
        self.items[self.id] = result
        return result

    def complete(self, result=None):
        self.set("completed", result=result)

    def fail(self, error=None):
        # Internal exceptions can carry local paths, printer identities, or secrets.
        message = str(error) if isinstance(error, InputError) else "操作未完成。请在插件窗口核对具体原因。"
        self.set("failed", message=message)


class Tools:
    def __init__(self, prefix):
        self.prefix = prefix
        self.entries = {}
        self.operation_sets = OrderedDict()
        self.tool("operation", "查询已受理的本次操作", dict(operation_id=ID),
                  ("operation_id",))(self.query)

    def tool(self, suffix, description, properties=None, required=(), *, mode="read", ui=False, external=False):
        name = f"{self.prefix}.{suffix}"
        descriptor = {"name": name, "description": description,
                      "inputSchema": obj(properties or {}, required), "mode": mode}
        if external:
            descriptor["external"] = True
        if ui:
            descriptor["ui"] = True

        def register(fn):
            self.entries[name] = (descriptor, fn)
            return fn

        return register

    def describe(self):
        return [deepcopy(d) for d, _ in self.entries.values()]

    def items(self, page):
        key = page.farm.root
        if key not in self.operation_sets:
            if len(self.operation_sets) == 16:
                raise InputError("本机已有太多农场会话，请重新打开套件")
            self.operation_sets[key] = OrderedDict()
        return self.operation_sets[key]

    def query(self, page, args):
        return deepcopy(self.items(page).get(args["operation_id"], {"status": "not_found"}))

    def start(self, page, state="accepted"):
        items = self.items(page)
        if len(items) >= 128:
            for key, result in tuple(items.items()):
                if result["status"] in ("completed", "cancelled", "failed"):
                    del items[key]
                    break
            else:
                raise InputError("请等待已有操作完成")
        operation = Operation(items, uuid4().hex)
        operation.set(state)
        return operation

    def call(self, page, name, args):
        if not QApplication.instance() or QThread.currentThread() != page.thread():
            return {"status": "failed", "message": "请在套件的界面线程调用"}
        if name not in self.entries:
            return {"status": "not_found"}
        if getattr(page, "closing", False) or getattr(page, "closed", False):
            return {"status": "failed", "message": "插件页面已关闭"}
        descriptor, fn = self.entries[name]
        try:
            _validate(descriptor["inputSchema"], args, "参数")
            if name != self.prefix + ".operation":
                if getattr(page.session, "exclusive", False):
                    raise InputError("农场数据正在备份或恢复")
                if QApplication.activeModalWidget() is not None and descriptor["mode"] != "read":
                    raise InputError("请先完成当前窗口中的核对")
            result = fn(page, args)
            json.dumps(result, ensure_ascii=False, allow_nan=False)
            return result
        except InputError as error:
            return {"status": "failed", "message": str(error)}
        except Exception:
            return {"status": "failed", "message": "操作未完成。请在插件窗口核对具体原因。"}


def accepted(operation):
    return {"status": "accepted", "operation_id": operation.id}


def sync(page):
    page.sync()
    if page.session is not None:
        page.session.changed(page)


def run(tools, page, key, action, *, effect=None, operation=None):
    if key in page.runner.active:
        if operation:
            operation.fail(InputError("相同操作正在处理"))
            return accepted(operation)
        raise InputError("相同操作正在处理")
    operation = operation or tools.start(page)
    operation.set("running")

    def done(result):
        try:
            operation.complete(effect(result) if effect else result)
        except Exception as error:
            operation.fail(error)

    if not page.runner.start(key, action, done, operation.fail):
        operation.fail(InputError("相同操作正在处理"))
    return accepted(operation)


def present(dialog, operation, done, on_cancel=None):
    """Return immediately. The specific native dialog owns the user's decision."""
    operation.set("awaiting_user")

    def finish(code):
        try:
            if code == QDialog.Accepted:
                done(dialog)
            else:
                if on_cancel:
                    on_cancel()
                operation.set("cancelled")
        except Exception as error:
            operation.fail(error)
        finally:
            dialog.deleteLater()

    dialog.finished.connect(finish)
    dialog.open()
    return accepted(operation)

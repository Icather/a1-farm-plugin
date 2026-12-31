"""Small, read-only views of the farm, with no connection data or untrusted logs."""
import re

from .ai_common import fields
from .library import LibraryError
from .matching import camera_route, match, number, VALIDATION_HMS


def _issue(text):
    # Log text is not a public API. Only emit fixed categories, never arbitrary substrings.
    if not isinstance(text, str):
        return None
    if VALIDATION_HMS in text:
        return "命令校验失败，请核实设备任务后用官方 Studio 发送"
    if "FTPS" in text or "回读校验" in text:
        return "检查文件传输、存储和回读校验"
    if "未授权" in text or "配对" in text or "证书" in text:
        return "核对设备配对、证书和控制权限"
    if "局域网控制授权" in text:
        return "核对机端控制权限及设备报错"
    if "清盘" in text:
        return "重新核实清盘和设备状态"
    if "超时" in text:
        return "检查连接和设备响应"
    return None


def receipt(row):
    out = fields(row, ("device", "status", "run"))
    if row["status"] == "unknown":
        out["action"] = "结果未知，核实原任务，禁止重发"
    elif row["status"] == "rejected":
        out["action"] = _issue(row.get("message")) or "检查设备状态和派单条件"
    if row.get("phase") in {"validation", "upload", "precheck", "publish", "reply"}:
        out["phase"] = row["phase"]
    if type(row.get("error_code")) is int and 0 < abs(row["error_code"]) <= 0xffffffff:
        out["error_code"] = row["error_code"]
    return out


def public_history(row, keys):
    out = fields(row, keys)
    if row["state"] in {"rejected", "interrupted", "unknown", "failed"}:
        out["action"] = ("核实原任务，禁止重发" if row["state"] == "unknown" else
                         _issue(row.get("note")) or "检查设备和原任务记录")
        if row["state"] == "rejected":
            out["phase"] = "reply" if row.get("sent") is not None else "before_send"
    return out


def machine(d):
    out = fields(d, ("id", "name", "state", "fresh", "controllable", "clear"))
    out["camera"] = camera_route(d)["mode"]
    if d.get("reserved"):
        out["reservation"] = fields(d["reserved"], ("id", "job", "state"))
    if d.get("origin") != "lan" or not d.get("fresh"):
        out["action"] = _issue(d.get("reason")) or "请直连刷新"
        return out
    out.update(fields(d, ("nozzle", "remaining", "current_layer", "layers")))
    out["slots"] = [fields(x, ("slot", "type", "color", "grams"))
                    for x in d.get("slots", ()) if x.get("present")]
    if d.get("manual_heat"):
        out["manual_heat"] = True
    if d.get("errors"):
        out["errors"] = [e for e in d["errors"] if isinstance(e, str)
                         and re.fullmatch(r"HMS [0-9A-F]{16}|打印错误 [0-9A-F]{8}", e)] or ["请查看机端报错"]
        if VALIDATION_HMS in out["errors"]:
            out["action"] = _issue(VALIDATION_HMS)
    return out


def _row(farm, job):
    out = fields(job, ("id", "name", "state", "remaining"))
    out.update(fields(job["options"], ("bed_leveling", "flow_cali", "timelapse")))
    if job.get("running") or job.get("failed"):
        rows, _ = farm.store.runs_page(job=job["id"], limit=1)
        if rows:
            out["last"] = public_history(rows[0], ("state", "device", "open"))
    try:
        plate = farm.library.get(job["plate"])
    except LibraryError:
        out["action"] = "检查切片库"
        return out, None
    out.update(fields(plate, ("seconds", "grams", "nozzle")))
    out["materials"] = [fields(s, ("type", "color")) for s in plate.get("filaments", ())]
    return out, plate


def overview(farm, jobs, devices, offset=0, limit=20):
    """Candidate matches never grant control or clear a bed, nor do they reserve or reorder jobs."""
    prepared = [(j, *_row(farm, j)) for j in jobs]
    prepared.sort(key=lambda entry: -(number(entry[1].get("seconds")) or 0))
    rows = []
    for job, out, plate in prepared[offset:offset + limit]:
        rows.append(out)
        if not plate or not job["remaining"]:
            continue
        out["matches"] = []
        for d in devices:
            if not farm.applies(job, d):
                continue
            detail = match(plate, d, job["options"])
            # Presence in the list means in scope. Keep every reason blocking a dispatch.
            match_row = {"device": d["id"]}
            if detail.errors:
                match_row["blocks"] = list(detail.errors)
            if detail.notes:
                match_row["notes"] = list(detail.notes)
            out["matches"].append(match_row)
    return {"devices": [machine(d) for d in devices], "jobs": rows, "total": len(jobs), "offset": offset}

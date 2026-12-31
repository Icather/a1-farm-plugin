"""Deterministic, conservative plate-to-device matching for Bambu A1 / AMS Lite."""

from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass

STATES = {
    "offline": "离线",
    "idle": "空闲",
    "printing": "打印中",
    "preparing": "准备中",
    "paused": "已暂停",
    "failed": "异常",
    "finished": "待取件",
    "clearing": "待清盘",
    "unknown": "待核对",
    "connecting": "连接中",
    "uploading": "上传中",
    "accepted": "已接单",
    "rejected": "已拒绝",
    "completed": "已完成",
    "interrupted": "已中断",
    "cleared": "已清盘",
    "cancelled": "已取消",
}
DEFAULT_OPTIONS = {
    "bed_leveling": True,
    "flow_cali": True,
    "timelapse": False,
    "source": "auto",
    "mapping": {},
    "allow_color": False,
}
VALIDATION_HMS = "HMS 0500050000010007"
ACTIVE = {"printing", "preparing", "paused"}
END = {"finished", "failed", "idle"}


def camera_route(device):
    """Public action for this device only. Never include profile paths or LAN addresses."""
    key = device["id"]
    state = device.get("state")
    if not device.get("fresh") or state not in END | ACTIVE:
        return {"mode": "refresh", "next_tool": "queue.refresh_devices", "arguments": {"device_ids": [key]}}
    if device.get("bound") != "host" or not device.get("profile"):
        return {"mode": "unpaired", "next_tool": "queue.manage_host_devices", "arguments": {}}
    if state in ACTIVE:
        return {"mode": "recorded_preview", "next_tool": "queue.camera", "arguments": {"device_id": key}}
    return {"mode": "idle_stream", "next_tool": "camera.status", "arguments": {"queue_device_id": key}}


def options(data=None):
    data = data or {}
    if not isinstance(data, dict) or set(data) - set(DEFAULT_OPTIONS):
        raise ValueError("打印设置中有未知项")
    result = {**DEFAULT_OPTIONS, **data}
    if any(type(result[k]) is not bool for k in ("bed_leveling", "flow_cali", "timelapse", "allow_color")):
        raise ValueError("请明确指定每项打印开关")
    if result["source"] not in ("auto", "external", "ams"):
        raise ValueError("请选择耗材来源")
    mapping = result["mapping"]
    if not isinstance(mapping, dict) or len(mapping) > 16:
        raise ValueError("槽位映射无效")
    for i, s in mapping.items():
        if not re.fullmatch(r"[0-9]|1[0-5]", str(i)) or type(s) is not int or not 0 <= s < 4:
            raise ValueError("AMS Lite 只接受 1 至 4 号槽")
    result["mapping"] = {str(i): s for i, s in mapping.items()}
    if mapping and result["source"] != "ams":
        raise ValueError("固定映射需要选择 AMS Lite")
    return result


def number(value, default=None):
    try:
        n = float(value)
        if math.isfinite(n):
            return n
    except (TypeError, ValueError):
        pass
    return default


def clean(value, limit=96):
    return "".join(c for c in str(value or "") if c.isprintable())[:limit].strip()


def color(value):
    text = str(value or "").lstrip("#").upper()
    return text[:6] if re.fullmatch(r"[0-9A-F]{6}(?:[0-9A-F]{2})?", text) else ""


def material(value):
    return " ".join(clean(value, 40).upper().split())


def distance(left, right):
    a, b = color(left), color(right)
    if not a or not b:
        return 500
    return round(math.sqrt(sum((int(a[i : i + 2], 16) - int(b[i : i + 2], 16)) ** 2 for i in (0, 2, 4))))


def _tray(data, slot, empty=False):
    tag = clean(data.get("tag_uid") or data.get("tray_uuid"))
    rfid = bool(tag and tag.strip("0- "))
    remain = number(data.get("remain"))
    weight = number(data.get("tray_weight"))
    known = rfid and remain is not None and 0 <= remain <= 100
    return {
        "slot": slot,
        "type": material(data.get("tray_type")),
        "color": color(data.get("tray_color")),
        "remain": remain if known else None,
        "rfid": rfid,
        "grams": weight * remain / 100 if known and weight and weight > 0 else None,
        "present": not empty and bool(data.get("tray_type")),
        "filament_id": clean(data.get("tray_info_idx")),
        "setting_id": clean(data.get("setting_id")),
        "nozzle_temp_min": number(data.get("nozzle_temp_min")),
        "nozzle_temp_max": number(data.get("nozzle_temp_max")),
    }


def telemetry(report):
    """Keep only useful fields. Never retain a raw printer response."""
    p = report
    state = {
        "IDLE": "idle",
        "FINISH": "finished",
        "FAILED": "failed",
        "RUNNING": "printing",
        "PAUSE": "paused",
        "PREPARE": "preparing",
        "SLICING": "preparing",
        "INIT": "preparing",
    }.get(p.get("gcode_state"), "unknown")
    ams = p.get("ams") or {}
    slots = []
    try:
        exists = int(str(ams.get("tray_exist_bits")), 16)
    except ValueError:
        exists = None
    units = ams.get("ams") or []
    for unit in units:
        if str(unit.get("id", "0")) != "0":
            continue
        trays = {str(t.get("id", i)): t for i, t in enumerate(unit.get("tray") or [])}
        for index in range(4):
            slots.append(
                _tray(trays.get(str(index)) or {}, index, exists is not None and not exists & (1 << index))
            )
    ext = p.get("vt_tray") or p.get("virtual_slot") or {}
    if isinstance(ext, list):
        ext = next((v for v in ext if isinstance(v, dict)), {})
    slots.append(_tray(ext, -1))
    errors = []
    code = p.get("print_error")
    if code not in (None, 0, "", "0", "00000000", "0x00000000"):
        errors.append(f"打印错误 {int(code):08X}" if str(code).isdigit() else clean(code))
    for item in (p.get("hms") or [])[:12]:
        if isinstance(item, dict):
            attr, code = item.get("attr"), item.get("code")
            if type(attr) is int and type(code) is int:
                errors.append(f"HMS {attr:08X}{code:08X}")
            else:
                errors.append("HMS " + clean(code))
    lights = {v.get("node"): v.get("mode") for v in (p.get("lights_report") or []) if isinstance(v, dict)}
    wifi = clean(p.get("wifi_signal"))
    return {
        "state": state,
        "nozzle": number(p.get("nozzle_diameter")),
        "nozzle_type": clean(p.get("nozzle_type")),
        "progress": number(p.get("mc_percent")),
        "current_layer": number(p.get("layer_num")),
        "layers": number(p.get("total_layer_num")),
        "remaining": number(p.get("mc_remaining_time")),
        "nozzle_temp": number(p.get("nozzle_temper")),
        "nozzle_target": number(p.get("nozzle_target_temper")),
        "bed_temp": number(p.get("bed_temper")),
        "bed_target": number(p.get("bed_target_temper")),
        "speed": number(p.get("spd_mag")),
        "light": clean(lights.get("chamber_light")),
        "wifi": wifi,
        "ssid": clean(p.get("ssid")),
        "bssid": clean(p.get("bssid")),
        "channel": clean(p.get("channel")),
        "auto_switch": p.get("auto_switch_filament") if type(p.get("auto_switch_filament")) is bool else None,
        "task": clean(p.get("subtask_name"), 150),
        "file": clean(p.get("gcode_file"), 180),
        "job_id": clean(p.get("subtask_id")),
        "slots": slots,
        "errors": errors,
        "sdcard": p.get("sdcard") if type(p.get("sdcard")) is bool else None,
        "stage": p.get("stg_cur") if type(p.get("stg_cur")) is int else None,
    }


@dataclass(frozen=True)
class Match:
    errors: tuple
    notes: tuple
    ams: bool
    mapping: tuple
    cost: int

    @property
    def ok(self):
        return not self.errors

    def summary(self):
        if self.errors:
            return " · ".join(self.errors)
        where = (
            "外挂"
            if not self.ams
            else " / ".join(f"料 {i + 1} → A{slot + 1}" for i, slot in enumerate(self.mapping) if slot >= 0)
        )
        return " · ".join([where, *self.notes])


def match(plate, device, settings, *, require_clear=True, skip_reservation=False):
    settings = options(settings)
    errors, notes = [], []
    if device.get("origin") != "lan" or not device.get("fresh"):
        errors.append("需直连刷新")
    if not device.get("controllable"):
        errors.append("未授权控制")
    if device.get("state") not in END:
        errors.append(STATES.get(device.get("state"), "状态未知"))
    if device.get("state") == "failed":
        errors.append("先在设备复位故障")
    if device.get("manual_heat"):
        errors.append("存在手动加热或校准占用")
    if device.get("reserved") and not skip_reservation:
        errors.append("已占用或回执待核")
    if require_clear and not device.get("clear"):
        errors.append("需确认清盘")
    if device.get("sdcard") is False:
        errors.append("未检测到存储卡")
    if device.get("errors"):
        errors.append("请先核对设备报错")
    if plate.get("model") != device.get("model") or not plate.get("model"):
        errors.append("机型不匹配或未知")
    diameter = number(plate.get("nozzle"))
    installed = number(device.get("nozzle"))
    if not diameter or not installed or abs(diameter - installed) > 0.001:
        errors.append("喷嘴直径不符或未知")
    hf = "high" in str(plate.get("nozzle_type", "")).lower()
    if hf and not device.get("high_flow"):
        errors.append("切片需要高流量喷嘴")
    if device.get("high_flow") and not hf:
        notes.append("高流量喷嘴使用标准切片")
    if not plate.get("bed"):
        notes.append("切片未标明板材，需要现场核对")
    if device.get("bed") and plate.get("bed") and device["bed"] != plate["bed"]:
        errors.append("登记的打印板不符")
    filaments = plate.get("filaments") or []
    choices = []
    if (
        not 1 <= len(filaments) <= 4
        or any(
            not material(f.get("type")) or type(f.get("slot")) is not int or not 0 <= f["slot"] < 16
            for f in filaments
        )
        or len({f["slot"] for f in filaments}) != len(filaments)
    ):
        errors.append("耗材信息缺失或超出 AMS Lite 能力")
    else:
        pending = {str(f["slot"]) for f in filaments}
        if set(settings["mapping"]) - pending:
            errors.append("固定映射引用了未使用的耗材")
        for use_ams in (False, True):
            if (use_ams and settings["source"] == "external") or (
                not use_ams and (settings["source"] == "ams" or len(filaments) > 1)
            ):
                continue
            slots = [s for s in device.get("slots", []) if s.get("present") and (s["slot"] >= 0) == use_ams]
            for combo in itertools.permutations(slots, len(filaments)):
                dist, unknown = 0, False
                reasons = []
                mapping = [-1] * (max(f["slot"] for f in filaments) + 1)
                for f, s in zip(filaments, combo):
                    fixed = settings["mapping"].get(str(f["slot"]))
                    if material(s.get("type")) != material(f["type"]) or (
                        fixed is not None and fixed != s["slot"]
                    ):
                        break
                    need, available = number(f.get("grams")), number(s.get("grams"))
                    if available is not None and need is not None and available < need:
                        break
                    if available is None or need is None:
                        unknown = True
                    diff = distance(f.get("color"), s.get("color"))
                    dist += diff
                    if diff > 70:
                        reasons.append(f"料 {f['slot'] + 1} 颜色差异大或未知")
                    elif diff:
                        reasons.append(f"料 {f['slot'] + 1} 颜色相近")
                    mapping[f["slot"]] = s["slot"]
                else:
                    choices.append((dist, use_ams, tuple(mapping), reasons, unknown))
        if not choices:
            errors.append("耗材类型、余量或指定槽位不匹配")
    if not choices:
        return Match(tuple(errors), tuple(notes), False, (), 100000)
    # Prefer a feasible assignment to a smaller total distance with one unacceptable slot.
    valid = [choice for choice in choices if not any("差异大" in note for note in choice[3])]
    cost, ams, mapping, colors, unknown = min(choices if settings["allow_color"] else valid or choices)
    if any("差异大" in note for note in colors) and not settings["allow_color"]:
        errors.extend(colors)
    else:
        notes.extend(colors)
    if unknown:
        notes.append("请核对实物余量")
    return Match(tuple(errors), tuple(notes), ams, mapping if ams else (), cost)

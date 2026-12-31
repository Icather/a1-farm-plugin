"""Local orchestration. Explicit release of individual beds, one-shot commands, no blind retries."""

from __future__ import annotations

import concurrent.futures
from contextlib import contextmanager
import sqlite3
import hashlib
import threading
import time
from collections import defaultdict
from pathlib import Path

from .devices import AGE, Gateway, bind, identity, passive_status, safe_reason, saved_profiles, unbind
from .lan import build_control, build_start
from .library import Library
from .matching import ACTIVE, END, VALIDATION_HMS, camera_route, clean, match, telemetry
from .reports import Reports
from .store import Store, title, token


class Blocked(ValueError):
    pass


class Farm:
    def __init__(self, context, *, gateway=None, clock=time.time, wait=None):
        self.context, self.clock = context, clock
        self.root = Path(context.data_dir).resolve()
        self.store = Store(self.root, clock)
        self.library = Library(self.root / "library")
        self.reports = Reports(self.root, max_gap_seconds=150)
        self.gateway = gateway or Gateway(context)
        self.lock = threading.RLock()
        self.locks = defaultdict(threading.RLock)
        self.send_lock = threading.Lock()
        self.stop = threading.Event()
        self.wait = wait or self.stop.wait
        self.last_start = 0
        self.authorized = set()
        self.grants = defaultdict(int)
        self.snapshots, self.release, self.progress = {}, {}, {}
        self.versions = {}
        self.store.interrupted()
        self.report_pending = not self.store.flush(self.reports)

    def devices(self):
        profiles = saved_profiles(self.context)
        configs = self.store.configs()
        now = self.clock()
        running = self.store.active()
        manual = self.store.manual()
        out = []
        for key in sorted(set(profiles) | set(configs)):
            saved = configs.get(key, {})
            profile = profiles.get(key)
            if not profile and saved.get("bound") != "plugin":
                continue
            host = (profile or saved)["host"]
            device = {
                "id": key,
                "host": host,
                "model": "A1",
                "serial": "",
                "group": "未分组",
                "link": "wifi",
                "bed": "",
                "high_flow": False,
                "name": (profile or saved).get("name", "A1"),
                "bound": "host",
                **saved,
            }
            if profile:
                device.update(host=host, bound="host", profile=profile["path"])
            with self.lock:
                cached = self.snapshots.get(key)
                if cached and cached.get("address") == host:
                    data = dict(cached)
                elif profile:
                    data = passive_status(profile, now)
                else:
                    data = {"updated": 0, "state": "unknown", "origin": "history", "fresh": False}
                if data.get("origin") == "lan" and not 0 <= now - data["updated"] <= AGE:
                    data.update(state="unknown", fresh=False, reason="直连状态已过期")
                device.update(data)
                device["controllable"] = key in self.authorized
                device["grant"] = self.grants[key]
                version = self.versions.get(key)
                if version and version[0] == host:
                    device["firmware"] = version[1]
                device["reserved"] = running.get(key)
                device["manual_heat"] = key in manual
                device["clear"] = self._released(device)
                device["transfer"] = self.progress.get(key)
            out.append(device)
        return sorted(out, key=lambda d: (d["group"], d["name"], d["id"]))

    def get(self, key):
        for d in self.devices():
            if d["id"] == key:
                return d
        raise Blocked("设备不在当前本机库内")

    def register(self, host, serial, code, ca, name, group):
        name, group = title(name), title(group)
        if any(d["host"] == host or d["serial"] == serial for d in self.devices()):
            raise Blocked("该设备已登记，请使用原档案")
        data = bind(host, serial, code, ca)
        self.store.save_device(data["id"], {**data, "name": name, "group": group})
        return data["id"]

    def customize(self, key, **changes):
        allowed = {"name", "group", "link", "high_flow", "bed", "notes"}
        if not changes or set(changes) - allowed:
            raise Blocked("未知设备属性")
        with self.locks[key]:
            d = self.get(key)
            if d.get("reserved") and d["reserved"]["state"] == "uploading":
                raise Blocked("设备正在接收文件")
            if "link" in changes and changes["link"] not in ("wifi", "wired"):
                raise Blocked("网络类型无效")
            for k in ("name", "group"):
                if k in changes:
                    changes[k] = title(changes[k])
            config = {**self.store.configs().get(key, {}), **changes}
            self.store.save_device(key, config)
            with self.lock:
                self.release.pop(key, None)

    def replace_ca(self, key, path):
        with self.locks[key]:
            d = self.get(key)
            if d.get("bound") != "plugin" or d.get("reserved"):
                raise Blocked("仅未占用的独立配对设备可以在此更新证书")
            ca = Path(path).resolve(strict=True)
            if not ca.is_file() or ca.stat().st_size > 1048576:
                raise Blocked("请选择受信任的打印机 CA 证书")
            serial, _ = identity(d["host"], ca)
            if serial != d["serial"]:
                raise Blocked("证书与已配对设备不符")
            self.store.save_device(key, {**self.store.configs()[key], "ca": str(ca)})
            self.authorize([key], False)
            with self.lock:
                self.snapshots.pop(key, None)

    def remove_device(self, key):
        with self.locks[key]:
            d = self.get(key)
            if d["bound"] != "plugin":
                raise Blocked("主程序档案请在多机管理中维护")
            self.store.remove_device(key)
            self.authorize([key], False)
            unbind(d["serial"])

    def authorize(self, keys, enabled):
        for key in keys:
            if enabled:
                self.get(key)
            with self.lock:
                if enabled:
                    self.authorized.add(key)
                else:
                    self.authorized.discard(key)
                    self.grants[key] += 1
                    self.release.pop(key, None)
            self.store.log("本次开启控制" if enabled else "关闭控制", "", key)

    def missing_holds(self):
        known = {d["id"] for d in self.devices()}
        return {k: v for k, v in self.store.offline_holds().items() if k not in known}

    def resolve_missing(self, key, expected, *, confirmed=False):
        with self.locks[key]:
            if confirmed is not True or not expected or self.missing_holds().get(key) != expected:
                raise Blocked("仅可在现场核实停机后，解除已移除设备的占用")
            self.authorize([key], False)
            with self.lock:
                self.snapshots.pop(key, None)
            self.store.close_offline(key, expected)
            self.report_pending = not self.store.flush(self.reports)

    @staticmethod
    def _signature(d):
        return tuple(
            d.get(k) for k in ("serial", "host", "state", "task", "file", "job_id", "bed", "nozzle", "grant")
        )

    @classmethod
    def clear_signature(cls, d):
        run = d.get("reserved") or {}
        return cls._signature(d) + (run.get("id"), run.get("marker"), run.get("state"))

    def _released(self, d):
        ticket = self.release.get(d["id"])
        return bool(
            d.get("fresh")
            and d["state"] in ("idle", "finished")
            and ticket
            and ticket[1] == self._signature(d)
            and 0 <= self.clock() - ticket[0] < 600
        )

    def _save(self, device, client):
        start = time.monotonic()
        data = telemetry(client.status())
        data.update(
            updated=self.clock(),
            serial=client.serial,
            origin="lan",
            fresh=True,
            reason="",
            address=device["host"],
            latency=round((time.monotonic() - start) * 1000),
        )
        key = device["id"]
        with self.lock:
            previous = self.snapshots.get(key, {})
            data["drops"] = previous.get("drops", 0)
            self.snapshots[key] = data
            if not self._released({**device, **data}) or data["errors"]:
                self.release.pop(key, None)
        self.store.observe_heat(key, data)
        self._reconcile(key, data)
        self.report_pending = not self.store.flush(self.reports)
        return self.get(key)

    def refresh(self, key):
        with self.locks[key]:
            d = self.get(key)
            try:
                client = self.gateway.connect(d)
                return self._save(d, client)
            except sqlite3.Error:
                raise Blocked("设备状态库无法写入，请检查磁盘。") from None
            except Exception as exc:
                note = (
                    "请重选设备证书" if d.get("bound") == "plugin" and not d.get("ca") else safe_reason(exc)
                )
                with self.lock:
                    prev = self.snapshots.get(key, {})
                    self.release.pop(key, None)
                    self.snapshots[key] = {
                        "origin": "lan",
                        "updated": self.clock(),
                        "state": "offline",
                        "address": d["host"],
                        "fresh": False,
                        "reason": note,
                        "drops": prev.get("drops", 0) + int(bool(prev.get("fresh"))),
                    }
                if prev.get("reason") != note:
                    self.store.log("刷新失败", note, key)
                return self.get(key)

    def refresh_all(self, keys=None):
        keys = [d["id"] for d in self.devices()] if keys is None else list(dict.fromkeys(keys))
        if not keys:
            return []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(keys))) as pool:
            results = list(pool.map(self.refresh, keys))
        self.reports.sample(self.devices(), now=self.clock())
        return results

    def prepare_camera(self, key):
        """Worker step shared by the native device page and confirmed queue.camera."""
        d = self.get(key)
        if camera_route(d)["mode"] == "refresh":
            d = self.refresh(key)
        mode = camera_route(d)["mode"]
        if mode == "refresh":
            raise Blocked("无法核实设备状态，请检查配对和网络，使用 queue.refresh_devices 刷新此设备。")
        if mode == "unpaired":
            raise Blocked("请先在主程序中为此设备完成局域网配对。")
        if mode == "idle_stream":
            return mode, None
        return mode, self.picture(key, recorded_only=True)

    def open_idle_camera(self, key):
        # Revalidate after crossing the worker/UI boundary. The host checks the
        # unique binding and waits for fresh idle telemetry before connecting.
        if camera_route(self.get(key))["mode"] != "idle_stream":
            raise Blocked("设备状态已变化，请刷新后再查看相机。")
        open_stream = getattr(self.context, "open_idle_camera", None)
        if not callable(open_stream):
            raise Blocked("此主程序请用 devices.list 查找设备，再用 camera.status → camera.open 查看空闲串流。")
        return open_stream(key)

    def picture(self, key, *, recorded_only=False):
        d = self.get(key)
        if recorded_only and camera_route(d)["mode"] != "recorded_preview":
            raise Blocked("设备状态已变化，请刷新后再查看相机。")
        if d.get("profile") is not None:
            from a1risk import privacy

            privacy.guard(d["profile"])
            if (d["profile"] / "停止本盘跟拍").exists() or (d["profile"] / privacy.STOP).exists():
                raise Blocked("本机已停止这台设备的相机采集")
            local = self.context.preview(d["profile"])
            if local and local.get("jpeg"):
                return local
        if recorded_only:
            raise Blocked("当前任务还没有可用的本机跟拍帧，请稍后查看。")
        if not d["fresh"]:
            raise Blocked("需要先刷新设备状态")
        return self.gateway.picture(d)

    def firmware(self, keys):
        """A user-initiated, read-only inventory for selected paired devices."""
        keys = list(dict.fromkeys(keys))
        if not keys:
            raise Blocked("请先选择设备")

        def read(key):
            with self.locks[key]:
                d = self.get(key)
                try:
                    value = self.gateway.connect(d).firmware()
                except Exception as exc:
                    with self.lock:
                        self.versions.pop(key, None)
                    return d["name"], "", safe_reason(exc)
                with self.lock:
                    self.versions[key] = (d["host"], value)
                return d["name"], value, ""

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(keys))) as pool:
            return list(pool.map(read, keys))

    def _reconcile(self, key, data):
        run = self.store.active().get(key)
        if not run or run["state"] in ("uploading", "finished", "failed"):
            return
        state = data["state"]
        # A previous file may linger after another task has already replaced it.
        # A marker is the first complete word, never a substring of user text.
        task = data["task"].strip()
        file = data["file"].replace("\\", "/").rsplit("/", 1)[-1].strip()
        task_match = task == run["marker"] or task.startswith(run["marker"] + " ")
        file_match = file == run["remote"]
        # Some firmware reports the internal plate path in gcode_file instead.
        internal = False
        if task_match and file.endswith(".gcode"):
            plate = self.library.get(self.store.get(run["job"])["plate"])
            internal = file == f"plate_{plate['plate']}.gcode"
        matches = (task_match and (not file or file_match or internal)) or (not task and file_match)
        now = self.clock()
        changes = {}
        if state in ACTIVE:
            if not matches:
                if run["state"] != "unknown":
                    self.store.update_run(run["id"], state="unknown", note="正在运行其他任务，须现场核对")
                return
            changes = {"state": state, "seen": now}
            if (state == "printing" and (data.get("current_layer") or 0) >= 1) or (
                (data.get("bed_target") or 0) > 0
                and data.get("bed_temp") is not None
                and data["bed_temp"] >= data["bed_target"] - 1
            ):
                changes["heating"] = 0
        elif state in ("finished", "failed") and matches:
            changes = {"state": state, "ended": now, "heating": 0}
        elif state in END and (run["seen"] or task_match or file_match) and not matches:
            changes = {"state": "unknown", "note": "设备已结束，未收到对应任务结果，需人工核对"}
        if changes:
            if state == "failed" and data.get("errors"):
                changes["note"] = "、".join(data["errors"])
            self.store.update_run(run["id"], **changes)
            if changes["state"] != run["state"]:
                self.store.log("设备回报", changes["state"], key)

    def clear(self, key, *, confirmed=False, resolution=None, expected=None):
        if confirmed is not True:
            raise Blocked("请在现场取件并确认打印板清洁、就位")
        with self.locks[key]:
            d = self.refresh(key)
            if expected is not None and expected != self.clear_signature(d):
                raise Blocked("设备或任务状态已改变，请重新核对现场")
            if not d["fresh"] or d["state"] not in ("idle", "finished") or d.get("errors"):
                raise Blocked("需要直连确认设备空闲、无故障后才能清盘")
            run = d.get("reserved")
            if run:
                if run["state"] == "uploading":
                    raise Blocked("正在上传文件")
                if run["state"] == "finished":
                    outcome = "completed"
                elif run["state"] == "failed":
                    outcome = "failed"
                elif resolution in ("completed", "failed", "interrupted"):
                    outcome = resolution
                else:
                    raise Blocked("上一次接单结果未核实，需逐台确认实际结果")
                now = self.clock()
                self.store.update_run(
                    run["id"],
                    state=outcome,
                    heating=0,
                    open=0,
                    cleared=now,
                    ended=run["ended"] or now,
                    note="现场已确认清盘",
                )
                self.report_pending = not self.store.flush(self.reports)
            self.store.observe_heat(key, d, manual_clear=True)
            with self.lock:
                self.release[key] = (self.clock(), self._signature(d))
            self.store.log("已确认取件并清盘", "本次许可 10 分钟内有效", key)
            return self.get(key)

    def enqueue(self, plate_id, copies=1, targets=(), team="", settings=None, owner="本机", name=None, *, project_id=""):
        with self.store.lock:
            plate = self.library.get(plate_id)
            return self.store.add(plate, copies, targets, team, settings or {}, owner, name, project_id=project_id)

    def remove(self, plate_id):
        with self.store.lock:
            self.library.remove(plate_id, in_use=self.store.in_use(plate_id))

    @staticmethod
    def applies(job, d):
        return (not job["targets"] or d["id"] in job["targets"]) and (
            not job["team"] or d["group"] == job["team"]
        )

    def _eligible(self, job, d, plate=None, *, uploading=False):
        if not self.applies(job, d) or job["state"] != "queued":
            raise Blocked("设备不在任务范围内或已暂缓")
        plate = plate or self.library.get(job["plate"])
        check = match(plate, d, job["options"], skip_reservation=uploading)
        if not check.ok:
            raise Blocked(check.summary())
        return check

    def plan(self, keys=None, jobs=None):
        """Use queue priority first, then best color fit. A bed appears at most once."""
        limits = self.store.settings()
        active = self.store.active()
        left = limits["heating"] - len(self.store.heating())
        links = {
            k: limits[k] - sum(r["link"] == k and r["state"] == "uploading" for r in active.values())
            for k in ("wifi", "wired")
        }
        devices = {d["id"]: d for d in self.devices() if keys is None or d["id"] in keys}
        plan = []
        for j in self.store.jobs():
            if (jobs is not None and j["id"] not in jobs) or not j["remaining"] or j["state"] != "queued":
                continue
            choices = []
            plate = self.library.get(j["plate"])
            for key, d in devices.items():
                if not self.applies(j, d):
                    continue
                result = match(plate, d, j["options"])
                if result.ok:
                    choices.append((result.cost, key, result))
            count = j["remaining"]
            for _, key, result in sorted(choices):
                d = devices[key]
                if count <= 0 or left <= 0:
                    break
                if links[d["link"]] <= 0:
                    continue
                plan.append(self.offer(j, d, result))
                links[d["link"]] -= 1
                left -= 1
                count -= 1
                del devices[key]
        return plan

    def offer(self, job, device, check=None):
        check = check or self._eligible(job, device)
        return {
            "job": job["id"],
            "project": job.get("project", ""),
            "project_id": job.get("project_id", ""),
            "device": device["id"],
            "name": job["name"],
            "printer": device["name"],
            "serial": device["serial"],
            "plate": job["plate"],
            "match": check.summary(),
            "mapping": check.mapping,
            "settings": job["options"],
            "release": self.release.get(device["id"]),
            "spools": self._spools(device),
        }

    @staticmethod
    def _spools(d):
        return tuple((s["slot"], s["present"], s["type"], s["color"]) for s in d.get("slots", []))

    def _validate_offer(self, job, device, plate, offer, *, uploading=False):
        check = self._eligible(job, device, plate, uploading=uploading)
        if self.offer(job, device, check) != offer:
            raise Blocked("设备、选料或任务已变化，本次未派发")
        if self.stop.is_set():
            raise Blocked("插件正在退出")
        return check

    def _report_start(self, run, job, d, plate):
        return {
            "device": d["id"],
            "name": d["name"],
            "serial": d.get("serial", ""),
            "model": d["model"],
            "group": d["group"],
            "job": job["name"],
            "state": "uploading",
            "start": self.clock(),
            "material": sorted({f["type"] for f in plate["filaments"]}),
            "grams": plate["grams"],
            "bed_leveling": job["options"]["bed_leveling"],
            "flow_cali": job["options"]["flow_cali"],
        }

    def dispatch_jobs(self, job_ids):
        """Allocate this selection once, then send it on the same worker."""
        if not job_ids:
            return []
        offers = self.plan(jobs=set(job_ids))
        return self.dispatch_batch(offers) if offers else []

    def print_once(self, plate_id, device_id, settings=None):
        """A one-off request never becomes an unattended future queue item."""
        key = self.enqueue(plate_id, targets=[device_id], settings=settings)
        try:
            return self.dispatch_jobs([key])
        finally:
            # Rejected requests return their reservation. Never cancel a sent or uncertain run.
            if self.store.get(key)["remaining"]:
                self.store.edit(key, state="cancelled")

    def dispatch(self, offer):
        key = offer["device"]
        with self.locks[key]:
            job = self.store.get(offer["job"])
            plate = self.library.get(job["plate"])
            d = self.get(key)
            self._validate_offer(job, d, plate, offer)
            run = token()
            marker, remote = "A1-" + run[:12], "plate_" + run[:20] + ".gcode.3mf"
            self.store.reserve(job, d, run, marker, remote, report=self._report_start(run, job, d, plate))
            sent = False
            phase, code = "validation", None
            try:
                self.report_pending = not self.store.flush(self.reports)
                path = self.library.verify(plate["id"])
                with path.open("rb") as fp:
                    digest = hashlib.file_digest(fp, "md5").hexdigest()
                client = self.gateway.connect(d)
                current = self._save(d, client)
                check = self._validate_offer(job, current, plate, offer, uploading=True)
                flags = {k: job["options"][k] for k in ("bed_leveling", "flow_cali", "timelapse")}
                flags.update(
                    use_ams=check.ams,
                    ams_mapping=list(check.mapping),
                    md5=digest,
                    name=(marker + " " + clean(job["name"], 82)).strip(),
                )
                build_start(remote, plate["plate"], flags)

                def progress(done, total):
                    if self.stop.is_set():
                        raise Blocked("已停止此次传输")
                    with self.lock:
                        self.progress[key] = (done, total)

                phase = "upload"
                result = client.upload(path, remote, progress=progress)
                if result != remote:
                    raise Blocked("设备返回的文件名与本次上传不一致")
                self.library.verify(plate["id"])

                phase = "precheck"
                # Upload in parallel. Serialize final status and MQTT handshake through publication.
                @contextmanager
                def commit():
                    nonlocal sent
                    with self.lock:
                        if (
                            key not in self.authorized
                            or self.stop.is_set()
                            or not self._released(current)
                            or self.grants[key] != current["grant"]
                        ):
                            raise Blocked("本次授权或清盘许可已失效")
                        self.store.prepare_send(run, job)
                        self.release.pop(key, None)
                        sent = True
                        try:
                            yield
                        finally:
                            self.last_start = self.clock()

                with self.send_lock:
                    gap = self.last_start + self.store.settings()["stagger"] - self.clock()
                    if self.last_start and gap > 0 and self.wait(gap):
                        raise Blocked("错峰等待已取消")
                    current = self._save(d, client)
                    self._validate_offer(job, current, plate, offer, uploading=True)
                    client.publish_guard = commit
                    phase = "publish"
                    reply = client.start(remote, plate["plate"], flags)
                    if not sent and reply.get("status") != "rejected":
                        raise Blocked("设备通道未能核实派单许可")
                state = reply.get("status")
                if state not in ("accepted", "rejected", "unknown"):
                    state = "unknown"
                detail = clean(reply.get("message"), 180)
                if sent and state != "unknown":
                    phase = "reply"
                if state == "rejected" and sent:
                    # One read only. Never repeat the publish or free an occupied bed on a conflicting reply.
                    code = reply.get("error_code")
                    if type(code) is int and 0 < abs(code) <= 0xffffffff:
                        detail += f" 错误码 {code}"
                    try:
                        after = self._save(d, client)
                    except Exception:
                        after = None
                    if after and after["state"] in ACTIVE:
                        state = "unknown"
                        detail = "收到拒绝回执，但设备正在运行。核实原任务，禁止重发。"
                    elif after and VALIDATION_HMS in after.get("errors", ()):
                        detail = f"{VALIDATION_HMS} 命令校验失败。请核实设备上没有同一任务后，通过官方 Studio 发送。"
            except Exception as exc:
                state = "unknown" if sent else "rejected"
                detail = clean(str(exc)) if isinstance(exc, Blocked) else safe_reason(exc)
                if sent:
                    detail = "请求已发出，未核实接单结果。禁止重发，请核对现场"
            finally:
                with self.lock:
                    self.progress.pop(key, None)
            if state == "rejected":
                self.store.fail_before_start(run, detail)
            else:
                self.store.update_run(run, state=state, note=detail)
                self.store.log("请求打印 · " + marker, detail, key)
            self.report_pending = not self.store.flush(self.reports)
            result = {"device": key, "name": d["name"], "run": run, "status": state, "message": detail,
                      "phase": phase}
            if type(code) is int and 0 < abs(code) <= 0xffffffff:
                result["error_code"] = code
            return result

    def dispatch_batch(self, offers):
        if not offers:
            return []
        if len({o["device"] for o in offers}) != len(offers):
            raise Blocked("同一台设备只能在本批出现一次")

        def send(o):
            try:
                return self.dispatch(o)
            except ValueError as exc:
                return {
                    "device": o["device"],
                    "name": o["printer"],
                    "status": "rejected",
                    "message": clean(exc, 140),
                }
            except Exception:
                return {
                    "device": o["device"],
                    "name": o["printer"],
                    "status": "unknown",
                    "message": "请查看派单记录并核对现场，勿重发",
                }

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(offers), 12)) as pool:
            return list(pool.map(send, offers))

    def control(self, key, action, params, *, confirmed=False, expected=None):
        """Never infer permission from a prior command or an old observation."""
        if confirmed is not True:
            raise Blocked("请确认本次设备操作")
        build_control(action, params)
        with self.locks[key]:
            d = self.get(key)
            if not d["controllable"] or not d["fresh"] or self.stop.is_set():
                raise Blocked("没有本次控制授权或状态已过期")
            signature = self._signature(d) if expected is None else expected
            client = self.gateway.connect(d)
            current = self._save(d, client)
            if signature != self._signature(current) or not current["controllable"]:
                raise Blocked("设备或运行任务已改变，请重新确认")
            state = current["state"]
            allowed = {
                "pause": {"printing", "preparing"},
                "resume": {"paused"},
                "stop": ACTIVE,
                "speed": {"printing"},
                "unload": {"idle", "finished"},
                "filament": {"idle", "finished"},
                "filament_set": {"idle", "finished"},
                "calibrate": {"idle", "finished"},
                "light": ACTIVE | END,
                "bed_temp": {"printing", "paused", "idle", "finished"},
                "nozzle_temp": {"printing", "paused", "idle", "finished"},
                "ams_auto_switch": {"idle", "finished", "printing", "paused"},
            }
            if state not in allowed.get(action, set()):
                raise Blocked("当前状态不支持该操作")
            if action not in ("stop", "pause", "light") and current.get("errors"):
                raise Blocked("设备有异常，请先在现场核查")
            if action in ("filament_set", "filament", "calibrate", "unload"):
                if current.get("reserved"):
                    raise Blocked("需要先核对在途任务并清盘")
                if action == "calibrate" and not current["clear"]:
                    raise Blocked("开始机器校准前需要先确认清盘")
                if action == "filament_set":
                    slot = params["slot"]
                    slot = -1 if slot is None else slot
                    tray = next((s for s in current["slots"] if s["slot"] == slot), None)
                    if not tray or tray["rfid"] or (slot >= 0 and not tray["present"]):
                        raise Blocked("跳过 RFID、空槽或不可用槽位")
            heating = action in ("calibrate", "unload", "filament") or (
                action in ("bed_temp", "nozzle_temp") and params["temp"] > 0
            )
            sent = False
            previous = None

            @contextmanager
            def commit():
                nonlocal previous, sent
                with self.lock:
                    if (
                        self.stop.is_set()
                        or key not in self.authorized
                        or self.grants[key] != current["grant"]
                    ):
                        raise Blocked("本次控制授权已撤销")
                    if action == "calibrate" and not self._released(current):
                        raise Blocked("清盘许可已失效，请重新核实")
                    if heating:
                        previous = self.store.hold_heat(key, action, params.get("temp", 0))
                    if action not in ("light", "speed", "pause", "resume"):
                        self.release.pop(key, None)
                    sent = True
                    try:
                        yield
                    finally:
                        if heating:
                            self.last_start = self.clock()

            self.store.log("提交单次操作", action, key)
            client.publish_guard = commit
            try:
                if heating:
                    with self.send_lock:
                        gap = self.last_start + self.store.settings()["stagger"] - self.clock()
                        if self.last_start and gap > 0 and self.wait(gap):
                            raise Blocked("错峰等待已取消")
                        if self._signature(self._save(current, client)) != signature:
                            raise Blocked("等待期间设备运行状态变化，请重新核对")
                        outcome = client.control(action, params)
                else:
                    outcome = client.control(action, params)
            except ValueError as exc:
                if not sent:
                    raise Blocked(str(exc)) from None
                outcome = {"status": "unknown", "message": "设备回执待核对"}
            except Exception:
                outcome = {"status": "unknown", "message": "未收到回执，请先查看设备状态"}
            if heating and sent and outcome["status"] == "rejected":
                self.store.undo_heat(key, action, previous)
            if (
                sent
                and action in ("bed_temp", "nozzle_temp")
                and params["temp"] == 0
                and outcome["status"] == "accepted"
            ):
                self.store.mark_cooling(key, action)
            self.store.log(action, outcome["status"] + "  " + clean(outcome.get("message")), key)
            return {**outcome, "device": key, "name": current["name"]}

    def batch_control(self, devices, action, params, *, confirmed=False):
        if not confirmed or not devices:
            raise Blocked("没有选择设备或未确认")
        if len({d["id"] for d in devices}) != len(devices):
            raise Blocked("同一设备不能重复操作")
        limits = self.store.settings()

        def perform(d):
            try:
                return self.control(d["id"], action, params, confirmed=True, expected=self._signature(d))
            except Blocked as e:
                note = str(e)
            except Exception as e:
                note = safe_reason(e)
            return {"device": d["id"], "name": d["name"], "status": "rejected", "message": note}

        if action in ("bed_temp", "nozzle_temp", "calibrate", "unload", "filament") and (
            action not in ("bed_temp", "nozzle_temp") or params.get("temp", 0) > 0
        ):
            # A blanket heater command must never sidestep the fleet power limit.
            occupied = self.store.heating()
            if len(occupied | {d["id"] for d in devices}) > limits["heating"]:
                raise Blocked("所选设备和在预热设备合计超过加热上限，请分批执行")
            results = []
            for d in devices:
                if self.stop.is_set():
                    break
                results.append(perform(d))
            return results
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(devices))) as pool:
            return list(pool.map(perform, devices))

    def submit(self, user, plate_id, copies, group):
        """A remote application is never directly runnable."""
        if group and group not in {d["group"] for d in self.devices()}:
            raise Blocked("分组不存在")
        if type(copies) is not int or not 1 <= copies <= 100:
            raise Blocked("申请数量需为 1 至 100")
        with self.store.lock:
            if sum(j["owner"] == user and j["remaining"] > 0 for j in self.store.jobs()) >= 20:
                raise Blocked("未结束申请已达上限")
            return self.store.add(self.library.get(plate_id), copies, [], group, {}, owner=user, hold=True)

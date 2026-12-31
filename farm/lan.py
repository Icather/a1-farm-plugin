"""One-shot MQTT and FTPS operations for a paired Bambu Lab A1."""

from __future__ import annotations

import ftplib
import hashlib
import json
import os
import re
import secrets
import socket
import ssl
import stat
import time
import uuid
from contextlib import nullcontext
from pathlib import Path


class LanError(RuntimeError):
    """An operation could not be completed."""


class LanAuthorizationError(LanError):
    """The pairing or device authorization could not be verified."""


_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")
_BLOCK_SIZE = 128 * 1024
_IDLE_STATES = {"IDLE", "FINISH", "FAILED"}


def _remote_name(remote: str) -> str:
    if not isinstance(remote, str) or not _FILENAME.fullmatch(remote) or remote.endswith("."):
        raise ValueError("远端文件名只允许字母、数字、点、下划线和短横线，且不能含目录")
    return remote


def _keys(values: dict, *keys: str) -> None:
    if not isinstance(values, dict) or values.keys() != set(keys):
        raise ValueError("参数必须包含且只包含 " + ", ".join(keys or ("无",)))


def _integer(value: int, minimum: int, maximum: int, key: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{key} 必须是 {minimum} 到 {maximum} 的整数")
    return value


def _boolean(value: bool, key: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{key} 必须是布尔值")
    return value


def _pattern(value: str, pattern: str, key: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"{key} 格式无效")
    return value


def build_start(remote: str, plate: int, options: dict) -> dict:
    """Construct an A1 project_file request. Lan adds the wire sequence ID."""
    remote = _remote_name(remote)
    if not remote.lower().endswith(".3mf"):
        raise ValueError("A1 启动文件必须是已切片的 3MF")
    _integer(plate, 1, 2**31 - 1, "plate")
    _keys(options, "bed_leveling", "flow_cali", "timelapse", "use_ams", "ams_mapping", "name", "md5")
    flags = {
        key: _boolean(options[key], key) for key in ("bed_leveling", "flow_cali", "timelapse", "use_ams")
    }
    name = options["name"]
    if not isinstance(name, str) or not name.strip() or len(name) > 120 or not name.isprintable():
        raise ValueError("任务名称必须为 1 到 120 个可显示字符")
    md5 = _pattern(options["md5"], r"[A-Fa-f0-9]{32}", "md5").lower()
    mapping = options["ams_mapping"]
    if not isinstance(mapping, list) or len(mapping) > 16:
        raise ValueError("ams_mapping 必须为至多 16 个槽位值的列表")
    slots = [_integer(slot, -1, 3, "ams_mapping 槽位") for slot in mapping]
    if flags["use_ams"] != any(slot >= 0 for slot in slots):
        raise ValueError("启用 AMS Lite 时需要至少一个实体槽，关闭时仅允许空列表或 -1")
    return {
        "print": {
            "command": "project_file",
            "param": f"Metadata/plate_{plate}.gcode",
            "url": f"file:///sdcard/{remote}",
            "subtask_name": name,
            "subtask_id": "0",
            "md5": md5,
            "ams_mapping": slots,
            **flags,
        }
    }


def _filament_settings(params: dict) -> dict:
    _keys(
        params, "slot", "material", "color", "filament_id", "setting_id", "nozzle_temp_min", "nozzle_temp_max"
    )
    external = params["slot"] is None
    slot = 0 if external else _integer(params["slot"], 0, 3, "slot")
    material = _pattern(params["material"], r"[A-Za-z0-9][A-Za-z0-9 +/_-]{0,29}", "material")
    color = _pattern(params["color"], r"(?:[A-Fa-f0-9]{6}|[A-Fa-f0-9]{8})", "color").upper()
    low = _integer(params["nozzle_temp_min"], 0, 300, "nozzle_temp_min")
    high = _integer(params["nozzle_temp_max"], low, 300, "nozzle_temp_max")
    return {
        "print": {
            "command": "ams_filament_setting",
            "ams_id": 255 if external else 0,
            "slot_id": slot,
            "tray_id": 254 if external else slot,
            "tray_info_idx": _pattern(params["filament_id"], r"[A-Za-z0-9_-]{1,80}", "filament_id"),
            "setting_id": _pattern(params["setting_id"], r"[A-Za-z0-9_-]{0,80}", "setting_id"),
            "tray_color": color + "FF" if len(color) == 6 else color,
            "tray_type": material,
            "nozzle_temp_min": low,
            "nozzle_temp_max": high,
        }
    }


def build_control(action: str, params: dict) -> dict:
    """Validate an allowlisted action and construct its A1 request."""
    if action in ("pause", "resume", "stop"):
        _keys(params)
        return {"print": {"command": action, "param": ""}}
    if action == "light":
        _keys(params, "on")
        return {
            "system": {
                "command": "ledctrl",
                "led_node": "chamber_light",
                "led_mode": "on" if _boolean(params["on"], "on") else "off",
                "led_on_time": 500,
                "led_off_time": 500,
                "loop_times": 1,
                "interval_time": 1000,
            }
        }
    if action == "speed":
        _keys(params, "level")
        return {"print": {"command": "print_speed", "param": str(_integer(params["level"], 1, 4, "level"))}}
    if action in ("bed_temp", "nozzle_temp"):
        _keys(params, "temp")
        is_bed = action == "bed_temp"
        temp = _integer(params["temp"], 0, 100 if is_bed else 300, "temp")
        return {"print": {"command": "gcode_line", "param": f"{'M140' if is_bed else 'M104'} S{temp}\n"}}
    if action == "unload":
        _keys(params)
        # Lan replaces the external-spool default with the source in the fresh device report.
        return {
            "print": {
                "command": "ams_change_filament",
                "ams_id": 255,
                "slot_id": 255,
                "target": 255,
                "curr_temp": 210,
                "tar_temp": 210,
            }
        }
    if action == "filament":
        _keys(params, "slot")
        slot = _integer(params["slot"], 0, 3, "slot")
        return {
            "print": {
                "command": "ams_change_filament",
                "ams_id": 0,
                "slot_id": slot,
                "target": slot,
                "curr_temp": -1,
                "tar_temp": -1,
            }
        }
    if action == "filament_set":
        return _filament_settings(params)
    if action == "ams_auto_switch":
        _keys(params, "enabled")
        return {
            "print": {
                "command": "print_option",
                "auto_switch_filament": _boolean(params["enabled"], "enabled"),
            }
        }
    if action == "calibrate":
        _keys(params, "bed_leveling", "vibration", "motor_noise")
        flags = [_boolean(params[key], key) for key in ("bed_leveling", "vibration", "motor_noise")]
        option = sum(flag << bit for bit, flag in enumerate(flags, start=1))
        if not option:
            raise ValueError("请至少选择一项校准")
        return {"print": {"command": "calibration", "option": option}}
    raise ValueError("打印机操作未列入支持清单")


def _validate_context(context: ssl.SSLContext, serial: str) -> None:
    if not isinstance(context, ssl.SSLContext) or context.verify_mode != ssl.CERT_REQUIRED:
        raise LanAuthorizationError("需要启用证书链验证的设备配对")
    if context.check_hostname:
        return

    # Paho uses the verified context as configured. The A1 suite's socket checks the
    # authenticated certificate CN against the paired serial during both handshakes.
    try:
        from a1risk.local_printer import PrinterSocket, PrinterTLS
    except ImportError:
        PrinterSocket = PrinterTLS = None
    if (
        type(context) is not PrinterTLS
        or context.sslsocket_class is not PrinterSocket
        or getattr(context, "serial", None) != serial
    ):
        raise LanAuthorizationError("需要对当前打印机完成证书身份配对")


def _result(status: str, message: str) -> dict:
    return {"status": status, "message": message}


def _reply_result(report: dict) -> dict | None:
    raw = report.get("result")
    normalized = raw.lower() if isinstance(raw, str) else None
    code = report.get("err_code")
    if isinstance(code, str) and re.fullmatch(r"-?[0-9]{1,12}", code):
        code = int(code)
    if type(code) is int and code != 0:
        reply = _result("rejected", "打印机返回命令错误。请核对设备状态和局域网控制授权。")
        if abs(code) <= 0xffffffff:
            reply["error_code"] = code
        return reply
    if normalized in {"fail", "failed", "error", "rejected", "denied"}:
        return _result("rejected", "打印机回复拒绝执行。请核对设备状态和局域网控制授权。")
    if normalized == "success":
        return _result("accepted", "打印机已确认接收指令")
    return None


def _snapshot(report: dict) -> bool:
    msg = report.get("msg")
    if "msg" in report and not (type(msg) is int and msg == 0):
        return False
    return (
        report.get("command") == "push_status"
        and isinstance(report.get("gcode_state"), str)
        and bool(report["gcode_state"])
        and all(
            type(report.get(key)) in (int, float) and -100 <= report[key] <= 400
            for key in ("bed_temper", "nozzle_temper")
        )
    )


def _hex_flags(value) -> int:
    if isinstance(value, str) and re.fullmatch(r"(?:0[xX])?[0-9A-Fa-f]{1,16}", value):
        return int(value, 16)
    if type(value) is int and 0 <= value <= 2**64 - 1:
        return value
    return 0


def _items(value) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _tray_temp(tray: dict) -> int:
    minimum, maximum = (str(tray.get(key)) for key in ("nozzle_temp_min", "nozzle_temp_max"))
    if re.fullmatch(r"[0-9]{1,3}", minimum) and re.fullmatch(r"[0-9]{1,3}", maximum):
        low, high = int(minimum), int(maximum)
        if 0 < low <= high <= 300:
            return (low + high) // 2
    return -1


class _Storage(ftplib.FTP_TLS):
    """Implicit FTPS, with protected data sockets bound to the control peer."""

    def __init__(self, context: ssl.SSLContext, timeout: float):
        super().__init__(context=context, timeout=timeout, encoding="utf-8")

    def open(self, host: str, code: str) -> None:
        self.host = host
        raw = socket.create_connection((host, 990), self.timeout)
        try:
            self.sock = self.context.wrap_socket(raw, server_hostname=host)
        except BaseException:
            raw.close()
            raise
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        ftplib.FTP.login(self, "bblp", code)
        self.prot_p()
        self.cwd("/")

    def makepasv(self) -> tuple[str, int]:
        # A PASV reply supplies a port. The authenticated control peer supplies the IP.
        peer = self.sock.getpeername()
        if self.af == socket.AF_INET:
            _, port = ftplib.parse227(self.sendcmd("PASV"))
        else:
            _, port = ftplib.parse229(self.sendcmd("EPSV"), peer)
        if not 1 <= port <= 65535:
            raise ftplib.error_proto("无效的 FTPS 数据端口")
        host = peer[0]
        if len(peer) == 4 and peer[3] and "%" not in host:
            host = f"{host}%{peer[3]}"
        return host, port

    def ntransfercmd(self, cmd: str, rest=None):
        if not self.passiveserver or not self._prot_p:
            raise LanAuthorizationError("FTPS 数据通道需要被动模式和 TLS 保护")
        session = self.sock.session
        if session is None:
            raise LanAuthorizationError("FTPS 控制通道未提供可复用的 TLS 会话")
        raw, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        try:
            wrapped = self.context.wrap_socket(raw, server_hostname=self.host, session=session)
        except BaseException:
            raw.close()
            raise
        if not wrapped.session_reused:
            wrapped.close()
            raise LanAuthorizationError("FTPS 数据连接未复用已校验的控制会话")
        return wrapped, size

    def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        """A1 may wait for TCP close before acknowledging the TLS data shutdown."""
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while block := fp.read(blocksize):
                conn.sendall(block)
                if callback is not None:
                    callback(block)
            # Only the reciprocal close notification can be delayed. Never retry
            # writes. Require the FTP completion reply and both full readbacks.
            conn.settimeout(min(1.0, self.timeout))
            try:
                conn.unwrap().close()
            except TimeoutError:
                pass
        reply = self.voidresp()
        if reply[:3] not in ("226", "250"):
            raise ftplib.error_reply(reply[:3])
        return reply

    def contains(self, name: str) -> bool:
        lines: list[str] = []
        self.retrlines("LIST", lines.append)
        for line in lines:
            if not line or line.startswith("total "):
                continue
            columns = line.split(maxsplit=8)
            if len(columns) != 9 or columns[0][0] not in "-d":
                raise LanError("设备目录格式无法确认")
            if columns[8].casefold() == name.casefold():
                if columns[0][0] != "-" or columns[8] != name:
                    raise LanError("远端存在目录或大小写不同的同名文件")
                return True
        return False

    def verify(self, name: str, size: int, digest: bytes) -> None:
        checksum = hashlib.sha256()
        amount = 0

        def consume(block: bytes) -> None:
            nonlocal amount
            amount += len(block)
            if amount > size:
                raise LanError("远端文件超过本地文件长度")
            checksum.update(block)

        self.retrbinary("RETR " + name, consume, blocksize=_BLOCK_SIZE)
        if amount != size or checksum.digest() != digest:
            raise LanError("远端文件长度或 SHA-256 与本地不符")


class Lan:
    """A paired target. Every call opens and then closes its own connection."""

    def __init__(self, host: str, serial: str, code: str, context: ssl.SSLContext, *, timeout: float = 12):
        _pattern(host, r"[A-Za-z0-9_.:%-]{1,253}", "局域网地址")
        if not isinstance(serial, str) or not re.fullmatch(r"039[A-Z0-9]{12}", serial):
            raise LanAuthorizationError("仅支持已配对的 A1 设备")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", code):
            raise LanAuthorizationError("缺少有效的局域网访问码，请先配对")
        if type(timeout) not in (int, float) or not 0 < timeout < float("inf"):
            raise ValueError("连接超时必须为正数")
        _validate_context(context, serial)
        self.host = host
        self.serial = serial
        self._code = code
        self._context = context
        self.timeout = timeout
        self.publish_guard = nullcontext

    def _exchange(self, request: dict | None) -> dict:
        version = request == {"info": {"command": "get_version"}}
        try:
            _validate_context(self._context, self.serial)
            import paho.mqtt.client as mqtt
        except LanAuthorizationError as error:
            if request is None or version:
                raise
            return _result("rejected", str(error))
        except ImportError:
            if request is None or version:
                raise LanError("缺少 paho-mqtt 2.x") from None
            return _result("rejected", "缺少 paho-mqtt 2.x，指令没有发送")

        wanted_topic = f"device/{self.serial}/report"
        request_topic = f"device/{self.serial}/request"
        # Fresh ID outside Studio's 20000–29999 range, within a signed 32-bit integer.
        sequence = str(30000 + secrets.randbelow(2**31 - 30000))
        snapshot = request is None
        request = (
            request
            if request is not None
            else {"pushing": {"command": "pushall", "version": 1, "push_target": 1}}
        )
        scope, original = next(iter(request.items()))
        outgoing = {scope: {**original, "sequence_id": sequence}}
        wire = json.dumps(outgoing, ensure_ascii=True, separators=(",", ":"))
        response = None
        failure = None
        attempted = False
        subscription = None

        def connected(client, _data, _flags, reason, _props):
            nonlocal failure, subscription
            if reason.is_failure:
                failure = LanAuthorizationError("打印机拒绝 MQTTs 登录，请核对局域网授权和访问码")
                return
            code, subscription = client.subscribe(wanted_topic, qos=0)
            if code != mqtt.MQTT_ERR_SUCCESS:
                failure = LanError("无法订阅打印机状态")

        def subscribed(client, _data, mid, reasons, _props):
            nonlocal attempted, failure
            if attempted or failure is not None or mid != subscription:
                return
            if not reasons or any(reason.is_failure for reason in reasons):
                failure = LanAuthorizationError("打印机拒绝状态订阅，请核对局域网授权")
                return
            # One application send. QoS 0 and a one-shot connection avoid protocol retries.
            # Hold a very short turnstile only across this publication, never across the reply wait.
            with nullcontext() if snapshot or version else self.publish_guard():
                attempted = True
                info = client.publish(request_topic, wire, qos=0, retain=False)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                failure = LanError("指令发送结果无法确认")

        def received(_client, _data, message):
            nonlocal response
            if (
                response is not None
                or not attempted
                or message.topic != wanted_topic
                or message.retain
                or message.dup
            ):
                return
            if len(message.payload) > 1024 * 1024:
                return
            try:
                root = json.loads(message.payload)
            except (ValueError, UnicodeError, RecursionError):
                return
            if not isinstance(root, dict):
                return
            report = root.get("print" if snapshot else scope)
            if not isinstance(report, dict):
                return
            if snapshot:
                if _snapshot(report):
                    response = report
            elif report.get("command") == original["command"] and str(report.get("sequence_id")) == sequence:
                response = report if version else _reply_result(report)

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            protocol=mqtt.MQTTv311,
            clean_session=True,
            reconnect_on_failure=False,
        )
        client.connect_timeout = self.timeout
        client.tls_set_context(self._context)
        client.username_pw_set("bblp", self._code)
        client.on_connect = connected
        client.on_subscribe = subscribed
        client.on_message = received
        deadline = time.monotonic() + self.timeout
        try:
            if client.connect(self.host, 8883, keepalive=30) != mqtt.MQTT_ERR_SUCCESS:
                failure = LanError("无法建立打印机 MQTTs 会话")
            while failure is None and response is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if client.loop(timeout=min(1, remaining)) != mqtt.MQTT_ERR_SUCCESS and failure is None:
                    failure = LanError("打印机 MQTTs 会话中断")
        except ssl.SSLCertVerificationError:
            failure = LanAuthorizationError("打印机证书校验未通过，请重新核对配对")
        except (OSError, RuntimeError):
            failure = LanError("无法完成打印机 MQTTs 会话")
        finally:
            try:
                client.disconnect()
            except OSError:
                pass
            client.on_connect = client.on_subscribe = client.on_message = None
        if response is not None:
            return response
        if snapshot:
            raise failure or LanError("等待打印机的新鲜全量状态超时")
        if version:
            raise failure or LanError("未收到相符的版本信息")
        if not attempted:
            return _result("rejected", str(failure or LanError("建立会话超时，指令没有发送")))
        return _result("unknown", "未收到对应的设备回执。请先查看打印机实际状态。")

    def status(self) -> dict:
        return self._exchange(None)

    def firmware(self) -> str:
        """Read the controller version. Do not retain unrelated fields or query updates."""
        data = self._exchange({"info": {"command": "get_version"}})
        modules = data.get("module")
        if not isinstance(modules, list) or len(modules) > 256:
            raise LanError("未上报固件信息")
        for name in ("ota", "rv1126", "esp32"):
            for item in modules:
                if not isinstance(item, dict) or item.get("name") != name:
                    continue
                version = item.get("sw_ver")
                if isinstance(version, str) and re.fullmatch(r"[A-Za-z0-9_.+-]{1,48}", version):
                    return version if name == "ota" else f"{name} {version}"
        raise LanError("未上报主控固件版本")

    def control(self, action: str, params: dict) -> dict:
        request = build_control(action, params)
        if action in {"calibrate", "unload", "filament", "filament_set", "ams_auto_switch", "bed_temp"}:
            try:
                report = self.status()
            except LanError as error:
                return _result("rejected", str(error))
            if (
                action in {"calibrate", "unload", "filament"}
                and report["gcode_state"].upper() not in _IDLE_STATES
            ):
                return _result("rejected", "请先等待打印机进入空闲状态")
            if action == "bed_temp":
                limit = report.get("bed_temperature_limit")
                if type(limit) is int and limit > 0 and params["temp"] > limit:
                    return _result("rejected", "温度超过打印机报告的热床温度上限")
                if _hex_flags(report.get("fun")) & (1 << 39):
                    request = {"print": {"command": "set_bed_temp", "temp": params["temp"]}}
            ams = report.get("ams") if isinstance(report.get("ams"), dict) else {}
            lite = next((unit for unit in _items(ams.get("ams")) if str(unit.get("id")) == "0"), None)
            current = str(ams.get("tray_now"))
            needs_lite = action in {"filament", "ams_auto_switch"} or (
                action == "filament_set" and params["slot"] is not None
            )
            if needs_lite and lite is None:
                return _result("rejected", "打印机状态未确认已连接 AMS Lite")
            if action == "unload":
                if current in {"0", "1", "2", "3"} and lite is not None:
                    request["print"]["ams_id"] = 0
                elif current != "254" and (lite is not None or report.get("hw_switch_state") != 1):
                    return _result("rejected", "状态未确认当前有已加载的 AMS Lite 或外挂耗材")
            if action == "filament":
                slot = params["slot"]
                if not _hex_flags(ams.get("tray_exist_bits")) & (1 << slot):
                    return _result("rejected", "打印机状态未确认目标槽内有耗材")
                trays = {str(tray.get("id")): tray for tray in _items(lite.get("tray"))}
                request["print"]["curr_temp"] = _tray_temp(trays.get(current, {}))
                request["print"]["tar_temp"] = _tray_temp(trays.get(str(slot), {}))
            if action == "ams_auto_switch" and report.get("support_command_ams_switch") is False:
                return _result("rejected", "打印机报告当前固件不支持 AMS 自动续料命令")
        return self._exchange(request)

    def upload(self, path: Path, remote: str, progress=None) -> str:
        """Publish a verified file through unique staging; interrupted calls can safely restart."""
        name = _remote_name(remote)
        _validate_context(self._context, self.serial)
        with Path(path).open("rb") as local:
            file_info = os.fstat(local.fileno())
            if not stat.S_ISREG(file_info.st_mode) or file_info.st_size <= 0:
                raise ValueError("上传文件必须是非空普通文件")
            size = file_info.st_size
            digest = hashlib.file_digest(local, "sha256").digest()
            local.seek(0)
            if progress is not None:
                progress(0, size)
            stage = f"farm-{uuid.uuid4().hex}.part"
            staged = False
            transfer = _Storage(self._context, self.timeout)
            try:
                transfer.open(self.host, self._code)
                if transfer.contains(name):
                    transfer.verify(name, size, digest)
                else:
                    staged = True
                    sent = 0

                    def update(block: bytes) -> None:
                        nonlocal sent
                        sent += len(block)
                        if sent > size:
                            raise LanError("本地文件在上传时发生变化")
                        if progress is not None and sent < size:
                            progress(sent, size)

                    transfer.storbinary("STOR " + stage, local, blocksize=_BLOCK_SIZE, callback=update)
                    transfer.verify(stage, size, digest)
                    if transfer.contains(name):
                        transfer.verify(name, size, digest)
                        transfer.delete(stage)
                    else:
                        transfer.rename(stage, name)
                    staged = False
                    transfer.verify(name, size, digest)
            except LanAuthorizationError:
                staged = False
                raise
            except ssl.SSLCertVerificationError:
                staged = False
                raise LanAuthorizationError("打印机 FTPS 证书校验未通过，请重新核对配对") from None
            except ftplib.error_perm as error:
                if str(error).startswith("530"):
                    staged = False
                    raise LanAuthorizationError("打印机拒绝 FTPS 访问，请核对局域网授权和访问码") from None
                raise LanError("打印机拒绝 FTPS 操作，请核对存储状态和访问权限") from None
            except ftplib.all_errors:
                raise LanError("FTPS 传输或回读校验未完成") from None
            finally:
                transfer.close()
                if staged:
                    # A failed data transfer may leave unread replies on the original session.
                    # Clean up only this operation's unique staging name on a new verified link.
                    cleanup = _Storage(self._context, self.timeout)
                    try:
                        cleanup.open(self.host, self._code)
                        cleanup.delete(stage)
                    except (*ftplib.all_errors, LanError):
                        pass
                    finally:
                        cleanup.close()
        if progress is not None:
            progress(size, size)
        return name

    def start(self, remote: str, plate: int, options: dict) -> dict:
        return self._exchange(build_start(remote, plate, options))

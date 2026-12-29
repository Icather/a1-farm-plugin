"""Local-only adapters. No discovery, credential access or network calls during startup."""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import ssl
import time
from contextlib import closing
from pathlib import Path

from .lan import Lan, LanAuthorizationError, LanError
from .matching import clean, telemetry

SERIAL = re.compile("[A-Z0-9]{15}")
SOURCE = re.compile("studio-[0-9a-f]{12}")
AGE = 40


def source(serial):
    return "studio-" + hashlib.sha256(serial.encode("ascii")).hexdigest()[:12]


def address(host):
    ip = ipaddress.ip_address(host)
    if ip.version != 4 or not any(
        ip in ipaddress.ip_network(net) for net in ("192.168.0.0/16", "172.16.0.0/12", "10.0.0.0/8")
    ):
        raise ValueError("请填写设备所在的私有局域网 IPv4 地址")
    return str(ip)


def safe_reason(exc):
    if isinstance(exc, LanAuthorizationError):
        return "设备未授权或证书不匹配，请检查本机配对和机端权限"
    if type(exc) is LanError:
        return clean(str(exc), 160)
    if isinstance(exc, TimeoutError):
        return "设备响应超时"
    if isinstance(exc, OSError):
        return "连接或文件操作失败，请检查网络和存储"
    return "未完成操作，请检查配对和设备状态"


def saved_profiles(context):
    result = {}
    for info in context.profiles():
        key = info.get("source", "")
        if not SOURCE.fullmatch(str(key)):
            continue
        try:
            host = address(info["host"])
        except (ValueError, TypeError):
            continue
        result[key] = {
            **info,
            "host": host,
            "id": key,
            "name": info["alias"] or "A1 · " + host.rsplit(".", 1)[-1],
            "model": "A1",
            "link": "wifi",
            "bound": "host",
        }
    return result


def passive_discovery(seconds=6):
    """Listen only to Bambu advertisements, never scan hosts or pair silently."""
    found = {}
    deadline = time.monotonic() + min(max(seconds, 1), 20)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("", 2021))
        while (left := deadline - time.monotonic()) > 0:
            listener.settimeout(left)
            try:
                packet, peer = listener.recvfrom(8192)
            except socket.timeout:
                break
            if b"bambu" not in packet.lower():
                continue
            try:
                host = address(peer[0])
            except ValueError:
                continue
            match = re.search(rb"\b039[A-Za-z0-9]{12}\b", packet)
            if match:
                serial = match[0].decode().upper()
                found[serial] = {"host": host, "serial": serial, "id": source(serial)}
    return list(found.values())


def _key(serial):
    if not SERIAL.fullmatch(serial):
        raise ValueError("设备身份不完整")
    return "A1PrintRisk/LocalDevices/" + serial


def identity(host, ca):
    """Resolve a certified A1 before looking up a code, including on older desktop hosts."""
    from a1risk import local_printer

    if hasattr(local_printer, "identity"):
        return local_printer.identity(host, ca)
    # Older hosts combine discovery and credential access in credentials().
    # Validate the chain first, then pin the certified serial on subsequent sockets.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.load_verify_locations(cafile=str(ca))
    with socket.create_connection((host, 990), 8) as sock, ctx.wrap_socket(sock, server_hostname=host) as tls:
        names = [v for group in tls.getpeercert()["subject"] for field, v in group if field == "commonName"]
    if len(names) != 1 or not re.fullmatch(r"039[A-Z0-9]{12}", names[0]):
        raise LanAuthorizationError("无法核对 A1 证书身份")
    pinned = local_printer.PrinterTLS(ssl.PROTOCOL_TLS_CLIENT)
    pinned.serial = names[0]
    pinned.check_hostname = False
    pinned.load_verify_locations(cafile=str(ca))
    return pinned.serial, pinned


def _paired_code(host):
    from a1risk import local_printer

    if hasattr(local_printer, "saved_code"):
        return local_printer.saved_code(host)
    import win32cred
    from a1risk.pair import target

    record = win32cred.CredRead(target(host), win32cred.CRED_TYPE_GENERIC)
    return record["CredentialBlob"].decode("utf-16-le")


def bind(host, expected, code, ca):
    """Only after a local user requests pairing, verify both identity and report first."""
    import win32cred

    host = address(host)
    if not re.fullmatch(r"039[A-Z0-9]{12}", expected) or not re.fullmatch(r"[A-Za-z0-9]{8}", code):
        raise ValueError("请核对 A1 机身序列号与 8 位访问码")
    if not Path(ca).is_file():
        raise ValueError("请选择可信的打印机 CA 文件")
    serial, tls = identity(host, ca)
    if serial != expected:
        raise LanAuthorizationError("机身序列号不匹配")
    Lan(host, serial, code, tls).status()
    win32cred.CredWrite(
        {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": _key(serial),
            "UserName": "bblp",
            "CredentialBlob": code.encode("utf-16-le"),
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        },
        0,
    )
    return {
        "id": source(serial),
        "model": "A1",
        "serial": serial,
        "host": host,
        "bound": "plugin",
        "ca": str(Path(ca).resolve()),
    }


def unbind(serial):
    import win32cred

    try:
        win32cred.CredDelete(_key(serial), win32cred.CRED_TYPE_GENERIC, 0)
    except Exception as e:
        if getattr(e, "winerror", None) != 1168:
            raise


class Gateway:
    def __init__(self, context):
        self.context = context

    def _auth(self, device):
        host = address(device["host"])
        if device.get("bound") == "plugin":
            import win32cred

            if not device.get("ca") or not Path(device["ca"]).is_file():
                raise LanAuthorizationError("请在设备管理中重选本机信任的打印机 CA")
            serial, tls = identity(host, device["ca"])
            if serial != device["serial"] or source(serial) != device["id"]:
                raise LanAuthorizationError("已登记的打印机身份发生改变")
            cred = win32cred.CredRead(_key(serial), win32cred.CRED_TYPE_GENERIC)
            code = cred["CredentialBlob"].decode("utf-16-le")
        else:
            # Resolve from the host each time. Never copy a host credential or trust a stale IP.
            profile = saved_profiles(self.context).get(device["id"])
            if not profile or host != profile["host"]:
                raise LanAuthorizationError("请重新核对当前配对地址")
            ca = profile["path"] / "打印机证书.cer"
            if not ca.is_file():
                from a1risk import desktop

                ca = desktop.home(profile["path"]) / "打印机证书.cer"
            serial, tls = identity(host, ca)
            if source(serial) != device["id"]:
                raise LanAuthorizationError("设备地址指向另一台打印机")
            code = _paired_code(host)
        return host, serial, code, tls

    def connect(self, device):
        return Lan(*self._auth(device))

    def picture(self, device):
        from a1risk import passive, privacy

        profile = saved_profiles(self.context).get(device["id"])

        def guard():
            if profile:
                root = profile["path"]
                privacy.guard(root)
                if any((root / name).exists() for name in (privacy.STOP, "停止本盘跟拍")):
                    raise InterruptedError("本机已停止跟拍")

        guard()
        host, _, code, tls = self._auth(device)
        with closing(passive.pictures(host, tls, code)) as pictures:
            data, _ = next(pictures)
        guard()
        if len(data) > 8 * 1024 * 1024 or not data.startswith(b"\xff\xd8"):
            raise ValueError("无效相机画面")
        return {"jpeg": data, "time": time.strftime("%H:%M:%S")}


def passive_status(profile, now):
    """Local snapshots remain view-only, even when the recorder called itself 'ready'."""
    updated = profile["updated"]
    try:
        data = telemetry(profile["report"])
    except (AttributeError, ValueError, TypeError):
        data = {}
    if not updated or not 0 <= now - updated <= AGE:
        data["state"] = "unknown"
    return {
        **data,
        "updated": updated,
        "origin": "history",
        "fresh": False,
        "reason": "采集快照 · 仅查看" if data["state"] != "unknown" else "等待刷新",
    }

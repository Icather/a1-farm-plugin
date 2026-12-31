"""Optional local HTTPS dashboard. Its only write callback creates approval requests."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qs, urlsplit

from .matching import STATES

COOKIE = "__Host-A1FarmSession"
ROLES = {"viewer": "查看者", "operator": "申请人"}
MAX_COPIES = 100
MAX_ACCOUNTS = 64
HASH_ROUNDS = 600_000
PRIVATE_NETWORKS = tuple(
    ipaddress.IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
PUBLIC_ID = re.compile(r"[0-9a-f]{64}")
DOTTED = re.compile(r"(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)")
SERIAL = re.compile(r"(?<![A-Z0-9])0[0-9]{2}[A-Z0-9]{12}(?![A-Z0-9])", re.I)


class ShareError(ValueError):
    """A local configuration or request error with a public-safe message."""


def validate_address(value: str) -> str:
    if not isinstance(value, str):
        raise ShareError("请选择本机的私网 IPv4 或 127.0.0.1")
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise ShareError("请选择本机的私网 IPv4 或 127.0.0.1") from None
    if str(address) == "127.0.0.1" or any(address in network for network in PRIVATE_NETWORKS):
        return str(address)
    raise ShareError("请选择本机的私网 IPv4 或 127.0.0.1")


def _write_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(exist_ok=True, mode=0o700, parents=True)
    fd, temporary = tempfile.mkstemp(prefix=".写入-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read_file(path: Path, maximum: int) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ShareError("共享配置文件已超过大小限制")
    return data


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _derive(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, HASH_ROUNDS)


def _account_name(username) -> str:
    if not isinstance(username, str) or not USERNAME.fullmatch(username):
        raise ShareError("账号使用 1 至 32 个英文字母、数字、点、下划线或短横线")
    return username.lower()


def _password_valid(password) -> bool:
    return (
        isinstance(password, str)
        and 12 <= len(password) <= 128
        and password.isprintable()
        and bool(password.strip())
    )


class Accounts:
    """Local-only account management. Every edit invalidates existing sessions."""

    def __init__(self, directory: Path):
        self.path = directory / "账号.json"
        self.lock = threading.RLock()
        self.data = {}
        try:
            stored = json.loads(_read_file(self.path, 128 * 1024))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            raise ShareError("无法读取本机共享账号配置") from None
        try:
            rows = stored["accounts"]
            if stored["version"] != 1 or not isinstance(rows, dict) or len(rows) > MAX_ACCOUNTS:
                raise ValueError
            for username, row in rows.items():
                if (
                    _account_name(username) != username
                    or row["role"] not in ROLES
                    or type(row["enabled"]) is not bool
                    or not TOKEN.fullmatch(row["revision"])
                    or len(bytes.fromhex(row["salt"])) != 16
                    or len(bytes.fromhex(row["hash"])) != 32
                ):
                    raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ShareError("本机共享账号配置格式无效") from None
        self.data = rows

    def list(self) -> list[dict]:
        with self.lock:
            return [
                {"username": name, "role": item["role"], "enabled": item["enabled"]}
                for name, item in sorted(self.data.items())
            ]

    def _save(self, accounts: dict) -> None:
        try:
            _write_file(self.path, _json({"version": 1, "accounts": accounts}))
        except OSError:
            raise ShareError("无法保存本机共享账号配置") from None
        self.data = accounts

    def upsert(self, username: str, role: str, enabled: bool, password: str | None = None) -> None:
        username = _account_name(username)
        if role not in ROLES or type(enabled) is not bool:
            raise ShareError("账号角色或状态无效")
        credentials = None
        if password is not None:
            if not _password_valid(password):
                raise ShareError("口令须为 12 至 128 个可显示字符")
            salt = secrets.token_bytes(16)
            credentials = {"salt": salt.hex(), "hash": _derive(password, salt).hex()}
        with self.lock:
            previous = self.data.get(username)
            if previous is None and (credentials is None or len(self.data) >= MAX_ACCOUNTS):
                raise ShareError("新账号需要口令，且共享账号最多可建 64 个")
            if credentials is None:
                credentials = {"salt": previous["salt"], "hash": previous["hash"]}
            record = {**credentials, "role": role, "enabled": enabled, "revision": secrets.token_urlsafe(32)}
            self._save({**self.data, username: record})

    def revoke(self, username: str) -> None:
        username = _account_name(username)
        with self.lock:
            if username not in self.data:
                raise ShareError("账号不存在")
            record = {**self.data[username], "revision": secrets.token_urlsafe(32)}
            self._save({**self.data, username: record})

    def delete(self, username: str) -> None:
        username = _account_name(username)
        with self.lock:
            if username not in self.data:
                raise ShareError("账号不存在")
            self._save({name: record for name, record in self.data.items() if name != username})

    def authenticate(self, username, password) -> tuple[str, str] | None:
        try:
            username = _account_name(username)
        except ShareError:
            username = ""
        if not _password_valid(password):
            return None
        with self.lock:
            record = self.data.get(username)
        salt = bytes.fromhex(record["salt"]) if record is not None else bytes(16)
        expected = bytes.fromhex(record["hash"]) if record is not None else bytes(32)
        matches = hmac.compare_digest(_derive(password, salt), expected)
        if record and matches and self.role(username, record["revision"]):
            return username, record["revision"]
        return None

    def role(self, username: str, revision: str) -> str | None:
        with self.lock:
            record = self.data.get(username)
            if record and record["enabled"] and hmac.compare_digest(record["revision"], revision):
                return record["role"]
        return None


def _make_certificate(directory: Path, host: str) -> tuple[ssl.SSLContext, Path, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    certificate_path = directory / "共享证书.pem"
    key_path = directory / "共享私钥.pem"
    address = ipaddress.IPv4Address(host)
    now = datetime.now(timezone.utc)
    try:
        certificate = x509.load_pem_x509_certificate(_read_file(certificate_path, 32 * 1024))
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if san.get_values_for_type(x509.IPAddress) != [
            address
        ] or certificate.not_valid_after_utc <= now + timedelta(days=1):
            certificate = None
    except (OSError, x509.ExtensionNotFound, ValueError):
        certificate = None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if certificate is not None:
        try:
            context.load_cert_chain(certificate_path, key_path)
        except OSError:
            certificate = None
    if certificate is None:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"A1 Farm Local {host}")])
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=90))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256())
        )
        _write_file(
            key_path,
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ),
        )
        _write_file(certificate_path, certificate.public_bytes(serialization.Encoding.PEM))
        context.load_cert_chain(certificate_path, key_path)
    return context, certificate_path, certificate.fingerprint(hashes.SHA256()).hex(":").upper()


def _label(value, fallback: str, secrets_to_remove=()) -> str:
    if not isinstance(value, str):
        return fallback
    value = value.strip()
    if (
        not value
        or len(value) > 100
        or not value.isprintable()
        or re.search(r"[/\\:<>\u202a-\u202e]", value)
        or DOTTED.search(value)
        or SERIAL.search(value)
        or any(term.casefold() in value.casefold() for term in secrets_to_remove)
    ):
        return fallback
    return value


def _measure(value, maximum: int) -> float | None:
    if type(value) in (int, float) and 0 <= value <= maximum:
        return round(value, 1)
    return None


def _rows(value, limit: int | None = None):
    if isinstance(value, list):
        selected = value if limit is None else value[:limit]
        for row in selected:
            if isinstance(row, dict):
                yield row


def _materials(values, *, device=False) -> list[dict]:
    materials = []
    for row in _rows(values, 16):
        kind = row.get("type")
        if not isinstance(kind, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 +_.-]{0,29}", kind):
            continue
        if SERIAL.search(kind) or DOTTED.search(kind):
            continue
        color = row.get("color")
        color = (
            color[:6]
            if isinstance(color, str) and re.fullmatch(r"[A-Fa-f0-9]{6}(?:[A-Fa-f0-9]{2})?", color)
            else ""
        )
        if device:
            slot = row.get("slot")
            if row.get("present") is not True or type(slot) is not int or not -1 <= slot <= 3:
                continue
            materials.append(
                {"type": kind, "color": color, "slot": slot, "remain": _measure(row.get("remain"), 100)}
            )
        else:
            materials.append({"type": kind, "color": color, "grams": _measure(row.get("grams"), 100_000)})
    return materials


class _Rate:
    def __init__(self):
        self.lock = threading.Lock()
        self.buckets = OrderedDict()

    def allow(self, key: tuple, limit: int, span: float) -> bool:
        now = time.monotonic()
        with self.lock:
            bucket = self.buckets.setdefault(key, deque())
            self.buckets.move_to_end(key)
            while len(self.buckets) > 1024:
                self.buckets.popitem(last=False)
            while bucket and now - bucket[0] >= span:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
        return True


class _Runtime:
    def __init__(self, accounts: Accounts, snapshots, plates, submit):
        self.accounts = accounts
        self.snapshots = snapshots
        self.plates = plates
        self.submit = submit
        self.session_lock = threading.RLock()
        self.sessions = {}
        self.stop_event = threading.Event()
        self.secret = secrets.token_bytes(32)
        self.rate = _Rate()
        self.login_slots = threading.BoundedSemaphore(2)

    def login(self, username, password) -> str | None:
        if not self.login_slots.acquire(blocking=False):
            raise ShareError("登录请求较多，请稍后重试")
        try:
            identity = self.accounts.authenticate(username, password)
        finally:
            self.login_slots.release()
        if identity is None:
            return None
        now = time.monotonic()
        with self.session_lock:
            if self.stop_event.is_set():
                return None
            self._expire(now)
            if len(self.sessions) >= 128:
                raise ShareError("共享会话数量已达上限，请稍后重试")
            session, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self.sessions[session] = (*identity, csrf, now, now)
            return session

    def _expire(self, now):
        for key, (username, revision, _, opened, used) in list(self.sessions.items()):
            if (
                now - opened >= 8 * 3600
                or now - used >= 30 * 60
                or not self.accounts.role(username, revision)
            ):
                del self.sessions[key]

    def session(self, token: str) -> dict | None:
        now = time.monotonic()
        with self.session_lock:
            if self.stop_event.is_set():
                return None
            self._expire(now)
            entry = self.sessions.get(token)
            if entry is None:
                return None
            username, revision, csrf, opened, _ = entry
            role = self.accounts.role(username, revision)
            if role is None:
                del self.sessions[token]
                return None
            self.sessions[token] = (username, revision, csrf, opened, now)
            return {"username": username, "role": role, "csrf": csrf}

    def logout(self, token: str):
        with self.session_lock:
            self.sessions.pop(token, None)

    def stop(self):
        self.stop_event.set()
        with self.session_lock:
            self.sessions.clear()

    def _token(self, namespace: str, original: str) -> str:
        return hmac.digest(self.secret, f"{namespace}:{original}".encode("utf-8"), "sha256").hex()

    def devices(self) -> tuple[list[dict], dict[str, dict]]:
        devices, groups = [], {}
        rows = list(_rows(self.snapshots(), 256))
        local_only = tuple(
            {
                value
                for row in rows
                for key, value in row.items()
                if key
                in {
                    "host",
                    "serial",
                    "address",
                    "profile",
                    "path",
                    "ssid",
                    "bssid",
                    "camera",
                    "access_code",
                    "code",
                    "password",
                    "credential",
                }
                and isinstance(value, str)
                and 4 <= len(value) <= 260
            }
        )
        for index, row in enumerate(rows, start=1):
            raw_group = row.get("group")
            has_group = isinstance(raw_group, str) and 0 < len(raw_group) <= 150 and raw_group.isprintable()
            key = self._token("group", raw_group) if has_group else ""
            if key and key not in groups:
                groups[key] = {
                    "label": _label(raw_group, f"分组 {len(groups) + 1}", local_only),
                    "raw": raw_group,
                }
            state = row.get("state")
            state = state if isinstance(state, str) and state in STATES else "unknown"
            devices.append(
                {
                    "name": _label(row.get("share_name") or row.get("name"), f"打印机 {index}", local_only),
                    "group": key,
                    "state": STATES[state],
                    "fresh": row.get("fresh") is True,
                    "progress": _measure(row.get("progress"), 100),
                    "remaining": _measure(row.get("remaining"), 10_080),
                    "materials": _materials(row.get("slots"), device=True),
                }
            )
        return devices, groups

    def iter_plates(self):
        for row in _rows(self.plates()):
            original = row.get("id")
            if (
                not isinstance(original, str)
                or not original
                or len(original) > 180
                or not original.isprintable()
            ):
                continue
            number = row.get("plate")
            key = self._token("plate", original)
            fields = {
                "plate_id": key,
                "name": _label(row.get("name"), "切片盘"),
                "plate": number if type(number) is int and 1 <= number <= 10_000 else None,
                "seconds": _measure(row.get("seconds"), 7 * 24 * 3600),
                "materials": _materials(row.get("filaments")),
            }
            yield original, fields


class _BoundServer(ThreadingHTTPServer):
    address_family = socket.AF_INET
    daemon_threads = True
    request_queue_size = 12

    def __init__(self, address, context, runtime):
        self.context = context
        self.runtime = runtime
        self.slots = threading.BoundedSemaphore(12)
        self.connection_lock = threading.Lock()
        self.connections = {}
        super().__init__(address, _Handler)
        host, port = self.server_address
        self.authority = host if port == 443 else f"{host}:{port}"
        self.origin = f"https://{self.authority}"

    def server_bind(self):
        # Avoid reverse DNS for the selected interface.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            with self.connection_lock:
                self.connections[request] = time.monotonic() + 15
            super().process_request(request, client_address)
        except BaseException:
            with self.connection_lock:
                self.connections.pop(request, None)
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        secured = None
        try:
            request.settimeout(4)
            secured = self.context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            with self.connection_lock:
                self.connections.pop(request, None)
                self.connections[secured] = time.monotonic() + 15
                if self.runtime.stop_event.is_set():
                    return
            secured.do_handshake()
            self.finish_request(secured, client_address)
        except OSError:
            pass
        except Exception:
            self.handle_error(request, client_address)
        finally:
            with self.connection_lock:
                self.connections.pop(secured, None)
                self.connections.pop(request, None)
            self.shutdown_request(secured if secured is not None else request)
            self.slots.release()

    def service_actions(self):
        self._close_connections(expired_only=True)

    def close_connections(self):
        self._close_connections(expired_only=False)

    def _close_connections(self, expired_only):
        now = time.monotonic()
        with self.connection_lock:
            for connection, deadline in self.connections.items():
                if expired_only and now < deadline:
                    continue
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.close()

    def handle_error(self, request, client_address):
        # Do not record request headers, bodies or tracebacks containing them.
        pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "A1Farm"
    sys_version = ""

    def log_message(self, *_):
        pass

    def send_error(self, code, message=None, explain=None):
        self._reply(code, {"error": "请求格式或方法无效"})

    def _reply(self, code: int, body, *, content_type="application/json; charset=utf-8", cookie=None):
        payload = body if isinstance(body, bytes) else _json(body)
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        if cookie is not None:
            value, age = cookie
            self.send_header(
                "Set-Cookie", f"{COOKIE}={value}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={age}"
            )
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _header(self, name, expected) -> bool:
        return self.headers.get_all(name, []) == [expected]

    def _ready(self, post=False) -> bool:
        if self.server.runtime.stop_event.is_set():
            self._reply(503, {"error": "共享已经停止"})
            return False
        if not self._header("Host", self.server.authority):
            self._reply(403, {"error": "访问地址不匹配"})
            return False
        fetch_site = self.headers.get_all("Sec-Fetch-Site", [])
        if fetch_site not in ([], ["none"], ["same-origin"]):
            self._reply(403, {"error": "仅接受同一共享页面发出的请求"})
            return False
        if post and not self._header("Origin", self.server.origin):
            self._reply(403, {"error": "仅接受同一共享页面发出的请求"})
            return False
        rate = self.server.runtime.rate
        if not rate.allow(("ip", self.client_address[0]), 180, 60) or not rate.allow(("global",), 900, 60):
            self._reply(429, {"error": "请求过于频繁，请稍后重试"})
            return False
        return True

    def _token(self) -> str:
        raw = self.headers.get_all("Cookie", [])
        if len(raw) == 1 and len(raw[0]) <= 1024:
            try:
                cookie = SimpleCookie(raw[0]).get(COOKIE)
            except CookieError:
                cookie = None
            if cookie is not None and TOKEN.fullmatch(cookie.value):
                return cookie.value
        return ""

    def _session(self, token):
        session = self.server.runtime.session(token)
        if session is None:
            self._reply(401, {"error": "请登录共享看板"})
        return session

    def _body(self) -> dict | None:
        length = self.headers.get_all("Content-Length", [])
        if (
            len(length) != 1
            or re.fullmatch(r"[0-9]{1,4}", length[0]) is None
            or not 0 < int(length[0]) <= 4096
            or self.headers.get_all("Transfer-Encoding", [])
        ):
            self._reply(400, {"error": "请求长度不合法"})
            return None
        if not self._header("Content-Type", "application/json"):
            self._reply(415, {"error": "该操作需要 JSON 请求"})
            return None
        try:
            raw = self.rfile.read(int(length[0]))
            body = json.loads(raw.decode("utf-8")) if len(raw) == int(length[0]) else None
        except (ValueError, OSError, RecursionError):
            body = None
        if not isinstance(body, dict):
            self._reply(400, {"error": "请求数据无效"})
            return None
        return body

    def do_GET(self):
        if not self._ready():
            return
        if len(self.path) > 1600 or not self.path.startswith("/") or self.path.startswith("//"):
            self._reply(404, {"error": "找不到该页面"})
            return
        try:
            location = urlsplit(self.path)
        except ValueError:
            self._reply(400, {"error": "请求格式无效"})
            return
        path = location.path
        if not location.query and path in ASSETS:
            body, content_type = ASSETS[path]
            self._reply(200, body, content_type=content_type)
            return
        if path not in {"/api/status", "/api/plates"}:
            self._reply(404, {"error": "找不到该页面"})
            return
        session = self._session(self._token())
        if session is None:
            return
        runtime = self.server.runtime
        try:
            if path == "/api/status" and not location.query:
                devices, groups = runtime.devices()
                self._reply(
                    200,
                    {
                        "devices": devices,
                        "groups": [{"id": key, "name": item["label"]} for key, item in groups.items()],
                        "account": session,
                    },
                )
                return
            if path == "/api/plates":
                self._plates(runtime, location.query)
                return
        except OSError:
            return
        except Exception:
            self._reply(503, {"error": "暂时无法读取本机数据"})
            return
        self._reply(400, {"error": "请求格式无效"})

    def _plates(self, runtime, query):
        try:
            filters = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
            if filters.keys() - {"q", "offset"} or any(len(values) != 1 for values in filters.values()):
                raise ValueError
            q = filters.get("q", [""])[0].strip().casefold()
            offset = filters.get("offset", ["0"])[0]
            if len(q) > 80 or not re.fullmatch(r"[0-9]{1,7}", offset):
                raise ValueError
            offset = int(offset)
        except ValueError:
            self._reply(400, {"error": "文件搜索参数无效"})
            return
        rows, count, more = [], 0, False
        for _, item in runtime.iter_plates():
            text = " ".join([item["name"], *(row["type"] for row in item["materials"])]).casefold()
            if q not in text:
                continue
            if count >= offset:
                if len(rows) == 48:
                    more = True
                    break
                rows.append(item)
            count += 1
        self._reply(200, {"plates": rows, "more": more})

    def do_POST(self):
        if not self._ready(post=True):
            return
        if self.path not in {"/api/login", "/api/logout", "/api/request"}:
            self._reply(404, {"error": "找不到该操作"})
            return
        if self.path == "/api/login":
            self._login()
            return
        token = self._token()
        session = self._session(token)
        if session is None:
            return
        csrf = self.headers.get_all("X-CSRF-Token", [])
        if (
            len(csrf) != 1
            or not TOKEN.fullmatch(csrf[0])
            or not hmac.compare_digest(csrf[0], session["csrf"])
        ):
            self._reply(403, {"error": "会话校验失败，请刷新页面"})
            return
        if self.path == "/api/logout":
            body = self._body()
            if body is None:
                return
            if body:
                self._reply(400, {"error": "退出登录不接受额外参数"})
                return
            self.server.runtime.logout(token)
            self._reply(200, {"message": "已退出"}, cookie=("", 0))
            return
        if session["role"] != "operator":
            self._reply(403, {"error": "该账号只能查看共享看板"})
            return
        self._submit(token, session)

    def _login(self):
        body = self._body()
        if body is None:
            return
        if body.keys() != {"username", "password"}:
            self._reply(400, {"error": "请输入账号和口令"})
            return
        runtime = self.server.runtime
        peer = self.client_address[0]
        if not runtime.rate.allow(("login", peer), 12, 300) or not runtime.rate.allow(("login",), 40, 60):
            self._reply(429, {"error": "尝试次数过多，请稍后再试"})
            return
        try:
            result = runtime.login(body["username"], body["password"])
        except ShareError as error:
            self._reply(429, {"error": str(error)})
            return
        if result is None:
            self._reply(401, {"error": "账号或口令错误，或账号已停用"})
            return
        runtime.logout(self._token())
        self._reply(200, {"message": "已登录"}, cookie=(result, 8 * 3600))

    def _submit(self, token, session):
        body = self._body()
        if body is None:
            return
        if (
            body.keys() != {"plate_id", "copies", "group"}
            or type(body["copies"]) is not int
            or not 1 <= body["copies"] <= MAX_COPIES
            or not isinstance(body["plate_id"], str)
            or not PUBLIC_ID.fullmatch(body["plate_id"])
            or not isinstance(body["group"], str)
            or (body["group"] and not PUBLIC_ID.fullmatch(body["group"]))
        ):
            self._reply(400, {"error": "请选择有效的文件、台数和分组"})
            return
        runtime = self.server.runtime
        if not runtime.rate.allow(("request", session["username"]), 6, 60):
            self._reply(429, {"error": "提交申请过于频繁，请稍后重试"})
            return
        try:
            actual = next(
                (
                    original
                    for original, item in runtime.iter_plates()
                    if hmac.compare_digest(item["plate_id"], body["plate_id"])
                ),
                None,
            )
            _, groups = runtime.devices() if body["group"] else ((), {})
            if actual is None or (body["group"] and body["group"] not in groups):
                self._reply(400, {"error": "文件或分组已变化，请刷新页面"})
                return
            current = runtime.session(token)
            if current is None or current["role"] != "operator":
                self._reply(403, {"error": "账号权限已变化，请重新登录"})
                return
            group = groups[body["group"]]["raw"] if body["group"] else ""
            request_id = runtime.submit(current["username"], actual, body["copies"], group)
        except Exception:
            self._reply(503, {"error": "服务器未能确认申请结果，请先在本机查看"})
            return
        payload = {"message": "申请已提交，等待本机批准"}
        if (
            isinstance(request_id, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", request_id)
            and not SERIAL.search(request_id)
        ):
            payload["id"] = request_id
        self._reply(202, payload)


class ShareService:
    def __init__(self, root: Path, snapshots, plates, submit):
        self.directory = Path(root) / "sharing"
        self.accounts = Accounts(self.directory)
        self.callbacks = (snapshots, plates, submit)
        self.server = None
        self.thread = None
        self.fingerprint = ""
        self.certificate_path = None

    def preferences(self) -> tuple[str, int]:
        try:
            values = json.loads(_read_file(self.directory / "监听设置.json", 4096))
            host, port = validate_address(values["host"]), values["port"]
            if type(port) is int and 1 <= port <= 65535:
                return host, port
        except (OSError, KeyError, TypeError, ValueError):
            pass
        return "", 8443

    @property
    def origin(self) -> str:
        return self.server.origin if self.server is not None else ""

    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, host: str, port: int = 8443) -> str:
        if self.server is not None:
            raise ShareError("共享已启动")
        host = validate_address(host)
        if type(port) is not int or not 0 <= port <= 65535:
            raise ShareError("端口必须在 1 至 65535 之间")
        if not any(account["enabled"] for account in self.accounts.list()):
            raise ShareError("请先创建并启用共享账号")
        runtime = _Runtime(self.accounts, *self.callbacks)
        server = None
        try:
            server = _BoundServer((host, port), None, runtime)
            server.context, cert_path, fingerprint = _make_certificate(self.directory, host)
            _write_file(self.directory / "监听设置.json", _json({"host": host, "port": server.server_port}))
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.12}, daemon=True, name="A1 局域网共享"
            )
            thread.start()
        except (OSError, ValueError, RuntimeError, ImportError):
            if server is not None:
                server.server_close()
            raise ShareError("无法启动共享，请检查选定地址、端口和本地证书配置") from None
        self.server, self.thread = server, thread
        self.certificate_path, self.fingerprint = cert_path, fingerprint
        return server.origin

    def stop(self):
        server, thread = self.server, self.thread
        if server is None:
            return
        server.runtime.stop()
        server.close_connections()
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)
        self.server = self.thread = None


_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>A1 农场共享看板</title><link rel="stylesheet" href="/board.css"><script src="/board.js" defer></script></head>
<body><header class="mast"><div class="wrap mast-inner"><h1><b>A1</b> <span>农场共享看板</span></h1><div class="account" id="account" hidden>
<span id="account-name"></span><button id="logout" type="button" class="quiet">退出</button></div></div></header>
<main class="wrap">
<section class="panel login" id="login-panel">
<h2>登录局域网共享</h2><form id="login"><label>账号<input name="username" maxlength="32" autocomplete="username" required></label>
<label>口令<input name="password" type="password" maxlength="128" autocomplete="current-password" required></label>
<button type="submit">登录</button><p id="login-message" class="message" role="status"></p></form></section>
<section id="board" hidden>
<div class="bar"><span id="refreshed"></span><button class="quiet" id="refresh" type="button">刷新状态</button></div>
<div class="overview" id="overview"></div>
<div class="layout">
<section class="panel">
<h2>打印机</h2><div class="filter"><label>分组<select id="device-group"></select></label>
<label>搜索打印机<input type="search" id="device-search" placeholder="名称或耗材" maxlength="80"></label></div>
<ul id="devices" class="cards"></ul></section>
<section class="panel">
<h2>切片文件</h2><label>搜索文件<input type="search" id="file-search" placeholder="名称或耗材" maxlength="80"></label>
<ul id="files" class="cards"></ul><button id="more-files" class="quiet" type="button" hidden>显示更多文件</button>
<form id="request" hidden><h3>申请打印</h3>
<p id="selected-file">请选择一个文件</p><div class="filter"><label>台数<input id="copies" name="copies" type="number" min="1" max="100" value="1" required></label>
<label>目标分组<select id="request-group"></select></label></div>
<button id="submit" type="submit" disabled>提交申请</button>
<p class="hint">申请提交后由本机批准排队。</p></form>
</section></div>
<p id="notice" class="message notice" role="status"></p>
</section></main></body></html>"""


_CSS = """:root {
  color-scheme: dark;
  --background: #111214;
  --panel: #191a1e;
  --elevated: #202127;
  --line: #32343d;
  --ink: #e4e6eb;
  --muted: #a1a6b2;
  --accent: #dfe5ee;
  --accent-ink: #171a22;
  --blue: #9aafd1;
  --danger: #db918a;
  --warning: #d1ab78;
  --selected: #282e3a;
  --indicator: #a5b5d3;
  --success: #8fb6a7;
  --mono: "Cascadia Mono", Consolas, "Microsoft YaHei UI", monospace;
}

* { box-sizing: border-box; }
[hidden] { display: none !important; }
body {
  margin: 0;
  background: var(--background);
  color: var(--ink);
  font: 14px/1.55 "Microsoft YaHei UI", "PingFang SC", system-ui, sans-serif;
}

.wrap { width: min(calc(100% - 60px), 1260px); margin-inline: auto; }
.mast { border-bottom: 1px solid var(--line); background: var(--panel); }
.mast-inner, .bar, .account { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.mast-inner { min-height: 64px; padding-block: 10px; }
h1, h2, h3, p { margin: 0; }
h1 { display: flex; align-items: center; gap: 8px; font-size: 16px; line-height: 1.3; }
h1 b {
  display: grid;
  flex: 0 0 34px;
  place-items: center;
  height: 34px;
  border: 1px solid #505d73;
  border-radius: 5px;
  background: var(--selected);
  color: var(--accent);
  font: 700 15px/1 var(--mono);
}

h2 { font-size: 18px; margin-bottom: 12px; }
h3 { font-size: 16px; margin-bottom: 8px; }
main { padding: 20px 0 40px; }
.account, .bar { color: var(--muted); }
.account span { overflow-wrap: anywhere; }
.bar { min-height: 38px; }
#refreshed, .metric strong, .detail, #copies, input[type=password] {
  font-family: var(--mono);
  font-variant-numeric: tabular-nums;
}

.layout { display: grid; grid-template-columns: minmax(0, 1.05fr) minmax(0, 1fr); gap: 14px; align-items: start; }
.panel { min-width: 0; padding: 16px; border: 1px solid var(--line); border-radius: 7px; background: var(--panel); }
.login { max-width: 405px; margin: clamp(14px, 8vh, 74px) auto 0; padding: 21px; }
.login button { margin-top: 6px; min-width: 96px; }
.overview { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 9px; margin: 10px 0 14px; }
.metric { border: 1px solid var(--line); border-radius: 6px; background: var(--panel); padding: 10px 13px; color: var(--muted); }
.metric strong { display: block; margin-bottom: 1px; color: var(--ink); font-size: 27px; line-height: 1.15; }
.metric.active strong { color: var(--blue); }
.metric.attention strong { color: var(--warning); }

.filter { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.25fr); gap: 9px; }
label { display: block; min-width: 0; color: var(--muted); font-size: 13px; }
input, select, button { min-height: 38px; border-radius: 5px; font: inherit; }
input, select {
  width: 100%;
  margin: 4px 0 9px;
  padding: 7px 9px;
  border: 1px solid #535767;
  background: var(--background);
  color: var(--ink);
}
input::placeholder { color: #9298a6; }
button {
  padding: 7px 13px;
  border: 1px solid var(--accent);
  background: var(--accent);
  color: var(--accent-ink);
  font-weight: 600;
  cursor: pointer;
}
button:not(:disabled):hover { background: #edf1f7; border-color: #edf1f7; }
button:disabled { background: var(--panel); border-color: var(--line); color: #9095a0; cursor: default; }
.quiet { border-color: var(--line); background: var(--elevated); color: var(--ink); }
.quiet:not(:disabled):hover, .files-select:not(:disabled):hover { background: #2b2e36; border-color: #6c7588; }
:focus-visible { outline: 2px solid var(--indicator); outline-offset: 2px; }

.cards { display: grid; gap: 7px; list-style: none; margin: 4px 0 0; padding: 0; }
.card { padding: 9px 11px; border: 1px solid var(--line); border-radius: 5px; background: var(--background); overflow-wrap: anywhere; }
.card-title { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.state, .hint, .detail { color: var(--muted); font-size: 12px; }
.state { flex: 0 1 auto; border: 1px solid currentColor; border-radius: 4px; padding: 1px 6px; text-align: right; }
.state.active { color: var(--blue); }
.state.attention { color: var(--warning); }
.state.error { color: var(--danger); }
.card .detail { margin-top: 3px; }
.files-select {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
  width: 100%;
  padding: 8px 11px;
  border: 1px solid var(--line);
  background: var(--background);
  color: var(--ink);
  text-align: left;
  overflow-wrap: anywhere;
}
.files-select strong { min-width: 0; }
.files-select .detail { flex: 0 1 auto; text-align: right; font-weight: 400; }
.files-select[aria-pressed=true], .files-select[aria-pressed=true]:hover {
  border-color: #748199;
  background: var(--selected);
}
#more-files { margin-top: 9px; }

.message { color: var(--warning); overflow-wrap: anywhere; }
.message:not(:empty) { margin: 9px 0; }
.notice:not(:empty) { min-height: 36px; padding: 8px 11px; border: 1px solid var(--line); border-radius: 5px; background: var(--elevated); }
#request { margin-top: 14px; padding-top: 13px; border-top: 1px solid var(--line); }
#request .hint { margin-top: 7px; }
#selected-file { margin-bottom: 8px; color: var(--muted); overflow-wrap: anywhere; }
progress { appearance: none; display: block; width: 100%; height: 7px; margin: 7px 0; border: 0; border-radius: 2px; background: var(--elevated); color: var(--blue); }
progress::-webkit-progress-bar { border-radius: 2px; background: var(--elevated); }
progress::-webkit-progress-value { border-radius: 2px; background: var(--blue); }
progress::-moz-progress-bar { border-radius: 2px; background: var(--blue); }

@media (max-width: 760px) {
  .wrap { width: calc(100% - 28px); }
  .layout { grid-template-columns: minmax(0, 1fr); }
  .panel { padding: 13px; }
}

@media (max-width: 520px) {
  .overview { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .mast-inner { flex-wrap: wrap; }
  .account { margin-left: auto; }
  .account button { min-height: 34px; padding-inline: 8px; }
  .files-select { flex-wrap: wrap; row-gap: 2px; }
  .files-select .detail { text-align: left; }
}

/* Motion follows an input or a visible state change. */
button, a, input, select { touch-action: manipulation; }
button {
  -webkit-tap-highlight-color: #a5b5d326;
  transition: background-color .16s ease, border-color .16s ease, color .16s ease,
    transform .13s cubic-bezier(.2,.7,.3,1), box-shadow .16s ease;
}
button:not(:disabled):active { transform: translateY(1px); transition-duration: .08s; }
button[aria-busy=true] { cursor: wait; opacity: .76; }
@media (hover: none) {
  button:not(:disabled):active { background-color: var(--selected); }
}
@media (prefers-reduced-motion: reduce) {
  button, .job, .files-select, dialog { transition: none !important; }
  button:not(:disabled):active { transform: none; }
}

h1 b { color: var(--indicator); background: var(--selected); }
.state.ready { border-color: #5b606d; }
.files-select[aria-pressed=true] { box-shadow: inset 2px 0 var(--indicator); }
.notice.notice-success { color: var(--success); }
@media (hover: none) {
  button:not(.quiet):not(.files-select):not(:disabled):active { background-color: #c9d3e3; }
}
@media (pointer: coarse) {
  input, select, button { min-height: 42px; }
}
"""


_JS = """'use strict';
const by = (id) => document.getElementById(id);
const el = (tag, text, style) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (style) node.className = style;
  return node;
};
const motionPreference = matchMedia('(prefers-reduced-motion: reduce)');
const transitions = new WeakMap();
function reveal(element, distance=4, opacity=.8, duration=165) {
  transitions.get(element)?.cancel();
  if (motionPreference.matches || typeof element.animate !== 'function') return;
  const animation = element.animate([
    {opacity, transform:'translateY(' + distance + 'px)'},
    {opacity:1, transform:'none'}
  ], {duration, easing:'cubic-bezier(.2,.7,.3,1)'});
  transitions.set(element, animation);
}
function setText(element, value) {
  const text = String(value);
  if (element.textContent !== text) element.textContent = text;
}
const deviceViews = new Map();
let metricCounts = [], lastFileView = '';
const quiet = (message, success=false) => {
  const notice = by('notice');
  setText(notice, message);
  notice.classList.toggle('notice-success', success);
  if (success) reveal(notice, 3, .62, 160);
};
let account = null, devices = [], groups = [], files = [], selected = null, offset = 0, more = false;
let fileEpoch = 0, statusPending = false, fileTimer;

async function api(path, body) {
  const args = {credentials:'same-origin', cache:'no-store', mode:'same-origin'};
  if (body !== undefined) {
    args.method = 'POST';
    args.headers = {'Content-Type':'application/json'};
    if (account) args.headers['X-CSRF-Token'] = account.csrf;
    args.body = JSON.stringify(body);
  }
  let response;
  try { response = await fetch(path, args); }
  catch (_) { throw new Error('暂时无法连接共享看板'); }
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error || '操作失败');
    error.status = response.status;
    throw error;
  }
  return result;
}

function loggedOut(text='') {
  account = null; devices = []; groups = []; files = []; selected = null; fileEpoch++;
  by('devices').replaceChildren(); by('files').replaceChildren(); by('overview').replaceChildren();
  deviceViews.clear(); metricCounts = []; lastFileView = '';
  by('device-group').replaceChildren(); by('request-group').replaceChildren();
  by('submit').disabled = true; by('selected-file').textContent = '请选择一个文件';
  by('device-search').value = ''; by('file-search').value = '';
  by('board').hidden = true; by('account').hidden = true; by('login-panel').hidden = false;
  by('login-message').textContent = text; quiet('');
}

function groupOptions(select, first) {
  const value = select.value;
  select.replaceChildren(new Option(first, ''), ...groups.map(group => new Option(group.name, group.id)));
  if (groups.some(group => group.id === value)) select.value = value;
}

function showOverview() {
  const overview = by('overview');
  const tally = [
    ['设备', devices.length, ''],
    ['打印中', devices.filter(d => d.fresh && d.state === '打印中').length, 'active'],
    ['空闲', devices.filter(d => d.fresh && d.state === '空闲').length, 'ready'],
    ['待核对', devices.filter(d => !d.fresh || ['离线','异常','待核对'].includes(d.state)).length, 'attention']
  ];
  if (!metricCounts.length) {
    metricCounts = tally.map(([name, count, tone]) => {
      const card = el('div', undefined, 'metric ' + tone);
      const metric = el('strong', count);
      card.append(metric, el('span', name));
      overview.append(card);
      return metric;
    });
  }
  tally.forEach(([,count],index)=>setText(metricCounts[index],count));
}

function deviceView(key) {
  if (deviceViews.has(key)) return deviceViews.get(key);
  const row = el('li', undefined, 'card');
  const title = el('div', undefined, 'card-title');
  const view = {
    row, name: el('strong'), state: el('span', '', 'state'),
    group: el('p', '', 'detail'), bar: el('progress'),
    progress: el('p', '', 'detail'), mats: el('p', '', 'detail')
  };
  view.bar.max = 100;
  view.bar.setAttribute('aria-label','打印进度');
  title.append(view.name, view.state);
  row.append(title, view.group, view.bar, view.progress, view.mats);
  deviceViews.set(key, view);
  return view;
}

function showDevices(fromFilter=false) {
  const filter = by('device-group').value, query = by('device-search').value.trim().toLowerCase();
  const rows = by('devices');
  const counts = new Map(), visible = [], activeKeys = new Set();
  for (const d of devices) {
    const group = groups.find(g => g.id === d.group)?.name || '未分组';
    const baseKey = JSON.stringify([d.group,d.name]);
    const occurrence = counts.get(baseKey) ?? 0;
    counts.set(baseKey, occurrence + 1);
    const key = baseKey + occurrence;
    activeKeys.add(key);
    const terms = [d.name, group, ...d.materials.map(item => item.type)].join(' ').toLowerCase();
    if ((filter && d.group !== filter) || !terms.includes(query)) continue;
    const view = deviceView(key);
    const tone = !d.fresh || d.state === '待核对' ? 'attention'
      : d.state === '打印中' ? 'active' : d.state === '空闲' ? 'ready'
      : ['离线', '异常'].includes(d.state) ? 'error' : '';
    setText(view.name, d.name);
    view.state.className = 'state ' + tone;
    setText(view.state,d.fresh ? d.state : d.state + ' · 待更新');
    setText(view.group,group);
    const printing = d.fresh && d.state === '打印中' && d.progress !== null;
    view.bar.hidden = view.progress.hidden = !printing;
    if (printing) {
      if (view.bar.value !== d.progress) view.bar.value = d.progress;
      setText(view.progress, d.progress + '%' + (d.remaining === null ? '' : ' · 预计 ' + d.remaining + ' 分钟'));
    }
    const mats = d.materials.map(m => (m.slot < 0 ? '外挂' : '槽 ' + (m.slot + 1)) + ' ' + m.type +
      (m.remain === null ? '' : ' ' + m.remain + '%'));
    view.mats.hidden = mats.length === 0;
    if (mats.length) setText(view.mats, mats.join(' · '));
    visible.push(view.row);
  }
  for (const key of deviceViews.keys()) if (!activeKeys.has(key)) deviceViews.delete(key);
  if (!visible.length) {
    visible.push(rows.querySelector('.results-empty') || el('li', '没有匹配的打印机', 'detail results-empty'));
  }
  let changed = rows.children.length !== visible.length;
  visible.forEach((row,index)=>{
    const at = rows.children[index];
    if (at !== row) {
      rows.insertBefore(row, at ?? null);
      changed = true;
    }
  });
  while (rows.children.length > visible.length) rows.lastElementChild.remove();
  if (fromFilter && changed) reveal(rows, 3, .81, 145);
}

async function refresh(feedback=false) {
  if (statusPending) return;
  statusPending=true;
  if (feedback) by('refresh').setAttribute('aria-busy','true');
  try {
    const data = await api('/api/status'); const first = account === null;
    const downgraded = account?.role !== data.account.role;
    const groupsChanged = first || JSON.stringify(groups) !== JSON.stringify(data.groups);
    account = data.account; devices = data.devices; groups = data.groups;
    by('account').hidden = false; by('board').hidden = false; by('login-panel').hidden = true;
    by('account-name').textContent = account.username + (account.role === 'operator' ? ' · 申请人' : ' · 查看者');
    by('request').hidden = account.role !== 'operator';
    if (groupsChanged) {
      groupOptions(by('device-group'), '全部分组');
      groupOptions(by('request-group'), '任意分组');
    }
    setText(by('refreshed'), '更新于 ' + new Date().toLocaleTimeString('zh-CN', {hour12:false}));
    showOverview();
    showDevices();
    if (feedback) reveal(first ? by('board') : by('refreshed'), 4, .68, 170);
    if (first) await loadFiles(false);
    else if (downgraded) showFiles();
  } catch (error) {
    if (error.status === 401) loggedOut(account ? '会话已失效，请重新登录' : '');
    else if (account) quiet(error.message); else by('login-message').textContent = error.message;
  } finally { statusPending=false; by('refresh').removeAttribute('aria-busy'); }
}

function describe(file) { return file.name + (file.plate === null ? '' : ' · 盘 ' + file.plate); }
function updateFileSelection() {
  for (const button of by('files').querySelectorAll('.files-select')) {
    button.setAttribute('aria-pressed',String(button.dataset.plate === selected?.plate_id));
  }
}
function showFiles(feedback=false) {
  const list = by('files');
  const current = JSON.stringify([account?.role,files]);
  by('more-files').hidden = !more;
  if (current === lastFileView) return;
  lastFileView = current;
  const fragment = document.createDocumentFragment();
  for (const file of files) {
    const row = el('li');
    const materials = file.materials.map(m => m.type + (m.grams === null ? '' : ' ' + m.grams + ' g')).join(' · ');
    const label = materials || (file.seconds === null ? '' : '约 ' + Math.round(file.seconds / 60) + ' 分钟');
    if (account?.role === 'operator') {
      const button = el('button', undefined, 'files-select'); button.type = 'button';
      button.dataset.plate = file.plate_id;
      button.append(el('strong', describe(file)), el('span', label, 'detail'));
      button.addEventListener('click', () => {
        if (selected?.plate_id === file.plate_id) return;
        selected = file;
        setText(by('selected-file'), describe(file));
        by('submit').disabled = false;
        updateFileSelection();
        reveal(by('selected-file'), 2, .64, 150);
      });
      row.append(button);
    } else {
      row.className='card'; row.append(el('strong', describe(file)), el('p', label, 'detail'));
    }
    fragment.append(row);
  }
  if (!fragment.childElementCount) fragment.append(el('li', '没有匹配的切片文件', 'detail'));
  list.replaceChildren(fragment);
  updateFileSelection();
  if (feedback) reveal(list, 3, .78, 150);
}

async function loadFiles(add, feedback=false) {
  if (!account) return;
  const epoch = ++fileEpoch, start = add ? offset : 0;
  by('more-files').disabled = true;
  try {
    const query = new URLSearchParams({q:by('file-search').value, offset:String(start)});
    const result = await api('/api/plates?' + query);
    if (epoch !== fileEpoch || !account) return;
    files = add ? files.concat(result.plates) : result.plates;
    offset = start + result.plates.length; more = result.more; showFiles(feedback);
  } catch (error) {
    if (epoch !== fileEpoch) return;
    if (error.status === 401) loggedOut('会话已失效，请重新登录'); else quiet(error.message);
  } finally {
    if (epoch === fileEpoch) by('more-files').disabled = false;
  }
}

by('login').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.currentTarget, button = form.querySelector('button');
  button.disabled = true; by('login-message').textContent = '';
  try {
    await api('/api/login', {username:form.username.value, password:form.password.value});
    form.password.value = ''; await refresh(true);
  } catch (error) { by('login-message').textContent = error.message; }
  finally { button.disabled = false; }
});
by('logout').addEventListener('click', async () => {
  try { await api('/api/logout', {}); loggedOut(); reveal(by('login-panel'), 4, .7, 170); }
  catch (error) { if (error.status === 401) loggedOut(); else quiet(error.message); }
});
by('request').addEventListener('submit', async event => {
  event.preventDefault();
  if (!selected || account?.role !== 'operator') return;
  by('submit').disabled = true; quiet('');
  try {
    const result = await api('/api/request', {plate_id:selected.plate_id, copies:Number(by('copies').value),
                                              group:by('request-group').value});
    quiet(result.message + (result.id ? '（申请编号 ' + result.id + '）' : ''), true);
    selected = null; setText(by('selected-file'), '请选择一个文件'); updateFileSelection();
  } catch (error) {
    if (error.status === 401) loggedOut('会话已失效，请重新登录'); else quiet(error.message);
  } finally { by('submit').disabled = selected === null; }
});
by('refresh').addEventListener('click', () => refresh(true));
by('device-group').addEventListener('change', () => showDevices(true));
by('device-search').addEventListener('input', () => showDevices(true));
by('file-search').addEventListener('input', () => {
  clearTimeout(fileTimer); fileTimer=setTimeout(() => loadFiles(false, true), 260);
});
by('more-files').addEventListener('click', () => loadFiles(true, true));
setInterval(() => { if (account && !document.hidden) refresh(); }, 30000);
refresh();
"""


ASSETS = {
    "/": (_HTML.encode("utf-8"), "text/html; charset=utf-8"),
    "/board.css": (_CSS.encode("utf-8"), "text/css; charset=utf-8"),
    "/board.js": (_JS.encode("utf-8"), "text/javascript; charset=utf-8"),
}

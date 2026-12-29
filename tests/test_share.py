import hashlib
import http.client
import json
import os
import re
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from farm import share

VIEWER = ("viewer.demo", "viewer demonstration secret")
OPERATOR = ("operator.demo", "operator demonstration secret")
HOST = "127.0.0.1"
DEVICE_HOST = "192.0.2.99"
DEVICE_SERIAL = "039D3M000000001"
RAW_PLATE = "b" * 64 + ":7"
PRIVATE_PATH = "D:/Private/only-local.gcode.3mf"


class ShareHTTPTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        self.requests = []
        self.device_data = [
            {
                "name": "一号机",
                "group": "结构组",
                "state": "printing",
                "fresh": True,
                "host": DEVICE_HOST,
                "serial": DEVICE_SERIAL,
                "profile": PRIVATE_PATH,
                "address": DEVICE_HOST,
                "id": "private-device-id",
                "camera": "private-camera-url",
                "code": "never-send-code",
                "password": "never-send-pass",
                "task": "private-task-name",
                "progress": 42,
                "remaining": 8,
                "slots": [
                    {
                        "slot": 0,
                        "type": "PETG",
                        "present": True,
                        "color": "A1B2C3FF",
                        "remain": 60,
                        "setting_id": "private-material-id",
                        "tag_uid": "private-tag",
                    }
                ],
            },
            {
                "name": f"设备 {DEVICE_HOST}",
                "group": "结构组",
                "state": "idle",
                "fresh": True,
            },
        ]
        self.plate_data = [
            {
                "id": RAW_PLATE,
                "name": "托架",
                "plate": 7,
                "folder": "原件内部目录",
                "path": PRIVATE_PATH,
                "sha256": "b" * 64,
                "seconds": 1250,
                "filaments": [{"type": "PETG", "color": "A1B2C3", "grams": 60, "path": PRIVATE_PATH}],
            }
        ]
        patcher = patch.object(share, "HASH_ROUNDS", 500)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = share.ShareService(
            self.root, lambda: self.device_data, lambda: self.plate_data, self.record
        )
        self.addCleanup(self.service.stop)
        self.service.accounts.upsert(VIEWER[0], "viewer", True, VIEWER[1])
        self.service.accounts.upsert(OPERATOR[0], "operator", True, OPERATOR[1])
        self.origin = self.service.start(HOST, 0)
        self.port = urlsplit(self.origin).port
        self.context = ssl.create_default_context(cafile=str(self.service.certificate_path))

    def record(self, user, plate, copies, group):
        self.requests.append((user, plate, copies, group))
        return "new-request-123"

    def call(self, url, *, method="GET", payload=None, cookie="", csrf=None, origin=None, extra=None):
        headers = dict(extra or {})
        body = None
        if cookie:
            headers["Cookie"] = cookie
        if csrf is not None:
            headers["X-CSRF-Token"] = csrf
        if method == "POST":
            headers.setdefault("Origin", self.origin if origin is None else origin)
            headers.setdefault("Content-Type", "application/json")
            body = json.dumps(payload).encode() if not isinstance(payload, bytes) else payload
        connection = http.client.HTTPSConnection(HOST, self.port, context=self.context, timeout=3)
        try:
            connection.request(method, url, body=body, headers=headers)
            result = connection.getresponse()
            raw = result.read()
            decoded = (
                json.loads(raw)
                if result.getheader("Content-Type", "").startswith("application/json")
                else raw
            )
            return result.status, decoded, dict(result.getheaders())
        finally:
            connection.close()

    def login(self, credentials=VIEWER):
        status, _, headers = self.call(
            "/api/login", method="POST", payload={"username": credentials[0], "password": credentials[1]}
        )
        self.assertEqual(status, 200)
        self.assertIn("Secure; HttpOnly; SameSite=Strict", headers["Set-Cookie"])
        self.assertTrue(headers["Set-Cookie"].startswith(share.COOKIE + "="))
        return headers["Set-Cookie"].split(";", 1)[0]

    def data(self, cookie):
        status, body, headers = self.call("/api/status", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        return body

    def choose(self, cookie):
        status, body, _ = self.call("/api/plates?q=%E6%89%98%E6%9E%B6", cookie=cookie)
        self.assertEqual(status, 200)
        return body["plates"][0]["plate_id"]

    def test_anonymous_access_and_crypto(self):
        status, page, headers = self.call("/")
        self.assertEqual(status, 200)
        self.assertIn("A1 农场共享看板".encode(), page)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.call("/api/status")[0], 401)
        self.assertEqual(self.call("/api/plates")[0], 401)
        self.assertEqual(self.call("/api/request", method="POST", payload={})[0], 401)
        self.assertEqual(self.call("/api/admin/accounts")[0], 404)
        self.assertEqual(self.call("/sharing/%E8%B4%A6%E5%8F%B7.json")[0], 404)
        no_trust = http.client.HTTPSConnection(
            HOST, self.port, context=ssl.create_default_context(), timeout=3
        )
        self.addCleanup(no_trust.close)
        with self.assertRaises(ssl.SSLCertVerificationError):
            no_trust.request("GET", "/")
        payload = self.service.certificate_path.read_text(encoding="ascii")
        expected = hashlib.sha256(ssl.PEM_cert_to_DER_cert(payload)).digest().hex(":").upper()
        self.assertEqual(self.service.fingerprint, expected)

    def test_only_whitelisted_fields_and_display_names_leave_host(self):
        cookie = self.login()
        state = self.data(cookie)
        status, files, _ = self.call("/api/plates?q=PETG", cookie=cookie)
        self.assertEqual(status, 200)
        full = json.dumps([state, files], ensure_ascii=False)
        for leak in (
            DEVICE_HOST,
            DEVICE_SERIAL,
            PRIVATE_PATH,
            RAW_PLATE,
            "private-",
            "never-send",
            "原件内部目录",
            '"serial"',
            '"camera"',
            '"host"',
            '"path"',
            '"sha256"',
        ):
            self.assertNotIn(leak, full)
        self.assertEqual(state["devices"][0]["name"], "一号机")
        self.assertEqual(state["devices"][1]["name"], "打印机 2")
        self.assertEqual(state["devices"][0]["materials"][0]["remain"], 60)
        self.assertEqual(files["plates"][0]["plate"], 7)
        self.assertRegex(files["plates"][0]["plate_id"], "^[0-9a-f]{64}$")

    def test_viewer_cannot_create_request(self):
        cookie = self.login()
        state = self.data(cookie)
        result = self.call(
            "/api/request",
            method="POST",
            cookie=cookie,
            csrf=state["account"]["csrf"],
            payload={"plate_id": self.choose(cookie), "copies": 2, "group": state["groups"][0]["id"]},
        )
        self.assertEqual(result[0], 403)
        self.assertEqual(self.requests, [])

    def test_operator_requires_same_origin_csrf_and_known_file_and_group(self):
        cookie = self.login(OPERATOR)
        state = self.data(cookie)
        csrf = state["account"]["csrf"]
        allowed = {"plate_id": self.choose(cookie), "copies": 2, "group": state["groups"][0]["id"]}
        for opts in (
            {"origin": "https://outside.invalid", "csrf": csrf},
            {"origin": "", "csrf": csrf},
            {"csrf": None},
            {"csrf": csrf, "extra": {"Host": "wrong.example"}},
            {"csrf": csrf, "extra": {"Sec-Fetch-Site": "cross-site"}},
        ):
            self.assertEqual(
                self.call("/api/request", method="POST", cookie=cookie, payload=allowed, **opts)[0], 403
            )
        for payload in (
            {**allowed, "plate_id": "a" * 64},
            {**allowed, "plate_id": RAW_PLATE},
            {**allowed, "group": "a" * 64},
            {**allowed, "copies": True},
            {**allowed, "copies": 101},
            {**allowed, "file": "../private"},
        ):
            self.assertEqual(
                self.call("/api/request", method="POST", cookie=cookie, csrf=csrf, payload=payload)[0], 400
            )
        self.assertEqual(self.requests, [])
        self.service.server.runtime.rate.buckets.clear()
        status, reply, _ = self.call("/api/request", method="POST", cookie=cookie, csrf=csrf, payload=allowed)
        self.assertEqual(status, 202)
        self.assertEqual(reply["id"], "new-request-123")
        self.assertIn("等待本机批准", reply["message"])
        self.assertEqual(self.requests, [(OPERATOR[0], RAW_PLATE, 2, "结构组")])

    def test_account_changes_logout_and_removal_invalidate_sessions(self):
        cookie = self.login()
        self.service.accounts.revoke(VIEWER[0])
        self.assertEqual(self.call("/api/status", cookie=cookie)[0], 401)
        cookie = self.login()
        csrf = self.data(cookie)["account"]["csrf"]
        self.assertEqual(
            self.call("/api/logout", method="POST", payload={}, cookie=cookie, csrf=csrf)[0], 200
        )
        self.assertEqual(self.call("/api/status", cookie=cookie)[0], 401)
        cookie = self.login(OPERATOR)
        self.service.accounts.upsert(OPERATOR[0], "viewer", False)
        self.assertEqual(self.call("/api/status", cookie=cookie)[0], 401)
        self.assertEqual(
            self.call(
                "/api/login", method="POST", payload={"username": OPERATOR[0], "password": OPERATOR[1]}
            )[0],
            401,
        )
        self.service.accounts.upsert(OPERATOR[0], "viewer", True)
        updated = self.login(OPERATOR)
        self.assertEqual(self.data(updated)["account"]["role"], "viewer")
        self.service.accounts.delete(OPERATOR[0])
        self.assertEqual(self.call("/api/status", cookie=updated)[0], 401)

    def test_json_bounds_rate_and_file_pagination(self):
        self.assertEqual(self.call("/api/login", method="POST", payload=b"a" * 4097)[0], 400)
        self.assertEqual(
            self.call("/api/login", method="POST", payload={}, extra={"Content-Type": "text/plain"})[0], 415
        )
        cookie = self.login()
        self.plate_data.extend(
            {"id": f"unit:{index}", "name": f"板 {index}", "plate": index} for index in range(1, 59)
        )
        status, first, _ = self.call("/api/plates?q=&offset=0", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(len(first["plates"]), 48)
        self.assertTrue(first["more"])
        _, second, _ = self.call("/api/plates?offset=48", cookie=cookie)
        self.assertEqual(len(second["plates"]), 11)
        self.assertFalse(second["more"])
        for _ in range(11):
            self.assertEqual(
                self.call(
                    "/api/login",
                    method="POST",
                    payload={"username": "invalid", "password": "invalid.long.password"},
                )[0],
                401,
            )
        self.assertEqual(
            self.call(
                "/api/login",
                method="POST",
                payload={"username": "invalid", "password": "invalid.long.password"},
            )[0],
            429,
        )

    def test_files_stay_in_sharing_and_listener_is_stopped(self):
        folder = self.root / "sharing"
        self.assertEqual(
            {path.name for path in folder.iterdir()},
            {"账号.json", "共享证书.pem", "共享私钥.pem", "监听设置.json"},
        )
        contents = (folder / "账号.json").read_text(encoding="utf-8")
        self.assertNotIn(VIEWER[1], contents)
        self.assertNotIn(OPERATOR[1], contents)
        records = json.loads(contents)["accounts"]
        for user, password in (VIEWER, OPERATOR):
            row = records[user]
            expected = hashlib.pbkdf2_hmac(
                "sha256", password.encode(), bytes.fromhex(row["salt"]), share.HASH_ROUNDS
            )
            self.assertEqual(row["hash"], expected.hex())
        self.assertNotEqual(records[VIEWER[0]]["salt"], records[OPERATOR[0]]["salt"])

        before = self.service.fingerprint
        self.service.stop()
        self.assertFalse(self.service.is_running())
        with self.assertRaises(OSError):
            self.call("/")
        self.service.start(HOST, 0)
        self.assertEqual(self.service.fingerprint, before)


class ShareDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_modeless_window_hides_and_shutdown_stops_loopback(self):
        from farm.share_ui import ShareDialog

        with tempfile.TemporaryDirectory() as root, patch.object(share, "HASH_ROUNDS", 500):
            dialog = ShareDialog(Path(root), list, list, lambda *_: "")
            self.addCleanup(dialog.shutdown)
            dialog.show()
            self.app.processEvents()
            self.assertFalse(dialog.is_running())
            self.assertEqual(dialog.address.currentData(), "")
            dialog.service.accounts.upsert(VIEWER[0], "viewer", True, VIEWER[1])
            dialog._reload()
            self.assertEqual(dialog.table.rowCount(), 1)
            dialog.address.setCurrentIndex(dialog.address.findData(HOST))
            start = dialog.service.start
            with patch.object(dialog.service, "start", side_effect=lambda host, _port: start(host, 0)):
                dialog.start_button.click()
            self.assertTrue(dialog.is_running())
            self.assertTrue(re.fullmatch(r"[0-9A-F]{2}(?::[0-9A-F]{2}){31}", dialog.fingerprint.text()))
            dialog.close()
            self.assertFalse(dialog.isVisible())
            self.assertTrue(dialog.is_running())
            dialog.show()
            dialog.shutdown()
            self.assertFalse(dialog.is_running())
            self.assertEqual(dialog.url.text(), "")

    def test_rejects_wildcard_and_public_addresses(self):
        for address in ("0.0.0.0", "8.8.8.8", "169.254.1.5", "127.0.0.2", "224.0.0.1", "::1", "localhost"):
            with self.subTest(address=address), self.assertRaises(share.ShareError):
                share.validate_address(address)
        self.assertEqual(share.validate_address("192.168.11.5"), "192.168.11.5")


if __name__ == "__main__":
    unittest.main()

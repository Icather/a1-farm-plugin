import ftplib
import json
import socket
import ssl
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

from farm import lan


HOST = "192.0.2.8"
SERIAL = "039012345678901"
CODE = "simcode0"
REPORT_TOPIC = f"device/{SERIAL}/report"


def data(**fields):
    return {
        "print": {
            "command": "push_status",
            "gcode_state": "IDLE",
            "bed_temper": 27.5,
            "nozzle_temper": 31,
            "mc_percent": 0,
            **fields,
        }
    }


def options(**changes):
    return {
        "bed_leveling": True,
        "flow_cali": False,
        "timelapse": True,
        "use_ams": False,
        "ams_mapping": [],
        "name": "中文任务",
        "md5": "a" * 32,
        **changes,
    }


def target(timeout=0.02):
    return lan.Lan(HOST, SERIAL, CODE, ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), timeout=timeout)


class BuildTests(unittest.TestCase):
    def test_start_plate_and_flags(self):
        body = lan.build_start("part.gcode.3mf", 3, options(use_ams=True, ams_mapping=[1, -1, 0]))["print"]
        self.assertEqual(body["url"], "file:///sdcard/part.gcode.3mf")
        self.assertEqual(body["param"], "Metadata/plate_3.gcode")
        self.assertEqual(body["subtask_name"], "中文任务")
        self.assertEqual(body["md5"], "a" * 32)
        self.assertEqual(body["ams_mapping"], [1, -1, 0])
        self.assertIs(body["bed_leveling"], True)

    def test_start_rejects_unsafe_paths_and_options(self):
        for name in ("../x.3mf", "foo\\x.3mf", "/x.3mf", "x\r\n.3mf", "%2ex.3mf", "x.gcode", "x.3mf "):
            with self.subTest(name=name), self.assertRaises(ValueError):
                lan.build_start(name, 1, options())
        for changes in (
            {"md5": "0"},
            {"bed_leveling": 1},
            {"use_ams": True},
            {"ams_mapping": [0]},
            {"use_ams": True, "ams_mapping": [4]},
            {"use_ams": True, "ams_mapping": [True]},
            {"unlisted": 1},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                lan.build_start("part.3mf", 1, options(**changes))
        for plate in (True, 0, -1, "1"):
            with self.subTest(plate=plate), self.assertRaises(ValueError):
                lan.build_start("part.3mf", plate, options())

    def test_control_whitelist_and_values(self):
        for action, params, scope, fields in (
            ("stop", {}, "print", {"command": "stop", "param": ""}),
            ("pause", {}, "print", {"command": "pause"}),
            ("resume", {}, "print", {"command": "resume"}),
            (
                "light",
                {"on": False},
                "system",
                {"command": "ledctrl", "led_node": "chamber_light", "led_mode": "off"},
            ),
            ("speed", {"level": 4}, "print", {"command": "print_speed", "param": "4"}),
            ("bed_temp", {"temp": 100}, "print", {"command": "gcode_line", "param": "M140 S100\n"}),
            ("nozzle_temp", {"temp": 222}, "print", {"command": "gcode_line", "param": "M104 S222\n"}),
            ("unload", {}, "print", {"command": "ams_change_filament", "target": 255, "slot_id": 255}),
            ("filament", {"slot": 3}, "print", {"command": "ams_change_filament", "target": 3, "slot_id": 3}),
            (
                "calibrate",
                {"bed_leveling": True, "vibration": False, "motor_noise": True},
                "print",
                {"command": "calibration", "option": 10},
            ),
            (
                "ams_auto_switch",
                {"enabled": True},
                "print",
                {"command": "print_option", "auto_switch_filament": True},
            ),
        ):
            with self.subTest(action=action):
                body = lan.build_control(action, params)[scope]
                for key, actual in fields.items():
                    self.assertEqual(body[key], actual)

    def test_rejects_invalid_control_inputs(self):
        for action, params in (
            ("gcode", {"param": "M112"}),
            ("resume", {"param": ""}),
            ("light", {"on": "true"}),
            ("speed", {"level": 0}),
            ("nozzle_temp", {"temp": "20\nM112"}),
            ("nozzle_temp", {"temp": 301}),
            ("bed_temp", {"temp": 101}),
            ("bed_temp", {"temp": True}),
            ("filament", {"slot": 4}),
            ("calibrate", {"bed_leveling": False, "vibration": False, "motor_noise": False}),
        ):
            with self.subTest(action=action, params=params), self.assertRaises(ValueError):
                lan.build_control(action, params)

    def test_filament_settings_virtual_and_ams(self):
        fields = dict(
            slot=None,
            material="PLA",
            color="Bbaa11",
            filament_id="GFA00",
            setting_id="GFSA00",
            nozzle_temp_min=190,
            nozzle_temp_max=230,
        )
        virtual = lan.build_control("filament_set", fields)["print"]
        self.assertEqual((virtual["ams_id"], virtual["slot_id"], virtual["tray_id"]), (255, 0, 254))
        self.assertEqual((virtual["tray_type"], virtual["tray_color"]), ("PLA", "BBAA11FF"))
        ams = lan.build_control("filament_set", {**fields, "slot": 2})["print"]
        self.assertEqual((ams["ams_id"], ams["slot_id"], ams["tray_id"]), (0, 2, 2))
        with self.assertRaises(ValueError):
            lan.build_control("filament_set", {**fields, "nozzle_temp_max": 189})


class FakeMqtt:
    def __init__(self, *args, **kwargs):
        self.connect_args = None
        self.context = None
        self.subscribed = []
        self.published = []
        self.pending = []
        self.configuration = kwargs
        self.disconnected = False
        self.login_failure = False
        self.sub_failure = False
        self.reply = lambda _body: []

    def tls_set_context(self, context):
        self.context = context

    def username_pw_set(self, username, password):
        assert (username, password) == ("bblp", CODE)

    def connect(self, host, port, keepalive):
        self.connect_args = (host, port)
        self.pending.append(
            lambda: self.on_connect(self, None, {}, SimpleNamespace(is_failure=self.login_failure), None)
        )
        return 0

    def subscribe(self, topic, qos):
        self.subscribed.append((topic, qos))
        self.pending.append(
            lambda: self.on_subscribe(self, None, 7, [SimpleNamespace(is_failure=self.sub_failure)], None)
        )
        return 0, 7

    def publish(self, topic, wire, qos, retain):
        body = json.loads(wire)
        self.published.append((topic, body, qos, retain))
        self.pending.extend(self.reply(body))
        return SimpleNamespace(rc=0, is_published=lambda: True)

    def looping_message(self, payload, topic=REPORT_TOPIC, retain=False, dup=False):
        return lambda: self.on_message(
            self,
            None,
            SimpleNamespace(
                payload=payload if isinstance(payload, bytes) else json.dumps(payload).encode(),
                topic=topic,
                retain=retain,
                dup=dup,
            ),
        )

    def loop(self, timeout):
        if self.pending:
            self.pending.pop(0)()
        return 0

    def disconnect(self):
        self.disconnected = True
        return 0


class MqttTests(unittest.TestCase):
    def setUp(self):
        self.printer = target()
        self.client = FakeMqtt()
        patcher = patch("paho.mqtt.client.Client", return_value=self.client)
        self.factory = patcher.start()
        self.addCleanup(patcher.stop)

    def test_status_waits_for_full_nonretained_report(self):
        complete = data(msg=0, ams={"raw": ["retained fields"]}, other_field=[1, 2, 3])

        def reports(_request):
            msg = self.client.looping_message
            return [
                msg(complete, topic="device/wrong/report"),
                msg(complete, retain=True),
                msg(complete, dup=True),
                msg(b"\xff"),
                msg(data(msg=1)),
                msg({"print": {"command": "push_status", "gcode_state": "RUNNING"}}),
                msg(complete),
            ]

        self.client.reply = reports
        self.assertEqual(self.printer.status(), complete["print"])
        self.assertEqual(self.client.connect_args, (HOST, 8883))
        self.assertEqual(self.client.subscribed, [(REPORT_TOPIC, 0)])
        topic, sent, qos, retain = self.client.published[0]
        self.assertEqual((topic, qos, retain), (f"device/{SERIAL}/request", 0, False))
        self.assertEqual(sent["pushing"]["command"], "pushall")
        self.assertTrue(self.client.context.check_hostname)
        self.assertFalse(self.factory.call_args.kwargs["reconnect_on_failure"])
        self.assertTrue(self.client.disconnected)

    def test_firmware_reads_exact_response_ignoring_stale_and_noncontroller_fields(self):
        def reports(request):
            info = request["info"]
            self.assertEqual(info["command"], "get_version")
            msg = self.client.looping_message
            valid = {
                **info,
                "module": [
                    {"name": "esp32", "sw_ver": "1.0"},
                    {"name": "ota", "sw_ver": "01.02.03.04", "sn": "private"},
                ],
            }
            return [
                msg({"info": {**valid, "sequence_id": "old", "module": []}}),
                msg({"info": valid}, retain=True),
                msg({"info": valid}),
            ]

        self.client.reply = reports
        self.assertEqual(self.printer.firmware(), "01.02.03.04")
        self.assertEqual(len(self.client.published), 1)

    def test_no_firmware_guess_when_controller_not_reported(self):
        self.client.reply = lambda req: [
            self.client.looping_message(
                {"info": {**req["info"], "module": [{"name": "ams", "sw_ver": "2.0"}]}}
            )
        ]
        with self.assertRaises(lan.LanError):
            self.printer.firmware()

    def test_publish_without_device_reply_remains_unknown(self):
        self.assertEqual(self.printer.start("part.3mf", 1, options())["status"], "unknown")
        self.assertEqual(len(self.client.published), 1)
        self.assertTrue(self.client.disconnected)

    def test_command_uses_topic_sequence_and_command_to_match_ack(self):
        def reports(request):
            sent = request["print"]
            msg = self.client.looping_message
            same = {"command": sent["command"], "sequence_id": sent["sequence_id"]}
            return [
                msg({"print": {**same, "result": "success"}}, retain=True),
                msg({"print": {**same, "command": "resume", "result": "success"}}),
                msg({"print": {**same, "sequence_id": "0", "result": "success"}}),
                msg({"print": {**same, "result": "fail", "reason": CODE}}),
            ]

        self.client.reply = reports
        outcome = self.printer.control("pause", {})
        self.assertEqual(outcome["status"], "rejected")
        self.assertNotIn(CODE, outcome["message"])
        self.assertEqual(len(self.client.published), 1)

    def test_guard_can_revoke_after_subscription_before_publish(self):
        from contextlib import contextmanager

        @contextmanager
        def revoked():
            raise ValueError("revoked by operator")
            yield

        self.printer.publish_guard = revoked
        with self.assertRaisesRegex(ValueError, "revoked"):
            self.printer.start("part.3mf", 2, options())
        self.assertFalse(self.client.published)

    def test_start_accepts_explicit_matched_device_ack(self):
        self.client.reply = lambda request: [
            self.client.looping_message(
                {
                    "print": {
                        "command": "project_file",
                        "sequence_id": int(request["print"]["sequence_id"]),
                        "result": "SUCCESS",
                    }
                }
            )
        ]
        self.assertEqual(self.printer.start("part.3mf", 2, options())["status"], "accepted")
        self.assertEqual(len(self.client.published), 1)

    def test_login_and_subscription_rejection_send_nothing(self):
        self.client.login_failure = True
        outcome = self.printer.control("stop", {})
        self.assertEqual(outcome["status"], "rejected")
        self.assertIn("授权", outcome["message"])
        self.assertEqual(self.client.published, [])

        other = FakeMqtt()
        other.sub_failure = True
        self.factory.return_value = other
        with self.assertRaises(lan.LanAuthorizationError):
            self.printer.status()
        self.assertEqual(other.published, [])

    def test_status_timeout_raises_without_returning_a_delta(self):
        self.client.reply = lambda _request: [self.client.looping_message(data(msg=1))]
        with self.assertRaises(lan.LanError):
            self.printer.status()

    def test_context_identity_is_required(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.serial = SERIAL
        with self.assertRaises(lan.LanAuthorizationError):
            lan.Lan(HOST, SERIAL, CODE, context)
        context.verify_mode = ssl.CERT_NONE
        with self.assertRaises(lan.LanAuthorizationError):
            lan.Lan(HOST, SERIAL, CODE, context)
        with self.assertRaises(lan.LanAuthorizationError):
            lan.Lan(HOST, SERIAL, "", ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))

    def test_allows_only_specific_serial_verified_context(self):
        class PrinterSocket(ssl.SSLSocket):
            pass

        class PrinterTLS(ssl.SSLContext):
            sslsocket_class = PrinterSocket

        module = SimpleNamespace(PrinterTLS=PrinterTLS, PrinterSocket=PrinterSocket)
        with patch.dict(sys.modules, {"a1risk": SimpleNamespace(), "a1risk.local_printer": module}):
            context = PrinterTLS(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.serial = SERIAL
            self.assertEqual(lan.Lan(HOST, SERIAL, CODE, context).serial, SERIAL)
            with self.assertRaises(lan.LanAuthorizationError):
                lan.Lan(HOST, "039999999999999", CODE, context)
            context.sslsocket_class = ssl.SSLSocket
            with self.assertRaises(lan.LanAuthorizationError):
                lan.Lan(HOST, SERIAL, CODE, context)

    def test_firmware_aware_controls(self):
        with patch.object(self.printer, "_exchange") as exchange:
            exchange.side_effect = [
                data(fun="8000000000")["print"],
                {"status": "accepted", "message": "reply"},
                data(ams={"ams": [{"id": "0"}], "tray_now": "2"})["print"],
                {"status": "accepted", "message": "reply"},
                data(gcode_state="RUNNING")["print"],
                data(ams={"ams": []})["print"],
            ]
            self.printer.control("bed_temp", {"temp": 50})
            self.printer.control("unload", {})
            self.assertEqual(
                self.printer.control(
                    "calibrate", dict(bed_leveling=True, vibration=False, motor_noise=False)
                )["status"],
                "rejected",
            )
            self.assertEqual(self.printer.control("filament", {"slot": 0})["status"], "rejected")
        self.assertEqual(exchange.call_args_list[1].args[0]["print"], {"command": "set_bed_temp", "temp": 50})
        self.assertEqual(exchange.call_args_list[3].args[0]["print"]["ams_id"], 0)

    def test_ams_load_checks_filament_and_uses_reported_temperatures(self):
        slots = [
            {"id": "0", "nozzle_temp_min": "190", "nozzle_temp_max": "230"},
            {"id": "3", "nozzle_temp_min": "225", "nozzle_temp_max": "255"},
        ]
        report = data(ams={"ams": [{"id": "0", "tray": slots}], "tray_exist_bits": "0x9", "tray_now": "0"})[
            "print"
        ]
        with patch.object(
            self.printer, "_exchange", side_effect=[report, {"status": "accepted"}, report]
        ) as exchange:
            self.assertEqual(self.printer.control("filament", {"slot": 3})["status"], "accepted")
            self.assertEqual(self.printer.control("filament", {"slot": 1})["status"], "rejected")
        body = exchange.call_args_list[1].args[0]["print"]
        self.assertEqual((body["curr_temp"], body["tar_temp"]), (210, 240))


class StoreTransferTests(unittest.TestCase):
    def setUp(self):
        self.storage = lan._Storage(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), timeout=12)
        self.data_socket = MagicMock()
        self.data_socket.__enter__.return_value = self.data_socket
        self.storage.voidcmd = Mock()
        self.storage.transfercmd = Mock(return_value=self.data_socket)
        self.storage.getline = Mock(return_value="226 Transfer complete")
        self.progress = Mock()

    def store(self):
        return self.storage.storbinary(
            "STOR stage.part", BytesIO(b"abcdef"), blocksize=2, callback=self.progress
        )

    def assert_sent_once(self):
        self.storage.voidcmd.assert_called_once_with("TYPE I")
        self.storage.transfercmd.assert_called_once_with("STOR stage.part", None)
        chunks = [call(b"ab"), call(b"cd"), call(b"ef")]
        self.assertEqual(self.data_socket.sendall.call_args_list, chunks)
        self.assertEqual(self.progress.call_args_list, chunks)

    def test_close_timeout_requires_completion_after_data_socket_closes(self):
        self.data_socket.unwrap.side_effect = TimeoutError("waiting for peer close")

        def completed():
            self.data_socket.__exit__.assert_called_once_with(None, None, None)
            return "226 Transfer complete"

        self.storage.getline.side_effect = completed
        self.assertEqual(self.store(), "226 Transfer complete")
        self.data_socket.settimeout.assert_called_once_with(1.0)
        self.data_socket.unwrap.assert_called_once_with()
        self.storage.getline.assert_called_once_with()
        self.assert_sent_once()

    def test_graceful_close_uses_lower_timeout_and_accepts_250_completion(self):
        self.storage.timeout = 0.5
        self.storage.getline.return_value = "250 Requested file action okay"
        self.assertEqual(self.store(), "250 Requested file action okay")
        self.data_socket.settimeout.assert_called_once_with(0.5)
        self.data_socket.unwrap.return_value.close.assert_called_once_with()
        self.assert_sent_once()

    def test_send_timeout_propagates_without_repeating_the_transfer(self):
        self.data_socket.sendall.side_effect = (None, TimeoutError("sending data"))
        with self.assertRaisesRegex(TimeoutError, "sending data"):
            self.store()
        self.storage.transfercmd.assert_called_once_with("STOR stage.part", None)
        self.assertEqual(self.data_socket.sendall.call_args_list, [call(b"ab"), call(b"cd")])
        self.progress.assert_called_once_with(b"ab")
        self.data_socket.unwrap.assert_not_called()
        self.storage.getline.assert_not_called()

    def test_other_tls_shutdown_error_is_not_treated_as_a_close_timeout(self):
        self.data_socket.unwrap.side_effect = ssl.SSLError("TLS shutdown failed")
        with self.assertRaises(ssl.SSLError):
            self.store()
        self.storage.getline.assert_not_called()
        self.assert_sent_once()

    def test_close_timeout_does_not_accept_unrelated_success_reply(self):
        self.data_socket.unwrap.side_effect = TimeoutError("waiting for peer close")
        self.storage.getline.return_value = "200 Command okay"
        with self.assertRaisesRegex(ftplib.error_reply, "200"):
            self.store()
        self.storage.getline.assert_called_once_with()
        self.assert_sent_once()

    def test_close_timeout_does_not_accept_a_rejected_transfer(self):
        self.data_socket.unwrap.side_effect = TimeoutError("waiting for peer close")
        self.storage.getline.return_value = "426 Connection closed; transfer aborted"
        with self.assertRaisesRegex(ftplib.error_temp, "426"):
            self.store()
        self.storage.getline.assert_called_once_with()
        self.assert_sent_once()

    def test_close_timeout_does_not_accept_a_missing_completion_reply(self):
        self.data_socket.unwrap.side_effect = TimeoutError("waiting for peer close")
        self.storage.getline.side_effect = TimeoutError("waiting for completion reply")
        with self.assertRaisesRegex(TimeoutError, "waiting for completion reply"):
            self.store()
        self.storage.getline.assert_called_once_with()
        self.assert_sent_once()


class FakeStorage:
    verify = lan._Storage.verify

    def __init__(self, files, events, corrupt=False, interrupted=False):
        self.files = files
        self.events = events
        self.corrupt = corrupt
        self.interrupted = interrupted

    def open(self, host, code):
        assert (host, code) == (HOST, CODE)

    def contains(self, name):
        return name in self.files

    def storbinary(self, command, fp, *, blocksize, callback):
        name = command.removeprefix("STOR ")
        self.events.append(("store", name))
        payload = fp.read()
        if self.interrupted:
            self.files[name] = payload[:1]
            raise TimeoutError(CODE)
        self.files[name] = bytes(value ^ 1 for value in payload) if self.corrupt else payload
        for offset in range(0, len(payload), blocksize):
            callback(payload[offset : offset + blocksize])

    def retrbinary(self, command, callback, *, blocksize):
        name = command.removeprefix("RETR ")
        self.events.append(("read", name))
        callback(self.files[name])

    def delete(self, name):
        self.events.append(("delete", name))
        if name not in self.files:
            raise ftplib.error_perm("550 missing")
        del self.files[name]

    def rename(self, source, dest):
        self.events.append(("rename", source, dest))
        self.files[dest] = self.files.pop(source)

    def close(self):
        pass


class FtpsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "part.3mf"
        self.contents = b"test payload" * 20_000
        self.path.write_bytes(self.contents)
        self.files = {}
        self.events = []

    def test_upload_stages_verifies_and_promotes(self):
        store = FakeStorage(self.files, self.events)
        progress = []
        with patch.object(lan, "_Storage", return_value=store):
            uploaded = target().upload(
                self.path, "part.3mf", lambda done, total: progress.append((done, total))
            )
        self.assertEqual(uploaded, "part.3mf")
        self.assertEqual(self.files, {"part.3mf": self.contents})
        stage = self.events[0][1]
        self.assertNotEqual(stage, uploaded)
        self.assertEqual(
            self.events, [("store", stage), ("read", stage), ("rename", stage, uploaded), ("read", uploaded)]
        )
        size = len(self.contents)
        self.assertEqual(progress, [(0, size), (lan._BLOCK_SIZE, size), (size, size)])

    def test_corrupt_upload_is_not_promoted_and_stage_is_cleaned(self):
        store = FakeStorage(self.files, self.events, corrupt=True)
        with (
            patch.object(lan, "_Storage", return_value=store),
            self.assertRaisesRegex(lan.LanError, "SHA-256"),
        ):
            target().upload(self.path, "part.3mf")
        self.assertEqual(self.files, {})
        self.assertEqual([item[0] for item in self.events], ["store", "read", "delete"])

    def test_truncated_final_readback_blocks_success_without_reupload(self):
        store = FakeStorage(self.files, self.events)
        rename = store.rename
        progress = Mock()

        def promote_then_truncate(source, destination):
            rename(source, destination)
            self.files[destination] = self.files[destination][:-1]

        with (
            patch.object(lan, "_Storage", return_value=store) as factory,
            patch.object(store, "rename", side_effect=promote_then_truncate),
            self.assertRaisesRegex(lan.LanError, "SHA-256"),
        ):
            target().upload(self.path, "part.3mf", progress)
        factory.assert_called_once()
        stage = self.events[0][1]
        self.assertEqual(self.events, [
            ("store", stage), ("read", stage), ("rename", stage, "part.3mf"), ("read", "part.3mf")
        ])
        self.assertNotIn(call(len(self.contents), len(self.contents)), progress.call_args_list)

    def test_interrupted_upload_can_restart_and_does_not_leak_credentials(self):
        stores = (
            FakeStorage(self.files, self.events, interrupted=True),
            FakeStorage(self.files, self.events),
            FakeStorage(self.files, self.events),
        )
        with patch.object(lan, "_Storage", side_effect=stores):
            with self.assertRaises(lan.LanError) as first:
                target().upload(self.path, "part.3mf")
            self.assertNotIn(CODE, str(first.exception))
            self.assertEqual(self.files, {})
            self.assertEqual(target().upload(self.path, "part.3mf"), "part.3mf")

    def test_unauthorized_upload_does_not_try_to_reconnect(self):
        store = FakeStorage(self.files, self.events)
        with (
            patch.object(lan, "_Storage", return_value=store) as factory,
            patch.object(store, "storbinary", side_effect=ftplib.error_perm("530 " + CODE)),
        ):
            with self.assertRaises(lan.LanAuthorizationError) as result:
                target().upload(self.path, "part.3mf")
        self.assertIsNone(result.exception.__cause__)
        self.assertNotIn(CODE, str(result.exception))
        factory.assert_called_once()
        self.assertEqual(self.files, {})

    def test_existing_identical_file_is_reused_and_other_contents_are_preserved(self):
        self.files["part.3mf"] = self.contents
        store = FakeStorage(self.files, self.events)
        with patch.object(lan, "_Storage", return_value=store):
            self.assertEqual(target().upload(self.path, "part.3mf"), "part.3mf")
            self.assertEqual(self.events, [("read", "part.3mf")])
            self.path.write_bytes(b"Different file version")
            with self.assertRaises(lan.LanError):
                target().upload(self.path, "part.3mf")
        self.assertEqual(self.files["part.3mf"], self.contents)

    def test_passive_reply_cannot_redirect_connections(self):
        connection = lan._Storage(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), timeout=0.02)
        connection.af = socket.AF_INET
        connection.sock = Mock()
        connection.sock.getpeername.return_value = (HOST, 990)
        with patch.object(
            connection, "sendcmd", return_value="227 Entering Passive Mode (198,51,100,4,195,80)"
        ):
            self.assertEqual(connection.makepasv(), (HOST, 50000))
        with patch.object(connection, "sendcmd", return_value="227 Entering Passive Mode (198,51,100,4,0,0)"):
            with self.assertRaises(ftplib.error_proto):
                connection.makepasv()

    def test_data_transfer_requires_tls_session_reuse(self):
        context = Mock()
        connection = lan._Storage(context, timeout=0.02)
        connection.host = HOST
        connection.sock = SimpleNamespace(session=object())
        connection._prot_p = True
        wrapped = Mock()
        context.wrap_socket.return_value = wrapped
        raw = Mock()
        with patch.object(ftplib.FTP, "ntransfercmd", return_value=(raw, 3)):
            wrapped.session_reused = False
            with self.assertRaises(lan.LanAuthorizationError):
                connection.ntransfercmd("RETR file")
            wrapped.close.assert_called_once_with()
            wrapped.session_reused = True
            self.assertEqual(connection.ntransfercmd("RETR file"), (wrapped, 3))
            context.wrap_socket.assert_called_with(raw, server_hostname=HOST, session=connection.sock.session)


if __name__ == "__main__":
    unittest.main()

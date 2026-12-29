"""Synthetic identity adapters. Neither a socket nor Windows credential storage is used."""

from contextlib import nullcontext
from pathlib import Path
import ssl
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import a1risk.local_printer
from farm import devices
from farm.lan import LanAuthorizationError


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(issubclass(a1risk.local_printer.PrinterTLS, ssl.SSLContext))
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ca = self.temp / "打印机证书.cer"
        self.ca.write_text("fixture", encoding="utf8")
        self.serial, self.host = "039000000000001", "192.168.12.1"
        self.key = devices.source(self.serial)
        self.credentials = MagicMock()
        self.credentials.CredRead.return_value = {"CredentialBlob": "testonly".encode("utf-16-le")}
        self.enterContext(patch.dict(sys.modules, {"win32cred": self.credentials}))
        self.socket = self.enterContext(
            patch.object(
                devices.socket, "create_connection", side_effect=AssertionError("No network in a test")
            )
        )
        self.info = {
            "id": self.key,
            "serial": self.serial,
            "host": self.host,
            "path": self.temp,
            "alias": "模拟设备",
            "source": self.key,
        }
        self.gateway = devices.Gateway(SimpleNamespace(profiles=lambda: [self.info]))

    def modern(self, serial):
        api = SimpleNamespace(
            identity=Mock(return_value=(serial, object())), saved_code=Mock(return_value="testonly")
        )
        self.enterContext(patch("a1risk.local_printer", api))
        return api

    def legacy(self, serial):
        secure = MagicMock()
        secure.getpeercert.return_value = {"subject": ((("commonName", serial),),)}
        context = MagicMock(spec=ssl.SSLContext)
        context.wrap_socket.return_value = nullcontext(secure)
        self.enterContext(patch.object(devices.ssl, "SSLContext", return_value=context))
        self.socket.side_effect = None
        self.socket.return_value = nullcontext(object())
        legacy = SimpleNamespace(PrinterTLS=MagicMock())
        self.enterContext(patch("a1risk.local_printer", legacy))
        return context, legacy.PrinterTLS.return_value

    def test_paired_device_on_newer_host(self):
        api = self.modern(self.serial)
        self.assertEqual(self.gateway._auth(self.info)[:3], (self.host, self.serial, "testonly"))
        api.saved_code.assert_called_once_with(self.host)
        self.credentials.CredRead.assert_not_called()
        self.socket.assert_not_called()

    def test_paired_device_on_older_host_pins_certificate_before_use(self):
        discovery, pinned = self.legacy(self.serial)
        self.assertEqual(self.gateway._auth(self.info), (self.host, self.serial, "testonly", pinned))
        self.assertEqual(pinned.serial, self.serial)
        for ctx in (discovery, pinned):
            ctx.load_verify_locations.assert_called_once_with(cafile=str(self.ca))
        self.credentials.CredRead.assert_called_once()
        self.credentials.CredWrite.assert_not_called()

    def test_wrong_address_rejected_before_lookup_on_either_host(self):
        api = self.modern("039000000000002")
        with self.assertRaises(LanAuthorizationError):
            self.gateway._auth(self.info)
        api.saved_code.assert_not_called()
        self.legacy("039000000000002")
        with self.assertRaises(LanAuthorizationError):
            self.gateway._auth(self.info)
        self.credentials.CredRead.assert_not_called()

    def test_plugin_pair_saves_only_after_status_and_uses_distinct_key(self):
        api = self.modern(self.serial)
        with patch.object(devices, "Lan") as transport:
            transport.return_value.status.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                devices.bind(self.host, self.serial, "testonly", self.ca)
            self.credentials.CredWrite.assert_not_called()
            transport.return_value.status.side_effect = None
            entry = devices.bind(self.host, self.serial, "testonly", self.ca)
            self.assertNotIn("testonly", str(entry))
            self.assertEqual(
                self.credentials.CredWrite.call_args.args[0]["TargetName"], devices._key(self.serial)
            )
            self.assertEqual(self.gateway._auth(entry)[:3], (self.host, self.serial, "testonly"))
            api.saved_code.assert_not_called()
            self.assertEqual(self.credentials.CredRead.call_args.args[0], devices._key(self.serial))

    def test_invalid_identity_is_rejected_without_using_a_code(self):
        self.legacy("not-an-a1")
        with self.assertRaises(LanAuthorizationError):
            self.gateway._auth(self.info)
        self.credentials.CredRead.assert_not_called()

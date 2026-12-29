"""离屏测试网络页。配对、设备凭据和被动广播均使用模拟接口。"""

import csv
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtWidgets
except ImportError:
    QtWidgets = None

if QtWidgets is not None:
    from farm import network_ui as network
    from farm.widgets import Runner, select_rows


SN_A = "039" + "A" * 12
SN_B = "039" + "B" * 12


if QtWidgets is not None:

    class FakeWindow(QtWidgets.QWidget):
        def __init__(self, root):
            super().__init__()
            self.farm = Mock()
            self.farm.root = root
            self.runner = Runner(self)
            self.refresh_view = Mock()


@unittest.skipIf(QtWidgets is None, "PySide6 未安装")
class NetworkPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.window = FakeWindow(self.root)
        self.addCleanup(self.close_window)
        self.page = network.NetworkPage(self.window)
        self.page.resize(830, 530)
        self.window.resize(830, 530)
        self.page.show()
        self.window.show()
        self.connect = Mock(side_effect=AssertionError("测试不得连接设备"))
        patcher = patch.object(network.devices, "passive_discovery", self.connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.devices = [
            {
                "id": "a",
                "name": "同名设备",
                "group": "东区",
                "link": "wifi",
                "host": "192.168.2.12",
                "serial": SN_A,
                "ssid": "Lab",
                "bssid": "11:22:33:44:55:66",
                "wifi": "-56 dBm",
                "channel": "11",
                "latency": 0,
                "drops": 0,
                "state": "idle",
                "origin": "lan",
                "fresh": True,
                "bound": "plugin",
                "high_flow": True,
                "ca": "",
            },
            {
                "id": "b",
                "name": "同名设备",
                "group": "西区",
                "link": "wired",
                "host": "192.168.2.13",
                "serial": SN_B,
                "latency": 102,
                "drops": 3,
                "origin": "history",
                "state": "unknown",
                "bound": "host",
            },
        ]
        self.page.reload(self.devices)

    def close_window(self):
        self.assertTrue(self.window.runner.pool.waitForDone(3500))
        self.window.close()
        self.window.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            self.app.processEvents()
            if time.monotonic() > deadline:
                self.fail("Qt 页面未在预期时间内更新")
            time.sleep(0.01)

    def test_reload_never_pairs_or_discovers_and_filters_by_visible_fields(self):
        self.assertLessEqual(self.page.minimumSizeHint().width(), 830)
        self.assertLessEqual(self.page.minimumSizeHint().height(), 530)
        self.connect.assert_not_called()
        self.window.farm.register.assert_not_called()
        self.window.farm.refresh.assert_not_called()
        self.assertEqual(self.page.grid.rowCount(), 2)
        self.page.links.setCurrentIndex(self.page.links.findData("wired"))
        self.assertEqual(self.page.grid.rowCount(), 1)
        self.assertEqual(self.page.grid.item(0, 0).data(QtCore.Qt.ItemDataRole.UserRole), "b")
        self.assertEqual(self.page.grid.item(0, 6).text(), "—")
        self.assertEqual(self.page.grid.item(0, 7).text(), "—")
        self.page.links.setCurrentIndex(0)
        self.page.ssids.setCurrentIndex(self.page.ssids.findData("Lab"))
        self.page.bssids.setCurrentIndex(self.page.bssids.findData("11:22:33:44:55:66"))
        self.assertEqual(self.page.grid.item(0, 0).data(QtCore.Qt.ItemDataRole.UserRole), "a")
        self.assertEqual(self.page.grid.item(0, 10).text(), "0")
        self.assertEqual(self.page.grid.item(0, 11).text(), "0")
        self.page.groups.setCurrentIndex(self.page.groups.findData("西区"))
        self.assertEqual(self.page.grid.rowCount(), 0)
        self.page.groups.setCurrentIndex(0)
        self.page.ssids.setCurrentIndex(0)
        self.page.bssids.setCurrentIndex(0)
        self.page.search.setText(SN_B)
        self.assertEqual(self.page.grid.rowCount(), 1)
        self.assertEqual(self.page.grid.item(0, 0).data(QtCore.Qt.ItemDataRole.UserRole), "b")

    def test_sorting_and_bulk_group_address_ids_when_names_match(self):
        self.page.grid.sortItems(10, QtCore.Qt.SortOrder.DescendingOrder)
        self.assertEqual(self.page.grid.item(0, 0).data(QtCore.Qt.ItemDataRole.UserRole), "b")
        select_rows(self.page.grid, ("a", "b"))
        with patch.object(QtWidgets.QInputDialog, "getText", return_value=("一组", True)):
            self.page.group_button.click()
        self.wait_for(lambda: self.window.refresh_view.called)
        keys = {call.args[0] for call in self.window.farm.customize.call_args_list}
        self.assertEqual(keys, {"a", "b"})
        self.assertTrue(
            all(call.kwargs == {"group": "一组"} for call in self.window.farm.customize.call_args_list)
        )

    def test_edit_dialog_applies_registration_and_local_note(self):
        def fill():
            dialog = self.page.findChild(network._EditDialog)
            dialog.name.setText("左机")
            dialog.group.setText("备件打印")
            dialog.link.setCurrentIndex(dialog.link.findData("wired"))
            dialog.bed.setCurrentIndex(dialog.bed.findData("Textured PEI Plate"))
            dialog.high_flow.setChecked(True)
            dialog.notes.setText("更换过喷嘴")
            dialog._accept()

        QtCore.QTimer.singleShot(0, fill)
        self.page.edit_device("a")
        self.wait_for(lambda: self.window.refresh_view.called)
        self.window.farm.customize.assert_called_once_with(
            "a",
            name="左机",
            group="备件打印",
            link="wired",
            bed="Textured PEI Plate",
            high_flow=True,
            notes="更换过喷嘴",
        )

    def test_discovery_requires_explicit_click_and_never_pairs_candidate(self):
        self.connect.side_effect = None
        self.connect.return_value = [
            {"host": "192.168.2.20", "serial": SN_A, "unused": "discard"},
            {"host": "8.8.8.8", "serial": SN_B},
        ]
        with patch.object(self.page, "_pair") as prompt:
            self.page._discover()
            self.wait_for(lambda: prompt.called)
        self.connect.assert_called_once_with()
        prompt.assert_called_once_with([{"host": "192.168.2.20", "serial": SN_A}], discovered=True)
        self.window.farm.register.assert_not_called()
        self.window.farm.context.profiles.assert_not_called()

    def test_sequential_pair_uses_masked_explicit_fields_and_sanitizes_failure(self):
        ca = self.root / "本机 CA.pem"
        called = []
        main_thread = threading.get_ident()

        def register(host, serial, code, certificate, name, group):
            called.append((host, serial, threading.get_ident()))
            if host.endswith(".16"):
                raise RuntimeError(f"内部细节禁止显示 {code}")

        self.window.farm.register.side_effect = register

        def fill():
            dialog = self.page.findChild(network._PairDialog)
            dialog._append({"host": "192.168.2.16", "serial": SN_B, "group": "校验"})
            for index, values in enumerate((("192.168.2.15", SN_A), ("192.168.2.16", SN_B))):
                for column, value in enumerate(values):
                    dialog.list.cellWidget(index, column).setText(value)
                field = dialog.list.cellWidget(index, 4)
                self.assertEqual(field.echoMode(), QtWidgets.QLineEdit.EchoMode.Password)
                field.setText("Aa000001")
                dialog._assign_ca(dialog._ca(index), ca)
            dialog._accept()
            self.assertEqual(dialog.list.cellWidget(0, 4).text(), "")

        self.window.farm.register.assert_not_called()
        QtCore.QTimer.singleShot(0, fill)
        self.page.add_device()
        self.wait_for(lambda: self.window.refresh_view.called)
        actual = [item[:2] for item in called]
        self.assertEqual(actual, [("192.168.2.15", SN_A), ("192.168.2.16", SN_B)])
        self.assertTrue(all(thread != main_thread for _, _, thread in called))
        self.assertIn("成功配对 1 台，1 台未通过", self.page.status.text())
        self.assertNotIn("Aa000001", self.page.status.toolTip())
        self.assertNotIn("内部细节", self.page.status.toolTip())
        self.connect.assert_not_called()

    def test_add_checks_precise_private_ip_and_duplicate_identity(self):
        dialog = network._PairDialog(self.page, [{"host": "192.168.2.0/24", "serial": SN_A}])
        field = dialog.list.cellWidget(0, 4)
        field.setText("Aa000001")
        dialog._assign_ca(dialog._ca(0), self.root / "ca.pem")
        dialog._accept()
        self.assertIn("局域网 IPv4", dialog.message.text())
        dialog.list.cellWidget(0, 0).setText("192.168.2.15")
        dialog._append({"host": "192.168.2.16", "serial": SN_A})
        dialog.list.cellWidget(1, 4).setText("Aa000001")
        dialog._assign_ca(dialog._ca(1), self.root / "ca.pem")
        dialog._accept()
        self.assertIn("重复", dialog.message.text())
        self.window.farm.register.assert_not_called()
        dialog.reject()

    def test_roster_without_password_only_prefills_pairing_dialog(self):
        roster = self.root / "名册.csv"
        roster.write_text(f"IP,序列号,名称,分组\n192.168.2.20,{SN_B},新机,西区\n", encoding="utf-8-sig")
        with patch.object(QtWidgets.QFileDialog, "getOpenFileName", return_value=(str(roster), "")):
            with patch.object(self.page, "_pair") as prompt:
                self.page._open_roster()
                self.wait_for(lambda: prompt.called)
        prompt.assert_called_once_with(
            [{"host": "192.168.2.20", "serial": SN_B, "name": "新机", "group": "西区"}]
        )
        self.window.farm.register.assert_not_called()
        roster.write_text(f"IP,序列号,访问码\n192.168.2.20,{SN_B},Aa000001", encoding="utf-8")
        with self.assertRaisesRegex(network._FormError, "口令") as error:
            network._read_roster(roster)
        self.assertNotIn("Aa000001", str(error.exception))

    def test_replace_ca_and_remove_apply_only_to_independent_device(self):
        select_rows(self.page.grid, ("b",))
        self.assertFalse(self.page.ca_button.isEnabled())
        self.assertFalse(self.page.remove_button.isEnabled())
        self.page.host_manager.click()
        self.window.farm.context.manage_devices.assert_called_once_with()
        select_rows(self.page.grid, ("a",))
        self.assertTrue(self.page.ca_button.isEnabled())
        self.window.refresh_view.reset_mock()
        certificate = self.root / "已有CA.crt"
        with patch.object(network, "_select_ca", return_value=certificate):
            self.page.ca_button.click()
            self.wait_for(lambda: self.window.refresh_view.called)
        self.window.farm.replace_ca.assert_called_once_with("a", certificate)
        self.window.refresh_view.reset_mock()
        with patch.object(network, "confirm", return_value=True):
            self.page.remove_button.click()
            self.wait_for(lambda: self.window.refresh_view.called)
        self.window.farm.remove_device.assert_called_once_with("a")

    def test_export_selected_columns_for_filtered_devices_and_escape_formula(self):
        self.devices[0]["name"] = "=HYPERLINK(1)"
        self.devices[0]["notes"] = "\t@SUM(1)"
        self.page.reload(self.devices)
        self.page.search.setText(SN_A)
        target = self.root / "私有拓扑.csv"

        def choose_columns():
            dialog = self.page.findChild(network._ExportDialog)
            for key, _, field in dialog.fields:
                field.setChecked(key in {"name", "host", "notes"})
            dialog.accept()

        with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(target), "")):
            QtCore.QTimer.singleShot(0, choose_columns)
            self.page.export_button.click()
            self.wait_for(lambda: "已导出" in self.page.status.text())
        with target.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        self.assertEqual(
            rows, [["设备", "IP 地址", "备注"], ["'=HYPERLINK(1)", "192.168.2.12", "'\t@SUM(1)"]]
        )
        self.window.farm.register.assert_not_called()
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()

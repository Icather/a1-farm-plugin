"""A1 农场的本机网络档案和被动发现页面。"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field as dataclass_field
from functools import partial
from html import escape
import os
from pathlib import Path
import re
import tempfile
import weakref

from PySide6 import QtCore, QtWidgets
from .widgets import CheckBox

from . import devices
from .lan import LanAuthorizationError
from .matching import STATES
from .store import title
from .widgets import (
    box,
    button,
    cell,
    choose,
    combo,
    confirm,
    label,
    line,
    refill,
    select_rows,
    selected,
    table,
)


_COLUMNS = (
    ("name", "设备", 141),
    ("group", "分组", 103),
    ("link", "网络登记", 93),
    ("host", "IP 地址", 123),
    ("serial", "机身序列号", 146),
    ("state", "状态", 86),
    ("ssid", "SSID", 142),
    ("bssid", "BSSID", 149),
    ("wifi", "信号", 88),
    ("channel", "信道", 72),
    ("latency", "往返延迟（ms）", 137),
    ("drops", "掉线计数", 107),
    ("firmware", "固件版本", 156),
    ("origin", "来源", 106),
    ("ca", "CA 登记", 96),
    ("bed", "打印板登记", 170),
    ("high_flow", "高流量登记", 108),
    ("notes", "备注", 190),
)
_LINKS = {"wifi": "Wi‑Fi", "wired": "有线"}
_BOARD_TYPES = (
    ("待核对", ""),
    ("纹理 PEI", "Textured PEI Plate"),
    ("光滑 PEI", "Smooth PEI Plate"),
    ("低温板", "Cool Plate"),
    ("工程板", "Engineering Plate"),
)
_FIELD_MAP = {
    "ip": "host",
    "ip地址": "host",
    "局域网ip": "host",
    "host": "host",
    "sn": "serial",
    "serial": "serial",
    "序列号": "serial",
    "机身号": "serial",
    "机身序列号": "serial",
    "名称": "name",
    "设备名": "name",
    "设备": "name",
    "name": "name",
    "分组": "group",
    "组": "group",
    "group": "group",
}
_EXPORT_ONLY = {caption for key, caption, _ in _COLUMNS if key not in {"name", "group", "host", "serial"}}
_DEVICE_FIELDS = {key for key, _, _ in _COLUMNS} | {"id", "bound", "fresh", "ca_missing"}
_SERIAL = re.compile(r"039[A-Z0-9]{12}")
_CODE = re.compile(r"[A-Za-z0-9]{8}")


class _FormError(ValueError):
    """可向用户显示且不包含外部异常文本的校验错误。"""


def _failure(error: Exception) -> str:
    if isinstance(error, _FormError):
        return str(error)
    if isinstance(error, LanAuthorizationError):
        return "身份、访问码或证书核验失败"
    if isinstance(error, TimeoutError):
        return "等待设备响应超时"
    if isinstance(error, PermissionError):
        return "本机没有读取或写入权限"
    if isinstance(error, OSError):
        return "设备连接或本地文件操作失败"
    if isinstance(error, ValueError):
        return "资料未通过核对，请检查设备档案和填写内容"
    return "操作未完成，请检查设备状态后重试"


def _display(device: dict, key: str):
    value = device.get(key)
    if key == "link":
        return _LINKS.get(value, "—")
    if key == "state":
        return STATES.get(value, "—")
    if key == "origin":
        if value == "lan":
            return "直连回报" if device.get("fresh") else "直连记录"
        return "历史快照" if value == "history" else "—"
    if key == "ca":
        if device.get("bound") == "host":
            return "主程序维护"
        if device.get("bound") == "plugin":
            return "已登记" if value and not device.get("ca_missing") else "待补选"
        return "—"
    if key == "high_flow":
        return "已登记" if value is True else "—"
    return "—" if value is None or value == "" else value


def _csv_value(value):
    if isinstance(value, str):
        first = value.lstrip().lstrip("\ufeff").lstrip()[:1]
        if first in ("=", "+", "-", "@", "＝", "＋", "－", "＠") or value.startswith(("\t", "\r", "\n")):
            return "'" + value
    return value


def _write_csv(path: Path, rows: list[dict], columns: tuple[tuple[str, str], ...]):
    anchor = path.absolute().anchor
    if anchor.startswith("\\\\"):
        raise _FormError("请选择本机盘符或本机目录")
    if os.name == "nt":
        from ctypes import windll

        if windll.kernel32.GetDriveTypeW(anchor) == 4:
            raise _FormError("请选择本机盘符或本机目录")
    working = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=".topology-",
            suffix=".tmp",
            mode="w",
            encoding="utf-8-sig",
            newline="",
            delete=False,
        ) as stream:
            working = Path(stream.name)
            writer = csv.writer(stream)
            writer.writerow([name for _, name in columns])
            for row in rows:
                writer.writerow([_csv_value(_display(row, key)) for key, _ in columns])
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(working, path)
    finally:
        if working:
            working.unlink(missing_ok=True)
    return len(rows)


def _read_roster(path: Path) -> list[dict]:
    try:
        if path.stat().st_size > 1024 * 1024:
            raise _FormError("名册超过 1 MiB，请拆分后导入")
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            headings = [name.strip() for name in next(reader, [])]
            keys = [_FIELD_MAP.get(name.casefold(), "") for name in headings]
            known = [key for key in keys if key]
            if (
                not {"host", "serial"} <= set(keys)
                or len(set(known)) != len(known)
                or any(not key and name not in _EXPORT_ONLY for key, name in zip(keys, headings))
            ):
                raise _FormError("名册须含 IP、序列号，可含名称、分组。请去掉口令及其他额外列")
            candidates = []
            seen_hosts, seen_serials = set(), set()
            for values in reader:
                if not any(value.strip() for value in values):
                    continue
                if len(values) != len(keys):
                    raise _FormError(f"名册第 {reader.line_num} 行列数不符")
                item = {key: value.strip() for key, value in zip(keys, values) if key}
                try:
                    host = devices.address(item["host"])
                    serial = item["serial"].upper()
                    if not _SERIAL.fullmatch(serial) or host in seen_hosts or serial in seen_serials:
                        raise ValueError()
                    item.update(host=host, serial=serial)
                except ValueError:
                    raise _FormError(
                        f"名册第 {reader.line_num} 行的局域网 IP 或 A1 机身号不符，或有重复"
                    ) from None
                seen_hosts.add(host)
                seen_serials.add(serial)
                candidates.append(item)
    except (csv.Error, UnicodeError):
        raise _FormError("请选择 UTF‑8 编码的有效 CSV 名册") from None
    if not candidates:
        raise _FormError("名册中没有设备")
    return candidates


def _discovered_candidates() -> list[dict]:
    found = []
    for item in devices.passive_discovery():
        try:
            host = devices.address(item["host"])
            serial = item["serial"].upper()
            if _SERIAL.fullmatch(serial):
                found.append({"host": host, "serial": serial})
        except (KeyError, TypeError, AttributeError, ValueError):
            continue
    return sorted(found, key=lambda item: (item["host"], item["serial"]))


@dataclass(frozen=True)
class _Pairing:
    host: str
    serial: str
    name: str
    group: str
    ca: Path
    code: str = dataclass_field(repr=False)


def _pair_devices(farm, requests: tuple[_Pairing, ...]):
    completed, failed = 0, []
    for index, request in enumerate(requests, 1):
        try:
            farm.register(request.host, request.serial, request.code, request.ca, request.name, request.group)
        except Exception as error:
            failed.append(f"第 {index} 台 · {_failure(error)}")
        else:
            completed += 1
    return completed, failed


def _group_devices(farm, keys: tuple[str, ...], group: str):
    count, failed = 0, []
    for index, key in enumerate(keys, 1):
        try:
            farm.customize(key, group=group)
        except Exception as error:
            failed.append(f"第 {index} 台 · {_failure(error)}")
        else:
            count += 1
    return count, failed


def _select_ca(parent):
    file, _ = QtWidgets.QFileDialog.getOpenFileName(
        parent,
        "选择现有可信 CA 证书",
        "",
        "证书文件 (*.pem *.crt *.cer);;所有文件 (*)",
    )
    return Path(file) if file else None


class _PairDialog(QtWidgets.QDialog):
    def __init__(self, parent, candidates=(), discovered=False):
        super().__init__(parent)
        self.setWindowTitle("本机独立配对")
        self.resize(795, 380)
        self.requests: tuple[_Pairing, ...] = ()
        layout = box(self, margin=12)
        tip = "按机身铭牌核对每台候选的 IP 和序列号，再填写访问码与现有可信 CA。"
        if not discovered:
            tip = "填写明确的局域网 IP、机身序列号、访问码与现有可信 CA。"
        label(layout, tip, "muted", wrap=True)
        self.list = table(
            layout,
            (
                ("IP 地址", 112),
                ("机身序列号", 137),
                ("名称", 106),
                ("分组", 94),
                ("访问码", 97),
                ("现有可信 CA", 175),
            ),
            stretch=1,
            height=35,
        )
        self.list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        tools = line(layout)
        button(tools, "添一台", lambda: self._append({}))
        button(tools, "移除所选行", self._remove_rows)
        button(tools, "选用同一份 CA…", self._set_all_ca)
        tools.addStretch()
        self.message = label(layout, "", "muted", wrap=True)
        actions = line(layout)
        actions.addStretch()
        button(actions, "取消", self.reject)
        button(actions, "逐台核验并配对", self._accept, "primary")
        for candidate in candidates or [{}]:
            self._append(candidate)

    def _append(self, candidate):
        row = self.list.rowCount()
        self.list.insertRow(row)
        for column, key in enumerate(("host", "serial", "name", "group")):
            field = QtWidgets.QLineEdit(str(candidate.get(key, "")))
            field.setMaxLength(64)
            field.setAccessibleName(self.list.horizontalHeaderItem(column).text())
            self.list.setCellWidget(row, column, field)
        code = QtWidgets.QLineEdit()
        code.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        code.setMaxLength(8)
        code.setAccessibleName("设备访问码")
        self.list.setCellWidget(row, 4, code)
        ca_widget = QtWidgets.QWidget()
        row_layout = box(ca_widget, horizontal=True, margin=1, gap=2)
        ca_field = QtWidgets.QLineEdit()
        ca_field.setReadOnly(True)
        ca_field.setPlaceholderText("请选择")
        ca_field.setAccessibleName("可信 CA 证书")
        row_layout.addWidget(ca_field, 1)
        ca_button = button(row_layout, "选择…", partial(self._select_row_ca, ca_field))
        ca_button.setMaximumWidth(64)
        self.list.setCellWidget(row, 5, ca_widget)

    @staticmethod
    def _assign_ca(field, path):
        field.setProperty("ca_path", str(path))
        field.setText(path.name)

    def _select_row_ca(self, field):
        path = _select_ca(self)
        if path:
            self._assign_ca(field, path)

    def _ca(self, row):
        return self.list.cellWidget(row, 5).findChild(QtWidgets.QLineEdit)

    def _set_all_ca(self):
        path = _select_ca(self)
        if path:
            for row in range(self.list.rowCount()):
                self._assign_ca(self._ca(row), path)

    def _remove_rows(self):
        indices = self.list.selectionModel().selectedRows()
        for row in sorted((index.row() for index in indices), reverse=True):
            self.list.cellWidget(row, 4).clear()
            self.list.removeRow(row)

    def _accept(self):
        requests, seen_hosts, seen_serials = [], set(), set()
        for row in range(self.list.rowCount()):
            host, serial, name, group, code = [self.list.cellWidget(row, i).text().strip() for i in range(5)]
            ca = self._ca(row).property("ca_path")
            if not any((host, serial, name, group, code)):
                continue
            serial = serial.upper()
            try:
                host = devices.address(host)
            except ValueError:
                self.message.setText(f"第 {row + 1} 行请填写明确的私有局域网 IPv4 地址")
                return
            if not _SERIAL.fullmatch(serial) or not _CODE.fullmatch(code) or not ca:
                self.message.setText(f"第 {row + 1} 行请核对 A1 机身号、8 位访问码和可信 CA")
                return
            if host in seen_hosts or serial in seen_serials:
                self.message.setText(f"第 {row + 1} 行 IP 或序列号重复")
                return
            try:
                name = title(name or f"A1 · {host.rsplit('.', 1)[-1]}")
                group = title(group or "未分组")
            except ValueError:
                self.message.setText(f"第 {row + 1} 行名称或分组含不可显示字符")
                return
            seen_hosts.add(host)
            seen_serials.add(serial)
            requests.append(_Pairing(host, serial, name, group, Path(ca), code))
        if not requests:
            self.message.setText("请先填写要配对的设备")
            return
        self.requests = tuple(requests)
        self._clear_codes()
        super().accept()

    def reject(self):
        self._clear_codes()
        super().reject()

    def _clear_codes(self):
        for row in range(self.list.rowCount()):
            self.list.cellWidget(row, 4).clear()


class _EditDialog(QtWidgets.QDialog):
    def __init__(self, parent, device: dict):
        super().__init__(parent)
        self.setWindowTitle("编辑设备档案")
        self.setMinimumWidth(390)
        self.changes = {}
        layout = box(self, margin=12)
        owner = "主程序设备" if device.get("bound") == "host" else "本机独立设备"
        label(layout, f"{owner}  ·  {device.get('host') or 'IP 待核'}", "muted")
        form = QtWidgets.QFormLayout()
        layout.addLayout(form)
        self.name = QtWidgets.QLineEdit(str(device.get("name") or ""))
        self.group = QtWidgets.QLineEdit(str(device.get("group") or ""))
        self.notes = QtWidgets.QLineEdit(str(device.get("notes") or ""))
        for field, caption, size in (
            (self.name, "名称", 64),
            (self.group, "分组", 64),
            (self.notes, "备注", 240),
        ):
            field.setMaxLength(size)
            form.addRow(caption, field)
        self.link = QtWidgets.QComboBox()
        self.link.addItem("待核对", None)
        for value, caption in _LINKS.items():
            self.link.addItem(caption, value)
        choose(self.link, device.get("link"))
        form.addRow("网络登记", self.link)
        self.bed = QtWidgets.QComboBox()
        self.bed.setEditable(True)
        self.bed.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.bed.lineEdit().setMaxLength(96)
        for caption, value in _BOARD_TYPES:
            self.bed.addItem(f"{caption}（{value}）" if value else caption, value)
        current_bed = str(device.get("bed") or "")
        found = self.bed.findData(current_bed)
        if found >= 0:
            self.bed.setCurrentIndex(found)
        else:
            self.bed.setEditText(current_bed)
        form.addRow("打印板登记", self.bed)
        self.high_flow = CheckBox("现场确认已装高流量喷嘴")
        self.high_flow.setChecked(device.get("high_flow") is True)
        form.addRow("喷嘴登记", self.high_flow)
        self.message = label(layout, "", "muted", wrap=True)
        actions = line(layout)
        actions.addStretch()
        button(actions, "取消", self.reject)
        button(actions, "保存", self._accept, "primary")

    def _accept(self):
        try:
            name = title(self.name.text().strip())
            group = title(self.group.text().strip())
            notes = self.notes.text().strip()
            if not notes.isprintable() and notes:
                raise ValueError()
        except ValueError:
            self.message.setText("请填写名称和分组，备注需为可显示字符")
            return
        board_text = self.bed.currentText().strip()
        index = self.bed.findText(board_text)
        bed = self.bed.itemData(index) if index >= 0 else board_text
        if bed and not bed.isprintable():
            self.message.setText("请填写可显示的打印板名称")
            return
        self.changes = {
            "name": name,
            "group": group,
            "bed": bed,
            "high_flow": self.high_flow.isChecked(),
            "notes": notes,
        }
        if self.link.currentData() is not None:
            self.changes["link"] = self.link.currentData()
        super().accept()


class _ExportDialog(QtWidgets.QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("选择 CSV 导出列")
        layout = box(self, margin=12)
        label(layout, "CSV 含所选设备资料，请保存在本机私有位置。", "muted", wrap=True)
        choices = QtWidgets.QGridLayout()
        layout.addLayout(choices)
        self.fields = []
        for index, (key, caption, _) in enumerate(_COLUMNS):
            field = CheckBox(caption)
            field.setChecked(True)
            choices.addWidget(field, index // 3, index % 3)
            self.fields.append((key, caption, field))
        actions = line(layout)
        actions.addStretch()
        button(actions, "取消", self.reject)
        self.save = button(actions, "选择保存位置…", self.accept, "primary")
        for _, _, field in self.fields:
            field.toggled.connect(self._check_fields)

    def _check_fields(self):
        self.save.setEnabled(bool(self.columns()))

    def columns(self):
        return tuple((key, caption) for key, caption, field in self.fields if field.isChecked())


class NetworkPage(QtWidgets.QWidget):
    """只使用传入的设备快照，发现和配对由用户触发。"""

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.farm = win.farm
        self._rows: dict[str, dict] = {}
        self._visible: list[dict] = []
        self._busy = False
        self._alive = [True]
        self.destroyed.connect(partial(self._invalidate, self._alive))

        layout = box(self, gap=7)
        top = line(layout)
        self._entry_buttons = (
            button(top, "独立配对…", self.add_device, "primary"),
            button(top, "导入名册…", self._open_roster, tip="CSV 列：IP、序列号、名称、分组"),
            button(top, "监听设备广播", self._discover, tip="监听 6 秒，仅显示候选设备"),
        )
        self.host_manager = button(top, "主程序多机管理", self._manage_devices)
        top.addStretch()
        self.export_button = button(top, "导出 CSV…", self._export)

        filters = line(layout)
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("搜索名称、IP、序列号")
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("搜索设备")
        filters.addWidget(self.search, 1)
        self.groups = combo(filters, ((None, "全部分组"),))
        self.links = combo(filters, ((None, "全部网络"), *_LINKS.items()))
        self.ssids = combo(filters, ((None, "全部 SSID"),))
        self.bssids = combo(filters, ((None, "全部 BSSID"),))
        for widget, name in (
            (self.groups, "筛选分组"),
            (self.links, "筛选网络"),
            (self.ssids, "筛选 SSID"),
            (self.bssids, "筛选 BSSID"),
        ):
            widget.setAccessibleName(name)
            widget.setMinimumContentsLength(9)
            widget.setSizeAdjustPolicy(
                QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            widget.currentIndexChanged.connect(self._filter)
        self.search.textChanged.connect(self._filter)

        self.grid = table(
            layout, tuple((caption, width) for _, caption, width in _COLUMNS), stretch=1, height=34
        )
        self.grid.setHorizontalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.grid.setSortingEnabled(True)
        self.grid.horizontalHeaderItem(10).setToolTip("最近一次直连取得设备状态的耗时，单位毫秒")
        self.grid.horizontalHeaderItem(11).setToolTip("本次运行中，从新鲜直连状态转为离线的次数")
        self.grid.sortItems(1, QtCore.Qt.SortOrder.AscendingOrder)
        self.grid.itemSelectionChanged.connect(self._availability)
        self.grid.itemDoubleClicked.connect(
            lambda item: self.edit_device(
                self.grid.item(item.row(), 0).data(QtCore.Qt.ItemDataRole.UserRole),
            )
        )

        actions = line(layout)
        self.edit_button = button(actions, "编辑档案…", self._edit_selected)
        self.group_button = button(actions, "批量分组…", self._bulk_group)
        self.firmware_button = button(
            actions, "读取固件版本", self._versions, tip="仅读取选中设备的版本信息，不检查或安装更新"
        )
        self.ca_button = button(actions, "补选 CA…", self._replace_ca)
        self.remove_button = button(actions, "移除独立设备", self._remove_device, "danger")
        actions.addStretch()
        self.count = label(actions, "0 台", "muted")
        label(
            layout, "— 表示字段未提供。网络类型按档案登记，信号及 SSID/BSSID 按设备回报。", "muted", wrap=True
        )
        self.status = label(layout, "", "muted", wrap=True)
        self._availability()

    @staticmethod
    def _invalidate(alive, *_):
        alive[0] = False

    def reload(self, devices: list[dict]):
        self._rows = {
            device["id"]: {field: device.get(field) for field in _DEVICE_FIELDS} for device in devices
        }
        for widget, key, heading in (
            (self.groups, "group", "全部分组"),
            (self.ssids, "ssid", "全部 SSID"),
            (self.bssids, "bssid", "全部 BSSID"),
        ):
            values = {str(row[key]) for row in self._rows.values() if row.get(key)}
            entries = [(None, heading), *((value, value) for value in sorted(values, key=str.casefold))]
            refill(widget, entries)
        self._filter()

    def _filter(self, *_):
        old = selected(self.grid)
        words = self.search.text().casefold().split()
        active = [
            (key, field.currentData())
            for key, field in (
                ("group", self.groups),
                ("link", self.links),
                ("ssid", self.ssids),
                ("bssid", self.bssids),
            )
            if field.currentData() is not None
        ]
        self._visible = []
        for device in self._rows.values():
            if any(device.get(key) != value for key, value in active):
                continue
            haystack = " ".join(str(_display(device, key)) for key, _, _ in _COLUMNS).casefold()
            if all(word in haystack for word in words):
                self._visible.append(device)
        with QtCore.QSignalBlocker(self.grid):
            self.grid.setSortingEnabled(False)
            self.grid.setRowCount(len(self._visible))
            for i, device in enumerate(self._visible):
                for j, (key, _, _) in enumerate(_COLUMNS):
                    value = _display(device, key)
                    item = cell(
                        self.grid,
                        i,
                        j,
                        value,
                        key=device["id"] if j == 0 else None,
                        tip=f"<p>{escape(str(value))}</p>",
                    )
                    if type(value) in (int, float):
                        item.setData(QtCore.Qt.ItemDataRole.DisplayRole, value)
            self.grid.setSortingEnabled(True)
            select_rows(self.grid, old)
        self.count.setText(f"{len(self._visible)} / {len(self._rows)} 台")
        self._availability()

    def _selected(self):
        keys = selected(self.grid)
        return self._rows.get(keys[0]) if len(keys) == 1 else None

    def _availability(self):
        device = self._selected()
        plugin = bool(device and device.get("bound") == "plugin")
        for entry in self._entry_buttons:
            entry.setEnabled(not self._busy)
        self.edit_button.setEnabled(device is not None and not self._busy)
        self.group_button.setEnabled(bool(selected(self.grid)) and not self._busy)
        self.firmware_button.setEnabled(
            bool(selected(self.grid)) and not self._busy and callable(getattr(self.farm, "firmware", None))
        )
        self.ca_button.setEnabled(
            plugin and not self._busy and callable(getattr(self.farm, "replace_ca", None))
        )
        self.remove_button.setEnabled(plugin and not self._busy)
        self.export_button.setEnabled(bool(self._visible) and not self._busy)
        self.host_manager.setEnabled(
            not self._busy and callable(getattr(self.farm.context, "manage_devices", None))
        )

    def _message(self, text, details=()):
        self.status.setText(text)
        self.status.setToolTip(
            "<p>" + "<br>".join(escape(line) for line in details) + "</p>" if details else ""
        )

    def _start(self, task, description, done):
        if self._busy:
            return
        self._busy = True
        self._availability()
        self._message(description)
        alive = self._alive
        page_ref = weakref.ref(self)

        def finish(result=None, error=None):
            page = page_ref()
            if not alive[0] or page is None:
                return
            page._busy = False
            page._availability()
            if error is not None:
                page._message(_failure(error))
                return
            try:
                done(page, result)
            except Exception:
                page._message("操作已结束，请刷新设备档案")

        if not self.win.runner.start("network-page", task, finish, lambda error: finish(error=error)):
            finish(error=_FormError("前一项网络资料操作仍在运行"))

    def _manage_devices(self):
        try:
            self.farm.context.manage_devices()
        except Exception:
            self._message("无法打开主程序多机管理")
        else:
            self.win.refresh_view()

    def _versions(self):
        keys = tuple(selected(self.grid))
        if not keys or self._busy:
            return

        def done(page, rows):
            page.win.refresh_view()
            if page.grid.rowCount():
                page.grid.scrollToItem(page.grid.item(0, 12), QtWidgets.QAbstractItemView.PositionAtCenter)
            details = [f"{name} · {value or reason}" for name, value, reason in rows]
            count = sum(bool(v) for _, v, _ in rows)
            page._message(f"已读取 {count} / {len(rows)} 台的版本，悬停查看明细。", details)

        self._start(partial(self.farm.firmware, keys), "正在通过局域网读取所选设备的固件版本…", done)

    def add_device(self):
        if not self._busy:
            self._pair()

    def _pair(self, candidates=(), discovered=False):
        dialog = _PairDialog(self, candidates, discovered)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            requests = dialog.requests
            dialog.requests = ()
            self._start(
                partial(_pair_devices, self.farm, requests), "正在逐台核验身份并登记…", self._pair_done
            )
        dialog.deleteLater()

    @staticmethod
    def _pair_done(page, result):
        count, failed = result
        page._message(f"成功配对 {count} 台" + (f"，{len(failed)} 台未通过" if failed else ""), failed)
        page.win.refresh_view()

    def _open_roster(self):
        if self._busy:
            return
        source, _ = QtWidgets.QFileDialog.getOpenFileName(self, "导入无口令设备名册", "", "CSV 文件 (*.csv)")
        if source:
            self._start(partial(_read_roster, Path(source)), "正在读取设备名册…", self._roster_done)

    @staticmethod
    def _roster_done(page, candidates):
        page._message(f"名册包含 {len(candidates)} 台设备，等待确认")
        page._pair(candidates)

    def _discover(self):
        self._start(_discovered_candidates, "正在监听局域网设备广播…", self._discovery_done)

    @staticmethod
    def _discovery_done(page, candidates):
        page._message(
            f"收到 {len(candidates)} 台设备的候选广播" if candidates else "监听结束，未收到 A1 候选广播"
        )
        if candidates:
            page._pair(candidates, discovered=True)

    def _edit_selected(self):
        device = self._selected()
        if device:
            self.edit_device(device["id"])

    def edit_device(self, key):
        if self._busy or key not in self._rows:
            return
        dialog = _EditDialog(self, self._rows[key])
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self._start(
                partial(self.farm.customize, key, **dialog.changes), "正在保存设备档案…", self._edited
            )
        dialog.deleteLater()

    @staticmethod
    def _edited(page, _):
        page._message("已更新设备档案")
        page.win.refresh_view()

    def _bulk_group(self):
        keys = tuple(selected(self.grid))
        if self._busy or not keys:
            return
        text, okay = QtWidgets.QInputDialog.getText(
            self, "批量分组", f"为所选 {len(keys)} 台设备填写同一个分组"
        )
        if not okay:
            return
        try:
            group = title(text.strip())
        except ValueError:
            self._message("分组须为 1 至 64 个可显示字符")
            return
        self._start(partial(_group_devices, self.farm, keys, group), "正在更新分组…", self._group_done)

    @staticmethod
    def _group_done(page, result):
        count, failed = result
        page._message(f"已分组 {count} 台" + (f"，{len(failed)} 台未更新" if failed else ""), failed)
        page.win.refresh_view()

    def _replace_ca(self):
        device = self._selected()
        if self._busy or not device or device.get("bound") != "plugin":
            return
        fn = getattr(self.farm, "replace_ca", None)
        if not callable(fn):
            return
        path = _select_ca(self)
        if path:
            self._start(partial(fn, device["id"], path), "正在更新本机可信 CA…", self._edited)

    def _remove_device(self):
        device = self._selected()
        if self._busy or not device:
            return
        if device.get("bound") != "plugin":
            self._message("请在主程序多机管理中维护这台设备")
            return
        if confirm(
            self, "移除独立设备", f"移除「{device['name']}」及其本机独立配对？", "移除设备", danger=True
        ):
            self._start(partial(self.farm.remove_device, device["id"]), "正在移除本机设备…", self._removed)

    @staticmethod
    def _removed(page, _):
        page._message("已移除独立设备")
        page.win.refresh_view()

    def _export(self):
        if self._busy or not self._visible:
            return
        dialog = _ExportDialog(self)
        okay = dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted
        columns = dialog.columns()
        dialog.deleteLater()
        if not okay or not columns:
            return
        destination, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "保存本机网络拓扑 CSV",
            str(self.farm.root / "网络拓扑.csv"),
            "CSV 文件 (*.csv)",
        )
        if not destination:
            return
        path = Path(destination)
        if path.suffix.lower() != ".csv":
            path = path.with_suffix(".csv")
        ordered = [
            self._rows[self.grid.item(i, 0).data(QtCore.Qt.ItemDataRole.UserRole)]
            for i in range(self.grid.rowCount())
        ]
        self._start(partial(_write_csv, path, ordered, columns), "正在导出本机 CSV…", self._exported)

    @staticmethod
    def _exported(page, count):
        page._message(f"已导出 {count} 台设备的所选列")

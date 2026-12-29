"""Local Qt controls for the optional A1 farm HTTPS share."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtNetwork import QNetworkInterface
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from .share import ROLES, ShareError, ShareService, validate_address
from .widgets import CheckBox


def _addresses() -> list[str]:
    result = {"127.0.0.1"}
    for address in QNetworkInterface.allAddresses():
        try:
            result.add(validate_address(address.toString()))
        except ShareError:
            continue
    return sorted(result)


class _AccountEditor(QDialog):
    def __init__(self, parent, accounts, entry: dict | None = None):
        super().__init__(parent)
        self.accounts = accounts
        self.entry = entry
        self.setWindowTitle("编辑共享账号" if entry else "创建共享账号")
        self.username = QLineEdit()
        self.username.setMaxLength(32)
        self.role = QComboBox()
        for key, label in ROLES.items():
            self.role.addItem(label, key)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setMaxLength(128)
        self.password.setPlaceholderText("留空沿用现有口令" if entry else "至少 12 个字符")
        self.enabled = CheckBox("允许登录")
        self.enabled.setChecked(True)
        if entry:
            self.username.setText(entry["username"])
            self.username.setReadOnly(True)
            self.role.setCurrentIndex(self.role.findData(entry["role"]))
            self.enabled.setChecked(entry["enabled"])
        form = QFormLayout()
        form.addRow("账号", self.username)
        form.addRow("角色", self.role)
        form.addRow("口令", self.password)
        form.addRow("", self.enabled)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        buttons = QDialogButtonBox()
        buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.notice)
        layout.addWidget(buttons)

    def _save(self):
        name = self.username.text().strip()
        if self.entry is None and any(row["username"] == name.lower() for row in self.accounts.list()):
            self.notice.setText("该账号已存在，请在账号列表中编辑")
            return
        try:
            self.accounts.upsert(
                name, self.role.currentData(), self.enabled.isChecked(), self.password.text() or None
            )
        except ShareError as error:
            self.notice.setText(str(error))
            return
        self.password.clear()
        self.accept()


class ShareDialog(QDialog):
    def __init__(self, root: Path, snapshots, plates, submit, parent=None):
        super().__init__(parent)
        self.setWindowTitle("局域网共享")
        self.resize(690, 525)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setModal(False)
        self.service = None
        self.configuration_error = ""
        try:
            self.service = ShareService(root, snapshots, plates, submit)
        except ShareError as error:
            self.configuration_error = str(error)

        self.address = QComboBox()
        self.address.addItem("请选择本机地址", "")
        for address in _addresses():
            label = f"{address}（仅本机）" if address == "127.0.0.1" else address
            self.address.addItem(label, address)
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(8443)
        if self.service:
            previous, port = self.service.preferences()
            self.address.setCurrentIndex(max(0, self.address.findData(previous)))
            self.port.setValue(port)
        self.start_button = QPushButton("启动共享")
        self.stop_button = QPushButton("停止共享")
        self.start_button.clicked.connect(self._start)
        self.stop_button.clicked.connect(self.shutdown)
        actions = QHBoxLayout()
        actions.addWidget(self.start_button)
        actions.addWidget(self.stop_button)
        actions.addStretch()

        self.state = QLabel()
        self.state.setWordWrap(True)
        self.url = QLineEdit()
        self.url.setReadOnly(True)
        self.fingerprint = QLineEdit()
        self.fingerprint.setReadOnly(True)
        self.copy_address = QPushButton("复制地址")
        self.copy_address.clicked.connect(lambda: QApplication.clipboard().setText(self.url.text()))
        self.copy_fingerprint = QPushButton("复制指纹")
        self.copy_fingerprint.clicked.connect(
            lambda: QApplication.clipboard().setText(self.fingerprint.text())
        )

        address_row = QHBoxLayout()
        address_row.addWidget(self.url, 1)
        address_row.addWidget(self.copy_address)
        fingerprint_row = QHBoxLayout()
        fingerprint_row.addWidget(self.fingerprint, 1)
        fingerprint_row.addWidget(self.copy_fingerprint)
        form = QFormLayout()
        form.addRow("监听地址", self.address)
        form.addRow("HTTPS 端口", self.port)
        form.addRow("访问网址", address_row)
        form.addRow("证书 SHA-256", fingerprint_row)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["账号", "角色", "状态"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.itemSelectionChanged.connect(self._selection)
        self.entries = []

        self.add_account = QPushButton("新建账号")
        self.edit_account = QPushButton("编辑")
        self.revoke_account = QPushButton("退出该账号全部会话")
        self.delete_account = QPushButton("删除")
        self.add_account.clicked.connect(lambda: self._edit(None))
        self.edit_account.clicked.connect(lambda: self._edit(self._selected()))
        self.revoke_account.clicked.connect(self._revoke)
        self.delete_account.clicked.connect(self._delete)
        accounts_bar = QHBoxLayout()
        for button in (self.add_account, self.edit_account, self.revoke_account, self.delete_account):
            accounts_bar.addWidget(button)
        accounts_bar.addStretch()

        guide = QLabel(
            "访问者先核对浏览器中的证书指纹，再使用共享账号登录。查看者可看设备与文件，"
            "申请人可提交打印申请。本机批准后才进入正常排队。隐藏本窗口后共享继续运行，"
            "停止共享或关闭插件会断开连接。"
        )
        guide.setWordWrap(True)
        hide = QPushButton("隐藏窗口")
        hide.clicked.connect(self.hide)
        end = QHBoxLayout()
        end.addStretch()
        end.addWidget(hide)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(actions)
        layout.addWidget(self.state)
        layout.addWidget(guide)
        layout.addWidget(QLabel("共享账号"))
        layout.addWidget(self.table, 1)
        layout.addLayout(accounts_bar)
        layout.addLayout(end)

        self.address.currentIndexChanged.connect(self._status)
        self._reload()
        self._status()

    def is_running(self) -> bool:
        return self.service is not None and self.service.is_running()

    def _status(self, *_):
        running = self.is_running()
        self.address.setEnabled(self.service is not None and not running)
        self.port.setEnabled(self.service is not None and not running)
        self.start_button.setEnabled(
            self.service is not None and not running and bool(self.address.currentData())
        )
        self.stop_button.setEnabled(running)
        self.copy_address.setEnabled(running)
        self.copy_fingerprint.setEnabled(running)
        self.url.setText(self.service.origin if running else "")
        self.fingerprint.setText(self.service.fingerprint if running else "")
        self.state.setText(self.configuration_error or ("共享运行中" if running else "共享未启动"))

    def _start(self):
        if self.service is None or self.is_running():
            return
        try:
            self.service.start(self.address.currentData(), self.port.value())
        except ShareError as error:
            self.state.setText(str(error))
        else:
            self._status()

    def shutdown(self):
        if self.service is not None:
            self.service.stop()
        self._status()

    def closeEvent(self, event):
        event.ignore()
        self.hide()

    def reject(self):
        self.hide()

    def _selected(self):
        row = self.table.currentRow()
        if 0 <= row < len(self.entries) and self.table.selectedItems():
            return self.entries[row]
        return None

    def _selection(self):
        selected = self._selected() is not None
        for button in (self.edit_account, self.revoke_account, self.delete_account):
            button.setEnabled(selected)

    def _reload(self):
        self.entries = self.service.accounts.list() if self.service else []
        self.add_account.setEnabled(self.service is not None)
        self.table.setRowCount(len(self.entries))
        self.table.clearSelection()
        for index, item in enumerate(self.entries):
            values = (item["username"], ROLES[item["role"]], "已启用" if item["enabled"] else "已停用")
            for column, value in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(value))
        self._selection()

    def _edit(self, entry):
        if self.service is None:
            return
        editor = _AccountEditor(self, self.service.accounts, entry)
        if editor.exec() == QDialog.DialogCode.Accepted:
            self._reload()

    def _revoke(self):
        selected = self._selected()
        if not selected:
            return
        try:
            self.service.accounts.revoke(selected["username"])
        except ShareError as error:
            self.state.setText(str(error))
        else:
            self.state.setText(f"{selected['username']} 的已有会话已退出")

    def _delete(self):
        selected = self._selected()
        if not selected:
            return
        answer = QMessageBox.question(self, "删除共享账号", f"删除 {selected['username']} 并退出其已有会话？")
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.service.accounts.delete(selected["username"])
        except ShareError as error:
            self.state.setText(str(error))
        else:
            self._reload()

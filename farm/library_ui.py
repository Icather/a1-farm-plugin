"""农场插件的已切片文件页面。"""

from __future__ import annotations

from functools import partial
from html import escape
from itertools import count
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets
from .widgets import Select


_ACCENT = "#aec0dd"
_JOB_IDS = count(1)


class _WorkBus(QtCore.QObject):
    completed = QtCore.Signal(int, object, object)


# 工作对象可在页面销毁后完成。Qt 自动断开已销毁页面的接收槽。
_WORK_BUS: _WorkBus | None = None


class _Job(QtCore.QRunnable):
    def __init__(self, bus: _WorkBus, ticket: int, action):
        super().__init__()
        self.bus = bus
        self.ticket = ticket
        self.action = action

    def run(self):
        try:
            result = self.action()
        except Exception as error:
            self.bus.completed.emit(self.ticket, None, error)
        else:
            self.bus.completed.emit(self.ticket, result, None)


def _import_batch(library, paths: list[Path], folder: str, preferred_plate: int | None):
    imported = {}
    failed = []
    for path in paths:
        try:
            imported.update((plate["id"], plate) for plate in library.import_file(path, folder))
        except (ValueError, OSError) as error:
            failed.append((path.name, str(error) if isinstance(error, ValueError) else "无法读写文件"))
    preferred = next((plate for plate in imported.values() if plate["plate"] == preferred_plate), None)
    if preferred is None:
        preferred = next(iter(imported.values()), None)
    return len(imported), failed, preferred


def _duration(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours} 小时 {minutes} 分" if hours else f"{minutes} 分"


def _nozzle(plate: dict) -> str:
    diameter = plate.get("nozzle")
    return f"{diameter:g} mm" if diameter else "—"


def _material_types(plate: dict) -> str:
    return "、".join(dict.fromkeys(item["type"] for item in plate["filaments"] if item["type"])) or "—"


class _FilesModel(QtCore.QAbstractTableModel):
    headings = ("文件名", "盘号", "机型 / 喷嘴", "耗材", "预计用时")

    def __init__(self, parent):
        super().__init__(parent)
        self.plates: list[dict] = []

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.plates)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.headings)

    def headerData(self, section, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if orientation == QtCore.Qt.Orientation.Horizontal and role == QtCore.Qt.ItemDataRole.DisplayRole:
            return self.headings[section]
        return None

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        plate = self.plates[index.row()]
        column = index.column()
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return (
                f"置顶 · {plate['name']}" if plate["pinned"] else plate["name"],
                str(plate["plate"]),
                f"{plate['model'] or '—'} / {_nozzle(plate)}",
                _material_types(plate),
                _duration(plate["seconds"]),
            )[column]
        if role == QtCore.Qt.ItemDataRole.ToolTipRole:
            return f"<p>{escape(plate['name'])}<br>第 {plate['plate']} 盘<br>{escape(plate['folder'] or '根目录')}</p>"
        if role == QtCore.Qt.ItemDataRole.ForegroundRole and column == 0 and plate["pinned"]:
            return QtGui.QBrush(QtGui.QColor(_ACCENT))
        if role == QtCore.Qt.ItemDataRole.TextAlignmentRole and column == 1:
            return QtCore.Qt.AlignmentFlag.AlignCenter
        return None

    def set_plates(self, plates: list[dict]):
        self.beginResetModel()
        self.plates = plates
        self.endResetModel()


class _Preview(QtWidgets.QLabel):
    def __init__(self):
        super().__init__("无缩略图")
        self.setObjectName("muted")
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.setFixedHeight(138)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
        self._image = QtGui.QPixmap()

    def set_image(self, data: bytes | None, message: str = "无缩略图"):
        self._image = QtGui.QPixmap()
        if data:
            self._image.loadFromData(data, "PNG")
        self.setFixedHeight(138 if not self._image.isNull() else 20)
        self.setVisible(not self._image.isNull() or message != "无缩略图")
        self.setText(message)
        self._scale()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._scale()

    def _scale(self):
        if not self._image.isNull():
            self.setPixmap(
                self._image.scaled(
                    self.size(),
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
            )


class LibraryPage(QtWidgets.QWidget):
    """文件库页面。调度信号携带库中的盘 ID，打印确认由外层控制。"""

    enqueue = QtCore.Signal(str)
    direct = QtCore.Signal(str)

    def __init__(self, library, parent=None, *, in_use, context, remove, admin=True):
        super().__init__(parent)
        self.library = library
        self._in_use = in_use
        self._context = context
        self._remove = remove
        self._admin = admin
        self._plates: list[dict] = []
        self._jobs: dict[int, str] = {}
        self._reload_ticket = None
        self._preview_ticket = None
        self._next_selected = None
        self._mutating = False
        self._preview_id = None

        global _WORK_BUS
        if _WORK_BUS is None:
            _WORK_BUS = _WorkBus()
        self._bus = _WORK_BUS
        self._bus.completed.connect(self._completed, QtCore.Qt.ConnectionType.QueuedConnection)
        self._preview_timer = QtCore.QTimer(self)
        self._preview_timer.setInterval(90)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._start_preview)
        self.setAcceptDrops(admin)
        self._build()
        self.reload()

    def _build(self):
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        toolbar = QtWidgets.QHBoxLayout()
        self._search = QtWidgets.QLineEdit()
        self._search.setPlaceholderText("搜索名称、机型、耗材")
        self._search.setAccessibleName("搜索切片盘")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._filter)
        toolbar.addWidget(self._search, 1)
        self._folders = Select()
        self._folders.setAccessibleName("筛选文件夹")
        self._folders.setMinimumContentsLength(11)
        self._folders.setSizeAdjustPolicy(
            QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._folders.currentIndexChanged.connect(self._filter)
        toolbar.addWidget(self._folders)
        self._admin_buttons = []
        if self._admin:
            self._import_button = self._button("导入文件…", self._pick_files, toolbar)
            self._context_button = self._button("导入主程序当前盘", self._import_context, toolbar)
            self._admin_buttons.extend((self._import_button, self._context_button))
        layout.addLayout(toolbar)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        self._table = QtWidgets.QTableView()
        self._model = _FilesModel(self)
        self._table.setModel(self._model)
        self._table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setAlternatingRowColors(False)
        self._table.verticalHeader().setDefaultSectionSize(44)
        self._table.horizontalHeader().setDefaultAlignment(QtCore.Qt.AlignLeft|QtCore.Qt.AlignVCenter)
        self._table.setShowGrid(False)
        self._table.verticalHeader().hide()
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        header.setSectionsClickable(False)
        self._table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._context_menu)
        self._table.selectionModel().currentRowChanged.connect(self._selection_changed)
        splitter.addWidget(self._table)

        panel = QtWidgets.QWidget()
        panel.setMinimumWidth(260)
        panel.setObjectName("sheet")
        side = QtWidgets.QVBoxLayout(panel)
        side.setContentsMargins(14, 14, 14, 14)
        side.setSpacing(6)
        # Details scroll independently of the controls. Fixed-size thumbnails must
        # never push filenames, material amounts or print actions on top of each other.
        scroll = QtWidgets.QScrollArea()
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        info = QtWidgets.QWidget()
        details = QtWidgets.QVBoxLayout(info)
        details.setContentsMargins(0, 0, 3, 0)
        details.setSpacing(6)
        scroll.setWidget(info)
        info.setAutoFillBackground(False)
        side.addWidget(scroll, 1)
        self._details = scroll
        self._name = QtWidgets.QLabel()
        self._name.setObjectName("section")
        self._name.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self._name.setWordWrap(True)
        self._name.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self._name.setMaximumHeight(48)
        details.addWidget(self._name)
        self._meta = QtWidgets.QLabel()
        self._meta.setObjectName("muted")
        self._meta.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self._meta.setWordWrap(True)
        self._meta.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        details.addWidget(self._meta)
        self._preview_widget = _Preview()
        details.addWidget(self._preview_widget)
        self._material = QtWidgets.QLabel()
        self._material.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self._material.setWordWrap(True)
        self._material.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        details.addWidget(self._material)
        details.addStretch()
        self._predict_button = self._button("查看炸单预测", self._prediction, side)
        actions = QtWidgets.QHBoxLayout()
        self._direct_button = self._button(
            "直接打印", partial(self._dispatch, self.direct), actions, "primary"
        )
        self._enqueue_button = self._button("加入队列", partial(self._dispatch, self.enqueue), actions)
        side.addLayout(actions)
        if self._admin:
            edits = QtWidgets.QHBoxLayout()
            self._pin_button = self._button("置顶", self._pin, edits)
            self._rename_button = self._button("改名", self._rename, edits)
            self._move_button = self._button("移动", self._move, edits)
            self._delete_button = self._button("删除", self._confirm_remove, edits, "danger")
            self._edit_buttons = (
                self._pin_button,
                self._rename_button,
                self._move_button,
                self._delete_button,
            )
            side.addLayout(edits)
        else:
            self._edit_buttons = ()
        splitter.addWidget(panel)
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([530, 270])
        layout.addWidget(splitter, 1)
        self._status = QtWidgets.QLabel()
        self._status.setObjectName("muted")
        self._status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        layout.addWidget(self._status)
        self._update_folders()
        self._selection_changed()

    @staticmethod
    def _button(text: str, slot, layout, object_name=""):
        button = QtWidgets.QPushButton(text)
        if object_name:
            button.setObjectName(object_name)
        # clicked(bool) 的布尔值不属于文件库操作参数。
        button.clicked.connect(lambda _checked=False: slot())
        layout.addWidget(button)
        return button

    def selected(self) -> dict | None:
        index = self._table.currentIndex()
        if not index.isValid():
            return None
        return self._model.plates[index.row()]

    def reload(self):
        self._reload_ticket = self._start("reload", self.library.list_plates)

    def _start(self, kind: str, action) -> int:
        ticket = next(_JOB_IDS)
        self._jobs[ticket] = kind
        QtCore.QThreadPool.globalInstance().start(_Job(self._bus, ticket, action))
        return ticket

    @QtCore.Slot(int, object, object)
    def _completed(self, ticket: int, result, error):
        kind = self._jobs.pop(ticket, None)
        if kind is None:
            return
        if kind == "preview":
            if ticket == self._preview_ticket:
                self._preview_widget.set_image(result, "缩略图读取失败" if error else "无缩略图")
            return
        if kind == "reload":
            if ticket != self._reload_ticket:
                return
            if error:
                self._set_status(self._error(error))
                return
            plate = self.selected()
            pid = self._next_selected
            self._next_selected = None
            if pid is None and plate:
                pid = plate["id"]
            self._plates = result
            self._update_folders()
            self._filter(preferred=pid)
            return

        self._mutating = False
        self._availability()
        if error:
            self._set_status(self._error(error))
            return
        if kind == "guard":
            self._remove_checked(*result)
            return
        if kind == "import":
            total, failed, preferred = result
            details = "\n".join(f"{name} — {reason}" for name, reason in failed)
            message = f"导入 {total} 盘" if not failed else f"导入 {total} 盘，{len(failed)} 个文件失败"
            if len(failed) == 1 and total == 0:
                message = f"导入失败，{failed[0][1]}"
            self._set_status(message, details)
            if preferred is not None:
                self._search.clear()
                folder = self._folders.currentData()
                if folder is not None and not self._inside(preferred["folder"], folder):
                    self._folders.setCurrentIndex(0)
                self._next_selected = preferred["id"]
        else:
            self._set_status("已删除切片盘" if kind == "remove" else "已更新切片资料")
            if kind == "edit":
                self._next_selected = result["id"]
                source_folder = self._folders.currentData()
                if source_folder is not None and not self._inside(result["folder"], source_folder):
                    self._folders.setCurrentIndex(0)
        self.reload()

    @staticmethod
    def _error(error: Exception) -> str:
        if isinstance(error, ValueError):
            return str(error) or "操作失败"
        return "操作失败，请重试"

    def _set_status(self, message: str, details: str = ""):
        self._status.setText(message)
        self._status.setToolTip(f"<p>{escape(details or message).replace(chr(10), '<br>')}</p>")

    def _update_folders(self):
        current = self._folders.currentData()
        folders = {plate["folder"] for plate in self._plates if plate["folder"]}
        folders |= {folder.split("/")[0] for folder in folders}
        with QtCore.QSignalBlocker(self._folders):
            self._folders.clear()
            self._folders.addItem("全部文件夹", None)
            self._folders.addItem("根目录", "")
            for folder in sorted(folders, key=str.casefold):
                self._folders.addItem(folder, folder)
            self._folders.setCurrentIndex(max(self._folders.findData(current), 0))

    @staticmethod
    def _inside(path: str, folder: str) -> bool:
        return path == folder or (bool(folder) and path.startswith(folder + "/"))

    def _filter(self, _value=None, *, preferred=None):
        current = self.selected()
        selected_id = preferred or (current["id"] if current else None)
        folder = self._folders.currentData()
        words = self._search.text().casefold().split()
        matches = []
        for plate in self._plates:
            if folder is not None and not self._inside(plate["folder"], folder):
                continue
            searchable = " ".join(
                (
                    plate["name"],
                    plate["folder"],
                    plate["model"],
                    plate["bed"],
                    _material_types(plate),
                    f"第{plate['plate']}盘",
                )
            ).casefold()
            if all(word in searchable for word in words):
                matches.append(plate)

        with QtCore.QSignalBlocker(self._table.selectionModel()):
            self._model.set_plates(matches)
            if matches:
                row = next((i for i, plate in enumerate(matches) if plate["id"] == selected_id), 0)
                self._table.selectRow(row)
                index = self._model.index(row, 0)
                self._table.setCurrentIndex(index)
                self._table.scrollTo(index)
        self._selection_changed()

    def _selection_changed(self, *_args):
        plate = self.selected()
        self._preview_timer.stop()
        self._preview_ticket = None
        self._preview_id = plate["id"] if plate else None
        self._details.verticalScrollBar().setValue(0)
        if plate is None:
            self._name.setText("选择一个切片盘")
            self._meta.clear()
            self._material.clear()
            self._preview_widget.set_image(None)
        else:
            self._name.setText(plate["name"])
            self._name.setToolTip(f"<p>{escape(plate['name'])}</p>")
            printer = plate["model"] or "机型未知"
            nozzle_type = {"Standard": "标准", "High Flow": "高流量"}.get(plate["nozzle_type"], "")
            nozzle = f"{_nozzle(plate)} {nozzle_type}".strip()
            bed = plate["bed"] or "热床未知"
            grams = f"{plate['grams']:g} g" if plate["grams"] is not None else "—"
            self._meta.setText(
                f"第 {plate['plate']} 盘  ·  {plate['folder'] or '根目录'}\n"
                f"{printer}  ·  {nozzle}\n{bed}\n预计 {_duration(plate['seconds'])}  ·  {grams}"
            )
            lines = []
            for material in plate["filaments"]:
                amount = f"{material['grams']:g} g" if material["grams"] is not None else "—"
                color = f" #{material['color']}" if material["color"] else ""
                lines.append(f"耗材 {material['slot'] + 1}  {material['type'] or '未知'}{color}  {amount}")
            self._material.setText("\n".join(lines) or "切片未提供耗材用量")
            self._preview_widget.set_image(None, "正在读取缩略图…")
            self._preview_timer.start()
        self._availability()

    def _availability(self):
        plate = self.selected()
        self._direct_button.setEnabled(plate is not None)
        self._enqueue_button.setEnabled(plate is not None)
        show_prediction = callable(getattr(self._context, "show_prediction", None))
        self._predict_button.setEnabled(plate is not None and show_prediction)
        for button in self._admin_buttons:
            button.setEnabled(not self._mutating)
        if self._admin:
            self._context_button.setEnabled(
                not self._mutating and callable(getattr(self._context, "selection", None))
            )
            self._pin_button.setText("取消置顶" if plate and plate["pinned"] else "置顶")
        for button in self._edit_buttons:
            button.setEnabled(plate is not None and not self._mutating)

    def _start_preview(self):
        if self._preview_id is not None:
            self._preview_ticket = self._start("preview", partial(self.library.preview, self._preview_id))

    def _mutation(self, kind: str, action, status: str):
        if self._admin and not self._mutating:
            self._mutating = True
            self._availability()
            self._set_status(status)
            self._start(kind, action)

    def _pick_files(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self,
            "导入已切片文件",
            "",
            "Bambu Studio 已切片文件 (*.3mf)",
        )
        self._import_paths([Path(path) for path in paths])

    def _import_context(self):
        if not self._admin:
            return
        try:
            selection = self._context.selection()
            if selection:
                self._import_paths([Path(selection["path"])], preferred_plate=selection.get("plate"))
            else:
                self._set_status("主程序尚未选择已切片文件")
        except (ValueError, OSError, KeyError, TypeError) as error:
            self._set_status(self._error(error))

    def _import_paths(self, paths: list[Path], *, preferred_plate: int | None = None):
        if paths:
            folder = self._folders.currentData() or ""
            self._mutation(
                "import",
                partial(_import_batch, self.library, paths, folder, preferred_plate),
                f"正在导入 {len(paths)} 个切片文件…",
            )

    @staticmethod
    def _local_paths(event) -> list[Path]:
        return [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]

    def _accept_drag(self, event):
        if (
            self._admin
            and not self._mutating
            and any(path.suffix.lower() == ".3mf" for path in self._local_paths(event))
        ):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragEnterEvent(self, event):
        self._accept_drag(event)

    def dragMoveEvent(self, event):
        self._accept_drag(event)

    def dropEvent(self, event):
        self._accept_drag(event)
        if event.isAccepted():
            self._import_paths(self._local_paths(event))

    def _dispatch(self, signal):
        plate = self.selected()
        if plate:
            signal.emit(plate["id"])

    def _prediction(self):
        plate = self.selected()
        if plate and callable(getattr(self._context, "show_prediction", None)):
            try:
                self._context.show_prediction(Path(plate["path"]), plate=plate["plate"])
            except (ValueError, OSError, RuntimeError) as error:
                self._set_status(self._error(error))

    def _pin(self):
        plate = self.selected()
        if plate:
            self._mutation(
                "edit", partial(self.library.pin, plate["id"], not plate["pinned"]), "正在更新置顶…"
            )

    def _rename(self):
        plate = self.selected()
        if plate and self._admin and not self._mutating:
            name, okay = QtWidgets.QInputDialog.getText(self, "重命名切片盘", "名称", text=plate["name"])
            if okay and name != plate["name"]:
                self._mutation("edit", partial(self.library.rename, plate["id"], name), "正在保存名称…")

    def _move(self):
        plate = self.selected()
        if plate and self._admin and not self._mutating:
            folder, okay = QtWidgets.QInputDialog.getText(
                self,
                "移动切片盘",
                "文件夹最多两级，用 / 分隔，留空移到根目录",
                text=plate["folder"],
            )
            if okay and folder != plate["folder"]:
                self._mutation("edit", partial(self.library.move, plate["id"], folder), "正在移动切片盘…")

    def _confirm_remove(self):
        plate = self.selected()
        if plate:
            self._mutation(
                "guard",
                partial(self._check_remove, self._in_use, plate["id"], plate["name"]),
                "正在核对切片引用…",
            )

    @staticmethod
    def _check_remove(check, plate_id: str, name: str):
        return plate_id, name, check(plate_id)

    def _remove_checked(self, plate_id: str, name: str, in_use: bool):
        if in_use:
            self._set_status("该切片盘仍被任务或模板引用，无法删除")
            return
        dialog = QtWidgets.QMessageBox(parent=self)
        dialog.setWindowTitle("删除切片盘")
        dialog.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        dialog.setText(f"从文件库删除「{name}」？")
        dialog.setStandardButtons(
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No
        )
        dialog.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
        answer = dialog.exec()
        dialog.deleteLater()
        if answer == QtWidgets.QMessageBox.StandardButton.Yes:
            self._mutation("remove", partial(self._remove, plate_id), "正在删除切片盘…")
        else:
            self._set_status("")

    def _context_menu(self, position):
        index = self._table.indexAt(position)
        if not index.isValid():
            return
        self._table.setCurrentIndex(index)
        menu = QtWidgets.QMenu(self)
        menu.addAction("直接打印", partial(self._dispatch, self.direct))
        menu.addAction("加入队列", partial(self._dispatch, self.enqueue))
        if self._predict_button.isEnabled():
            menu.addAction("查看炸单预测", self._prediction)
        if self._admin and not self._mutating:
            menu.addSeparator()
            menu.addAction(self._pin_button.text(), self._pin)
            menu.addAction("重命名", self._rename)
            menu.addAction("移动", self._move)
            menu.addAction("删除", self._confirm_remove)
        try:
            menu.exec(self._table.viewport().mapToGlobal(position))
        finally:
            menu.deleteLater()

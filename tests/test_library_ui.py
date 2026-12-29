"""无界面设备的 Qt 文件库交互测试。"""

import os
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtGui, QtWidgets
except ImportError:
    QtWidgets = None

from farm.library import Library

if QtWidgets is not None:
    from farm.library_ui import LibraryPage


def make_archive(path: Path, indices=(1,), preview: bytes | None = None):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.comment = path.name.encode("utf-8")
        archive.writestr("[Content_Types].xml", "<Types/>")
        for index in indices:
            archive.writestr(
                f"Metadata/plate_{index}.gcode",
                (
                    "; BambuStudio 02.09.02.62\n"
                    "; printer_model = Bambu Lab A1\n"
                    "; nozzle_diameter = 0.4\n"
                    "; nozzle_volume_type = Standard\n"
                    "; filament_type = PETG\n"
                    "; filament_colour = #123456\n"
                    "; total filament weight [g] : 2.10\n"
                    "; total estimated time: 3m 5s\n"
                    "G1 X1 Y1 E0.1\n"
                ),
            )
            if preview is not None:
                archive.writestr(f"Metadata/plate_{index}.png", preview)
    return path


class StubContext:
    def __init__(self):
        self.current = None
        self.predictions = []

    def selection(self):
        return self.current

    def show_prediction(self, path, *, plate):
        self.predictions.append((path, plate))


@unittest.skipIf(QtWidgets is None, "PySide6 未安装")
class LibraryPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.library = Library(self.root / "文件库")
        self.context = StubContext()
        self.referenced = set()
        self.remove_calls = []
        self.main_thread = threading.get_ident()

    def open_page(self, **kwargs):
        def remove(plate_id):
            self.remove_calls.append((plate_id, threading.get_ident()))
            self.library.remove(plate_id, in_use=plate_id in self.referenced)

        page = LibraryPage(
            self.library,
            in_use=self.referenced.__contains__,
            context=self.context,
            remove=remove,
            **kwargs,
        )
        page.resize(830, 530)
        page.show()
        self.addCleanup(self.destroy_page, page)
        return page

    def destroy_page(self, page):
        page.close()
        page.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def until(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.app.processEvents()
            if time.monotonic() >= deadline:
                self.fail("页面未在预期时间内更新")
            time.sleep(0.005)

    def test_open_search_preview_and_dispatch_with_plate_number(self):
        image = QtGui.QImage(12, 12, QtGui.QImage.Format.Format_RGBA8888)
        image.fill(QtGui.QColor("#087F72"))
        raw = QtCore.QBuffer()
        raw.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        self.assertTrue(image.save(raw, "PNG"))
        file = make_archive(self.root / "上件.gcode.3mf", (2, 15), bytes(raw.data()))
        first, last = self.library.import_file(file, "比赛/上件")
        self.library.rename(last["id"], "末盘")
        page = self.open_page()
        self.until(lambda: page.selected() is not None)
        self.assertLessEqual(page.minimumSizeHint().width(), 830)
        self.assertLessEqual(page.minimumSizeHint().height(), 530)
        page._search.setText("末盘 PETG")
        self.assertEqual(page.selected()["id"], last["id"])
        self.assertIn("第 15 盘", page._meta.text())
        self.until(lambda: not page._preview_widget._image.isNull())
        chosen = []
        page.enqueue.connect(lambda plate: chosen.append(("enqueue", plate)))
        page.direct.connect(lambda plate: chosen.append(("direct", plate)))
        page._enqueue_button.click()
        page._direct_button.click()
        page._predict_button.click()
        self.assertEqual(chosen, [("enqueue", last["id"]), ("direct", last["id"])])
        self.assertEqual(self.context.predictions, [(Path(last["path"]), 15)])
        page._search.clear()
        page._folders.setCurrentIndex(page._folders.findData("比赛"))
        self.assertEqual(page._model.rowCount(), 2)
        page._folders.setCurrentIndex(page._folders.findData(""))
        self.assertIsNone(page.selected())
        self.assertFalse(page._direct_button.isEnabled())

    def test_current_selection_import_and_admin_edit(self):
        source = make_archive(self.root / "双盘.gcode.3mf", (1, 7))
        self.context.current = {"path": source, "plate": 7}
        page = self.open_page()
        page._context_button.click()
        self.until(lambda: page.selected() is not None and page.selected()["plate"] == 7)
        key = page.selected()["id"]
        self.assertEqual(page._model.rowCount(), 2)
        with patch.object(QtWidgets.QInputDialog, "getText", return_value=("重命名", True)):
            page._rename_button.click()
        self.until(lambda: page.selected() and page.selected()["name"] == "重命名")
        with patch.object(QtWidgets.QInputDialog, "getText", return_value=("比赛/壁板", True)):
            page._move_button.click()
        self.until(lambda: page.selected() and page.selected()["folder"] == "比赛/壁板")
        page._pin_button.click()
        self.until(lambda: page.selected() and page.selected()["pinned"])
        self.assertEqual(page.selected()["id"], key)
        self.assertEqual(page._model.plates[0]["id"], key)

    def test_drop_batches_reports_partial_failure(self):
        first = make_archive(self.root / "左侧.gcode.3mf")
        second = make_archive(self.root / "右侧.gcode.3mf")
        bad = self.root / "普通工程.3mf"
        bad.write_bytes(b"not sliced")
        page = self.open_page()
        mime = QtCore.QMimeData()
        mime.setUrls(
            [
                QtCore.QUrl.fromLocalFile(str(first)),
                QtCore.QUrl.fromLocalFile(str(second)),
                QtCore.QUrl.fromLocalFile(str(bad)),
            ]
        )
        drag = QtGui.QDragEnterEvent(
            QtCore.QPoint(6, 5),
            QtCore.Qt.DropAction.CopyAction,
            mime,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )
        page.dragEnterEvent(drag)
        self.assertTrue(drag.isAccepted())
        drop = QtGui.QDropEvent(
            QtCore.QPointF(6, 5),
            QtCore.Qt.DropAction.CopyAction,
            mime,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )
        page.dropEvent(drop)
        self.until(lambda: page._model.rowCount() == 2)
        self.assertIn("导入 2 盘，1 个文件失败", page._status.text())
        self.assertIn("普通工程.3mf", page._status.toolTip())

    def test_file_picker_batch_and_context_menu(self):
        first = make_archive(self.root / "左支架.gcode.3mf")
        second = make_archive(self.root / "右支架.gcode.3mf")
        page = self.open_page()
        with patch.object(
            QtWidgets.QFileDialog, "getOpenFileNames", return_value=([str(first), str(second)], "")
        ):
            page._import_button.click()
        self.until(lambda: page._model.rowCount() == 2)

        selected = []
        page.direct.connect(selected.append)
        row_two = page._model.index(1, 0)
        position = page._table.visualRect(row_two).center()

        seen_actions = []

        def trigger_print():
            menu = page.findChild(QtWidgets.QMenu)
            try:
                actions = {action.text(): action for action in menu.actions()}
                seen_actions.extend(actions)
                actions["直接打印"].trigger()
            finally:
                menu.close()

        QtCore.QTimer.singleShot(0, trigger_print)
        page._context_menu(position)
        self.app.processEvents()
        self.assertIn("重命名", seen_actions)
        self.assertEqual(selected, [page._model.plates[1]["id"]])

    def test_delete_guard_and_external_remove_run_without_gui_thread(self):
        plate = self.library.import_file(make_archive(self.root / "待删.gcode.3mf"))[0]
        page = self.open_page()
        self.until(lambda: page.selected() is not None)
        self.referenced.add(plate["id"])
        page._delete_button.click()
        self.until(lambda: "仍被" in page._status.text())
        self.assertEqual(self.remove_calls, [])
        self.referenced.clear()
        with patch.object(
            QtWidgets.QMessageBox,
            "exec",
            return_value=QtWidgets.QMessageBox.StandardButton.Yes,
        ):
            page._delete_button.click()
            self.until(lambda: page._model.rowCount() == 0)
        self.assertEqual(len(self.remove_calls), 1)
        self.assertEqual(self.remove_calls[0][0], plate["id"])
        self.assertNotEqual(self.remove_calls[0][1], self.main_thread)

    def test_non_admin_can_browse_and_dispatch(self):
        plate = self.library.import_file(make_archive(self.root / "公共.gcode.3mf"))[0]
        page = self.open_page(admin=False)
        self.until(lambda: page.selected() is not None)
        self.assertFalse(page.acceptDrops())
        self.assertEqual(page._edit_buttons, ())
        self.assertEqual(page._admin_buttons, [])
        chosen = []
        page.enqueue.connect(chosen.append)
        page._enqueue_button.click()
        page._predict_button.click()
        self.assertEqual(chosen, [plate["id"]])
        self.assertEqual(self.context.predictions, [(Path(plate["path"]), 1)])

    def test_destroy_while_background_job_finishes(self):
        released = threading.Event()
        started = threading.Event()
        finished = threading.Event()
        list_plates = self.library.list_plates

        def slow_reload():
            try:
                started.set()
                released.wait(3)
                return list_plates()
            finally:
                finished.set()

        with patch.object(self.library, "list_plates", side_effect=slow_reload):
            page = LibraryPage(
                self.library,
                in_use=lambda _: False,
                context=self.context,
                remove=lambda _: None,
                admin=False,
            )
            self.until(started.is_set)
            self.destroy_page(page)
            released.set()
            self.until(finished.is_set)
            self.assertTrue(QtCore.QThreadPool.globalInstance().waitForDone(3000))


if __name__ == "__main__":
    unittest.main()

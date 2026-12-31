"""Task-card raster reuse must preserve data, selection, scaling and live feedback."""

import os
from types import SimpleNamespace
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6 import QtCore, QtGui, QtWidgets
except ImportError:
    QtWidgets = None

if QtWidgets is not None:
    from farm.project_board import ProjectBoard, TaskList


@unittest.skipIf(QtWidgets is None, "PySide6 未安装")
class TaskSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.board = ProjectBoard(SimpleNamespace(preview=lambda key: None))
        self.lane = TaskList(self.board, "p")
        self.lane.setParent(self.board.canvas)
        self.lane.cards["1"] = ("传感器底盖", "plate:3", "排队中", "queued", "待打 2 / 2", "11 分钟", "")
        item = QtWidgets.QListWidgetItem("1")
        item.setData(QtCore.Qt.UserRole, "1")
        self.lane.addItem(item)
        self.addCleanup(self.board.deleteLater)

    def draw(self, scale=1.5, offset=1, *, direct=False, selected=False, font="Microsoft YaHei UI"):
        image = QtGui.QImage(820, 320, QtGui.QImage.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(scale)
        image.fill(QtGui.QColor("#16171b"))
        option = QtWidgets.QStyleOptionViewItem()
        option.rect = QtCore.QRect(3, offset, 305, 99)
        option.font = QtGui.QFont(font)
        option.state = QtWidgets.QStyle.State_Enabled
        if selected:
            option.state |= QtWidgets.QStyle.State_Selected
        saved = self.board._surfaces
        try:
            if direct:
                self.board._surfaces = None
            with QtGui.QPainter(image) as p:
                self.lane.itemDelegate().paint(p, option, self.lane.model().index(0, 0))
        finally:
            self.board._surfaces = saved
        return image

    def test_same_surface_when_scrolling_to_same_subpixel_origin(self):
        for scale in (1., 1.25, 1.5, 1.75, 2.):
            for y in (0, 1, 2, 3, 4, 5):
                with self.subTest(dpr=scale, y=y):
                    self.assertEqual(self.draw(scale, y), self.draw(scale, y, direct=True))
        cache = self.board._surfaces
        count, cost = len(cache.tiles), cache.cost
        self.assertTrue(0 < count < 30)
        self.draw(scale=2., offset=6)
        self.assertEqual((len(cache.tiles), cache.cost), (count, cost))

    def test_live_feedback_is_never_frozen_and_changes_are_visible(self):
        normal = self.draw()
        self.assertNotEqual(normal, self.draw(selected=True))
        name, plate, _, _, _, amount, _ = self.lane.cards["1"]
        self.lane.cards["1"] = (name, plate, "需处理", "attention", "待打 1 / 2", amount, "")
        changed = self.draw()
        self.assertNotEqual(normal, changed)
        self.assertEqual(self.draw(direct=True), changed)
        preview = QtGui.QPixmap(100, 70)
        preview.fill(QtGui.QColor("orange"))
        self.board.previews[plate] = preview
        self.assertNotEqual(changed, self.draw())
        self.assertEqual(self.draw(font="Courier New"), self.draw(font="Courier New", direct=True))
        count = len(self.board._surfaces.tiles)
        self.lane.hovered["1"] = .5
        self.assertEqual(self.draw(), self.draw(direct=True))
        self.lane.hovered.clear()
        self.lane.entering.add("1")
        self.lane.appear = .4
        self.assertEqual(self.draw(), self.draw(direct=True))
        self.assertEqual(len(self.board._surfaces.tiles), count)

    def test_resize_bypasses_reuse_and_memory_is_bounded(self):
        cache = self.board._surfaces
        self.board.canvas._ease_lane = SimpleNamespace(_goal=QtCore.QRect(0, 0, 987, 400))
        self.draw()
        self.assertFalse(cache.tiles)
        self.board.canvas._ease_lane = None
        cache.LIMIT = 330000
        for i in range(6):
            self.lane.cards["1"] = (str(i), *self.lane.cards["1"][1:])
            self.assertEqual(self.draw(), self.draw(direct=True))
            self.assertLessEqual(cache.cost, cache.LIMIT)
        self.assertEqual(len(cache.tiles), 1)

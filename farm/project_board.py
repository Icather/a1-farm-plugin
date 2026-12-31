"""Project columns for the shared queue. No separate jobs or dispatch path."""
from collections import OrderedDict
from math import ceil

from PySide6.QtCore import Qt, QSize, QRect, QLine, QPointF, QPoint, QSignalBlocker, Signal
from PySide6.QtGui import QColor, QFont, QPen, QPainter, QPixmap, QPolygon
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QLabel, QListWidget, QListWidgetItem, QScrollArea,
    QStyle, QStyledItemDelegate, QWidget,
)

from .library import LibraryError
from .widgets import motion, box, label, line, mass_text, time_text, total

COLORS = ("#aec0dd", "#a6b6d0", "#d1ab78", "#9aafd1", "#b5a4c4", "#db918a")
STATUS = {
    "held": ("暂缓", "#d7b484", "#382c1f"),
    "queued": ("排队中", "#a6b6d0", "#2b3241"),
    "ready": ("可派发", "#a2c3b9", "#23322f"),
    "active": ("在途", "#9eb7d8", "#283444"),
    "attention": ("需处理", "#db918a", "#402528"),
    "clear": ("待清盘", "#d7b484", "#382c1f"),
}
MONO_FAMILIES = ("Cascadia Mono", "Consolas", "Microsoft YaHei UI")
LANE_SHADE = QColor("#16171b")
CARD_EDGE = QPen(QColor("#333740"), 1.)
CARD_SHADE = QColor("#202127")
THUMB_SHADE = QColor("#13171c")
GRID_PEN = QPen(QColor("#28313b"), 1)
CORNERS_PEN = QPen(QColor("#627080"), 1)
TEXT_LEFT = Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine
TEXT_CENTER = Qt.AlignVCenter | Qt.AlignHCenter | Qt.TextSingleLine
TEXT_RIGHT = Qt.AlignVCenter | Qt.AlignRight | Qt.TextSingleLine
THUMB_GRIDS = {
    side: QPolygon([QPoint(x, y) for x in range(8, side, 8) for y in range(8, side, 8)])
    for side in (46, 64)
}
THUMB_CORNERS = {
    side: [
        line
        for x, sx in ((6, 1), (side - 7, -1))
        for y, sy in ((6, 1), (side - 7, -1))
        for line in (QLine(x, y, x + sx * 5, y), QLine(x, y, x, y + sy * 5))
    ]
    for side in (46, 64)
}


class _CardSurfaces:
    """Per-board, in-memory LRU for stable tiles. No global pixmap cache."""
    LIMIT = 16 * 1024 * 1024

    def __init__(self):
        self.tiles = OrderedDict()
        self.cost = 0

    def remember(self, key, tile):
        self.tiles[key] = tile
        self.cost += tile.width() * tile.height() * 4
        while self.cost > self.LIMIT or len(self.tiles) > 128:
            old = self.tiles.popitem(last=False)[1]
            self.cost -= old.width() * old.height() * 4

    def paint(self, painter, rect, identity, draw, args):
        # Keep the exact device-pixel origin on fractional-scale screens.
        # Other paint transforms (e.g. scaled drag previews) use the delegate.
        transform = painter.deviceTransform()
        scale = transform.m11()
        if (not 1. <= scale <= 3. or scale != transform.m22() or transform.m12()
                or transform.m21() or scale != painter.device().devicePixelRatioF()):
            return False
        x, y = transform.map(QPointF(rect.topLeft())).toTuple()
        fx, fy = x % 1, y % 1
        if fx * 8 != round(fx * 8) or fy * 8 != round(fy * 8):
            return False
        key = identity, rect.width(), rect.height(), scale, fx, fy
        start = QPointF(rect.x() - fx/scale, rect.y() - fy/scale)
        tile = self.tiles.get(key)
        if tile is None:
            tile = QPixmap(ceil(rect.width()*scale + fx), ceil(rect.height()*scale + fy))
            if tile.isNull():
                return False
            tile.setDevicePixelRatio(scale)
            tile.fill(LANE_SHADE)
            with QPainter(tile) as layer:
                layer.translate(-start)
                draw(layer, *args)
            self.remember(key, tile)
        else:
            self.tiles.move_to_end(key)
        painter.save()
        painter.setClipRect(rect, Qt.IntersectClip)
        painter.drawPixmap(start, tile)
        painter.restore()
        return True


class TaskCard(QStyledItemDelegate):
    """Paint just the visible cards. The native list retains keyboard and drag support."""

    def __init__(self, lane):
        super().__init__(lane)
        self.lane = lane
        self._base_font = None
        self._fonts = {}

    def _font(self, size, bold, mono=False):
        key = size, bold, mono
        font = self._fonts.get(key)
        if font is None:
            font = QFont(self._base_font)
            if mono:
                font.setFamilies(MONO_FAMILIES)
            font.setPixelSize(size)
            font.setBold(bold)
            self._fonts[key] = font
        return font

    def sizeHint(self, option, index):
        return QSize(100, 70 if self.lane.compact else 99)

    def paint(self, painter, option, index):
        key = index.data(Qt.UserRole)
        if key not in self.lane.cards:
            return
        name, plate, status, state, count, amount, _ = self.lane.cards[key]
        if self._base_font != option.font:
            self._base_font = QFont(option.font)
            self._fonts.clear()
        selected = bool(option.state & QStyle.State_Selected)
        hover = self.lane.hovered.get(key, float(bool(option.state & QStyle.State_MouseOver)))
        active = self.lane.picks.get(key, float(selected))
        if selected:
            active *= getattr(self.lane.board.transition, "selection_strength", 1.)
        down = self.lane.down if key == self.lane.pressed_key else 0.
        reveal = self.lane.appear if key in self.lane.entering else 1.
        preview = self.lane.board.preview(plate)
        args = (option, name, plate, status, state, count, amount,
                selected, hover, active, down, reveal, preview)
        if (not down and not hover and reveal == 1. and active in (0., 1.)
                and 0 < option.rect.width() <= 720 and not option.rect.isEmpty()
                and self.lane.state() != QAbstractItemView.DraggingState):
            column = self.lane.parentWidget()
            goal = getattr(getattr(column, "_ease_lane", None), "_goal", None)
            surfaces = getattr(self.lane.board, "_surfaces", None)
            # A column changing width would fill the LRU with single-use sizes.
            if surfaces is not None and (goal is None or goal.width() == column.width()):
                identity = (name, plate, status, state, count, amount, selected, active,
                            self.lane.compact, self._base_font.key(), preview.cacheKey() if preview else 0)
                if surfaces.paint(painter, option.rect, identity, self._draw, args):
                    return
        self._draw(painter, *args)

    def _draw(self, painter, option, name, plate, status, state, count, amount,
              selected, hover, active, down, reveal, preview):
        painter.save()
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        painter.setRenderHint(painter.RenderHint.SmoothPixmapTransform)
        lift = round(1.8*hover - 2*down - (1-reveal)*7)
        r = option.rect.adjusted(2, 3, -3, -5).translated(0, -lift)
        painter.setClipRect(option.rect)
        if reveal < 1:
            painter.setOpacity(.46 + .54*reveal)
        if hover or active or (selected and not motion):
            if motion:
                edge = motion.mix(motion.mix("#333740", "#5f687a", hover), "#8599bb", active)
                shade = motion.mix(motion.mix("#202127", "#2a2e36", hover), "#292f3c", active)
            else:
                edge = QColor("#8599bb" if selected else "#586779" if hover else "#333740")
                shade = QColor("#292f3c" if selected else "#2a2e36" if hover else "#202127")
            painter.setPen(QPen(edge, 1. + .35*active))
            painter.setBrush(shade)
        else:
            painter.setPen(CARD_EDGE)
            painter.setBrush(CARD_SHADE)
        painter.drawRoundedRect(r, 6, 6)
        compact = self.lane.compact
        side = 46 if compact else 64
        thumb = QRect(r.x() + 10, r.center().y() - side // 2, side, side)
        painter.setPen(Qt.NoPen)
        painter.setBrush(THUMB_SHADE)
        painter.drawRoundedRect(thumb, 4, 4)
        if preview:
            # The 3MF thumbnail need not be square.
            fitted = preview.size().scaled(thumb.size(), Qt.KeepAspectRatio)
            target = QRect(thumb.topLeft(), fitted)
            target.moveCenter(thumb.center())
            painter.drawPixmap(target, preview)
        else:
            # Keep the original device-pixel alignment during fractional scaling
            # and card motion. Only the two small vector batches are reused.
            painter.translate(thumb.topLeft())
            painter.setPen(GRID_PEN)
            painter.drawPoints(THUMB_GRIDS[side])
            painter.setPen(CORNERS_PEN)
            painter.drawLines(THUMB_CORNERS[side])
            painter.translate(-thumb.left(), -thumb.top())
            plate_no = plate.rsplit(":", 1)[-1]
            painter.setFont(self._font(14 if compact else 18, True, True))
            painter.setPen(QColor("#c6d4eb" if selected else "#b2bfd1"))
            painter.drawText(thumb, Qt.AlignCenter, "#" + plate_no.zfill(2))

        x, y = thumb.right() + 12, r.y()
        width = r.right() - x - 10

        def text(rect, value, size, ink, bold=False, flags=TEXT_LEFT, mono=False):
            painter.setFont(self._font(size, bold, mono))
            painter.setPen(QColor(ink))
            value = painter.fontMetrics().elidedText(value, Qt.ElideRight, max(1, rect.width()))
            painter.drawText(rect, flags, value)

        if compact:
            text(QRect(x, y + 8, width - 63, 20), name, 13, "#f0f3f7", True)
            text(QRect(x, y + 34, width - 80, 18), amount, 12, "#afbbcb")
        else:
            text(QRect(x, y + 8, width, 20), name, 14, "#f0f3f7", True)
            text(QRect(x, y + 32, width, 18), amount, 12, "#afbbcb")
        tag, ink, tint = STATUS.get(state, (status, "#bec9d7", "#2a323c"))
        pill = QRect(x + width - 60, y + 8, 60, 21) if compact else QRect(x, y + 58, 60, 21)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(tint))
        painter.drawRoundedRect(pill, 4, 4)
        painter.setBrush(QColor(ink))
        painter.drawEllipse(pill.left() + 6, pill.top() + 8, 5, 5)
        text(pill.adjusted(10, 0, 0, 0), tag, 12, ink, True, TEXT_CENTER)
        qty = QRect(x + width - 80, y + 32, 80, 22) if compact else QRect(x + 62, y + 57, width - 62, 23)
        text(qty, count, 12 if compact else 13, "#d3deeb", False, TEXT_RIGHT, True)
        painter.restore()


class TaskList(QListWidget):
    def __init__(self, board, pid):
        super().__init__()
        self.board, self.pid, self.cards = board, pid, {}
        self.compact = False
        self.hovered, self.picks = {}, {}
        self.pressed_key, self.over, self.chosen = None, None, None
        self.down, self.appear = 0., 1.
        self.entering = set()
        self.setItemDelegate(TaskCard(self))
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setUniformItemSizes(True)
        self.setMinimumSize(0, 0)
        self.setMouseTracking(True)
        self.setStyleSheet("QListWidget {background:transparent;border:0;outline:0;padding:0;}")
        self.currentItemChanged.connect(self.pick)
        self.itemClicked.connect(self.pick)
        self.itemDoubleClicked.connect(lambda item: board.edit.emit(item.data(Qt.UserRole)))

    def feedback(self, key, hover=False):
        attr, values = ("over", self.hovered) if hover else ("chosen", self.picks)
        previous = getattr(self, attr)
        if key == previous:
            return
        setattr(self, attr, key)
        if not motion:
            return
        start = dict(values)
        if key is not None:
            start.setdefault(key, 0.)
        if previous is not None:
            start.setdefault(previous, 1.)

        def tick(t):
            values.clear()
            if t < 1:
                values.update({k: v + (float(k == key) - v)*t for k, v in start.items()})
            elif key is not None:
                values[key] = 1.
            self.viewport().update()

        motion.animate(self, attr, 0., 1., tick, 132 if hover else 178)

    def mouseMoveEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        self.feedback(item.data(Qt.UserRole) if item is not None else None, hover=True)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.feedback(None, hover=True)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        if motion and item is not None and event.button() == Qt.LeftButton:
            self.pressed_key = item.data(Qt.UserRole)
            motion.animate(self, "tap", .65, 1., self._tap, 70)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.LeftButton:
            self._lift()

    def startDrag(self, actions):
        self._lift()
        super().startDrag(actions)

    def hideEvent(self, event):
        if motion:
            motion.cancel(self, "tap")
        self.pressed_key, self.down = None, 0.
        super().hideEvent(event)

    def _lift(self):
        if motion and self.pressed_key is not None:
            motion.animate(self, "tap", self.down, 0., self._tap, 156)

    def _tap(self, value):
        self.down = value
        self.viewport().update()

    def reveal(self, value):
        self.appear = value
        if value >= 1:
            self.entering.clear()
        self.viewport().update()

    def pick(self, item, *_):
        if item is not None and item.data(Qt.UserRole) != self.board.selected_key:
            self.board.picked.emit(item.data(Qt.UserRole))

    def dropEvent(self, event):
        item = self.currentItem()
        if event.source() is not self or not self.dragEnabled() or not item:
            event.ignore()
            return
        point = event.position().toPoint()
        target = self.itemAt(point)
        pos = self.count() if target is None else self.row(target) + int(
            point.y() > self.visualItemRect(target).center().y())
        pos -= int(pos > self.row(item))
        key = item.data(Qt.UserRole)
        # Store.move owns the ordering; Qt must not delete an item after the drop.
        event.ignore()
        if pos != self.row(item):
            self.board.moved.emit(key, pos)


class Lane(QFrame):
    def __init__(self, board, pid, tone):
        super().__init__()
        self.setObjectName("projectLane")
        self.setStyleSheet("QFrame#projectLane {background:" + LANE_SHADE.name()
                           + ";border:1px solid #2d3036;border-radius:7px;}")
        b = box(self, margin=8, gap=4)
        head = line(b, 8)
        head.setContentsMargins(5, 4, 5, 0)
        bar = label(head, "")
        bar.setFixedSize(3, 15)
        bar.setStyleSheet("background:"+tone+";border-radius:2px;")
        self.title = label(head, "", "section", 1)
        self.title.setMinimumWidth(0)
        self.count = label(head, "")
        self.count.setStyleSheet("color:"+tone+";background:#222730;padding:3px 7px;border-radius:4px;font-weight:600;")
        self.totals = label(b, "", "muted")
        self.totals.setContentsMargins(6, 0, 0, 3)
        self.listing = TaskList(board, pid)
        b.addWidget(self.listing, 1)
        self.blank = label(b, "暂无待打任务", "muted", 1)
        self.blank.setAlignment(Qt.AlignCenter)
        self.blank.hide()

    def fill(self, name, jobs, summary, movable, empty):
        listing = self.listing
        listing.setAccessibleName(name + " 任务")
        self.title.setToolTip(name)
        self.count.setText(f"{sum(j['remaining'] for j in jobs)} 份待打")
        waiting = [summary[j["id"]] for j in jobs if j["remaining"]]
        self.totals.setText(f"{len(jobs)} 项  ·  {time_text(total(waiting, 'remaining_seconds'))}"
                            f"  ·  {mass_text(total(waiting, 'remaining_grams'))}")
        self.blank.setText(empty)
        self.blank.setVisible(not jobs)
        listing.setVisible(bool(jobs))
        listing.setDragEnabled(movable and all(j["remaining"] for j in jobs))
        listing.setAcceptDrops(listing.dragEnabled())
        cards = {}
        for job in jobs:
            key = job["id"]
            info = summary[key]
            amount = time_text(info["remaining_seconds"]) + "  ·  " + mass_text(info["remaining_grams"])
            if not job["remaining"]:
                amount = job["order_name"] or job["owner"]
            count = f"待打 {job['remaining']} / {job['copies']}"
            if job["running"]:
                count = f"在途 {job['running']} · 余 {job['remaining']}"
            extra = "\n".join(x for x in (job["order_name"], info["reason"], job["note"]) if x)
            cards[key] = (job["name"], job["plate"], info["label"], info["state"], count, amount, extra)
        if cards == listing.cards and list(cards) == list(listing.cards):
            return
        changed = list(cards) != list(listing.cards)
        if changed:
            listing.entering = set(cards).difference(listing.cards)
        scroll = listing.verticalScrollBar().value()
        with QSignalBlocker(listing):
            listing.clear()
            listing.cards = cards
            for key, (title, _, status, _, count, amount, extra) in cards.items():
                item = QListWidgetItem(f"{title}  {count}  {status}")
                item.setData(Qt.UserRole, key)
                item.setToolTip(f"{title}\n{amount}  ·  {count}\n{extra}")
                listing.addItem(item)
            listing.doItemsLayout()
            listing.verticalScrollBar().setValue(scroll)
        if changed and motion:
            listing.feedback(None, hover=True)
            if listing.entering:
                motion.animate(listing, "filter", 0., 1., listing.reveal, 172)
            else:
                motion.cancel(listing, "filter")
                listing.reveal(1.)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = self.height() < 249
        self.totals.setVisible(self.height() >= 145)
        if compact != self.listing.compact:
            self.listing.compact = compact
            self.listing.doItemsLayout()
        self.fit_title()

    def fit_title(self):
        width = max(48, self.width() - self.count.sizeHint().width() - 60)
        self.title.setText(self.title.fontMetrics().elidedText(self.title.toolTip(), Qt.ElideRight, width))


class ProjectBoard(QScrollArea):
    picked = Signal(str)
    edit = Signal(str)
    moved = Signal(str, int)

    def __init__(self, library):
        super().__init__()
        self.library = library
        self.lanes, self.locations, self.previews = {}, {}, OrderedDict()
        self._surfaces = _CardSurfaces()
        self.selected_key = None
        self.transition = None
        # Keep a bounded number of temporarily filtered columns, including
        # their scroll positions. Never keep a second set of clickable items.
        self._parked = OrderedDict()
        self.setAccessibleName("项目看板")
        self.setFrameShape(QFrame.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.horizontalScrollBar().setAccessibleName("左右浏览项目")
        self.horizontalScrollBar().setStyleSheet("""
            QScrollBar:horizontal {background:#181c22;height:11px;border-radius:5px;margin:0;}
            QScrollBar::handle:horizontal {background:#4b5565;min-width:44px;border-radius:6px;margin:1px;}
            QScrollBar::handle:horizontal:hover {background:#73829a;}
            QScrollBar::handle:horizontal:disabled {background:#2d3036;}
            QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal {width:0;}
        """)
        self.canvas = QWidget()
        self.setWidget(self.canvas)
        self.canvas.setAutoFillBackground(False)
        self.empty = QLabel(self.viewport())
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setStyleSheet("color:#a1a6b1;")
        self.setMinimumSize(0, 139)

    def preview(self, key):
        if key not in self.previews:
            try:
                raw = self.library.preview(key)
            except (LibraryError, OSError):
                raw = None
            pix = QPixmap()
            self.previews[key] = pix.scaled(144, 144, Qt.KeepAspectRatio, Qt.SmoothTransformation) if (
                raw and pix.loadFromData(raw, "PNG")) else None
            if len(self.previews) > 128:
                self.previews.popitem(last=False)
        self.previews.move_to_end(key)
        return self.previews[key]

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange()

    def arrange(self, origins=None):
        width, height = self.viewport().width(), self.viewport().height()
        self.empty.setGeometry(self.viewport().rect())
        n = max(1, len(self.lanes))
        gap = 12
        visible = max(1, min(n, (width+gap)//(286+gap)))
        size = max(286, (width+gap)//visible-gap)
        if n > visible and size > 395:
            size = max(286, int((width+gap)/(visible+.4))-gap)
        self.canvas.resize(max(width, n*(size+gap)-gap), max(0, height-1))
        for i, (pid, lane) in enumerate(self.lanes.items()):
            end = QRect(i*(size+gap), 0, size, self.canvas.height())
            current = getattr(lane, "_ease_lane", None)
            if origins is not None:
                # Expand surviving columns in place. On reversal their actual
                # rectangles and velocity are the starting point for the new layout.
                if pid in origins:
                    lane.raise_()
                start = origins.get(pid, end.translated(0, 10))
                # A far-off lane should not fly across multiple screens.
                if abs(start.x() - end.x()) > width:
                    start = end.translated(0, 10)
                motion.glide(lane, "lane", start, end, lane.setGeometry, 236)
            elif current is None or getattr(current, "_goal", None) != end:
                if current is not None:
                    motion.cancel(lane, "lane")
                lane.setGeometry(end)
            lane.fit_title()

    def render_jobs(self, projects, rows, summary, movable, empty, *, transition=False):
        origins = None
        if (transition and list(self.lanes) != list(projects) and motion
                and hasattr(motion, "glide") and motion.enabled(self)):
            origins = {pid: lane.geometry() for pid, lane in self.lanes.items()}
        groups = {pid: [] for pid in projects}
        self.locations = {}
        for job in rows.values():
            pid = job["project_id"]
            self.locations[job["id"]] = (pid, len(groups[pid]))
            groups[pid].append(job)
        if list(self.lanes) != list(groups):
            for pid, lane in self.lanes.items():
                if pid not in groups:
                    if motion:
                        motion.cancel(lane, "lane")
                    lane.hide()
                    self._parked[pid] = lane
            arranged = {}
            for i, pid in enumerate(groups):
                lane = self.lanes.get(pid) or self._parked.pop(pid, None)
                if lane is None:
                    lane = Lane(self, pid, COLORS[i % len(COLORS)] if pid else "#acb8c8")
                    lane.setParent(self.canvas)
                arranged[pid] = lane
            self.lanes = arranged
            while len(self._parked) > 16:
                self._parked.popitem(last=False)[1].deleteLater()
        self.empty.setText(empty)
        self.empty.setVisible(not groups)
        for pid, lane in self.lanes.items():
            lane.fill(projects[pid], groups[pid], summary, movable, empty)
            if lane.isHidden():
                lane.show()
        self.arrange(origins)

    def reveal_lane(self, pid):
        lane = self.lanes[pid]
        bar = self.horizontalScrollBar()
        rect = getattr(getattr(lane, "_ease_lane", None), "_goal", lane.geometry())
        if rect.x() < bar.value():
            bar.setValue(rect.x())
        elif rect.x() + rect.width() > bar.value() + self.viewport().width():
            bar.setValue(rect.x() + rect.width() - self.viewport().width())

    def select(self, key, reveal=False):
        self.selected_key = key
        pid, row = self.locations.get(key, (None, -1))
        for lane_id, lane in self.lanes.items():
            listing = lane.listing
            target = row if lane_id == pid else -1
            listing.feedback(key if target >= 0 else None)
            with QSignalBlocker(listing):
                if listing.currentRow() != target:
                    old = listing.verticalScrollBar().value()
                    listing.setCurrentRow(target)
                    if not reveal:
                        listing.verticalScrollBar().setValue(old)
            if target >= 0 and reveal:
                self.reveal_lane(pid)
                listing.scrollToItem(listing.item(row))

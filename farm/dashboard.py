"""Native device overview, camera wall and allowlisted local controls."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGridLayout,
    QLineEdit,
    QMenu,
    QScrollArea,
    QStackedWidget,
    QWidget,
)
from .lan import build_control
from .matching import STATES, camera_route
from .widgets import (
    box,
    button,
    card,
    cell,
    check,
    choose,
    combo,
    confirm,
    duration,
    label,
    line,
    notice,
    refill,
    safe_text,
    select_rows,
    selected,
    spin,
    stamp,
    table,
)

TINT = {
    "printing": "#aec0dd",
    "preparing": "#9aafd1",
    "paused": "#d1ab78",
    "failed": "#db918a",
    "offline": "#a1a6b1",
    "unknown": "#aab4c3",
    "finished": "#9daeff",
    "idle": "#9bbab3",
    "clearing": "#d1ab78",
    "uploading": "#9aafd1",
    "accepted": "#9aafd1",
}
ACTIONS = {
    "pause": "暂停打印",
    "resume": "继续打印",
    "stop": "终止打印",
    "light": "照明",
    "speed": "打印速度",
    "bed_temp": "热床温度",
    "nozzle_temp": "喷嘴温度",
    "filament": "AMS Lite 进料",
    "unload": "退料",
    "calibrate": "机器校准",
    "ams_auto_switch": "AMS 自动续料",
    "filament_set": "设置耗材类型和颜色",
}
COLUMNS = [
    ("设备", 160),
    ("状态", 108),
    ("进度", 74),
    ("正在打印 / 上次任务", 0),
    ("预计剩余", 96),
    ("喷嘴 / 热床", 113),
    ("耗材", 129),
    ("分组", 100),
    ("控制", 88),
    ("喷嘴直径", 92),
    ("速度", 72),
    ("层数", 87),
    ("上次状态", 136),
    ("型号", 67),
    ("序列号", 169),
    ("告警", 200),
]
DEFAULT_COLS = {0, 1, 2, 3, 4, 5, 6, 8}


def value(v, suffix="", digits=0):
    return "—" if v is None else f"{v:.{digits}f}{suffix}"


def view_state(d):
    r = d.get("reserved")
    if not d.get("fresh"):
        return d.get("state", "unknown")
    if r and r["state"] in ("uploading", "accepted", "unknown"):
        return r["state"]
    if d["state"] == "finished" and d["clear"]:
        return "idle"
    return d["state"]


def fields(d):
    key = view_state(d)
    pct = value(d.get("progress"), "%")
    if d.get("transfer") and key == "uploading":
        n, total = d["transfer"]
        pct = value(100 * n / max(1, total), "%")
    if key in ("offline", "unknown", "idle"):
        pct = "—"
    status = STATES.get(key, "未知")
    if key == "idle" and d["clear"]:
        status = "已清盘"
    source = "、".join(dict.fromkeys(s["type"] for s in d.get("slots", []) if s["present"]))
    return [
        d["name"],
        status,
        pct,
        d.get("task") or d.get("file") or d.get("reason") or "—",
        duration(d.get("remaining")) if key in ("printing", "preparing", "paused") else "—",
        value(d.get("nozzle_temp"), "°") + " / " + value(d.get("bed_temp"), "°"),
        source or "—",
        d["group"],
        "已开启" if d["controllable"] else "只读",
        value(d.get("nozzle"), " mm", 1),
        value(d.get("speed"), "%"),
        value(d.get("current_layer")) + " / " + value(d.get("layers")),
        stamp(d.get("updated"), True),
        d.get("model", "A1"),
        d.get("serial") or "待直连",
        "、".join(d.get("errors", [])) or "—",
    ]


def spools(d):
    rows = []
    for s in d.get("slots", []):
        where = "外挂" if s["slot"] == -1 else f"A{s['slot'] + 1}"
        if not s["present"]:
            rows.append(f"{where}    空槽或未上报")
            continue
        suffix = f"    余 {s['remain']:g}%" if s["remain"] is not None else "    余量未知"
        rows.append(
            f"{where}    {s['type']}    #{s['color'] or '未知'}" + ("    RFID" if s["rfid"] else "") + suffix
        )
    return "\n".join(rows) or "设备还没有上报耗材。"


class Control(QDialog):
    def __init__(self, window, devices, action="pause"):
        super().__init__(window)
        self.setWindowTitle("设备控制")
        self.resize(565, 405)
        self.devices = devices
        b = box(self, margin=20, gap=11)
        label(b, f"已选择 {len(devices)} 台设备", "title")
        title = " · ".join(d["name"] for d in devices)
        label(b, title[:180] + ("…" if len(title) > 180 else ""), "muted", wrap=True)
        self.action = combo(b, list(ACTIONS.items()))
        self.pages = QStackedWidget()
        b.addWidget(self.pages, 1)
        self.pages_by_key = {}
        self.entries = {}
        for key in ACTIONS:
            w = QWidget()
            p = box(w, gap=8)
            if key in ("pause", "resume", "stop", "unload"):
                label(
                    p,
                    {
                        "pause": "对正在准备或打印的选中任务发送暂停请求。",
                        "resume": "确认异常已处理、可安全续打后再执行。",
                        "stop": "终止当前打印。此操作不能通过「继续打印」恢复。",
                        "unload": "仅在设备空闲时退料。请留意喷嘴加热与料路。",
                    }[key],
                    wrap=True,
                )
            elif key in ("light", "ams_auto_switch"):
                self.entries[key] = combo(p, [(True, "开启"), (False, "关闭")])
            elif key == "speed":
                self.entries[key] = combo(p, [(1, "静音"), (2, "标准"), (3, "运动"), (4, "狂暴")])
                choose(self.entries[key], 2)
            elif key in ("bed_temp", "nozzle_temp"):
                s = self.entries[key] = spin(0, 100 if key == "bed_temp" else 300, 0, " °C")
                p.addWidget(s)
                label(
                    p, "设置实际目标温度，0 °C 表示关闭加热。请先核对材料与当前工况。", "warning", wrap=True
                )
            elif key == "filament":
                self.entries[key] = combo(p, [(i, f"A{i + 1}") for i in range(4)])
            elif key == "calibrate":
                self.entries[key] = {
                    k: check(p, text, k == "bed_leveling")
                    for k, text in (
                        ("bed_leveling", "热床调平"),
                        ("vibration", "振动补偿"),
                        ("motor_noise", "电机降噪"),
                    )
                }
                label(p, "仅限已确认清盘的空闲设备。随单流量动态校准请在新建任务时设置。", "muted", wrap=True)
            elif key == "filament_set":
                self.slot = combo(p, [(None, "外挂")] + [(i, f"A{i + 1}") for i in range(4)])
                self.input = {}
                r = line(p)
                for tag, caption in (("material", "耗材类型"), ("color", "颜色 RRGGBB")):
                    field = self.input[tag] = QLineEdit()
                    field.setPlaceholderText(caption)
                    r.addWidget(field)
                r = line(p)
                for tag, caption in (("filament_id", "耗材 ID"), ("setting_id", "参数配置 ID（可空）")):
                    field = self.input[tag] = QLineEdit()
                    field.setPlaceholderText(caption)
                    r.addWidget(field)
                r = line(p)
                label(r, "喷嘴温度区间")
                self.low, self.high = spin(0, 300, 0, " °C"), spin(0, 300, 0, " °C")
                r.addWidget(self.low)
                label(r, "至")
                r.addWidget(self.high)
                self.slot.currentIndexChanged.connect(self.read_slot)
                self.read_slot()
                label(p, "使用耗材的实际配置。设备上报的 RFID 槽或空槽将跳过。", "muted", wrap=True)
            p.addStretch()
            self.pages_by_key[key] = self.pages.addWidget(w)
        self.action.currentIndexChanged.connect(
            lambda: self.pages.setCurrentIndex(self.pages_by_key[self.action.currentData()])
        )
        choose(self.action, action)
        foot = line(b)
        label(foot, "将再次核对状态并逐台报告。", "muted", 1)
        button(foot, "取消", self.reject)
        button(foot, "核对操作", self.verify, "primary")

    def read_slot(self, *_):
        slot = self.slot.currentData()
        s = next(
            (s for s in self.devices[0].get("slots", []) if s["slot"] == (-1 if slot is None else slot)), {}
        )
        for name, w in self.input.items():
            w.setText(s.get("type" if name == "material" else name, ""))
        self.low.setValue(int(s.get("nozzle_temp_min") or 0))
        self.high.setValue(int(s.get("nozzle_temp_max") or 0))

    def params(self):
        key = self.action.currentData()
        if key in ("pause", "resume", "stop", "unload"):
            return {}
        if key == "calibrate":
            return {k: v.isChecked() for k, v in self.entries[key].items()}
        if key == "filament_set":
            if not 1 <= self.low.value() <= self.high.value() <= 300:
                raise ValueError("请核对耗材的喷嘴温度区间")
            return {
                **{k: w.text().strip().lstrip("#") for k, w in self.input.items()},
                "slot": self.slot.currentData(),
                "nozzle_temp_min": self.low.value(),
                "nozzle_temp_max": self.high.value(),
            }
        if key in ("bed_temp", "nozzle_temp"):
            return {"temp": self.entries[key].value()}
        return {
            {"light": "on", "ams_auto_switch": "enabled", "speed": "level", "filament": "slot"}[
                key
            ]: self.entries[key].currentData()
        }

    def verify(self):
        key = self.action.currentData()
        try:
            params = self.params()
            build_control(key, params)
        except ValueError as e:
            notice(self, "设置有误", str(e))
            return
        info = self.action.currentText()
        if key in ("light", "speed", "filament", "ams_auto_switch"):
            info += " · " + self.entries[key].currentText()
        elif key in ("bed_temp", "nozzle_temp"):
            info += f" · {params['temp']} °C"
        elif key == "filament_set":
            info += f" · {self.slot.currentText()} · {params['material']} #{params['color']}"
        elif key == "calibrate":
            info += " · " + "、".join(v.text() for v in self.entries[key].values() if v.isChecked())
        machines = "\n".join(
            f"{d['name']} · {d.get('serial') or d['host']} · {d.get('task') or STATES[d['state']]}"
            for d in self.devices
        )
        if confirm(
            self,
            "确认控制设备",
            f"{info}\n\n{machines}\n\n确认现场可安全执行？",
            f"确认执行 · {len(self.devices)} 台",
            key in ("stop", "bed_temp", "nozzle_temp"),
        ):
            self.payload = (key, params)
            self.accept()


class Dashboard(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.data = {}
        self.images = {}
        self.nodes = {}
        self.layout_key = None
        self.wall_enabled = False
        b = box(self, gap=11)
        head = line(b)
        label(head, "设备概览", "title")
        self.subtitle = label(head, "本机已配对设备", "muted", 1)
        self.live = check(head, "持续刷新")
        self.live.setToolTip("仅在本次窗口打开期间定期向已配对设备读取状态。")
        self.live.toggled.connect(win.monitor_changed)
        self.refresh = button(head, "直连刷新", win.refresh, "primary")
        button(head, "添加设备", lambda: win.add_device())
        counters = line(b, 10)
        self.values = []
        for name, tint in (
            ("全部设备", "#e6e8ed"),
            ("打印中", "#aec0dd"),
            ("空闲", "#9aafd1"),
            ("待取件", "#d1ab78"),
            ("异常 / 暂停", "#db918a"),
            ("离线 / 待核", "#a8b4c7"),
        ):
            c = card(counters, 1, margin=11, gap=2)
            label(c, name, "muted")
            val = label(c, "0", "number")
            val.setStyleSheet(f"color:{tint}")
            self.values.append(val)
        filters = line(b)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索名称、任务、地址或序列号")
        self.search.setClearButtonEnabled(True)
        filters.addWidget(self.search, 1)
        self.group = combo(filters, [("", "所有分组")])
        self.group.setMaximumWidth(150)
        self.state = combo(
            filters,
            [("", "所有状态")]
            + [
                (s, STATES[s])
                for s in (
                    "idle",
                    "printing",
                    "preparing",
                    "paused",
                    "failed",
                    "finished",
                    "offline",
                    "unknown",
                    "uploading",
                    "accepted",
                )
            ],
        )
        self.errors = check(filters, "有告警")
        self.columns = button(filters, "显示列", self.show_columns)
        self.wall = button(filters, "看板", self.toggle_wall)
        self.wall.setCheckable(True)
        self.snaps = check(filters, "相机画面")
        self.snaps.hide()
        self.snaps.toggled.connect(self.snap_mode)
        self.stack = QStackedWidget()
        b.addWidget(self.stack, 1)
        holder = QWidget()
        self.grid = table(box(holder), COLUMNS, stretch=1, height=46)
        self.grid.setMinimumHeight(120)
        self.grid.horizontalHeader().setMinimumSectionSize(65)
        self.grid.horizontalHeader().setSectionsMovable(True)
        self.grid.setSortingEnabled(True)
        self.grid.sortByColumn(0, Qt.AscendingOrder)
        self.grid.itemSelectionChanged.connect(self.update_details)
        self.grid.cellDoubleClicked.connect(lambda *_: self.details())
        self.stack.addWidget(holder)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.stack.addWidget(self.scroll)
        self.empty = QWidget()
        empty = box(self.empty, margin=24)
        empty.addStretch()
        label(empty, "还没有可显示的设备", "title").setAlignment(Qt.AlignCenter)
        label(empty, "可从已有多机库读取设备，或在「设备与网络」添加已授权的 A1。", "muted").setAlignment(
            Qt.AlignCenter
        )
        empty.addStretch()
        self.stack.addWidget(self.empty)
        self.detail = label(b, "", "muted", wrap=True)
        bar = line(b)
        self.all = button(bar, "全选", self.toggle_selection)
        self.auth = button(bar, "开启控制", self.authorize)
        self.clear = button(bar, "确认清盘", self.clear_beds)
        self.details_btn = button(bar, "详情 / 耗材", self.details)
        self.actions = button(bar, "设备控制", self.control)
        bar.addStretch()
        self.schedule_btn = button(bar, "选文件打印", lambda: win.page(1), "primary")
        for item in (self.group, self.state):
            item.currentIndexChanged.connect(self.render)
        self.search.textChanged.connect(self.render)
        self.errors.toggled.connect(self.render)
        configured = win.farm.store.settings()["columns"]
        for i, (name, _) in enumerate(COLUMNS):
            self.grid.setColumnHidden(
                i, i != 0 and (name not in configured if configured else i not in DEFAULT_COLS)
            )

    def reload(self, devices):
        self.data = {d["id"]: d for d in devices}
        view = [view_state(d) for d in devices]
        values = [
            len(view),
            sum(s in ("printing", "preparing", "accepted", "uploading") for s in view),
            view.count("idle"),
            view.count("finished"),
            sum(view_state(d) in ("paused", "failed") or bool(d.get("errors")) for d in devices),
            view.count("offline") + view.count("unknown"),
        ]
        for label_, n in zip(self.values, values):
            label_.setText(str(n))
        current = sum(bool(d["fresh"]) for d in devices)
        self.subtitle.setText(
            f"{current} 台状态已核实" if current else "本机档案  ·  直连刷新后可核对当前状态"
        )
        refill(self.group, [("", "所有分组")] + [(g, g) for g in sorted({d["group"] for d in devices})])
        self.render()

    def render(self, *_):
        old = selected(self.grid)
        search = self.search.text().strip().casefold()
        visible = []
        for d in self.data.values():
            if (
                self.group.currentData()
                and d["group"] != self.group.currentData()
                or self.state.currentData()
                and view_state(d) != self.state.currentData()
                or self.errors.isChecked()
                and not d.get("errors")
                or search
                and search not in " ".join(fields(d) + [d["host"]]).casefold()
            ):
                continue
            visible.append(d)
        self.visible_ids = [d["id"] for d in visible]
        self.grid.blockSignals(True)
        self.grid.setSortingEnabled(False)
        self.grid.setRowCount(len(visible))
        for i, d in enumerate(visible):
            for j, text in enumerate(fields(d)):
                tip = (
                    f"{d['name']}  ·  {d['host']}\n{d.get('reason') or stamp(d.get('updated'), True)}"
                    if j == 0
                    else spools(d)
                    if j == 6
                    else text
                )
                cell(
                    self.grid,
                    i,
                    j,
                    text,
                    key=d["id"] if not j else None,
                    tip=tip,
                    color=TINT.get(view_state(d)) if j == 1 else None,
                )
        self.grid.setSortingEnabled(True)
        select_rows(self.grid, old)
        self.grid.blockSignals(False)
        self.stack.setCurrentIndex((1 if self.wall_enabled else 0) if visible else 2)
        if self.wall_enabled:
            self.render_wall(visible)
        self.update_details()

    def toggle_wall(self):
        self.wall_enabled = self.wall.isChecked()
        self.wall.setText("列表" if self.wall_enabled else "看板")
        self.snaps.setVisible(self.wall_enabled)
        self.columns.setVisible(not self.wall_enabled)
        if not self.wall_enabled:
            self.snaps.setChecked(False)
        self.render()

    def render_wall(self, visible):
        ncol = max(1, min(6, (self.width() - 22) // 267))
        key = (tuple(self.visible_ids), ncol, self.snaps.isChecked())
        if self.layout_key != key:
            self.nodes.clear()
            wall = QWidget()
            grid = QGridLayout(wall)
            grid.setContentsMargins(0, 0, 5, 4)
            grid.setSpacing(10)
            for i, d in enumerate(visible):
                node = d["id"]
                frame = QFrame()
                frame.setObjectName("sheet")
                b = box(frame, margin=13, gap=6)
                top = line(b)
                pick = check(top, "")
                pick.setToolTip("选择此设备")
                pick.toggled.connect(lambda v, k=node: self.pick_card(k, v))
                name = label(top, "", "", 1)
                name.setStyleSheet("font-weight:700;")
                flag = label(top, "", "key")
                image = label(b, "等待读取相机", "muted")
                image.setAlignment(Qt.AlignCenter)
                image.setFixedHeight(135)
                image.setStyleSheet("background:#131417;border-radius:5px;color:#a4afc0")
                image.setVisible(self.snaps.isChecked())
                sub = label(b, "", "muted")
                base = line(b)
                stats = label(base, "", "small", 1)
                button(base, "相机", lambda k=node: self.view_camera(k), "link")
                button(base, "详情", lambda k=node: self.details(k), "link")
                grid.addWidget(frame, i // ncol, i % ncol)
                self.nodes[node] = (pick, name, flag, image, sub, stats)
            for i in range(ncol):
                grid.setColumnStretch(i, 1)
            grid.setRowStretch((len(visible) + ncol - 1) // ncol, 1)
            self.scroll.setWidget(wall)
            self.layout_key = key
        for d in visible:
            pick, name, flag, image, sub, stats = self.nodes[d["id"]]
            values = fields(d)
            name.setText(name.fontMetrics().elidedText(values[0], Qt.ElideRight, 142))
            flag.setText(values[1])
            flag.setStyleSheet(f"color:{TINT.get(view_state(d), '#c3cddd')};font-weight:600;")
            sub.setText(sub.fontMetrics().elidedText(values[3], Qt.ElideMiddle, 226))
            sub.setToolTip(values[3])
            stats.setText(f"{values[2]}   ·   {values[5]}   ·   {values[4]}")
            stats.setToolTip(spools(d))

    def pick_card(self, key, checked):
        keys = set(selected(self.grid))
        (keys.add if checked else keys.discard)(key)
        select_rows(self.grid, keys)

    def toggle_selection(self):
        if self.grid.rowCount() and len(selected(self.grid)) == self.grid.rowCount():
            self.grid.clearSelection()
        else:
            self.grid.selectAll()

    def chosen(self):
        return [self.data[k] for k in selected(self.grid) if k in self.data]

    def update_details(self):
        chosen = self.chosen()
        ids = {d["id"] for d in chosen}
        for key, (pick, *_) in self.nodes.items():
            pick.blockSignals(True)
            pick.setChecked(key in ids)
            pick.blockSignals(False)
        self.auth.setText("关闭控制" if chosen and all(d["controllable"] for d in chosen) else "开启控制")
        self.all.setText("取消全选" if chosen and len(chosen) == self.grid.rowCount() else "全选")
        self.details_btn.setEnabled(len(chosen) == 1)
        self.auth.setEnabled(bool(chosen))
        self.clear.setEnabled(bool(chosen))
        self.actions.setEnabled(bool(chosen) and all(d.get("controllable") and d["fresh"] for d in chosen))
        if len(chosen) == 1:
            d = chosen[0]
            info = d.get("reason") or ("、".join(d.get("errors", [])) or stamp(d.get("updated"), True))
            self.detail.setText(
                f"{d['name']}  ·  {d['host']}  ·  {info}  ·  "
                + ("本次已确认清盘" if d["clear"] else "开打前需现场清盘")
            )
        elif chosen:
            self.detail.setText(f"已选择 {len(chosen)} 台，可以批量确认清盘或控制设备。")
        else:
            self.detail.setText("按 Ctrl 多选设备，双击查看详情。过期记录只供参考。")

    def show_columns(self):
        menu = QMenu(self)
        for i, (name, _) in enumerate(COLUMNS):
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(not self.grid.isColumnHidden(i))
            action.setEnabled(i > 0)
            action.toggled.connect(lambda v, j=i: self.set_col(j, v))
        menu.exec(self.columns.mapToGlobal(self.columns.rect().bottomLeft()))

    def set_col(self, col, visible):
        self.grid.setColumnHidden(col, not visible)
        self.win.farm.store.configure(
            columns=[n for i, (n, _) in enumerate(COLUMNS) if not self.grid.isColumnHidden(i)]
        )

    def authorize(self, devices=None, enable=None):
        devices = self.chosen() if devices is None else devices
        if not devices:
            return False
        if enable is None:
            enable = not all(d["controllable"] for d in devices)
        if enable and not confirm(
            self,
            "开启本次局域网控制",
            "、".join(d["name"] for d in devices) + "\n\n仅对你有权控制、机端允许第三方控制的设备开启。"
            "此操作不更改固件和机端模式，不会启动打印。关闭插件后授权失效。",
            "开启本次控制",
        ):
            return False
        self.win.farm.authorize([d["id"] for d in devices], enable)
        self.win.refresh_view()
        return True

    def clear_beds(self, devices=None, on_done=None, on_error=None, on_cancel=None):
        devices = self.chosen() if devices is None else devices
        if not devices:
            return False
        keys = [d["id"] for d in devices]
        current = {d["id"]: d for d in self.win.farm.devices()}
        if not set(keys) <= current.keys():
            notice(self, "设备已变化", "请刷新后重新选择需要清盘的设备。")
            return False
        devices = [current[k] for k in keys]
        stale = [d["id"] for d in devices if not d.get("fresh") or d.get("origin") != "lan"]
        if not stale:
            return self._confirm_beds(devices, on_done, on_error)

        def checked(_):
            # Keep the original selection. Compare the task/bed signature again after confirmation.
            fresh = {d["id"]: d for d in self.win.farm.devices()}
            latest = [fresh.get(key) for key in keys]
            if any(not d or not d.get("fresh") or d.get("origin") != "lan" for d in latest):
                if on_done:
                    on_done([{"device": k, "status": "rejected", "action": "先核实所选设备的直连状态"}
                             for k in keys])
                else:
                    notice(self, "无法确认清盘", "所选设备未全部直连，未放行。请检查配对和连接。")
                return
            if not self._confirm_beds(latest, on_done, on_error) and on_cancel:
                on_cancel()

        return self.win.run("clear", "正在刷新所选设备的清盘状态…",
                            lambda: self.win.farm.refresh_all(stale), checked, on_error)

    def _confirm_beds(self, devices, on_done, on_error):
        if any(d["state"] not in ("idle", "finished") or d.get("errors") for d in devices):
            if on_done:
                on_done([{"device": d["id"], "status": "rejected", "action": "先确认所选设备均空闲且无报错"}
                         for d in devices])
                return True
            notice(self, "无法确认清盘", "所选设备未全部空闲或仍有报错，未放行。")
            return False
        unresolved = [
            d for d in devices if d.get("reserved") and d["reserved"]["state"] not in ("finished", "failed")
        ]
        resolution = None
        if unresolved:
            if len(devices) != 1:
                notice(self, "请逐台核对", "选择中有接单结果未知或尚未结束的任务，请先逐台确认。")
                return
            run = unresolved[0]["reserved"]
            if run["state"] == "uploading":
                notice(self, "文件正在传输", "请等待传输结束，确认设备状态后再操作。")
                return
            dialog = QDialog(self)
            dialog.setWindowTitle("核实上次任务")
            b = box(dialog, margin=18)
            label(b, f"{devices[0]['name']}  ·  {run['marker']}", "title")
            label(
                b, "未收到可核实的最终结果。请检查打印机、成品和任务记录，选定实际结果。", "muted", wrap=True
            )
            actual = combo(
                b,
                [
                    (None, "尚未查明"),
                    ("completed", "现场确认已完成"),
                    ("failed", "现场确认打印失败"),
                    ("interrupted", "现场确认未开始或已中断"),
                ],
            )
            row = line(b)
            button(row, "取消", dialog.reject)
            button(row, "已查明，继续核对清盘", dialog.accept, "primary")
            if not dialog.exec() or not actual.currentData():
                return
            resolution = actual.currentData()
        names = "\n".join(f"{d['name']} · {d.get('serial') or d['host']} · {d.get('task') or '空闲'}"
                          for d in devices)
        if not confirm(
            self,
            "现场确认清盘",
            names + "\n\n已逐台取下成品、清除残料，打印板已放置正确？"
            "\n本次确认在设备状态不变时有效 10 分钟。",
            "确认并复查设备",
        ):
            return

        def work():
            result = []
            statuses = []
            for d in devices:
                try:
                    self.win.farm.clear(
                        d["id"],
                        confirmed=True,
                        resolution=resolution,
                        expected=self.win.farm.clear_signature(d),
                    )
                    result.append(d["name"] + "  ·  已确认清盘")
                    statuses.append({"device": d["id"], "status": "cleared"})
                except Exception as exc:
                    result.append(d["name"] + "  ·  " + safe_text(exc))
                    statuses.append({"device": d["id"], "status": "rejected", "action": "核对当前任务和清盘状态"})
            return "\n".join(result), statuses

        def finish(output):
            result, statuses = output
            if on_done:
                on_done(statuses)
            elif len(devices) > 1 or "已确认清盘" not in result:
                notice(self, "清盘核对", result)
            else:
                self.win.status.setText(result)

        return self.win.run(
            "clear",
            "正在核对清盘条件…",
            work,
            finish,
            on_error,
        )

    def control(self, action="pause"):
        devices = self.chosen()
        if not devices:
            return
        dialog = Control(self.win, devices, action)
        if dialog.exec():
            key, params = dialog.payload
            self.win.run(
                "command",
                "正在逐台核对控制回执…",
                lambda: self.win.farm.batch_control(devices, key, params, confirmed=True),
                self.win.outcomes,
            )

    def details(self, key=None):
        if key is None:
            if not self.chosen():
                return
            key = self.chosen()[0]["id"]
        d = self.data[key]
        dialog = QDialog(self.win)
        dialog.setWindowTitle("设备与耗材")
        dialog.resize(588, 526)
        b = box(dialog, margin=18, gap=10)
        line1 = line(b)
        label(line1, d["name"], "title", 1)
        label(line1, fields(d)[1], "key")
        label(
            b,
            f"{d['model']}   ·   {d['host']}   ·   {d.get('serial') or '未直连'}   ·   {d['group']}",
            "muted",
        )
        summary = card(b)
        label(summary, d.get("task") or "没有上报任务", wrap=True)
        label(
            summary,
            f"进度 {fields(d)[2]}     层数 {fields(d)[11]}     剩余 {fields(d)[4]}     速度 {fields(d)[10]}",
            "muted",
        )
        label(
            summary,
            "喷嘴 "
            + value(d.get("nozzle_temp"), "°")
            + " / "
            + value(d.get("nozzle_target"), "°")
            + "      热床 "
            + value(d.get("bed_temp"), "°")
            + " / "
            + value(d.get("bed_target"), "°")
            + "      直径 "
            + fields(d)[9],
            "muted",
        )
        if d.get("reserved"):
            label(
                summary,
                f"占用 {d['reserved']['marker']}   ·   {d['reserved']['note'] or STATES[d['reserved']['state']]}",
                "warning",
                wrap=True,
            )
        label(
            summary,
            f"最后状态 {stamp(d.get('updated'), True)}   ·   {d.get('reason') or '局域网直连'}",
            "muted",
        )
        if d.get("errors"):
            label(summary, "、".join(d["errors"]), "warning", wrap=True)
        panel = card(b)
        label(panel, "供料与余量", "key")
        label(panel, spools(d), wrap=True)
        active = {True: "已开启", False: "已关闭"}.get(d.get("auto_switch"), "设备未上报")
        label(panel, "自动续料  ·  " + active, "muted")
        colors = {}
        for s in d.get("slots", []):
            if s["present"] and s["slot"] >= 0 and s["color"]:
                colors.setdefault((s["type"], s["color"]), []).append("A" + str(s["slot"] + 1))
        same = [" / ".join(g) for g in colors.values() if len(g) > 1]
        if same:
            label(
                panel,
                "同类型同色候选  ·  " + "，".join(same) + "，实际续料关系由固件确认。",
                "muted",
                wrap=True,
            )
        b.addStretch()
        foot = line(b)
        button(foot, "修改档案", lambda: dialog.done(2))
        button(foot, "查看相机", lambda: dialog.done(3))
        change = button(foot, "设置耗材", lambda: dialog.done(4))
        change.setEnabled(d["controllable"] and d.get("fresh", False))
        foot.addStretch()
        button(foot, "关闭", dialog.accept, "primary")
        result = dialog.exec()
        if result == 2:
            self.win.network.edit_device(key)
        elif result == 3:
            self.view_camera(key)
        elif result == 4:
            select_rows(self.grid, [key])
            self.control("filament_set")
        dialog.deleteLater()

    def view_camera(self, key):
        if key not in self.data:
            return
        d = self.data[key]

        def open_camera(result):
            mode, info = result
            if mode == "idle_stream":
                try:
                    self.win.farm.open_idle_camera(key)
                except ValueError as exc:
                    notice(self, "串流不可用", str(exc))
            else:
                self.show_picture(d, info)

        self.win.run(
            "camera-" + key,
            "正在核对设备和相机状态…",
            lambda: self.win.farm.prepare_camera(key),
            open_camera,
        )

    def show_picture(self, d, info):
        pm = QPixmap()
        if not pm.loadFromData(info["jpeg"], "JPEG"):
            notice(self, "快照不可用", "收到的图像无法读取。")
            return
        preview = QDialog(self.win)
        preview.setWindowTitle(d["name"] + "  ·  相机快照")
        b = box(preview, margin=14)
        label(b, "").setPixmap(pm.scaled(820, 495, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        label(b, f"采样时间 {info['time']}    ·    单张快照，不能证明此刻已清盘", "muted")
        button(b, "关闭", preview.accept)
        preview.exec()
        preview.deleteLater()

    def snap_mode(self, enabled):
        self.render()
        if enabled:
            self.capture()
        else:
            self.images.clear()

    def capture(self):
        if not self.snaps.isChecked() or not self.wall_enabled or not self.isVisible():
            return
        for key in self.visible_ids:
            device, target = self.data[key], self.nodes[key][3]
            mode = camera_route(device)["mode"]
            if mode != "recorded_preview":
                target.setToolTip("")
                if mode == "idle_stream":
                    paint = getattr(self.win.farm.context, "paint_idle_camera", None)
                    if not paint or not paint(device["profile"], target):
                        target.setText("点「相机」查看空闲串流")
                else:
                    target.setText("先刷新直连状态" if mode == "refresh" else "请先完成主程序配对")
                continue
            self.win.runner.start(
                "snap-" + key,
                lambda k=key: self.win.farm.picture(k, recorded_only=True),
                lambda pic, k=key: self.set_picture(k, pic),
                lambda exc, k=key: self.set_picture(k, None),
            )

    def set_picture(self, key, info):
        if key not in self.nodes or not self.snaps.isChecked() or not self.isVisible():
            return
        target = self.nodes[key][3]
        pm = QPixmap()
        if camera_route(self.data[key])["mode"] != "recorded_preview":
            target.clear()
            target.setToolTip("")
            return
        if not info or not pm.loadFromData(info["jpeg"], "JPEG"):
            target.setText("暂无跟拍帧")
            target.setToolTip("请核对相机占用、采集隐私设置和网络。")
        else:
            target.setPixmap(
                pm.scaled(max(175, target.width() - 4), 132, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
            target.setToolTip("采样时间 " + str(info["time"]))

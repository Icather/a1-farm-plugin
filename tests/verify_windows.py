"""Verify the two API 2 farm workspaces in an isolated Windows desktop process."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import zipfile


REPO = Path(__file__).resolve().parents[1]
HOST_SOURCE = REPO.parent / "A1插件接口"
QUEUE = "a1_print_queue"
ORDERS = "a1_print_orders"
CHECK = "isolated_workspace_check"
PACKAGES = {QUEUE: "队列管理", ORDERS: "打印下单"}

# Frozen hosts run this at the first --open-plugin dispatch. Source mode installs
# it before importing the desktop entry point. The test data/profile are isolated
# before either process is launched.
OFFLINE_GUARD = """
from pathlib import Path
import os
import sys

def stay_offline():
    if getattr(sys, "_a1_workspace_probe_offline", False):
        return
    sys._a1_workspace_probe_offline = True
    journal = Path(os.environ["A1_WORKSPACE_PROBE"]) / "blocked.txt"

    def block(action):
        with journal.open("a", encoding="ascii") as output:
            output.write(action + "\\n")
        raise RuntimeError("Offline workspace probe refused " + action)

    def audit(event, args):
        if event.startswith("socket.") or event in ("subprocess.Popen", "os.system", "os.startfile"):
            block(event)

    sys.addaudithook(audit)
    try:
        import win32cred
    except ImportError:
        return
    for name in ("CredRead", "CredReadDomainCredentials", "CredEnumerate", "CredWrite", "CredDelete", "CredRename"):
        if hasattr(win32cred, name):
            setattr(win32cred, name, lambda *args, _name=name, **kwargs: block("win32cred." + _name))
"""

SOURCE_BOOT = (
    OFFLINE_GUARD
    + """
import runpy
stay_offline()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
)

WORKSPACE_PROBE = (
    OFFLINE_GUARD
    + """
import json
import time
import traceback

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from a1risk.plugins import Registry

QUEUE = "a1_print_queue"
ORDERS = "a1_print_orders"
NAMES = {QUEUE: "队列管理", ORDERS: "打印下单"}


def open_plugin(context):
    root = Path(os.environ["A1_WORKSPACE_PROBE"])
    stay_offline()
    probe = Probe(context, root)
    probe.later(probe.ready)


class Probe:
    def __init__(self, context, root):
        self.context = context
        self.root = root
        self.host = context.window
        self.ext = self.host.extensions
        self.app = QApplication.instance()
        self.result = root / "result.json"
        self.fixture = root / "首件.gcode.3mf"
        self.stage = "startup"
        self.stopped = False
        self.queue = None
        self.orders = None
        self.pages = []

    def later(self, action, delay=0):
        def invoke():
            if self.stopped:
                return
            try:
                action()
            except BaseException:
                self.fail(traceback.format_exc())
        QTimer.singleShot(delay, invoke)

    def wait_until(self, stage, predicate, next_action, timeout=12):
        self.stage = stage
        deadline = time.monotonic() + timeout

        def check():
            if predicate():
                self.later(next_action)
            elif time.monotonic() >= deadline:
                raise AssertionError("Timed out: " + stage)
            else:
                self.later(check, 60)
        self.later(check)

    def fail(self, detail):
        if self.stopped:
            return
        self.stopped = True
        self.result.write_text(json.dumps({"status": "failed", "stage": self.stage, "detail": detail},
                                          ensure_ascii=False), encoding="utf-8")
        self.app.exit(1)

    def ready(self):
        assert self.context.api == 2
        assert Path(self.context.profile_dir) == self.root / "synthetic"
        assert Registry().root == self.root / "tempuser" / "A1PrintRisk" / "plugins-v1"
        assert self.root in Path(self.context.data_dir).parents
        self.watch = QTimer(self.host)
        self.watch.timeout.connect(self.check_modal)
        self.watch.start(100)
        self.wait_until("desktop startup", lambda: bool(self.host.info) and not self.host.refreshing,
                        self.manager_and_workspaces)

    def check_modal(self):
        modal = self.app.activeModalWidget()
        if modal is not None:
            self.fail("Unexpected modal dialog at " + self.stage)
            modal.reject()

    def manager_and_workspaces(self):
        self.stage = "native sidebar and manager"
        assert not self.ext.opened
        assert self.host.plugin_btn is self.host.rail.manage
        assert self.host.plugin_btn.menu() is None
        self.host.plugin_btn.click()
        assert self.ext.active == "@manage"
        manager = self.ext.manager
        assert manager is self.host.pages.currentWidget() and manager.isVisible()
        assert manager.objectName() == "pluginManager"
        self.digests = {}
        rail = self.host.rail.items
        for key, name in NAMES.items():
            package, enabled = self.ext.registry.read(key)
            assert enabled and package.manifest["api"] == 2 and package.manifest["name"] == name
            self.digests[key] = package.digest
            assert manager.cards[key][2].accessibleName() == "打开" + name
            assert rail[key].objectName() == "extension_" + key and rail[key].isVisible()

        def visit(key):
            rail[key].click()
            view = self.ext.opened[key]
            pane = self.ext.containers[key]
            assert self.ext.active == key and self.host.pages.currentWidget() is pane
            assert pane.widget() is view and not view.isWindow() and rail[key].isChecked()
            return view, pane

        self.queue, queue_pane = visit(QUEUE)
        self.orders, orders_pane = visit(ORDERS)
        assert visit(QUEUE) == (self.queue, queue_pane)
        assert visit(ORDERS) == (self.orders, orders_pane)
        assert visit(QUEUE) == (self.queue, queue_pane)
        self.session = self.queue.session
        self.farm = self.queue.farm
        assert self.orders.session is self.session and self.orders.farm is self.farm
        assert list(self.ext.services.values()) == [self.session]
        assert self.session.pages == {QUEUE: self.queue, ORDERS: self.orders}
        assert self.session.lock.isLocked()
        assert self.root in self.farm.root.parents
        assert not self.farm.devices()
        assert not self.farm.store.jobs()
        assert self.queue.stack.count() == len(self.queue.nav) == 6
        self.visit_page(0)

    def visit_page(self, index):
        self.stage = "queue page " + str(index)
        button = self.queue.nav[index]
        assert button.isVisible() and button.isEnabled()
        button.click()
        assert button.isChecked() and self.queue.stack.currentIndex() == index
        self.pages.append(index)
        next_action = (lambda: self.visit_page(index + 1)) if index < 5 else self.preview_share
        self.wait_until(self.stage, self.queue.can_close, next_action)

    def preview_share(self):
        self.stage = "shared dashboard closed by default"
        assert self.queue.sharing is None
        assert not self.queue.shared_running()
        self.queue.share_btn.click()
        assert self.queue.sharing.isVisible()
        assert not self.queue.shared_running()
        assert not self.queue.sharing.url.text()
        self.queue.sharing.close()
        assert not self.queue.sharing.isVisible() and not self.queue.shared_running()

        self.stage = "host prediction of plate 15"
        self.context.show_prediction(self.fixture, plate=15)
        self.wait_until(self.stage, lambda: bool(self.context.selection()) and not self.host.busy,
                        self.from_prediction)

    def from_prediction(self):
        self.stage = "prediction action"
        selection = self.context.selection()
        assert selection["path"] == self.fixture and selection["plate"] == 15
        assert set(self.host.prediction.data["plates"]) == {2, 15}
        button = self.ext.actions[ORDERS]
        assert not button.isHidden() and button.isEnabled()
        button.click()
        assert self.ext.active == ORDERS and self.ext.opened[ORDERS] is self.orders
        assert self.host.pages.currentWidget() is self.ext.containers[ORDERS]
        self.wait_until("import plate 15", self.orders.can_close, self.submit_order)

    def submit_order(self):
        self.stage = "submit one order"
        assert [row.plate["plate"] for row in self.orders.cart.values()] == [15]
        assert [plate["plate"] for plate in sorted(self.farm.library.list_plates(),
                                                 key=lambda plate: plate["plate"])] == [2, 15]
        assert not self.farm.store.jobs()
        self.orders.name.setText("合成验收订单")
        assert self.orders.submit_btn.isEnabled()
        self.orders.submit_btn.click()
        self.wait_until(self.stage, self.orders.can_close, self.order_to_queue)

    def order_to_queue(self):
        self.stage = "jump to submitted order"
        assert len(self.orders.last_keys) == 1, self.orders.message.text()
        [job] = self.farm.store.jobs()
        assert job["id"] == self.orders.last_keys[0] and job["order_name"] == "合成验收订单"
        assert job["remaining"] == job["copies"] == 1
        assert self.farm.library.get(job["plate"])["plate"] == 15
        assert self.orders.jump.isVisible() and self.orders.jump.isEnabled()
        self.orders.jump.click()
        assert self.ext.active == QUEUE and self.ext.opened[QUEUE] is self.queue
        assert self.host.pages.currentWidget() is self.ext.containers[QUEUE]
        assert self.queue.stack.currentIndex() == 2 and self.queue.queue.current()["id"] == job["id"]
        page = self.queue.queue
        assert page.board_mode and page.board.isVisible() and not page.grid.isVisible()
        assert page.board.selected_key == job["id"]
        assert page.board.lanes[""].listing.count() == 1
        for n in range(12):
            self.farm.store.save_project(f"项目 {n}")
        page.reload()
        assert len(page.board.lanes) == 13 and page.board.horizontalScrollBar().maximum() > 0
        assert page.current()["id"] == job["id"]
        self.wait_until("workspace idle", lambda: self.queue.can_close() and self.orders.can_close(),
                        self.finish)

    def finish(self):
        self.stage = "normal shutdown"
        assert not self.farm.authorized and not self.farm.snapshots and not self.farm.release
        assert not self.farm.store.active()
        assert not self.queue.shared_running()
        assert not (self.root / "blocked.txt").exists()
        self.host.exit_app()
        assert self.host.exiting and not self.ext.opened and not self.ext.services
        assert self.queue.closing and self.orders.closed and not self.session.pages
        assert self.farm.stop.is_set() and not self.session.lock.isLocked()
        self.stopped = True
        self.result.write_text(json.dumps({
            "status": "OK", "packages": self.digests, "pages": self.pages,
            "plate": 15, "jobs": 1, "shared_session": True, "profile": "synthetic",
        }, ensure_ascii=False), encoding="utf-8")
"""
)


def install_probe(registry, parse):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(
            "plugin.json",
            json.dumps(
                {
                    "api": 2,
                    "id": CHECK,
                    "name": "隔离验收",
                    "description": "用合成切片检查桌面工作区",
                    "version": "1.0.0",
                    "ui": {"icon": "puzzle", "order": 1000},
                },
                ensure_ascii=False,
            ),
        )
        bundle.writestr("plugin/__init__.py", WORKSPACE_PROBE)
    parsed = parse(archive.getvalue())
    registry.install(parsed, parsed.digest)


def child_environment(root, source):
    keep = ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATH", "PATHEXT")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    for name in ("tempuser", "temproaming", "temphome", "temp"):
        (root / name).mkdir()
    env.update(
        LOCALAPPDATA=str(root / "tempuser"),
        APPDATA=str(root / "temproaming"),
        USERPROFILE=str(root / "temphome"),
        TEMP=str(root / "temp"),
        TMP=str(root / "temp"),
        QT_QPA_PLATFORM="offscreen",
        PYINSTALLER_RESET_ENVIRONMENT="1",
        A1_WORKSPACE_PROBE=str(root),
    )
    if source:
        env["PYTHONPATH"] = str(source)
    return env


def probe(desktop, source=None):
    sys.path.insert(0, str(REPO))
    host_source = source or HOST_SOURCE
    if (host_source / "a1risk" / "plugins.py").is_file():
        sys.path.insert(0, str(host_source))
    from a1risk.plugins import Registry, inspect_package, parse
    from build_plugin import build
    from support import package as fixture

    if desktop is not None:
        from a1risk import updates

        home = updates.suite_home(desktop)
        if (
            home == desktop.parent
            and (home / (updates.UI + ".txt")).is_file()
            and updates.selected(home, updates.UI) != desktop
        ):
            raise ValueError("请直接指定支持 API 2 的版本 EXE，避免启动器转交给其他版本")

    with TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        fixture(root, (2, 15))
        env = child_environment(root, source)
        registry = Registry(root / "tempuser" / "A1PrintRisk" / "plugins-v1")
        packages = build(root / "packages")
        if set(packages) != set(PACKAGES):
            raise ValueError("构建必须生成队列管理与打印下单两个包")
        for key, (path, digest) in packages.items():
            package = inspect_package(path)
            if package.key != key or package.digest != digest or package.manifest["api"] != 2:
                raise ValueError("构建结果的清单或摘要不一致")
            registry.install(package, digest)
        install_probe(registry, parse)
        args = ["--data", str(root / "synthetic"), "--open-plugin", CHECK]
        if source:
            command = [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-c",
                SOURCE_BOOT,
                str(source / "desktop_entry.py"),
                *args,
            ]
        else:
            command = [str(desktop), *args]

        with subprocess.Popen(
            command, cwd=root, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        ) as child:
            try:
                code = child.wait(timeout=65)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                code = "timeout"

        evidence_path = root / "result.json"
        evidence = json.loads(evidence_path.read_text(encoding="utf-8")) if evidence_path.exists() else {}
        expected = {
            "status": "OK",
            "packages": {key: pair[1] for key, pair in packages.items()},
            "pages": list(range(6)),
            "plate": 15,
            "jobs": 1,
            "shared_session": True,
            "profile": "synthetic",
        }
        if (root / "blocked.txt").exists():
            print("offline guard blocked:", (root / "blocked.txt").read_text(encoding="ascii").strip())
            raise SystemExit(1)
        if code != 0 or evidence != expected:
            print("exit", code, evidence.get("stage", ""), evidence.get("detail", "未能回读工作区验收结果"))
            raise SystemExit(1)
        print("exit 0 OK", json.dumps(evidence, ensure_ascii=False, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", nargs="?", type=Path, help="直接支持 API 2 的可信 Windows EXE")
    parser.add_argument(
        "--source", nargs="?", const=HOST_SOURCE, type=Path, help="在源码模式下启动宿主，可指定源码目录"
    )
    args = parser.parse_args()
    if (args.desktop is None) == (args.source is None):
        parser.error("请指定一个 Windows EXE 或选择 --source")
    desktop = args.desktop.resolve(strict=True) if args.desktop else None
    source = args.source.resolve(strict=True) if args.source else None
    if desktop is not None and (desktop.suffix.lower() != ".exe" or not desktop.is_file()):
        parser.error("请选择直接支持 API 2 的 Windows EXE")
    if source is not None and not (source / "desktop_entry.py").is_file():
        parser.error("找不到源码宿主的 desktop_entry.py")
    probe(desktop, source)


if __name__ == "__main__":
    main()

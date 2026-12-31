"""Verify the legacy packages directly with the host read-only in-memory loader."""

import argparse
from contextlib import ExitStack
import importlib
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import patch

from build_queue import AI_QUEUE, DASHBOARD, ENTRY, MANIFEST, read_release

os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6 import QtCore, QtWidgets


QUEUE = "a1_print_queue"
ORDERS = "a1_print_orders"
DEVICE_IDS = ("studio-000000000001", "studio-000000000002")


class Context:
    api = 2
    background = True
    window = None

    def __init__(self, root, key, services):
        self.root, self.key, self.services = root, key, services
        self.data_dir = root / key

    def shared(self, key, factory):
        if key not in self.services:
            self.services[key] = factory()
        return self.services[key]

    def release_shared(self, key, session):
        assert self.services.pop(key) is session

    def profiles(self):
        return [dict(source=key, alias=f"合成设备 {i}", host=f"192.168.253.{i}",
                     report={}, updated=0, path=self.root / f"合成档案{i}")
                for i, key in enumerate(DEVICE_IDS, 1)]

    def available(self, key):
        return key in (QUEUE, ORDERS)

    def badge(self, count):
        pass


def descriptors(module):
    return {d["name"]: d for d in module.ai_tools(QUEUE)}


def run_case(app, queue_package, order_package, order_first, scratch_dir):
    with TemporaryDirectory(prefix=".离线验收-", dir=scratch_dir) as folder, ExitStack() as stack:
        root = Path(folder)
        modules = {p.key: p.module() for p in (queue_package, order_package)}
        blocked = []

        def forbid(obj, field):
            blocked.append(stack.enter_context(patch.object(
                obj, field, side_effect=AssertionError(f"严禁离线验收触发 {field}"))))

        for module in modules.values():
            devices = importlib.import_module(module.__name__ + ".devices")
            engine = importlib.import_module(module.__name__ + ".engine")
            for method in ("connect", "_auth", "picture"):
                forbid(devices.Gateway, method)
            for method in ("dispatch", "dispatch_jobs", "print_once"):
                forbid(engine.Farm, method)
        queue_module = modules[QUEUE]
        dashboard = importlib.import_module(queue_module.__name__ + ".dashboard")
        ai_queue = importlib.import_module(queue_module.__name__ + ".ai_queue")
        forbid(dashboard, "confirm")
        forbid(ai_queue, "confirm")
        for dialog in (QtWidgets.QDialog, QtWidgets.QMessageBox):
            for method in ("exec", "open", "show"):
                forbid(dialog, method)

        services, pages = {}, {}

        def unlock_on_failure():
            for unfinished in services.values():
                unfinished.lock.unlock()

        stack.callback(unlock_on_failure)
        order = (ORDERS, QUEUE) if order_first else (QUEUE, ORDERS)
        for key in order:
            pages[key] = modules[key].open_plugin(Context(root, key, services))
        queue, orders = pages[QUEUE], pages[ORDERS]
        assert queue.session is orders.session and queue.farm is orders.farm
        farm, session = queue.farm, queue.session
        assert session.lock.isLocked() and farm.root == root / "a1_local_farm"
        assert set(session.pages) == {QUEUE, ORDERS} and len(services) == 1
        assert queue.stack.count() == 6
        queue.tick.stop()
        queue.monitor.stop()
        queue.page(0)
        target, neighbor = DEVICE_IDS
        select_rows = importlib.import_module(queue_module.__name__ + ".widgets").select_rows
        select_rows(queue.dashboard.grid, [target])
        panel = queue.dashboard
        assert not farm.authorized and panel.auth.text() == "开启控制" and panel.auth.isEnabled()
        panel.auth.click()
        assert farm.authorized == {target} and panel.auth.text() == "关闭控制"
        panel.auth.click()
        assert not farm.authorized and panel.auth.text() == "开启控制"

        farm.authorize([neighbor], True)
        neighbor_grant = farm.grants[neighbor]
        target_grant = farm.grants[target]
        for enabled in (True, False):
            result = queue_module.ai_call(queue, "queue.authorize", {"device_ids": [target], "enabled": enabled})
            assert result == {"device_ids": [target], "enabled": enabled}
            assert farm.authorized == ({target, neighbor} if enabled else {neighbor})
            assert farm.grants[neighbor] == neighbor_grant
        assert farm.grants[target] == target_grant + 1
        result = queue_module.ai_call(queue, "queue.authorize", {"device_ids": ["studio-000000000099"], "enabled": True})
        assert result["status"] == "failed" and farm.authorized == {neighbor}
        def complete(receipt):
            assert receipt["status"] == "accepted", receipt
            limit = time.monotonic() + 4
            while time.monotonic() < limit:
                app.processEvents()
                result = queue_module.ai_call(queue, "queue.operation", {"operation_id": receipt["operation_id"]})
                if result["status"] == "completed":
                    return result["result"]
                assert result["status"] in ("accepted", "running"), result
                time.sleep(0.005)
            raise AssertionError("模拟操作未结束")

        light = {"device_ids": [target], "action": "light", "params": {"on": True}}
        rejected = queue_module.ai_call(queue, "queue.control", light)
        assert rejected.get("status") == "failed"
        chosen = dict(farm.get(neighbor), fresh=True, origin="lan", state="idle", errors=[], reserved=None)
        with (patch.object(ai_queue, "_devices", return_value=[chosen]),
              patch.object(farm, "batch_control", return_value=[{"device": neighbor, "status": "fixture"}]) as send):
            response = complete(queue_module.ai_call(queue, "queue.control", {**light, "device_ids": [neighbor]}))
            assert response == [{"device": neighbor, "status": "fixture"}], response
            send.assert_called_once_with([chosen], "light", {"on": True}, confirmed=True)
        with (patch.object(ai_queue, "_devices", return_value=[chosen]),
              patch.object(farm, "devices", return_value=[chosen]),
              patch.object(farm, "clear_signature", return_value="fixture"),
              patch.object(farm, "clear") as clear, patch.object(ai_queue, "sync")):
            response = complete(queue_module.ai_call(queue, "queue.clear_beds", {"device_ids": [neighbor]}))
            assert response == [{"device": neighbor, "status": "cleared"}], response
            clear.assert_called_once_with(neighbor, confirmed=True, expected="fixture")
            chosen["state"] = "printing"
            rejected = complete(queue_module.ai_call(queue, "queue.clear_beds", {"device_ids": [neighbor]}))
            assert rejected[0]["status"] == "rejected" and clear.call_count == 1

        calls = []
        service = SimpleNamespace(stop=lambda: calls.append("stopped"))
        sharing = SimpleNamespace(service=service, is_running=lambda: not calls, _status=lambda: None)
        with patch.object(queue, "sharing", sharing):
            assert complete(queue_module.ai_call(queue, "queue.share_stop", {})) == {"running": False}
            assert queue_module.ai_call(queue, "queue.share_stop", {}) == {"running": False}
            assert calls == ["stopped"]
        with patch.object(farm, "remove_device", side_effect=AssertionError("host profile")) as remove:
            result = queue_module.ai_call(queue, "queue.remove_device", {"device_id": target})
            assert result["status"] == "failed"
            remove.assert_not_called()
        assert not farm.store.jobs() and not farm.store.active() and farm.last_start == 0
        app.processEvents()
        assert QtWidgets.QApplication.activeModalWidget() is None
        assert pages[order[0]].close() and session.lock.isLocked()
        # In 2.6.0 the queue page revokes its own visual pane leases when it closes.
        assert farm.authorized == ({neighbor} if order_first else set())
        assert pages[order[1]].close() and not session.lock.isLocked()
        assert not farm.authorized and not session.pages and not services and farm.stop.is_set()
        for page in pages.values():
            page.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        for guard in blocked:
            guard.assert_not_called()
        assert not list(root.glob("**/管理会话.lock"))
        return {"模拟控制仅一次": True, "未授权拒绝": True, "指定清盘与忙碌拒绝": True,
                "首开": order[0], "原生按钮开启及撤回": True, "共享停止仅一次": True, "主机档案保留": True, "AI直接回执及指定设备隔离": True,
                "混装共用会话及末页关停": True, "弹窗、连接、开打调用": 0}


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--host-source", type=Path, required=True)
    args.add_argument("--baseline", type=Path, required=True)
    args.add_argument("--candidate", type=Path, required=True)
    args.add_argument("--orders", type=Path, required=True)
    args.add_argument("--scratch-dir", type=Path)
    options = args.parse_args()
    sys.path.insert(0, str(options.host_source.resolve()))
    from a1risk.plugins import inspect_package

    base_path, new_path, orders_path = options.baseline, options.candidate, options.orders
    scratch_dir = options.scratch_dir or new_path.resolve().parent
    baseline, candidate, same_session = [read_release(p) for p in (base_path, new_path, orders_path)]
    assert baseline.keys() == candidate.keys() and len(candidate) == 26
    changed = {key for key in baseline if baseline[key] != candidate[key]}
    assert changed == {MANIFEST, ENTRY, DASHBOARD, AI_QUEUE}
    common = (candidate.keys() & same_session.keys()) - {MANIFEST, ENTRY}
    assert {"plugin/session.py", "plugin/engine.py", "plugin/store.py"} <= common
    assert all(candidate[name] == same_session[name] for name in common)
    original, new, orders = [inspect_package(p) for p in (base_path, new_path, orders_path)]
    assert new.manifest == {**original.manifest, "version": "2.6.4"}
    assert new.module().VERSION == "2.6.4"
    assert orders.key == "a1_print_orders"
    assert orders.module().VERSION == orders.manifest["version"] in ("2.6.0", "2.6.1")
    if orders.manifest["version"] == "2.6.1":
        assert same_session["plugin/ai_orders.py"] == (Path(__file__).resolve().parents[1] / "farm" / "ai_orders.py").read_bytes()
    original_descriptors = descriptors(original.module())
    new_descriptors = descriptors(new.module())
    assert new_descriptors.keys() == original_descriptors.keys()
    changes = {"queue.share_stop", "queue.remove_device"}
    assert {n for n in new_descriptors if new_descriptors[n] != original_descriptors[n]} == changes
    src = Path(__file__).resolve().parents[1] / "farm"
    assert candidate[AI_QUEUE] == (src / "ai_queue.py").read_text(encoding="utf-8").encode()
    assert candidate[DASHBOARD] == (src / "dashboard.py").read_text(encoding="utf-8").encode()
    for name in changes | {"queue.authorize", "queue.camera", "queue.control", "queue.cancel_job", "queue.clear_beds"}:
        spec = new_descriptors[name]
        assert spec["mode"] == "write" and spec["external"] is True and "ui" not in spec

    app = QtWidgets.QApplication([])
    assert app.platformName() == "offscreen"
    results = [run_case(app, new, orders, first, scratch_dir) for first in (False, True)]
    print(json.dumps({"结论": "PASS", "包": new_path.name, "SHA256": new.digest,
                      "打印下单": orders.manifest["version"], "下单摘要": orders.digest,
                      "基线": original.digest, "共用模块逐字节一致": len(common),
                      "保持原样的其他工具": len(new_descriptors) - len(changes),
                      "更改的归档条目": sorted(changed), "测试": results}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

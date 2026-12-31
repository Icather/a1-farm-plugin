"""A single owner of the local catalog, job database and device leases per host."""

from __future__ import annotations

from copy import copy
from pathlib import Path

from PySide6.QtCore import QLockFile

from .engine import Farm
from .widgets import notice

# Both independently installable packages use this exact session contract.
# Keep the v1 location so operators can continue existing jobs and restore backups.
SERVICE = "a1_local_farm/workspace/2"


class Session:
    def __init__(self, context):
        root = Path(context.data_dir).parent / "a1_local_farm"
        root.mkdir(parents=True, exist_ok=True)
        if root.resolve() != root.absolute():
            raise ValueError("插件数据目录不能指向外部位置")
        self.lock = QLockFile(str(root / "管理会话.lock"))
        self.lock.setStaleLockTime(0)
        if not self.lock.tryLock(0):
            raise BlockingIOError("这份队列已在另一窗口打开，请先关闭旧版或切回正在使用的套件。")
        self.pages = {}
        self.exclusive = False
        try:
            adapter = copy(context)
            adapter.data_dir = root
            self.farm = Farm(adapter)
        except BaseException:
            self.lock.unlock()
            raise

    def release(self, context):
        self.pages.pop(context.key, None)
        if not self.pages:
            self.farm.stop.set()
            self.farm.authorized.clear()
            self.farm.release.clear()
            self.lock.unlock()
            context.release_shared(SERVICE, self)

    def changed(self, source):
        for view in tuple(self.pages.values()):
            if view is not source and not self.exclusive:
                view.sync()

    def other_busy(self, source):
        return any(not page.can_close() for page in self.pages.values() if page is not source)

    def set_exclusive(self, source, busy):
        self.exclusive = busy
        for view in tuple(self.pages.values()):
            if view is not source:
                view.setEnabled(not busy)

    def after_restore(self, source):
        # Closing both views also drops the old in-memory device telemetry and authorizations.
        for view in tuple(self.pages.values()):
            if view is not source:
                view.context.close_page()
        source.context.close_page()


def open_page(context, page_type):
    try:
        session = context.shared(SERVICE, lambda: Session(context))
    except BlockingIOError as error:
        if not getattr(context, "background", False):
            notice(context.window, "队列正在使用", str(error))
        return None
    if session.exclusive:
        if not getattr(context, "background", False):
            notice(context.window, "正在维护", "数据备份或恢复中，完成后再打开工作页。")
        return None
    if context.key in session.pages:
        return session.pages[context.key]
    try:
        page = page_type(session.farm, session=session, context=context)
        session.pages[context.key] = page
        return page
    except BaseException:
        session.release(context)
        raise

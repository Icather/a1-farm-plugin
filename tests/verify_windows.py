"""Run explicitly with a trusted v1-compatible Windows desktop executable and PYTHONPATH set.

The executable must handle --open-plugin directly. This uses synthetic fixtures and a
temporary user plugin directory. It never starts a printer, login or sharing service.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import argparse, io, json, os, subprocess, sys, zipfile
from a1risk.plugins import Registry, inspect_package, parse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build_plugin import build
from support import package as fixture

code = """
import traceback
from pathlib import Path
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from a1risk.plugins import Registry
def open_plugin(context):
    root=Path(context.profile_dir).parent
    def run():
        try:
            parent=context.window
            package,enabled=Registry().read('a1_local_farm')
            assert enabled
            parent.extensions.populate()
            assert not parent.extensions.opened
            menu_item=next(a for a in parent.extensions.menu.actions() if a.text()==package.manifest['name'])
            menu_item.trigger()
            child=parent.extensions.opened[package.key]
            menu_item.trigger()
            assert parent.extensions.opened[package.key] is child
            child.resize(1160,735)
            for i in range(6):
                child.page(i)
                QApplication.processEvents()
            child.show_shared()
            assert not child.shared_running()
            child.sharing.hide()
            child.page(0)
            plates=child.farm.library.import_file(root/'首件.gcode.3mf')
            assert [p['plate'] for p in plates]==[2,15]
            package_context=child.farm.context
            assert set(package_context.analyze(root/'首件.gcode.3mf')['plates'])=={2,15}
            package_context.show_prediction(root/'首件.gcode.3mf',plate=15)
            attempts=[0]
            def finalize():
                try:
                    attempts[0]+=1
                    if (child.library._jobs or not package_context.selection()) and attempts[0]<75:
                        QTimer.singleShot(150,finalize)
                        return
                    assert package_context.selection()['plate']==15,package_context.selection()
                    assert not child.farm.store.jobs()
                    assert not child.farm.authorized and not child.farm.snapshots
                    (root/'result.txt').write_text('OK '+package.digest+' '+str(child.stack.count())+' '+str(parent.root.name),encoding='utf8')
                    child.close()
                except BaseException:
                    (root/'result.txt').write_text(traceback.format_exc(),encoding='utf8')
                QApplication.quit()
            QTimer.singleShot(400,finalize)
        except BaseException:
            (root/'result.txt').write_text(traceback.format_exc(),encoding='utf8')
            QApplication.quit()
    QTimer.singleShot(700,run)
"""


def probe(exe):
    with TemporaryDirectory() as td:
        root = Path(td).resolve()
        fixture(root, (2, 15))
        env = dict(
            os.environ,
            LOCALAPPDATA=str(root / "tempuser"),
            QT_QPA_PLATFORM="offscreen",
            PYINSTALLER_RESET_ENVIRONMENT="1",
        )
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        reg = Registry(root / "tempuser" / "A1PrintRisk" / "plugins-v1")
        candidate, digest = build(root / "package")
        reg.install(inspect_package(candidate), digest)
        mem = io.BytesIO()
        with zipfile.ZipFile(mem, "w") as z:
            z.writestr(
                "plugin.json",
                json.dumps(
                    dict(api=1, id="isolated_check", name="隔离核对", description="合成测试", version="0.1.0")
                ),
            )
            z.writestr("plugin/__init__.py", code)
        pkg = parse(mem.getvalue())
        reg.install(pkg, pkg.digest)
        result = root / "result.txt"
        proc = subprocess.Popen(
            [str(exe), "--data", str(root / "synthetic"), "--open-plugin", pkg.key],
            cwd=exe.parent,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            rc = proc.wait(timeout=65)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=10)
            rc = "timeout"
        evidence = result.read_text(encoding="utf8") if result.exists() else "未能回读"
        print("exit", rc, evidence)
        if not evidence.startswith("OK " + digest + " 6") or rc != 0:
            raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop", type=Path, help="Path to the trusted desktop EXE")
    probe(parser.parse_args().desktop.resolve(strict=True))

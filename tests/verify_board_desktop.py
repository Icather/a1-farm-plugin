"""Real OS processes, temporary libraries. No real profiles, rich UI or printer connections."""
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import zipfile
from a1risk import plugins, updates

PROBE = """
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget
def open_plugin(context):
    w = context.window
    timer = QTimer(w)
    def check():
        if (w.root / "done").is_file():
            timer.stop()
            w.exit_app()
    timer.timeout.connect(check)
    timer.start(100)
    (w.root / "ready").touch()
    return QWidget()
"""


def verify(exe, package, work, previous=None, from_board=None):
    env = dict(os.environ, LOCALAPPDATA=str(work), APPDATA=str(work), QT_QPA_PLATFORM="offscreen",
               PYTHONDONTWRITEBYTECODE="1")
    root = work / "data"
    root.mkdir()
    reg = plugins.Registry(work / "A1PrintRisk" / "plugins-v1")
    with io.BytesIO() as buf:
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("plugin.json", json.dumps(dict(id="board_probe", name="Probe", version="1.0.0",
                       description="Isolated test", api=2, ui={"icon":"grid"})))
            z.writestr("plugin/__init__.py", PROBE)
        probe = plugins.parse(buf.getvalue())
    reg.install(probe, probe.digest)
    board = plugins.inspect_package(package)
    assert board.key == "a1_print_board"
    first = plugins.inspect_package(from_board) if from_board else board
    assert first.key == board.key
    reg.install(first, first.digest)
    if previous:
        from a1risk import farm_upgrade
        for p in previous:
            old = plugins.inspect_package(p)
            reg.install(old, old.digest)
        farm_upgrade.stage_board(updates.suite_home(exe), root, first.digest, registry=reg)
    cmd = [str(exe), "--data", str(root)]
    def call(*requests, mode="--ai"):
        data = b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in requests)
        proc = subprocess.run(cmd + [mode], env=env, input=data, capture_output=True, timeout=25, check=True)
        assert proc.stdout, proc.stderr[-400:]
        return [json.loads(line) for line in proc.stdout.splitlines()]

    def use(name, /, **args):
        result, = call({"name": "board."+name,"arguments":args})
        return result

    pid = tid = None
    for cycle in range(2):
        if cycle and from_board:
            reg.install(board, board.digest)
            assert reg.read(board.key)[0].digest == board.digest
        (root / "done").unlink(missing_ok=True)
        (root / "ready").unlink(missing_ok=True)
        server = subprocess.Popen(cmd+["--open-plugin","board_probe"],env=env)
        try:
            for _ in range(180):
                if (root/"ready").exists():
                    break
                assert server.poll() is None
                time.sleep(.1)
            assert (root/"ready").exists(), "startup timeout"
            init,tools,summary = call({"id":1,"jsonrpc":"2.0","method":"initialize"},
                {"jsonrpc":"2.0","method":"notifications/initialized"},
                {"id":2,"jsonrpc":"2.0","method":"tools/list"},
                {"id":3,"jsonrpc":"2.0","method":"tools/call","params":{"name":"board.overview","arguments":{}}},
                mode="--mcp")
            if previous:
                assert "board.overview" in init["result"]["instructions"]
                for key in farm_upgrade.PAIR:
                    assert reg.read(key)[1] is False
            names = {t["name"] for t in tools["result"]["tools"]}
            assert not {n for n in names if n.startswith(("queue.", "orders."))}
            actual = {n for n in names if n.startswith("board.")}
            if cycle or not from_board:
                spec = next(t for t in tools["result"]["tools"] if t["name"] == "board.guide")
                assert "ai_direct" in spec["inputSchema"]["properties"]["intent"]["enum"]
                assert "reminder" not in use("guide")
                tip = use("guide", intent="ai_direct")
                assert "开发者模式" in tip["reminder"] and "wiki.bambulab.com" in tip["official_guide"]
                assert not use("guide", intent="ai_direct", developer_mode="enabled")["reminder"]
                print("PASS desktop AI direct guide, ordinary requests and user confirmation",flush=True)
            assert actual == {"board."+s for s in ("overview","tasks","task","history","guide","sync","project","add","update","move")},actual
            assert not summary["result"].get("isError"),summary
            print("MCP",len(names),"board",len(actual),"no queue or orders controls",flush=True)
            if cycle==0:
                assert use("overview")["projects"]==[]
                pid = use("project",name="测试项目",request_id="p")["id"]
                new = dict(project_id=pid,title="试件",quantity=4,progress="图纸已确认",next_step="切片",request_id="t")
                row=use("add",**new)
                tid=row["id"]
                assert use("add",**new)["replayed"]
                assert use("update",task_id=tid,revision=1,progress="已切片",next_step="核对耗材",request_id="u")["saved"]
                assert use("update",task_id=tid,revision=1,progress="先前的记录",request_id="v")["error"]=="revision_conflict"
                out=use("move",task_id=tid,revision=2,from_stage="plan",to_stage="ready",quantity=3,request_id="m")
                assert out["counts"]["plan"]==1 and out["counts"]["ready"]==3
            else:
                summary=use("overview",project_id=pid)
                assert summary["counts"]["ready"]==3 and summary["counts"]["plan"]==1,summary
                assert use("task",task_id=tid)["next_step"]=="核对耗材"
                assert len(use("history",task_id=tid)["events"])==3
                assert use("guide",task_id=tid)["steps"]
                assert not use("guide",task_id=tid,intent="ai_direct")["reminder"]
                assert use("tasks",project_id=pid,stage="ready")["total"]==1
                print("PASS desktop restart, second client reads pending counts, history, next action, no duplicate writes",flush=True)
        finally:
            (root/"done").touch()
            try:
                server.wait(10)
            except subprocess.TimeoutExpired:
                server.terminate()
                server.wait()
            assert server.returncode==0,server.returncode


if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("host",type=Path)
    ap.add_argument("package",type=Path)
    ap.add_argument("--previous",type=Path,nargs=2)
    ap.add_argument("--from-board", type=Path, help="Start the first desktop with board 3.0.0, then upgrade the test registry.")
    args=ap.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        verify(args.host.resolve(), args.package.resolve(), Path(folder), args.previous, args.from_board)

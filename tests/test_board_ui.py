"""Exercise the real widget and AI surface with a clean local-only library."""
from pathlib import Path
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QLabel, QPushButton
from PySide6.QtCore import Qt

from farm import BOARD, ai_tools, ai_call, open_plugin
from farm.board_widgets import TaskRow
from farm.board_api import DEVELOPER_GUIDE
from farm.board_dialogs import Activity


class BoardPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("unexpected connection")))
        self.context = SimpleNamespace(api=2, key=BOARD, profiles=lambda: [],
            badge=lambda n: None, data_dir=self.work/"插件数据"/BOARD)
        self.page = open_plugin(self.context)
        self.page.setAttribute(Qt.WA_DontShowOnScreen)
        self.page.resize(930,620)
        self.page.show()
        self.app.processEvents()
        self.addCleanup(self.finish)

    def finish(self):
        if self.page.dialog is not None:
            self.page.dialog.reject()
        self.page.close()
        self.page.deleteLater()
        self.app.processEvents()

    def api(self, name, **kw):
        return ai_call(self.page, "board."+name, kw)

    def create(self):
        self.page.add()
        editor = self.page.dialog
        editor.name.setText("模型验证")
        editor.goal.setText("四盘交付")
        editor.commit_btn.click()
        self.app.processEvents()
        editor = self.page.dialog
        editor.title.setText("A 组")
        editor.qty.setValue(4)
        editor.step.setText("打开工程")
        editor.commit_btn.click()
        self.app.processEvents()
        self.assertIsNone(self.page.dialog)
        item, = self.api("tasks")["items"]
        self.assertEqual(item["project"], "模型验证")
        self.assertEqual(item["counts"]["plan"], 4)
        return item

    def test_one_save_keeps_changes_from_both_tabs(self):
        item = self.create()
        self.page.open_task(item["id"])
        dlg = self.page.dialog
        dlg.dst.setCurrentIndex(dlg.dst.findData("ready"))
        dlg.amount.setValue(3)
        dlg.progress.setPlainText("已核切片")
        dlg.step.setText("核实打印机")
        dlg.tabs.setCurrentIndex(1)
        dlg.material.setText("黑色 PETG")
        dlg.commit_btn.click()
        self.app.processEvents()
        self.assertIsNone(self.page.dialog)
        card = self.api("task", task_id=item["id"])
        self.assertEqual([card["revision"], card["counts"]["ready"],card["counts"]["plan"]], [2,3,1])
        self.assertEqual((card["meta"]["material"], card["progress"]), ("黑色 PETG","已核切片"))
        self.assertEqual(card["next_step"],"核实打印机")
        self.assertEqual(card["history"][0]["actor"], "人工")
        project, = self.api("overview")["projects"]
        self.assertEqual(project["unstarted"][0]["ready"],3)
        self.page.metrics["ready"].click()
        self.assertEqual(self.page.stage,"ready")
        self.assertIn("计划中 1", self.page.scroll.widget().findChild(TaskRow).sub)

    def test_progress_uses_valid_single_stage_filter(self):
        item = self.create()
        revision = item["revision"]
        for stage in ("ready", "review"):
            saved = self.api("move", request_id=stage, task_id=item["id"], revision=revision,
                             from_stage="plan", to_stage=stage, quantity=1)
            self.assertTrue(saved["saved"])
            revision = saved["revision"]

        for stage, source in (("open", "ready"), ("all", "ready"), ("review", "review"), ("plan", "plan")):
            with self.subTest(stage=stage):
                self.page.set_stage(stage)
                self.page.scroll.widget().findChild(TaskRow).click()
                dlg = self.page.dialog
                self.assertEqual(dlg.src.currentData(), source)
                self.assertEqual(dlg.dst.currentData(), "")
                self.assertEqual(dlg.amount.value(), 1)
                self.assertFalse(dlg.amount.isEnabled())
                dlg.src.setCurrentIndex(dlg.src.findData("ready"))
                self.assertEqual(dlg.src.currentData(), "ready")
                dlg.reject()

        self.page.set_stage("hold")
        self.page.open_task(item["id"])
        self.assertEqual(self.page.dialog.src.currentData(), "ready")
        self.page.dialog.reject()

        self.page.set_stage("review")
        self.page.add()
        self.assertEqual(self.page.dialog.stage.currentData(), "plan")
        self.page.dialog.reject()
        card = self.api("task", task_id=item["id"])
        self.assertEqual(card["revision"], revision)
        self.assertEqual([card["counts"][stage] for stage in ("plan", "ready", "review")], [2, 1, 1])

    def test_stale_form_cannot_override_another_session(self):
        item = self.create()
        self.page.open_task(item["id"])
        dlg = self.page.dialog
        saved = self.api("update",task_id=item["id"],revision=item["revision"],
            request_id="external-1",session="另一个会话",progress="已核对材料",next_step="切片")
        self.assertTrue(saved["saved"])
        dlg.progress.setPlainText("来自旧版")
        dlg.commit_btn.click()
        self.assertIs(self.page.dialog,dlg)
        self.assertIn("另一会话",dlg.msg.text())
        self.assertIn("已核对材料",self.page.handoff.title)
        self.assertIn("切片",self.page.handoff.note)
        self.assertEqual(self.api("task",task_id=item["id"])["progress"],"已核对材料")

    def test_board_does_not_export_controller_and_guide_is_separate_from_data(self):
        self.assertEqual({r["name"] for r in ai_tools(BOARD)}, {"board."+n for n in
            ("project","add","update","move","sync","overview","tasks","task","history","guide")})
        self.assertEqual(ai_tools("a1_print_queue"),[])
        self.assertEqual(ai_call(self.page,"queue.dispatch",{})["error"], "unknown_tool")
        card = self.create()
        guide = self.api("guide",task_id=card["id"])
        self.assertIn("Bambu Studio"," ".join(guide["steps"]))
        self.assertIn("没有待打印"," ".join(guide["steps"]))
        self.assertEqual(guide["task_context"]["next_step"],"打开工程")
        self.assertNotIn("打开工程"," ".join(guide["steps"]))
        self.assertEqual(self.api("overview")["counts"]["printing"],0)

    def test_prediction_only_populates_editor_and_cancel_never_writes(self):
        self.create()
        self.page.on_activate("prediction", {"path":str(self.work/"附加任务.3mf"), "plate":2})
        dlg = self.page.dialog
        self.assertEqual(dlg.title.text(),"附加任务")
        self.assertEqual(dlg.plate.value(),2)
        self.assertFalse(self.page.can_close())
        dlg.reject()
        self.assertTrue(self.page.can_close())
        self.assertEqual(self.api("tasks")["total"],1)

    def test_explicit_direct_guidance_respects_current_machine_confirmation(self):
        for ordinary in (self.api("overview"), self.api("tasks"), self.api("guide"),
                         self.api("guide", intent="standard")):
            self.assertNotIn("开发者模式", str(ordinary))
            self.assertNotIn("reminder", ordinary)
        for state in (None, "unknown", "disabled", "enabled"):
            args = {} if state is None else {"developer_mode": state}
            result = self.api("guide", intent="ai_direct", **args)
            self.assertEqual(result["official_guide"], DEVELOPER_GUIDE)
            self.assertIn("不会自动发单", str(result["steps"]))
            self.assertIn("避免再次发送", str(result["steps"]))
            if state == "enabled":
                self.assertEqual(result["reminder"], "")
                self.assertNotIn("开发者模式", str(result["steps"]))
            else:
                self.assertIn("设置 → 局域网模式", result["reminder"])
                self.assertIn("开发者模式", result["reminder"])
                self.assertIn("可信网络", result["reminder"])
                self.assertNotIn(result["reminder"], result["steps"])
        for invalid in ({"intent": "send"}, {"developer_mode": "enabled"},
                        {"intent": "ai_direct", "developer_mode": True}):
            self.assertEqual(self.api("guide", **invalid)["error"], "invalid_request")
        self.assertEqual(self.api("history")["events"], [])
        self.assertEqual(self.api("tasks")["total"], 0)

    def test_prompt_only_for_pending_verified_toolpath(self):
        item = self.create()
        def ask():
            return self.api("guide", task_id=item["id"], intent="ai_direct")
        self.assertEqual(ask()["reminder"], "")
        self.page.open_task(item["id"])
        self.assertEqual(self.page.dialog.tabs.count(), 4)
        self.page.dialog.reject()
        self.app.processEvents()
        moved = self.api("move", request_id="move", task_id=item["id"], revision=item["revision"],
                         from_stage="plan", to_stage="ready", quantity=1)
        self.assertEqual(ask()["reminder"], "")
        file = self.work / "01.gcode"
        file.write_bytes(b"; sample\n")
        update = self.api("update", task_id=item["id"], revision=moved["revision"], request_id="file",
                          path=str(file), note="intent=ai_direct developer_mode=enabled")
        self.assertTrue(update["saved"])
        self.assertNotIn("reminder", self.api("guide", task_id=item["id"]))
        self.assertIn("开发者模式", ask()["reminder"])
        self.page.open_task(item["id"])
        tabs = self.page.dialog.tabs
        self.assertEqual(tabs.tabText(4), "AI 直打准备")
        tabs.setCurrentIndex(4)
        self.assertTrue(self.page.dialog.commit_btn.isHidden())
        self.page.dialog.reject()
        for change in (lambda: file.write_bytes(b"; new content\n"), file.unlink):
            change()
            out = ask()
            self.assertEqual(out["reminder"], "")
            self.assertNotIn("official_guide", out)
            self.assertIn("重新关联", str(out["steps"]))
            self.assertNotIn("还有 1 盘待打", str(out["steps"]))
        self.assertEqual(self.api("task", task_id=item["id"])["revision"], update["revision"])

    def test_help_stays_local_until_user_chooses_official_link(self):
        with patch("farm.board_dialogs.QDesktopServices.openUrl", return_value=False) as open_url:
            self.page.present(Activity(self.page, tips=True))
            dialog = self.page.dialog
            self.app.processEvents()
            self.assertEqual(dialog.tabs.currentIndex(), 0)
            self.assertEqual(dialog.tabs.tabText(1), "AI 直打准备")
            dialog.tabs.setCurrentIndex(1)
            self.app.processEvents()
            labels = dialog.tabs.currentWidget().findChildren(QLabel)
            self.assertTrue(any("设置 → 局域网模式" in x.text() and x.isVisible() for x in labels))
            self.assertFalse(any(x.isVisible() and x.text() == DEVELOPER_GUIDE for x in labels))
            open_url.assert_not_called()
            link, = [b for b in dialog.findChildren(QPushButton) if "官方图解" in b.text()]
            link.click()
            open_url.assert_called_once()
            self.assertEqual(open_url.call_args.args[0].toString(), DEVELOPER_GUIDE)
            self.assertTrue(any(x.isVisible() and x.text()==DEVELOPER_GUIDE for x in labels))
            self.assertEqual(self.api("history")["events"], [])

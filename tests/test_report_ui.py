import csv
import os
import tempfile
import time
import unittest
from codecs import BOM_UTF8
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import QApplication, QFileDialog

from farm.report_ui import ReportPage
from farm.reports import Reports


class ReportPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.reports = Reports(self.root, max_gap_seconds=120)
        self.now = time.time()
        self.devices = [
            {"id": "a", "name": "工作台", "group": "北区", "model": "A1"},
            {"id": "b", "name": "工作台", "group": "南区", "model": "A1 mini"},
        ]

    def page(self, reports=None, *, admin=True):
        page = ReportPage(self.reports if reports is None else reports, admin=admin)
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.close)
        self.addCleanup(self.app.processEvents)
        return page

    def jobs(self):
        self.reports.record(
            {
                "id": "job-a",
                "device": "a",
                "name": "工作台",
                "group": "北区",
                "model": "A1",
                "serial": "ASN1",
                "job": "外壳 <与> 支架",
                "state": "completed",
                "start": self.now,
                "end": self.now + 30,
                "cleared": self.now + 60,
                "material": ["PLA", "PETG"],
                "grams": {"PLA": 14, "PETG": 4},
                "bed_leveling": True,
                "flow_cali": False,
            }
        )
        self.reports.record(
            {
                "id": "job-b",
                "device": "b",
                "name": "工作台",
                "group": "南区",
                "model": "A1 mini",
                "job": "盖板",
                "state": "failed",
                "start": self.now,
                "error": "喷嘴堵塞",
                "material": "PLA",
            }
        )

    def test_trend_updates_from_real_samples_and_paints_at_two_sizes(self):
        page = self.page()
        self.assertEqual(page._metrics["live"].text(), "—")
        self.assertIn("采集", page._trend_status.text())
        self.reports.sample(
            [
                {**self.devices[0], "state": "printing"},
                {**self.devices[1], "state": "idle"},
            ],
            now=self.now - 30,
        )
        page.reload(self.devices)
        self.assertEqual(page._metrics["live"].text(), "50.0%")
        page._trend_group.setCurrentIndex(page._trend_group.findData("北区"))
        page._period.setCurrentIndex(page._period.findData("7d"))
        self.assertEqual(page._metrics["live"].text(), "100.0%")
        self.assertEqual(page._chart.result["utilization"], 100.0)
        self.assertEqual(len(page._chart.result["points"]), 7)
        self.assertIn("未覆盖", page._trend_status.text())

        page.show()
        for width, height in ((830, 530), (1050, 680)):
            with self.subTest(width=width):
                page.resize(width, height)
                QApplication.processEvents()
                self.assertEqual(page.width(), width)
                self.assertEqual(page.height(), height)
                self.assertFalse(page._chart.grab().isNull())
                self.assertGreaterEqual(page._chart.height(), 215)

    def test_history_uses_all_filters_and_exposes_original_values(self):
        self.jobs()
        page = self.page()
        page.reload(self.devices)
        page._tabs.setCurrentIndex(1)
        self.assertEqual(page._jobs.rowCount(), 2)
        self.assertIn("工作台 · a", page._device.itemText(page._device.findData("a")))
        for combo, value in (
            (page._device, "a"),
            (page._group, "北区"),
            (page._model, "A1"),
            (page._state, "completed"),
        ):
            combo.setCurrentIndex(combo.findData(value))
        page._job.setText("外壳")
        page._material.setText("PLA、PETG")
        page._limit_date.setChecked(True)
        page._after.setDate(QDate.currentDate())
        page._before.setDate(QDate.currentDate())
        page._refresh_history()
        self.assertEqual(page._jobs.rowCount(), 1)
        self.assertEqual(page._jobs.rows[0]["serial"], "ASN1")
        self.assertEqual(page._jobs.data(page._jobs.index(0, 0)), "外壳 <与> 支架")
        self.assertIn("&lt;与&gt;", page._jobs.data(page._jobs.index(0, 0), Qt.ItemDataRole.ToolTipRole))
        self.assertEqual(page._jobs.data(page._jobs.index(0, 2)), "已完成")
        page.reload(list(reversed(self.devices)))
        self.assertEqual(page._device.currentData(), "a")
        self.assertEqual(page._jobs.rowCount(), 1)
        page._after.setDate(QDate.currentDate().addDays(1))
        page._refresh_history()
        self.assertIn("起始日", page._history_status.text())

    def test_csv_export_uses_current_filters_and_dialog_cancel_is_safe(self):
        self.jobs()
        page = self.page()
        page.reload(self.devices)
        page._tabs.setCurrentIndex(1)
        page._group.setCurrentIndex(page._group.findData("北区"))
        target = self.root / "北区流水"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "CSV")) as dialog:
            page._export_history()
        dialog.assert_called_once()
        csv_path = target.with_suffix(".csv")
        self.assertTrue(csv_path.read_bytes().startswith(BOM_UTF8))
        with csv_path.open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual([row["id"] for row in csv.DictReader(stream)], ["job-a"])
        self.assertIn("已导出 1 条", page._history_status.text())
        with patch.object(QFileDialog, "getSaveFileName", return_value=("", "")):
            with patch.object(self.reports, "export") as export:
                page._export_history()
                export.assert_not_called()

    def test_nonadmin_cannot_query_or_export_even_via_page_methods(self):
        reports = Mock(wraps=self.reports)
        page = self.page(reports, admin=False)
        page.reload(self.devices)
        self.assertEqual(page._tabs.count(), 1)
        with patch.object(QFileDialog, "getSaveFileName") as dialog:
            page._refresh_history()
            page._export_history()
        reports.search.assert_not_called()
        reports.export.assert_not_called()
        dialog.assert_not_called()
        reports.trend.assert_called()


if __name__ == "__main__":
    unittest.main()

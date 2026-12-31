import csv
import os
import tempfile
import time
import unittest
from codecs import BOM_UTF8
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QAbstractAnimation, QDate, QEasingCurve, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from farm import report_ui
from farm.report_ui import ReportPage, _TrendChart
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

    def chart(self, *, reduced=False):
        self.addCleanup(self.app.setProperty, "a1ReduceMotion", self.app.property("a1ReduceMotion"))
        self.app.setProperty("a1ReduceMotion", reduced)
        chart = _TrendChart()
        chart.resize(540, 240)
        self.addCleanup(chart.deleteLater)
        self.addCleanup(chart.close)
        return chart

    def chart_result(self):
        return {
            "observed_seconds": 7200,
            "period": "24h",
            "start": self.now - 7200,
            "end": self.now,
            "points": [
                {"time": self.now - 7200, "coverage": 100.0, "utilization": None},
                {"time": self.now - 3600, "coverage": 90.0, "utilization": 50.0},
            ],
        }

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

    def test_trend_reveal_follows_host_and_cancels_on_filter_or_hide(self):
        motion = Mock()
        motion.animate.side_effect = lambda owner, key, start, end, update, ms, **kw: update(start)
        with patch.multiple(report_ui, _animate=motion.animate, _cancel_animation=motion.cancel):
            chart = self.chart()
            result = self.chart_result()
            chart.set_result(result, ("24h", None))
            motion.animate.assert_not_called()
            chart.show()
            owner, key, start, end, update, duration = motion.animate.call_args.args
            self.assertEqual((owner, start, end, duration), (chart, 0.0, 1.0, 360))
            self.assertEqual(motion.animate.call_args.kwargs["curve"], QEasingCurve.Type.OutCubic)
            self.assertIsNone(chart._local_reveal)
            update(0.35)
            chart.set_result(result, ("24h", None))
            self.assertEqual(motion.animate.call_count, 1)
            self.assertEqual(chart._reveal_progress, 0.35)

            motion.reset_mock()
            chart.set_result(result, ("24h", "北区"))
            self.assertEqual([entry[0] for entry in motion.method_calls], ["cancel", "animate"])
            motion.cancel.assert_called_once_with(chart, key)
            self.assertEqual(motion.animate.call_args.args[-1], 230)
            self.assertEqual(chart._reveal_progress, 0.0)

            motion.reset_mock()
            chart.hide()
            motion.cancel.assert_called_once_with(chart, key)
            self.assertEqual(chart._reveal_progress, 1.0)
            chart.show()
            motion.animate.assert_not_called()
            chart.hide()

    def test_trend_uses_local_animation_when_host_api_is_missing(self):
        with patch.multiple(report_ui, _animate=None, _cancel_animation=None):
            chart = self.chart()
            chart.set_result(self.chart_result(), ("24h", None))
            chart.show()
            self.assertEqual(chart._local_reveal.duration(), 360)
            self.assertEqual(chart._local_reveal.state(), QAbstractAnimation.State.Running)
            chart._local_reveal.setCurrentTime(120)
            self.assertTrue(0.0 < chart._reveal_progress < 1.0)
            chart.hide()
            self.assertEqual(chart._local_reveal.state(), QAbstractAnimation.State.Stopped)
            self.assertEqual(chart._reveal_progress, 1.0)

    def test_trend_honors_reduced_motion_in_host_and_standalone(self):
        for animate in (Mock(), None):
            with self.subTest(host=animate is not None), patch.multiple(
                report_ui, _animate=animate, _cancel_animation=Mock() if animate is not None else None
            ):
                chart = self.chart(reduced=True)
                chart.set_result(self.chart_result(), ("24h", None))
                chart.show()
                self.assertEqual(chart._reveal_progress, 1.0)
                if animate is not None:
                    animate.assert_not_called()
                else:
                    self.assertEqual(chart._local_reveal.state(), QAbstractAnimation.State.Stopped)
                chart.hide()

    def test_trend_reuses_reveal_series_but_rebuilds_for_data_and_size(self):
        with patch.multiple(report_ui, _animate=None, _cancel_animation=None):
            chart = self.chart()
            result = self.chart_result()
            chart.set_result(result, ("24h", None))
            with patch.object(chart, "_draw_series", wraps=chart._draw_series) as draw:
                chart.show()
                chart._local_reveal.setCurrentTime(60)
                self.assertFalse(chart.grab().isNull())
                chart._local_reveal.setCurrentTime(120)
                self.assertFalse(chart.grab().isNull())
                self.assertEqual(draw.call_count, 1)
                chart.resize(650, 260)
                self.assertFalse(chart.grab().isNull())
                self.assertEqual(draw.call_count, 2)
                new_result = self.chart_result()
                new_result["points"][1]["utilization"] = 35.0
                chart.set_result(new_result, ("24h", None))
                self.assertFalse(chart.grab().isNull())
                self.assertEqual(draw.call_count, 3)
                chart._local_reveal.setCurrentTime(chart._local_reveal.duration())
                self.assertFalse(chart.grab().isNull())
                self.assertEqual(draw.call_count, 3)
                self.assertIsNone(chart._reveal_series)
            chart.set_result(new_result, ("24h", "北区"))
            QTest.keyClick(chart, Qt.Key.Key_End)
            self.assertEqual(chart._reveal_progress, 1.0)
            self.assertIsNone(chart._reveal_series)
            self.assertIn("利用率 35.0%", chart.accessibleDescription())
            QTest.keyClick(chart, Qt.Key.Key_Escape)
            self.assertIsNone(chart._selected_index)
            chart.hide()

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

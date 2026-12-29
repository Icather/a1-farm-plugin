import csv
import sqlite3
import tempfile
import unittest
from codecs import BOM_UTF8
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from farm.reports import Reports


DAY = 86400
T0 = 1_800_000_000


def device(device_id, state, group="北区"):
    return {
        "id": device_id,
        "name": f"设备 {device_id}",
        "group": group,
        "model": "A1",
        "serial": f"SN-{device_id}",
        "state": state,
        "progress": 30,
    }


class ReportsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.reports = Reports(self.root, max_gap_seconds=40, live_stale_seconds=35)

    def test_utilization_uses_actual_intervals_and_expires_stale_samples(self):
        self.reports.sample([device("1", "printing")], now=T0)
        self.reports.sample([device("1", "idle")], now=T0 + 30)
        self.reports.sample([device("1", "printing")], now=T0 + 90)

        result = self.reports.trend(now=T0 + 120)
        self.assertAlmostEqual(result["utilization"], 60.0)
        self.assertAlmostEqual(result["coverage"], 100 * 100 / DAY)
        self.assertEqual(result["live"], 100)
        self.assertEqual(result["uncovered_seconds"], DAY - 100)
        self.assertEqual(len(result["points"]), 24)
        latest = result["points"][-1]
        self.assertEqual(latest["time"], T0 + 120 - 3600)
        self.assertEqual(latest["printing_seconds"], 60)
        self.assertEqual(latest["online_seconds"], 100)
        self.assertAlmostEqual(latest["coverage"], 100 * 100 / 3600)
        self.assertIsNone(result["points"][0]["utilization"])
        self.assertIsNone(self.reports.trend(now=T0 + 126)["live"])

    def test_offline_unknown_and_uncovered_are_distinct_and_grouped(self):
        self.reports.sample(
            [
                device("1", "printing"),
                device("2", "offline"),
                device("3", "unknown", "南区"),
            ],
            now=T0,
        )
        self.reports.sample(
            [
                device("1", "idle", "南区"),
                device("2", "offline"),
                device("3", "unknown", "南区"),
            ],
            now=T0 + 20,
        )

        north = self.reports.trend(group="北区", now=T0 + 80)
        self.assertEqual(north["printing_seconds"], 20)
        self.assertEqual(north["online_seconds"], 20)
        self.assertEqual(north["offline_seconds"], 60)
        self.assertEqual(north["unknown_seconds"], 0)
        self.assertEqual(north["observed_seconds"], 80)
        self.assertEqual(north["uncovered_seconds"], 2 * (DAY - 80) + 20)
        self.assertEqual(north["utilization"], 100)
        self.assertIsNone(north["live"])
        south = self.reports.trend(group="南区", now=T0 + 80)
        self.assertEqual(south["unknown_seconds"], 60)
        self.assertEqual(south["online_seconds"], 40)
        self.assertEqual(south["utilization"], 0)
        self.assertEqual(self.reports.trend(now=T0 + 80)["utilization"], 100 / 3)

    def test_rolling_buckets_split_fractional_intervals_and_ignore_future_samples(self):
        end = T0 + 3600.125
        self.reports.sample([device("1", "printing")], now=T0 - 9.875)
        self.reports.sample([device("1", "idle")], now=T0 + 10.125)
        self.reports.sample([device("1", "printing")], now=end + 1)

        result = self.reports.trend(now=end)
        self.assertEqual(result["points"][-2]["printing_seconds"], 10)
        self.assertEqual(result["points"][-1]["printing_seconds"], 10)
        self.assertEqual(result["points"][-1]["online_seconds"], 50)
        self.assertIsNone(result["live"])
        self.assertEqual(len(self.reports.trend("7d", now=end)["points"]), 7)
        self.assertEqual(len(self.reports.trend("30d", now=end)["points"]), 30)

    def test_empty_fleet_and_reused_sample_timestamp(self):
        empty = self.reports.trend(now=T0)
        self.assertIsNone(empty["utilization"])
        self.assertIsNone(empty["live"])
        self.assertEqual(empty["coverage"], 0)

        self.reports.sample([device("1", "printing")], now=T0)
        self.reports.sample([device("1", "idle", "南区")], now=T0)
        self.reports.sample([], now=T0 + 20)
        self.assertEqual(self.reports.trend(group="北区", now=T0 + 30)["expected_seconds"], 0)
        south = self.reports.trend(group="南区", now=T0 + 30)
        self.assertEqual(south["printing_seconds"], 0)
        self.assertEqual(south["online_seconds"], 20)
        self.assertEqual(south["utilization"], 0)
        self.assertIsNone(south["live"])

    def test_retention_keeps_only_boundary_predecessor_and_recent_samples(self):
        cutoff = T0 - 30 * DAY
        for at in (cutoff - DAY, cutoff - 20, T0):
            self.reports.sample([device("1", "printing")], now=at)
        self.reports.sample([device("2", "idle")], now=cutoff - DAY * 2)

        with closing(sqlite3.connect(self.reports.path)) as database:
            expected = [(cutoff - 20,), (T0,)]
            self.assertEqual(
                database.execute("SELECT sampled_at FROM snapshots ORDER BY sampled_at").fetchall(), expected
            )
            self.assertEqual(
                database.execute("SELECT sampled_at FROM snapshot_groups ORDER BY sampled_at").fetchall(),
                expected,
            )
        result = self.reports.trend("30d", now=T0)
        self.assertEqual(result["points"][0]["printing_seconds"], 20)
        self.assertEqual(result["printing_seconds"], 20)
        self.assertEqual(result["live"], 100)

    def test_jobs_incremental_updates_and_combined_filters(self):
        self.reports.record(
            {
                "id": "job-1",
                "device": "a1-1",
                "name": "打印机甲",
                "group": "北区",
                "model": "A1",
                "serial": "SN0001",
                "job": "试件 Housing",
                "state": "printing",
                "start": T0,
                "material": ["PLA", "PETG", "TPU"],
                "grams": {"PLA": 23.5, "PETG": 4, "TPU": 0.5},
                "bed_leveling": True,
                "flow_cali": False,
            }
        )
        self.reports.record({"id": "job-1", "state": "failed", "end": T0 + 70, "error": "喷嘴堵塞"})
        self.reports.record({"id": "job-1", "cleared": T0 + 120})
        self.reports.record(
            {
                "id": "job-2",
                "device": "a1-2",
                "group": "北区",
                "model": "A1 mini",
                "job": "其他 Housing",
                "state": "finished",
                "start": T0 + 1,
                "material": "PLA",
            }
        )
        self.assertEqual([job["id"] for job in self.reports.search(job="housing")], ["job-2", "job-1"])
        rows = self.reports.search(
            after=T0,
            before=T0 + 1,
            device="a1-1",
            group="北区",
            job="试件 housing",
            state="failed",
            model="A1",
            material=("pla", " PETG "),
        )
        self.assertEqual(len(rows), 1)
        job = rows[0]
        self.assertEqual(job["serial"], "SN0001")
        self.assertEqual(job["start"], T0)
        self.assertEqual(job["end"], T0 + 70)
        self.assertEqual(job["cleared"], T0 + 120)
        self.assertEqual(job["material"], ["PLA", "PETG", "TPU"])
        self.assertEqual(job["grams"], {"PLA": 23.5, "PETG": 4, "TPU": 0.5})
        self.assertIs(job["bed_leveling"], True)
        self.assertIs(job["flow_cali"], False)
        self.assertEqual(job["error"], "喷嘴堵塞")
        self.assertEqual(self.reports.search(material=["PLA", "ABS"]), [])
        self.reports.record({"id": "job-1", "error": None})
        self.assertIsNone(Reports(self.root).search(device="a1-1")[0]["error"])

    def test_excel_csv_with_bom_filters_and_formula_escaping(self):
        self.reports.record(
            {
                "id": "=J1",
                "device": "打印机一号",
                "name": "\ufeff  @name",
                "job": '  ="A,B"',
                "state": "failed",
                "error": "\t+危害\r\n结尾",
                "serial": "-001",
                "group": "＋备件",
                "model": "A1",
                "material": ["PLA", "PETG"],
                "grams": 14.5,
            }
        )
        self.reports.record({"id": "J2", "state": "finished"})
        output = self.root / "测试流水.csv"
        self.assertEqual(self.reports.export(output, state="failed"), 1)
        self.assertTrue(output.read_bytes().startswith(BOM_UTF8))
        with output.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "'=J1")
        self.assertEqual(rows[0]["device"], "打印机一号")
        self.assertEqual(rows[0]["name"], "'\ufeff  @name")
        self.assertEqual(rows[0]["job"], '\'  ="A,B"')
        self.assertEqual(rows[0]["error"], "'\t+危害\r\n结尾")
        self.assertEqual(rows[0]["serial"], "'-001")
        self.assertEqual(rows[0]["group"], "'＋备件")
        self.assertEqual(rows[0]["grams"], "14.5")
        self.assertEqual(self.reports.search(state="failed")[0]["id"], "=J1")
        self.assertEqual(self.reports.export(output, state="unknown"), 0)
        with output.open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(list(csv.DictReader(stream)), [])
        with self.assertRaises(ValueError):
            self.reports.export(self.reports.path)

    def test_concurrent_patches_preserve_unrelated_columns(self):
        updates = {
            "job": "订单 A",
            "name": "打印机甲",
            "group": "北区",
            "start": T0,
            "state": "printing",
            "grams": 10.5,
            "material": "PLA",
            "flow_cali": True,
        }

        def write_and_read(item):
            key, value = item
            self.reports.record({"id": "parallel", key: value})
            self.reports.sample([device("1", "printing")], now=T0)
            return self.reports.trend(now=T0 + 1)["live"]

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(list(executor.map(write_and_read, updates.items())), [100] * len(updates))
        (job,) = self.reports.search()
        self.assertEqual({name: job[name] for name in updates}, updates)

    def test_invalid_input_does_not_overwrite_existing_data(self):
        self.reports.sample([device("1", "printing")], now=T0)
        with self.assertRaises(ValueError):
            self.reports.sample([device("1", "idle"), device("1", "idle")], now=T0)
        self.assertEqual(self.reports.trend(now=T0)["live"], 100)
        with self.assertRaises(ValueError):
            self.reports.trend("5d", now=T0)
        with self.assertRaises(ValueError):
            self.reports.sample([], now=float("nan"))
        self.reports.record({"id": "job-1", "state": "finished"})
        with self.assertRaises(ValueError):
            self.reports.record({"id": "job-1", "state": "idle", "start": float("inf")})
        self.assertEqual(self.reports.search()[0]["state"], "finished")


if __name__ == "__main__":
    unittest.main()

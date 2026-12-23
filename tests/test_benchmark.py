"""Offline benchmark reporting and CLI regression tests; no hardware or API keys."""
import contextlib
import csv
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from fixpoint import benchmark as bench


def row(status="valid", error=0.0, elapsed=1.0, corrections=0):
    data = dict.fromkeys(bench.DETAIL_FIELDS)
    data.update(seed=7, firmware="fine", target_size_px=24.0, target_index=1,
                status=status, error_px=error, elapsed_s=elapsed, corrections=corrections)
    return data


class ReportTests(unittest.TestCase):
    def test_predictions_and_missing_detections_are_not_successes_or_zero_errors(self):
        rows = [row(), row("valid", 4.0, 3.0, 2),
                row("predicted", None, 8.0, 4), row("lost", None, 10.0, 6)]
        report = bench.summarize(rows)
        self.assertEqual(report["valid_rate"], 0.5)
        self.assertEqual(report["predicted"], 1)
        self.assertEqual(report["lost"], 1)
        self.assertEqual(report["valid_median_s"], 2.0)
        self.assertEqual(report["valid_p95_s"], 3.0)
        self.assertEqual(report["observed_error_count"], 2)
        self.assertEqual(report["observed_mean_error_px"], 2.0)
        self.assertEqual(report["mean_corrections"], 3.0)

    def test_no_success_and_calibration_failure_have_missing_metrics(self):
        report = bench.summarize([row("calibration_failed", None, None, None)])
        self.assertEqual(report["calibration_failed"], 1)
        self.assertEqual(report["valid_rate"], 0)
        for key in ("valid_median_s", "valid_p95_s", "observed_mean_error_px", "mean_corrections"):
            self.assertIsNone(report[key])

    def test_nearest_rank_p95(self):
        report = bench.summarize([row(elapsed=float(i)) for i in range(1, 21)])
        self.assertEqual(report["valid_p95_s"], 19.0)

    def test_empty_report_rejected(self):
        with self.assertRaises(ValueError):
            bench.summarize([])


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.world = SimpleNamespace(size=(640, 480), reflectance=np.ones((480, 640)),
                                     background=np.zeros((480, 640, 3)))
        self.world.reflectance[100:200, 200:300] = 0
        self.world.background[300:400, 400:500] = 255

    def test_seeded_boxes_have_correct_size_and_avoid_holes_and_glare(self):
        boxes = bench.sample_targets(self.world, 30, 24, 7)
        self.assertEqual(boxes, bench.sample_targets(self.world, 30, 24, 7))
        self.assertNotEqual(boxes, bench.sample_targets(self.world, 30, 24, 8))
        for x1, y1, x2, y2 in boxes:
            self.assertAlmostEqual(x2 - x1, 24)
            self.assertAlmostEqual(y2 - y1, 24)
            self.assertTrue(0 <= x1 < x2 <= 640 and 0 <= y1 < y2 <= 480)
            self.assertFalse(x1 < 300 and x2 > 200 and y1 < 200 and y2 > 100)
            self.assertFalse(x1 < 500 and x2 > 400 and y1 < 400 and y2 > 300)

    def test_empty_scene_fails_instead_of_hanging(self):
        self.world.reflectance[:] = 0
        with self.assertRaisesRegex(ValueError, "could not sample"):
            bench.sample_targets(self.world, 1, 24, 7)

    def test_invalid_dimensions_rejected(self):
        for size in (0, -1, float("nan"), 201):
            with self.assertRaises(ValueError):
                bench.sample_targets(self.world, 1, size, 7)


class CommandTests(unittest.TestCase):
    def run_cli(self, args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return bench.main(args)

    def test_csv_preserves_missing_values_and_expands_cases(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "results"
            def fake_run(seed, mode, size, count, noise, latency):
                result = row("predicted", None)
                result.update(seed=seed, firmware=mode, target_size_px=size,
                              message='No detection, "predicted" only')
                return [result]
            with patch.object(bench, "run_case", side_effect=fake_run) as run:
                code = self.run_cli(["--output", str(output), "--seeds", "1", "2", "1",
                                     "--sizes", "12", "24", "--firmware", "both", "--targets", "1"])
            self.assertEqual(code, 0)
            self.assertEqual(run.call_count, 8)
            with (output / "targets.csv").open(newline="", encoding="utf-8") as stream:
                details = list(csv.DictReader(stream))
            with (output / "summary.csv").open(newline="", encoding="utf-8") as stream:
                summaries = list(csv.DictReader(stream))
            self.assertEqual(len(details), 8)
            self.assertEqual(len(summaries), 8)
            self.assertEqual(details[0]["error_px"], "")
            self.assertEqual(details[0]["message"], 'No detection, "predicted" only')
            self.assertEqual(summaries[0]["valid_rate"], "0.0")

    def test_existing_results_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(bench, "run_case") as run:
                self.assertEqual(self.run_cli(["--output", temp]), 2)
                run.assert_not_called()

    def test_calibration_failure_returns_nonzero_and_is_exported(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "results"
            with patch.object(bench, "run_case", return_value=[row("calibration_failed", None, None, None)]):
                self.assertEqual(self.run_cli(["--output", str(output)]), 1)
            self.assertIn("calibration_failed", (output / "targets.csv").read_text())

    def test_completed_cases_survive_later_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "results"
            with patch.object(bench, "run_case", side_effect=[[row()], RuntimeError("test failure")]):
                self.assertEqual(self.run_cli(["--output", str(output), "--seeds", "1", "2"]), 1)
            with (output / "summary.csv").open(newline="") as stream:
                self.assertEqual(len(list(csv.DictReader(stream))), 1)

    def test_invalid_arguments_fail_before_running(self):
        for option, value in (("--targets", "0"), ("--seeds", "-1"), ("--noise", "nan"),
                              ("--latency", "inf"), ("--sizes", "0"), ("--sizes", "201")):
            with self.subTest(option=option, value=value), patch.object(bench, "run_case") as run:
                with self.assertRaises(SystemExit):
                    self.run_cli([option, value])
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

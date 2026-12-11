from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import snapshot_summary


class SnapshotSummaryTests(unittest.TestCase):
    def test_after_phase_includes_last_full_second_only(self):
        data = {
            "configuration": {"test_time": 4},
            "ALL STATS": {"Totals": {
                "Count": 100, "Max Latency": 10,
                "Percentile Latencies": {"p99.00": 1, "p99.90": 2},
                "Time-Serie": {
                    "0": {"Count": 1, "Max Latency": 1},
                    "1": {"Count": 100, "Max Latency": 1},
                    "2": {"Count": 80, "Max Latency": 2},
                    "3": {"Count": 10, "Max Latency": 10},
                    "4": {"Count": 0, "Max Latency": 99},
                },
            }},
        }
        result = snapshot_summary.analyze(
            data, {"trigger_offset_s": 1.5, "complete_offset_s": 2.5},
        )
        self.assertEqual(result["after"]["seconds"], 1)
        self.assertEqual(result["after"]["min_1s_qps"], 10)
        self.assertEqual(result["after"]["max_latency_ms"], 10)

    def test_no_after_phase_when_snapshot_reaches_run_end(self):
        data = {
            "configuration": {"test_time": 4},
            "ALL STATS": {"Totals": {
                "Count": 1, "Max Latency": 1,
                "Percentile Latencies": {"p99.00": 1, "p99.90": 1},
                "Time-Serie": {"3": {"Count": 1, "Max Latency": 1}},
            }},
        }
        result = snapshot_summary.analyze(
            data, {"trigger_offset_s": 1, "complete_offset_s": 3.5},
        )
        self.assertEqual(result["during"]["seconds"], 1)
        self.assertEqual(result["after"]["seconds"], 0)


if __name__ == "__main__":
    unittest.main()

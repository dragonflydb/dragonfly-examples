import json
from pathlib import Path
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import ab_summary


class RemoteSummaryTests(unittest.TestCase):
    def test_only_result_files_are_summarized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / "mixed_reads" / "r0-vk"
            run.mkdir(parents=True)
            (run / "STATUS").write_text("COMPLETE")
            result = {
                "configuration": {"test_time": 10},
                "ALL STATS": {"Totals": {
                    "Count": 100, "Max Latency": 1,
                    "Percentile Latencies": {"p99.00": 0.1, "p99.90": 0.2},
                }},
            }
            for name in ("valkey_t16.json", "valkey_t16.writer.json", "valkey_t2.json"):
                (run / name).write_text(json.dumps(result))
            (run / "valkey_t16.commands.json").write_text('[["get"], ["set"]]')
            (run / "valkey_t16.other.json").write_text("[]")

            rows = list(ab_summary.runs(root))
            self.assertEqual(
                {(workload, workers, side, label) for workload, workers, side, label, _ in rows},
                {("mixed_reads", "t16", "GET", "vk"),
                 ("mixed_reads", "t16", "write", "vk"),
                 ("mixed_reads", "t2", "all", "vk")},
            )
            self.assertTrue(all(row[4]["qps"] == 10 for row in rows))


if __name__ == "__main__":
    unittest.main()

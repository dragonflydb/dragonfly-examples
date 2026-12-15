import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPORT = Path(__file__).resolve().parents[1] / "lib" / "report_compare.py"
CARD = Path(__file__).resolve().parents[1] / "card_report.py"
HAS_DEPS = (importlib.util.find_spec("plotly") and importlib.util.find_spec("matplotlib")
            and shutil.which("plot_memtier_latency.py"))


@unittest.skipUnless(HAS_DEPS, "requires report dependencies and the Dragonfly plotter on PATH")
class ReportCompareTests(unittest.TestCase):
    def test_synthetic_and_framework_reports(self):
        cases = [
            ("mixed", "SET:GET 1:10"),
            ("mset", "MSET"),
            ("txn", "MULTI/EXEC"),
            ("zset", "ZRANK"),
            ("bullmq", "BULLMQ"),
            ("asynq", "ASYNQ"),
            ("feast", "FEAST"),
        ]
        for kind, label in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                totals = {
                    "Count": 100, "Ops/sec": 10, "Average Latency": 0.1, "Max Latency": 0.3,
                    "Percentile Latencies": {"p50.00": 0.1, "p99.00": 0.2, "p99.90": 0.3},
                    "Time-Serie": {
                        str(i): {"Count": 10, "Average Latency": 0.1, "Max Latency": 0.3}
                        for i in range(6)
                    },
                }
                cfg = {"threads": 2, "clients": 4, "pipeline": 1, "test_time": 6}
                stats = {"Totals": totals, "Runtime": {"Total duration": 6000}}
                data = {"configuration": cfg, "ALL STATS": stats}
                if kind == "mixed":
                    cfg["ratio"] = "1:10"
                elif kind == "mset":
                    stats["Msets"] = totals
                elif kind == "txn":
                    stats["Transactions"] = totals
                elif kind == "zset":
                    cfg["zset"] = {"op": "zrank"}
                else:
                    data["framework_stats"] = {"framework": kind}
                    stats.pop("Runtime")
                    for bucket in totals["Time-Serie"].values():
                        bucket.pop("Average Latency")
                (out / "valkey_t2.json").write_text(json.dumps(data))
                result = subprocess.run(
                    [sys.executable, str(REPORT), str(out)], stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, env=dict(os.environ, MPLBACKEND="Agg"),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                report = (out / "report.html").read_text()
                self.assertIn(f"Workload: {label},", report)
                if kind == "asynq":
                    self.assertIn("handler invocations before acknowledgement", report)
                if kind in ("bullmq", "asynq", "feast"):
                    self.assertIn("Per-second latency data is unavailable.", report)
                    self.assertNotIn("<iframe", report)
                else:
                    self.assertIn("valkey_t2_latency.html", report)
                    self.assertTrue((out / "valkey_t2_latency.html").exists())

    def test_asynq_metric_semantics_in_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exp, out = root / "experiment", root / "card"
            for name in ("asynq_steady_q1", "asynq_bulk_drain"):
                run = exp / name / "r0-vk"
                run.mkdir(parents=True)
                (run / "STATUS").write_text("COMPLETE at 2026-01-01")
                data = {
                    "configuration": {"test_time": 10},
                    "ALL STATS": {"Totals": {
                        "Count": 100, "Max Latency": 1,
                        "Percentile Latencies": {"p50.00": 0.1, "p99.00": 0.2, "p99.90": 0.3},
                    }},
                    "framework_stats": {"framework": "asynq"},
                }
                (run / "valkey_t2.json").write_text(json.dumps(data))
            result = subprocess.run(
                [sys.executable, str(CARD), "--ref-workers", "2", str(out), f"Valkey={exp}:vk"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=dict(os.environ, MPLBACKEND="Agg"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("handler invocations before acknowledgement", (out / "card.html").read_text())
            metrics = json.loads((out / "card.json").read_text())["metric_semantics"]
            self.assertEqual(metrics["asynq_steady_q1"]["throughput"], "handler_invocations")
            self.assertEqual(metrics["asynq_steady_q1"]["latency"], "enqueue_to_handler_pickup")
            self.assertFalse(metrics["asynq_steady_q1"]["acknowledged_completions_observed"])
            self.assertIsNone(metrics["asynq_bulk_drain"]["latency"])

    def test_card_chart_labels_selectability_and_basic_plotly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "card"
            for slug, ops in (("vk", 100), ("df", 250)):
                run = root / f"exp-{slug}" / "get_2g_hit100" / f"r0-{slug}"
                run.mkdir(parents=True)
                (run / "STATUS").write_text("COMPLETE at 2026-01-01")
                data = {
                    "configuration": {"test_time": 10},
                    "ALL STATS": {"Totals": {
                        "Count": ops * 10, "Ops/sec": ops, "Max Latency": 1,
                        "Percentile Latencies": {"p50.00": 0.1, "p99.00": 0.2, "p99.90": 0.3},
                    }},
                }
                (run / "valkey_t2.json").write_text(json.dumps(data))
            result = subprocess.run(
                [sys.executable, str(CARD), "--ref-workers", "2", str(out),
                 f"Valkey={root / 'exp-vk'}:vk", f"Dragonfly={root / 'exp-df'}:df"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=dict(os.environ, MPLBACKEND="Agg"),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            card_html = (out / "card.html").read_text()
            self.assertIn("plotly-basic-4.1.1.min.js", card_html)
            self.assertNotIn("cdn.plot.ly/plotly-4.1.1.min.js", card_html)
            self.assertNotIn("Dragonfly vs Valkey", card_html)
            self.assertIn("<div class='chart-title'>Throughput Speedup by Theme vs. Valkey", card_html)
            self.assertIn("user-select: text !important", card_html)


if __name__ == "__main__":
    unittest.main()

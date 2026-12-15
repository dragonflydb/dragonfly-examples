import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

BENCH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BENCH / "lib"))
import diagnostics  # noqa: E402


class SocketTests(unittest.TestCase):
    def test_socket_observations_are_in_microseconds_without_endpoints(self):
        row = diagnostics.parse_ss(
            "private-peer cubic rtt:0.132/0.015 minrtt:0.101 retrans:0/3\n"
            "cubic rtt:1.5/0.2 rcv_rtt:2.5\n"
            "cubic rcv_rtt:2.5\n"
        )
        self.assertEqual(row, {"rtt_us": [132, 1500], "rttvar_us": [15, 200],
                               "min_rtt_us": [101], "retrans": 3})
        self.assertIsNone(diagnostics.parse_ss("")["retrans"])


@unittest.skipUnless(importlib.util.find_spec("plotly"), "requires plotly")
class DiagnosticsReportTests(unittest.TestCase):
    def test_card_compares_hosts_and_latency_without_exporting_private_fields(self):
        sys.path.insert(0, str(BENCH))
        import card_report as card

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            specs = []
            for label, rtt in (("a", 50), ("b", 130)):
                exp = root / label
                specs.append(f"{label}={exp}:test")
                run = exp / "mixed_hot/r0-test"
                diag = run / "diagnostics"
                diag.mkdir(parents=True)
                (run / "STATUS").write_text("COMPLETE")
                (run / "valkey_t2.json").write_text(json.dumps({
                    "configuration": {"test_time": 10},
                    "ALL STATS": {"Totals": {"Count": 100, "Percentile Latencies": {}}},
                }))
                (run / "commands.txt").write_text(
                    f"memtier -t 2 -c 4 --pipeline {5 if label == 'a' else 10} "
                    "--json-out-file valkey_t2.json\n")
                for side in ("client", "server"):
                    (diag / f"{side}.json").write_text(json.dumps({
                        "boot_hash": f"private-boot-{label}", "kernel": f"private-kernel-{label}",
                        "driver": {"driver": "private-driver"},
                    }))
                for phase in ("before", "after"):
                    (diag / f"valkey_t2.{phase}.json").write_text(json.dumps({
                        "tcp_us": [rtt, rtt, rtt + 20], "ping_us": [rtt + 30],
                        "hostname": "private-host",
                    }))
                if label == "a":
                    (diag / "valkey_t2.loaded.jsonl").write_text(
                        '{"rtt_us":[120,140],"retrans":2}\n{"rtt_us":[160],"retrans":3}\n')
            out = root / "card"
            card.main([str(out), *specs])
            html = (out / "card.html").read_text()
            raw = (out / "card.json").read_text()
            self.assertNotIn("private-", html + raw)
            for warning in ("Server boot", "Client kernel", "Idle TCP RTT",
                            "Load or CPU pinning", "probes are unavailable"):
                self.assertIn(warning, html)
                self.assertIn(warning, raw)
            a, b = json.loads(raw)["diagnostics"]["measurements"]
            self.assertEqual(a["srtt_us"], {"count": 3, "min": 120, "p50": 140, "p95": 160})
            self.assertEqual(a["peak_retrans"], 3)
            self.assertIsNone(b["srtt_us"])
            self.assertIsNone(b["peak_retrans"])
            self.assertEqual(b["before_tcp_us"]["p50"], 130)

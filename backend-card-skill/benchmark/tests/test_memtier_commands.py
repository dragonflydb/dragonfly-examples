import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


LIB = Path(__file__).resolve().parents[1] / "lib" / "common.sh"


def command(workload, invocation, overrides=""):
    script = f"""
set -euo pipefail
source "$1"
load_workload "$2"
MEMTIER_BIN=/selected/memtier
{overrides}
{invocation}
printf '%s\\0' "${{MEMTIER_CMD[@]}}"
"""
    env = dict(os.environ, MIMALLOC_VERBOSE="0", MIMALLOC_SHOW_STATS="0")
    result = subprocess.run(
        ["bash", "-c", script, "bash", str(LIB), workload],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    return result.stdout.decode().rstrip("\0").split("\0")


def option(args, name):
    return args[args.index(name) + 1]


class MemtierCommandTests(unittest.TestCase):
    def test_local_runner_rejects_snapshots_before_any_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(
                os.environ, BENCH_ROOT=str(root / "bench"), BENCH_ATTACHED_OK="1",
                MIN_FREE_GB="0", MEMTIER_BIN="/missing/memtier",
            )
            runner = LIB.parent.parent / "local_ab.sh"
            for name in (
                "snapshot_reads_2g", "snapshot_writes_2g", "snapshot_mixed_2g",
                "snapshot_reads_4g", "snapshot_writes_4g", "snapshot_mixed_4g",
            ):
                with self.subTest(workload=name):
                    result = subprocess.run(
                        ["bash", str(runner), "sample", "1", "2", f"mixed_balanced {name}",
                         "test=/missing/server"],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"Snapshot workload {name} is not supported", result.stderr)
                    self.assertIn("remote ab.sh", result.stderr)
                    self.assertFalse((root / "bench").exists())

    def test_mget_and_custom_command(self):
        args = command(
            "mget32_2g_hit50",
            'memtier_command host 6382 1,2 2 3 10 5 /result.json main',
        )
        self.assertEqual(args[:4], ["taskset", "-c", "1,2", "/selected/memtier"])
        self.assertEqual(option(args, "--command"), "MGET" + " __key__" * 32)
        self.assertEqual(option(args, "--command-key-pattern"), "R")
        self.assertEqual(option(args, "--key-maximum"), "31999999")
        self.assertEqual(option(args, "--pipeline"), "10")

    def test_split_zipf_and_rate_limits(self):
        invocation = (
            'memtier_command host 6382 "" 2 3 10 5 /result.json writer 101'
        )
        args = command("split_zipf", invocation)
        self.assertEqual(option(args, "--ratio"), "1:0")
        self.assertEqual(option(args, "--key-pattern"), "Z:Z")
        self.assertEqual(option(args, "--key-zipf-exp"), "0.99")
        self.assertEqual(option(args, "--rate-limiting"), "17")
        args = command("split_zipf", invocation.replace("writer 101", "main"))
        self.assertEqual(option(args, "--ratio"), "0:1")
        self.assertNotIn("--rate-limiting", args)

    def test_environment_overrides_apply_to_measurement(self):
        args = command(
            "mixed_balanced",
            'memtier_command host 6382 "" 2 3 4 5 /result.json main',
            "RATIO=1:9; KEY_MAXIMUM=7; DATA_SIZE=32; MEMTIER_EXTRA='--random-data'",
        )
        self.assertEqual(args[0], "/selected/memtier")
        self.assertEqual(option(args, "--ratio"), "1:9")
        self.assertEqual(option(args, "--key-maximum"), "7")
        self.assertEqual(option(args, "-d"), "32")
        self.assertIn("--random-data", args)

    def test_prefill_uses_selected_binary_and_prefill_range(self):
        args = command(
            "get_2g_hit50", 'memtier_prefill_command host 6382 3',
            "PREFILL_THREADS=4; PREFILL_CONNECTIONS=2; PREFILL_PIPELINE=12",
        )
        self.assertEqual(args[:4], ["taskset", "-c", "3", "/selected/memtier"])
        self.assertEqual(option(args[3:], "-t"), "4")
        self.assertEqual(option(args[3:], "-c"), "2")
        self.assertEqual(option(args, "--pipeline"), "12")
        self.assertEqual(option(args, "--key-maximum"), "15999999")
        self.assertEqual(option(args, "--requests"), "allkeys")
        self.assertEqual(option(args, "--ratio"), "1:0")

    def test_custom_prefill_command_is_preserved(self):
        args = command("hmget65_750k", 'memtier_prefill_command host 6382 ""')
        self.assertTrue(option(args, "--command").startswith("HSET __key__ "))
        self.assertEqual(option(args, "--command-key-pattern"), "P")
        self.assertEqual(option(args, "--pipeline"), "32")
        self.assertNotIn("--ratio", args)

    def test_runners_use_selected_memtier_for_prefill_and_measurement(self):
        with tempfile.TemporaryDirectory(prefix=".backend-card-test-", dir=Path.home()) as tmp:
            root = Path(tmp)
            tools = root / "tools"
            tools.mkdir()

            def executable(name, contents):
                path = tools / name
                path.write_text(contents)
                path.chmod(0o755)
                return path

            executable("taskset", '#!/bin/sh\nshift 2\nexec "$@"\n')
            executable(
                "redis-cli",
                """#!/bin/sh
case "$*" in
  *--json*) echo '[["COMMAND"],["DBSIZE"],["FLUSHALL"],["GET"],["INFO"],["PING"],["SET"]]' ;;
  *ping*) echo PONG ;;
  *dbsize*) echo 1000000 ;;
esac
""",
            )
            executable("ssh", "#!/bin/sh\nexit 0\n")
            executable("pidstat", "#!/bin/sh\nexit 0\n")
            executable("curl", "#!/bin/sh\nexit 0\n")
            server = executable("server", "#!/bin/sh\nexec sleep 30\n")
            memtier = executable("selected-memtier", """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["TRACE"], "a") as f:
    f.write(json.dumps(args) + "\\n")
if "--version" in args:
    print("memtier_benchmark 2.5.0")
elif "--help" in args:
    print("--key-zipf-exp")
elif "--json-out-file" in args:
    path = args[args.index("--json-out-file") + 1]
    with open(path, "w") as f:
        json.dump({"configuration": {"test_time": 1}, "ALL STATS": {"Totals": {
            "Count": 1, "Max Latency": 1,
            "Percentile Latencies": {"p99.00": 1, "p99.90": 1}}}}, f)
""")
            env = dict(
                os.environ, PATH=f"{tools}:{os.environ['PATH']}", BENCH_ROOT=str(root / "bench"),
                BENCH_ATTACHED_OK="1", MIN_FREE_GB="0", MEMTIER_BIN=str(memtier),
                SERVER_CPUS="0", CLIENT_CPUS="1", CLIENT_THREADS="1", CLIENT_CONNECTIONS="1",
                TEST_TIME="1", TRACE=str(root / "trace"), MIMALLOC_VERBOSE="0",
                MIMALLOC_SHOW_STATS="0",
            )
            runner = LIB.parent.parent / "local_ab.sh"
            subprocess.run(
                ["bash", str(runner), "sample", "1", "2", "mixed_hot", f"test={server}"],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            calls = [json.loads(line) for line in (root / "trace").read_text().splitlines()]
            prefill = next(args for args in calls if "--requests" in args)
            measurement = next(args for args in calls if "--json-out-file" in args)
            self.assertEqual(option(prefill, "--key-maximum"), "999999")
            self.assertEqual(option(measurement, "--key-maximum"), "999")
            manifest = (root / "bench/experiments/sample/manifest.txt").read_text()
            self.assertIn("memtier_benchmark 2.5.0", manifest)

            (root / "trace").write_text("")
            env.update(BENCH_HOST="benchmark.invalid", CAPTURE_MEMORY="0")
            remote_out = root / "bench" / "remote"
            script = """
set -euo pipefail
source "$1"
load_workload mixed_hot
bash "$2" -S valkey -T 2 -t 1 -v /fake/server -o "$3"
"""
            subprocess.run(
                ["bash", "-c", script, "bash", str(LIB), str(LIB.parent / "runner.sh"),
                 str(remote_out)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            calls = [json.loads(line) for line in (root / "trace").read_text().splitlines()]
            prefill = next(args for args in calls if "--requests" in args)
            measurement = next(args for args in calls if "--json-out-file" in args)
            self.assertEqual(option(prefill, "--key-maximum"), "999999")
            self.assertEqual(option(measurement, "--key-maximum"), "999")
            self.assertTrue((remote_out / "STATUS").read_text().startswith("COMPLETE"))


class MemtierVersionTests(unittest.TestCase):
    def test_version_gate_and_zipf_capability(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "memtier"
            binary.write_text(
                '#!/bin/sh\ncase "$1" in --version) echo "$FAKE_VERSION";; '
                '--help) echo "$FAKE_HELP";; esac\n'
            )
            binary.chmod(0o755)
            script = 'set -euo pipefail; source "$1"; require_memtier_binary "$2" "$3"'
            cases = [
                ("memtier_benchmark 1.4.0", "0", False),
                ("memtier_benchmark 2.4.99", "0", False),
                ("memtier_benchmark 2.5.0-rc.1", "0", False),
                ("memtier_benchmark 2.5.0", "0", True),
                ("memtier_benchmark 2.5.0+build", "0", True),
                ("memtier_benchmark 2.5.1-rc.1", "0", True),
                ("memtier_benchmark v3.0.0", "1", True),
                ("memtier_benchmark v=2.5.0", "0", True),
                ("memtier_benchmark unknown", "0", False),
            ]
            for version, zipf, expected in cases:
                with self.subTest(version=version, zipf=zipf):
                    env = dict(os.environ, FAKE_VERSION=version, FAKE_HELP="--key-zipf-exp")
                    result = subprocess.run(
                        ["bash", "-c", script, "bash", str(LIB), str(binary), zipf],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                    )
                    self.assertEqual(result.returncode == 0, expected, result.stderr.decode())
            env = dict(os.environ, FAKE_VERSION="memtier_benchmark 2.5.0", FAKE_HELP="")
            result = subprocess.run(
                ["bash", "-c", script, "bash", str(LIB), str(binary), "1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"--key-zipf-exp", result.stderr)

    def test_fixed_load_workloads_do_not_require_memtier(self):
        script = (
            'set -euo pipefail; source "$1"; '
            'require_memtier_capabilities /missing/memtier txn_1k10 zset_256x100k_zrank'
        )
        result = subprocess.run(
            ["bash", "-c", script, "bash", str(LIB)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_entry_points_reject_old_memtier_before_starting_servers(self):
        with tempfile.TemporaryDirectory(prefix=".backend-card-test-", dir=Path.home()) as tmp:
            root = Path(tmp)
            tools = root / "tools"
            tools.mkdir()
            binary = tools / "memtier"
            binary.write_text('#!/bin/sh\necho "memtier_benchmark 2.4.99"\n')
            binary.chmod(0o755)
            ssh = tools / "ssh"
            ssh.write_text('#!/bin/sh\necho invoked > "$SSH_MARKER"\nexit 1\n')
            ssh.chmod(0o755)
            env = dict(
                os.environ, PATH=f"{tools}:{os.environ['PATH']}", BENCH_ROOT=str(root / "bench"),
                BENCH_HOST="benchmark.invalid", BENCH_ATTACHED_OK="1", MIN_FREE_GB="0",
                MEMTIER_BIN=str(binary), VARIANTS="test=/fake/server", SSH_MARKER=str(root / "ssh"),
                BENCH_DRIVER="memtier", WORKLOAD="mixed_balanced", MIMALLOC_VERBOSE="0",
                MIMALLOC_SHOW_STATS="0",
            )
            bench = LIB.parent.parent
            commands = [
                ["bash", str(bench / "local_ab.sh"), "test", "1", "2", "mixed_balanced",
                 "test=/fake/server"],
                ["bash", str(bench / "ab.sh"), "test", "mixed_balanced"],
                ["bash", str(bench / "slo_sweep.sh"), "test", "mixed_balanced"],
                ["bash", str(LIB.parent / "runner.sh"), "-S", "valkey", "-T", "2",
                 "-v", "/fake/server", "-o", str(root / "bench" / "remote")],
            ]
            for args in commands:
                with self.subTest(script=args[1]):
                    result = subprocess.run(
                        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b"memtier >= 2.5.0", result.stderr)
                    self.assertFalse((root / "ssh").exists())
            env["BENCH_DRIVER"] = "unknown"
            result = subprocess.run(
                commands[-1], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            self.assertNotIn(b"memtier >=", result.stderr)
            self.assertIn(b"Unsupported benchmark driver", result.stderr)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root / "ssh").exists())


if __name__ == "__main__":
    unittest.main()

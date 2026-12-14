#!/usr/bin/env python3
"""Summarize before/during/after snapshot impact from memtier JSON + BGSAVE timing.

Usage: snapshot_summary.py MEMTIER_JSON SNAPSHOT_META_JSON OUT_JSON [--memory-json PATH]

Partitions memtier's per-second Time-Serie into before, during, and after the BGSAVE window
(skipping second 0 connection setup) and reports QPS drop, p99/max spikes, snapshot duration,
and CoW RSS amplification when memory/<tag>.json is provided.
"""
import argparse
import json
import math
import statistics as st
import sys
from pathlib import Path


def _phase_stats(series, sec_range):
    rows = [series[str(s)] for s in sec_range if str(s) in series]
    if not rows:
        return {
            "seconds": 0, "avg_qps": None, "min_1s_qps": None,
            "avg_p99_ms": None, "max_p99_ms": None, "max_latency_ms": None,
        }
    counts = [r["Count"] for r in rows]
    maxes = [r.get("Max Latency", 0.0) for r in rows]
    p99s = [
        r["Percentile Latencies"]["p99.00"]
        for r in rows
        if isinstance(r.get("Percentile Latencies"), dict)
        and "p99.00" in r["Percentile Latencies"]
    ]
    return {
        "seconds": len(rows),
        "avg_qps": round(st.mean(counts), 1),
        "min_1s_qps": min(counts),
        "avg_p99_ms": round(st.mean(p99s), 3) if p99s else None,
        "max_p99_ms": round(max(p99s), 3) if p99s else None,
        "max_latency_ms": round(max(maxes), 3),
    }


def analyze(memtier_data, snap_meta, memory_data=None):
    totals = memtier_data["ALL STATS"]["Totals"]
    series = totals.get("Time-Serie") or {}
    duration = int(memtier_data["configuration"]["test_time"])

    trig = float(snap_meta["trigger_offset_s"])
    comp = snap_meta.get("complete_offset_s")
    start_s = max(1, int(math.floor(trig)))
    if comp is not None:
        end_s = min(duration - 1, int(math.ceil(comp)) - 1)
    else:
        end_s = duration - 1
    end_s = max(start_s, end_s)

    before = _phase_stats(series, range(1, start_s))
    during = _phase_stats(series, range(start_s, end_s + 1))
    after = _phase_stats(series, range(end_s + 1, duration))

    qps_drop_pct = None
    if before["avg_qps"] and during["avg_qps"] is not None:
        qps_drop_pct = round((during["avg_qps"] / before["avg_qps"] - 1.0) * 100.0, 2)

    mem_impact = {}
    if memory_data:
        msum = memory_data.get("summary") or {}
        pre_rss = msum.get("prefilled_rss_bytes")
        peak_rss = msum.get("peak_rss_bytes")
        cow_bytes = snap_meta.get("rdb_last_cow_size")
        # peak_rss_bytes tracks the parent server's VmHWM only (not a forked child's RSS);
        # rdb_last_cow_bytes reports the kernel-measured copy-on-write overhead when available.
        mem_impact = {
            "prefilled_rss_bytes": pre_rss,
            "parent_peak_rss_bytes": peak_rss,
            "rdb_last_cow_bytes": cow_bytes,
            "parent_rss_growth_ratio": (
                round(peak_rss / pre_rss, 3) if pre_rss and peak_rss else None
            ),
            "cow_overhead_ratio": (
                round(cow_bytes / pre_rss, 3) if pre_rss and cow_bytes else None
            ),
        }

    return {
        "snapshot": {
            "trigger_offset_s": trig,
            "complete_offset_s": comp,
            "duration_s": snap_meta.get("duration_s"),
            "completed": snap_meta.get("completed", False),
            "status": snap_meta.get("status"),
            "rdb_last_cow_size": snap_meta.get("rdb_last_cow_size"),
        },
        "overall": {
            "qps": round(totals["Count"] / max(1, duration), 1),
            "p99_ms": totals["Percentile Latencies"]["p99.00"],
            "p999_ms": totals["Percentile Latencies"]["p99.90"],
            "max_ms": totals["Max Latency"],
        },
        "before": before,
        "during": during,
        "after": after,
        "qps_change_during_pct": qps_drop_pct,
        "memory": mem_impact,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("memtier_json")
    parser.add_argument("snapshot_meta_json")
    parser.add_argument("out_json")
    parser.add_argument("--memory-json", default="")
    args = parser.parse_args(argv)

    memtier_data = json.loads(Path(args.memtier_json).read_text())
    snap_meta = json.loads(Path(args.snapshot_meta_json).read_text())
    memory_data = (
        json.loads(Path(args.memory_json).read_text())
        if args.memory_json and Path(args.memory_json).exists()
        else None
    )
    out = analyze(memtier_data, snap_meta, memory_data)
    dst = Path(args.out_json)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    sys.exit(main())

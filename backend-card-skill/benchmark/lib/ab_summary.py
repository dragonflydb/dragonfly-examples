#!/usr/bin/env python3
"""Summarizes interleaved A/B experiments from local_ab.sh or ab.sh.

Usage: ab_summary.py EXPERIMENT_DIR BASE_LABEL   medians per (workload, workers, side, label)
       ab_summary.py --one RUN_DIR               one local run (progress lines)
Throughput is Count / configured seconds. For each label: median cmd/s, change against BASE
and the [min-max] range over rounds, median p99 and p99.9, and the largest max. FLAGGED lines
need attention: a throughput median outside +-5%, p99.9 up >15% (+0.2 ms) or max up >50% (+1 ms).
Local invocation-to-invocation noise was about +-4%; compare labels within one experiment.
"""
import collections
import json
import re
import statistics as st
import sys
from pathlib import Path


def stats(path):
    data = json.loads(path.read_text())
    t = data["ALL STATS"]["Totals"]
    pl = t["Percentile Latencies"]
    threads = data["ALL STATS"].get("CPU", {}).get("Per Thread", {}).values()
    cpu = max((x["cores_used"] for x in threads), default=0)
    return dict(qps=t["Count"] / data["configuration"]["test_time"], p99=pl["p99.00"],
                p999=pl["p99.90"], max=t["Max Latency"], client_thread_cpu=cpu)


def runs(root):
    """Yields (workload, workers, side, label, stats)."""
    for path in root.glob("r*/*/t*/*/DONE"):  # local_ab.sh
        run = path.parent
        wl, workers, label = run.parent.parent.name, run.parent.name, run.name
        for name, side in (("memtier.json", "all"), ("memtier-get.json", "GET"),
                           ("memtier-set.json", "write")):
            if (run / name).exists():
                yield wl, workers, side, label, stats(run / name)
    for path in root.glob("*/r*-*/*_t*.json"):  # ab.sh
        match = re.fullmatch(r"(.+_t([0-9]+))(\.writer)?\.json", path.name)
        if not match:
            continue
        stem, workers, writer = match.groups()
        if not (path.parent / "STATUS").read_text().startswith("COMPLETE"):
            continue
        side = "write" if writer else "all"
        if side == "all" and path.with_name(stem + ".writer.json").exists():
            side = "GET"
        label = path.parent.name.split("-", 1)[1]
        yield path.parent.parent.name, "t" + workers, side, label, stats(path)


def _opt_med(xs, key):
    vals = [x[key] for x in xs if x[key] is not None]
    return st.median(vals) if vals else None


def _opt_max(xs, key):
    vals = [x[key] for x in xs if x[key] is not None]
    return max(vals) if vals else None


def _fmt_lat(val, fmt):
    return format(val, fmt) if val is not None else f"{'N/A':>{fmt.split('.')[0]}}"


def summary(root, base):
    d = collections.defaultdict(list)
    for wl, workers, side, label, s in runs(root):
        d[wl, workers, side, label].append(s)
    labels = sorted({k[3] for k in d}, key=lambda x: (x != base, x))
    if base not in labels:
        raise SystemExit(f"no runs for base label {base}; labels: {labels}")
    flagged = []
    for wl, workers, side in sorted({k[:3] for k in d}, key=lambda k: (k[0], int(k[1][1:]), k[2])):
        b = d.get((wl, workers, side, base))
        bq = st.median(x["qps"] for x in b) if b else None
        print(f"{wl} {workers} {side}")
        for label in labels:
            xs = d.get((wl, workers, side, label))
            if not xs:
                continue
            q = st.median(x["qps"] for x in xs)
            p99, p999 = _opt_med(xs, "p99"), _opt_med(xs, "p999")
            mx = _opt_max(xs, "max")
            rel = f"{(q / bq - 1) * 100:+6.1f}%" if bq and label != base else " " * 7
            line = (f"  {label:14} n={len(xs)} {q:>12,.0f} {rel} [{min(x['qps'] for x in xs):,.0f}"
                    f"-{max(x['qps'] for x in xs):,.0f}]  p99 {_fmt_lat(p99, '7.3f')}  "
                    f"p99.9 {_fmt_lat(p999, '7.3f')}  max {_fmt_lat(mx, '8.2f')}")
            print(line)
            if b and label != base:
                bp999 = _opt_med(b, "p999")
                bmax = _opt_max(b, "max")
                lat_flag = (
                    (p999 is not None and bp999 is not None and p999 > bp999 * 1.15 + 0.2)
                    or (mx is not None and bmax is not None and mx > bmax * 1.5 + 1)
                )
                if abs(q / bq - 1) > 0.05 or lat_flag:
                    flagged.append(f"{wl} {workers} {side} {label}: {line.strip()}")
    print(f"\nFLAGGED against {base}:")
    print("\n".join(flagged) or "none")


def one(run):
    parts = []
    for name in ("memtier.json", "memtier-get.json", "memtier-set.json"):
        if (run / name).exists():
            s = stats(run / name)
            p99_s = f"{s['p99']:.3f}" if s["p99"] is not None else "N/A"
            max_s = f"{s['max']:.1f}" if s["max"] is not None else "N/A"
            parts.append(f"{name.split('.')[0]} {s['qps']:,.0f}/s p99={p99_s} "
                         f"max={max_s} client_thread_cpu_max={s['client_thread_cpu']:.0%}")
    print("  ".join(parts))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--one":
        one(Path(sys.argv[2]))
    elif len(sys.argv) == 3:
        summary(Path(sys.argv[1]), sys.argv[2])
    else:
        raise SystemExit(__doc__)

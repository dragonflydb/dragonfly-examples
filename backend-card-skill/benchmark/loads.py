#!/usr/bin/env python3
"""Inspect named client loads and check workload/worker coverage in the retained profiles."""
import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import workloads  # noqa: E402

SPEC = Path(__file__).resolve().parent / "loads.tsv"
COLS = ["workload", "workers", "threads", "conns", "pipeline", "edge_of", "srv_busy", "cli_busy",
        "ops", "p99_ms", "baseline", "date", "profile"]


def read(path=SPEC):
    if not Path(path).exists():
        return []
    lines = [line for line in Path(path).read_text().splitlines()
             if line and not line.startswith("#")]
    return list(csv.DictReader(lines, delimiter="\t"))


def profiles():
    paths = [SPEC, *sorted((SPEC.parent / "loads").glob("*.tsv"))]
    result = []
    for path in paths:
        rows = read(path)
        result.append({
            "path": path,
            "rows": len(rows),
            "workloads": len({r["workload"] for r in rows}),
            "workers": sorted({int(r["workers"]) for r in rows}),
            "profiles": sorted({r["profile"] for r in rows}),
        })
    return result


def coverage(names, workers, path=SPEC):
    rows = read(path)
    available = {(r["workload"], int(r["workers"])) for r in rows}
    fixed = sorted({name for name in names if workloads.fixed_load(name, 1) is not None})
    loadable = sorted({name for name in names if name not in fixed})
    missing = [(name, workers_count) for name in loadable for workers_count in workers
               if (name, workers_count) not in available]
    return loadable, fixed, missing


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    show = sub.add_parser("show")
    show.add_argument("workload", nargs="?")
    show.add_argument("--table", default=SPEC)
    sub.add_parser("profiles")
    check = sub.add_parser("check")
    check.add_argument("workload", nargs="+")
    check.add_argument("--workers", type=int, nargs="+", required=True)
    check.add_argument("--table", default=SPEC)
    a = ap.parse_args()
    if a.cmd == "show":
        rows = [r for r in read(a.table) if not a.workload or r["workload"] == a.workload]
        widths = {c: max([len(c)] + [len(r[c]) for r in rows]) for c in COLS}
        print("  ".join(c.ljust(widths[c]) for c in COLS))
        for r in rows:
            print("  ".join(r[c].ljust(widths[c]) for c in COLS))
    elif a.cmd == "profiles":
        for profile in profiles():
            print(
                f'{profile["path"]}\trows={profile["rows"]}'
                f'\tworkloads={profile["workloads"]}'
                f'\tworkers={",".join(map(str, profile["workers"]))}'
                f'\tprofiles={",".join(profile["profiles"])}'
            )
    elif a.cmd == "check":
        workers = sorted(set(a.workers))
        loadable, fixed, missing = coverage(a.workload, workers, a.table)
        print(f"table: {a.table}")
        print(f"workers: {' '.join(map(str, workers))}")
        print(f"loadable: {len(loadable)} ({len(loadable) * len(workers)} pairs)")
        print(f"fixed-load: {len(fixed)}")
        if missing:
            print(f"missing: {len(missing)}", file=sys.stderr)
            for name, workers_count in missing:
                print(f"  {name} workers={workers_count}", file=sys.stderr)
            raise SystemExit(1)
        print("complete: yes")


if __name__ == "__main__":
    main()

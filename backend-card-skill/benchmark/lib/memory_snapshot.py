#!/usr/bin/env python3
"""Record server memory checkpoints (INFO memory/keyspace + /proc/PID/status) to JSON.

Usage: memory_snapshot.py OUT_JSON PHASE --info-file PATH [--proc-status-file PATH]

Accumulates checkpoints (typically "idle", "prefilled", "post_run") into OUT_JSON and
maintains a top-level "summary" with prefilled bytes/key and peak RSS/memory across phases.
Missing or unavailable fields are recorded as null so minimal servers still succeed.
"""
import argparse
import datetime
import json
import re
import sys
from pathlib import Path

INFO_INT_FIELDS = (
    "used_memory",
    "used_memory_rss",
    "used_memory_peak",
    "used_memory_dataset",
    "used_memory_overhead",
)


def parse_info(text):
    """Extract memory metrics and total key count from Redis/Valkey/Dragonfly INFO output."""
    out = {k: None for k in INFO_INT_FIELDS}
    out["mem_fragmentation_ratio"] = None
    db_keys = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, val = line.split(":", 1)
        if key in INFO_INT_FIELDS:
            try:
                out[key] = int(val)
            except ValueError:
                pass
        elif key == "mem_fragmentation_ratio":
            try:
                out[key] = float(val)
            except ValueError:
                pass
        elif re.fullmatch(r"db\d+", key):
            m = re.search(r"(?:^|,)keys=(\d+)", val)
            if m:
                db_keys[key] = int(m.group(1))
    out["keys"] = sum(db_keys.values()) if db_keys else None
    return out


def parse_proc_status(text):
    """Extract VmRSS, VmHWM, and VmSize (converted from kB to bytes) from /proc/PID/status."""
    mapping = {
        "VmRSS": "vm_rss_bytes",
        "VmHWM": "vm_hwm_bytes",
        "VmSize": "vm_size_bytes",
    }
    out = {dst: None for dst in mapping.values()}
    for raw in text.splitlines():
        if ":" not in raw:
            continue
        key, rest = raw.split(":", 1)
        dst = mapping.get(key.strip())
        if not dst:
            continue
        fields = rest.split()
        if fields and fields[0].isdigit():
            unit = fields[1].lower() if len(fields) > 1 else "kb"
            mult = 1024 if unit == "kb" else 1
            out[dst] = int(fields[0]) * mult
    return out


def build_checkpoint(info_text, proc_text):
    cp = parse_info(info_text)
    cp.update(parse_proc_status(proc_text))
    keys = cp["keys"]
    rss = cp["vm_rss_bytes"] if cp["vm_rss_bytes"] is not None else cp["used_memory_rss"]
    if keys and keys > 0:
        cp["used_memory_per_key"] = (
            round(cp["used_memory"] / keys, 2) if cp["used_memory"] is not None else None
        )
        cp["rss_per_key"] = round(rss / keys, 2) if rss is not None else None
        cp["dataset_per_key"] = (
            round(cp["used_memory_dataset"] / keys, 2)
            if cp["used_memory_dataset"] is not None else None
        )
    else:
        cp["used_memory_per_key"] = None
        cp["rss_per_key"] = None
        cp["dataset_per_key"] = None
    cp["captured_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return cp


def _max_non_null(values):
    present = [v for v in values if v is not None]
    return max(present) if present else None


def summarize(checkpoints):
    idle = checkpoints.get("idle", {})
    pre = checkpoints.get("prefilled", {})
    all_cps = list(checkpoints.values())

    def rss_of(cp):
        return cp.get("vm_rss_bytes") if cp.get("vm_rss_bytes") is not None else cp.get(
            "used_memory_rss"
        )

    peak_rss = _max_non_null(
        [cp.get("vm_hwm_bytes") for cp in all_cps]
        + [cp.get("vm_rss_bytes") for cp in all_cps]
        + [cp.get("used_memory_rss") for cp in all_cps]
    )
    peak_used = _max_non_null(
        [cp.get("used_memory_peak") for cp in all_cps]
        + [cp.get("used_memory") for cp in all_cps]
    )
    return dict(
        idle_rss_bytes=rss_of(idle),
        prefilled_keys=pre.get("keys"),
        prefilled_used_memory_bytes=pre.get("used_memory"),
        prefilled_rss_bytes=rss_of(pre),
        prefilled_used_bytes_per_key=pre.get("used_memory_per_key"),
        prefilled_rss_bytes_per_key=pre.get("rss_per_key"),
        peak_rss_bytes=peak_rss,
        peak_used_memory_bytes=peak_used,
    )


def record(out_path, phase, info_text, proc_text=""):
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text()) if path.exists() else {"checkpoints": {}}
    data.setdefault("checkpoints", {})[phase] = build_checkpoint(info_text, proc_text)
    data["summary"] = summarize(data["checkpoints"])
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out_json", help="Destination JSON file")
    parser.add_argument("phase", help="Checkpoint phase name (idle, prefilled, post_run)")
    parser.add_argument("--info-file", required=True, help="File with INFO output")
    parser.add_argument("--proc-status-file", default="", help="Optional /proc/PID/status file")
    args = parser.parse_args(argv)
    info_text = Path(args.info_file).read_text(errors="replace") if Path(
        args.info_file
    ).exists() else ""
    proc_text = (
        Path(args.proc_status_file).read_text(errors="replace")
        if args.proc_status_file and Path(args.proc_status_file).exists()
        else ""
    )
    record(args.out_json, args.phase, info_text, proc_text)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Sample CPU usage of all processes inside a running Docker container.

Emits pidstat -u -t compatible Average: lines so ab_multi_report.py and card_report.py track
the true container worker CPU instead of the 0%-CPU `docker` CLI wrapper.

Usage: sample_container_cpu.py CONTAINER_NAME DURATION_SEC OUT_FILE
"""
import os
import subprocess
import sys
import time
from pathlib import Path


def _container_init_pid(container):
    try:
        out = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.State.Pid}}", container],
            stderr=subprocess.DEVNULL, text=True, timeout=2,
        ).strip()
        pid = int(out)
        return pid if pid > 0 else 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def _cgroup_dir(pid, proc_root=Path("/proc"), cgroup_root=Path("/sys/fs/cgroup")):
    try:
        lines = (proc_root / str(pid) / "cgroup").read_text().splitlines()
    except OSError:
        return None
    v1_cpu = None
    for line in lines:
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hier, controllers, rel = parts
        rel = rel.lstrip("/")
        if hier == "0" and controllers == "":
            cand = cgroup_root / rel
            if cand.is_dir():
                return cand
        if "cpu" in controllers.split(","):
            cand = cgroup_root / "cpu" / rel
            if cand.is_dir():
                v1_cpu = cand
    return v1_cpu


def _cgroup_pids(cg_dir):
    pids = set()
    if not cg_dir or not cg_dir.is_dir():
        return pids
    for procs_file in cg_dir.rglob("cgroup.procs"):
        try:
            for line in procs_file.read_text().splitlines():
                if line.isdigit():
                    pids.add(int(line))
        except OSError:
            continue
    return pids


def _read_tid_stat(stat_path):
    try:
        raw = stat_path.read_text()
    except OSError:
        return None
    lpar = raw.find("(")
    rpar = raw.rfind(")")
    if lpar < 0 or rpar < 0 or rpar + 2 >= len(raw):
        return None
    comm = raw[lpar + 1:rpar].replace(" ", "_") or "worker"
    rest = raw[rpar + 2:].split()
    if len(rest) < 13:
        return None
    # Fields after comm: index 11 is utime, 12 is stime (clock ticks).
    try:
        return int(rest[11]), int(rest[12]), comm
    except ValueError:
        return None


def snapshot_cgroup_threads(cg_dir, proc_root=Path("/proc")):
    """Return {tid: (utime_ticks, stime_ticks, comm)} for all worker threads in cg_dir."""
    snap = {}
    for pid in _cgroup_pids(cg_dir):
        task_dir = proc_root / str(pid) / "task"
        try:
            entries = list(task_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.name.isdigit():
                continue
            st = _read_tid_stat(entry / "stat")
            if st is not None:
                snap[int(entry.name)] = st
    return snap


def compute_sample_deltas(prev, cur, dt_sec, clk_tck):
    """Compute per-TID (usr%, sys%, total%, comm) and aggregate (usr%, sys%, total%)."""
    if dt_sec <= 0 or clk_tck <= 0:
        return {}, (0.0, 0.0, 0.0)
    per_tid = {}
    tot_u = tot_s = 0.0
    for tid, (u, s, comm) in cur.items():
        pu, ps, _ = prev.get(tid, (0, 0, comm))
        du = max(0, u - pu)
        ds = max(0, s - ps)
        up = (du / clk_tck) / dt_sec * 100.0
        sp = (ds / clk_tck) / dt_sec * 100.0
        per_tid[tid] = (up, sp, up + sp, comm)
        tot_u += up
        tot_s += sp
    return per_tid, (tot_u, tot_s, tot_u + tot_s)


def format_pidstat_average(init_pid, container_label, samples, tid_acc):
    """Format pidstat -u -t compatible Average: lines (exact 11 columns per data row)."""
    hdr = (
        "Average:      UID      TGID       TID    %usr %system  %guest   %wait"
        "    %CPU   CPU  Command\n"
    )
    if samples <= 0:
        return hdr
    label = container_label.replace(" ", "_") or "container"
    tot_u = sum(v["u"] for v in tid_acc.values()) / samples
    tot_s = sum(v["s"] for v in tid_acc.values()) / samples
    tot_c = tot_u + tot_s
    lines = [
        hdr,
        f"Average:        0 {init_pid:9d}         - {tot_u:7.2f} {tot_s:7.2f}"
        f"    0.00    0.00 {tot_c:7.2f}     -  {label}\n",
    ]
    min_denom = max(1, samples // 2)
    for tid in sorted(tid_acc):
        v = tid_acc[tid]
        denom = max(v["n"], min_denom)
        u = v["u"] / denom
        s = v["s"] / denom
        c = u + s
        comm = v["comm"].replace(" ", "_") or "worker"
        lines.append(
            f"Average:        0         - {tid:9d} {u:7.2f} {s:7.2f}"
            f"    0.00    0.00 {c:7.2f}     -  |__{comm}\n"
        )
    return "".join(lines)


def sample_container(container, duration_sec, out_path):
    clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
    deadline = time.monotonic() + 15.0
    init_pid = 0
    while time.monotonic() < deadline:
        init_pid = _container_init_pid(container)
        if init_pid > 0:
            break
        time.sleep(0.05)
    if init_pid <= 0:
        Path(out_path).write_text(format_pidstat_average(0, container, 0, {}))
        return 0
    cg_dir = _cgroup_dir(init_pid)
    if not cg_dir:
        Path(out_path).write_text(format_pidstat_average(init_pid, container, 0, {}))
        return 0

    prev = snapshot_cgroup_threads(cg_dir)
    t_prev = time.monotonic()
    tid_acc = {}
    samples = 0
    for _ in range(max(1, int(duration_sec))):
        time.sleep(1.0)
        t_now = time.monotonic()
        cur = snapshot_cgroup_threads(cg_dir)
        if not cur:
            break
        per_tid, _ = compute_sample_deltas(prev, cur, t_now - t_prev, clk_tck)
        samples += 1
        for tid, (up, sp, _, comm) in per_tid.items():
            rec = tid_acc.setdefault(tid, {"u": 0.0, "s": 0.0, "n": 0, "comm": comm})
            rec["u"] += up
            rec["s"] += sp
            rec["n"] += 1
            rec["comm"] = comm
        prev = cur
        t_prev = t_now

    Path(out_path).write_text(format_pidstat_average(init_pid, container, samples, tid_acc))
    return 0


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 3:
        sys.exit("usage: sample_container_cpu.py CONTAINER_NAME DURATION_SEC OUT_FILE")
    return sample_container(args[0], int(args[1]), args[2])


if __name__ == "__main__":
    sys.exit(main())

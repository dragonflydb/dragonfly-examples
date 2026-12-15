#!/usr/bin/env python3
"""Build an Anthropic-style static HTML Datastore Card comparing in-memory stores.

Usage: card_report.py [--title TITLE] [--ref-workers N] [--slo-kv-ms MS] [--slo-queue-ms MS]
                      [--sweep SWEEP_JSON] [--notes HTML]
                      OUT_DIR LABEL=EXPERIMENT_DIRS:RUN_LABEL ...

Reuses ab.sh experiment directories (same syntax as ab_multi_report.py) and automatically
enriches the card with:
  - Headline scorecard matrix grouped by use-case category (Read-Only Cache, Sorted Sets,
    Snapshots, Mixed KV, Hot-Key Contention, Batch Writes, Split/Transactions, Frameworks)
  - Core scaling charts and (when --sweep is given) Throughput vs. p99 Latency SLO curves
  - Background snapshot impact table from memory/<tag>.snapshot.json (QPS drop, CoW size)
  - Machine-readable card.json summary alongside card.html
"""
import argparse
import glob
import html
import json
import math
import re
import statistics as st
import sys
from datetime import datetime, timezone
from pathlib import Path

import plotly.graph_objects as go
from plotly.subplots import make_subplots

sys.dont_write_bytecode = True
BENCH_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH_DIR))
sys.path.insert(0, str(BENCH_DIR / "lib"))
import ab_multi_report as amr  # noqa: E402
import workloads as wl_lib  # noqa: E402

THEMES = [
    (
        "read-only-get",
        "Read-Only Cache (GET)",
        "2 GB prefilled single-key GET workloads (16M × 128B or 2M × 1 KiB) exceeding CPU LLC "
        "across 100% / 80% / 50% / 10% hit rates and Zipf(0.99).",
        "Prefilling 2 GB of live data exceeds server L3 caches by 20–40×, exposing true DRAM "
        "point-lookup cost, negative-lookup (miss) efficiency, and I/O-thread scaling under "
        "single-key reads.",
        wl_lib.READ_ONLY_GET,
    ),
    (
        "read-only-mget",
        "Read-Only Multi-Key (MGET)",
        "2 GB prefilled batched MGET workloads (32 or 100 keys/command, 128B or 1 KiB values) "
        "across 100% / 80% / 50% hit rates.",
        "Separates multi-key fan-out, cross-shard/segment coordination, and large reply "
        "serialization from single-key GET ops/s scales (note: 32 × 1 KiB replies can hit VM "
        "NIC egress limits).",
        wl_lib.READ_ONLY_MGET,
    ),
    (
        "sorted-sets",
        "Sorted Sets",
        "256 sharded sorted sets (20B members, random score insertion, pipeline 10) running "
        "heavy ZRANGEBYSCORE, ZRANK, ZCOUNT, and ZADD score-update queries.",
        "Modeled on Valkey's fbtree vs. skiplist evaluation (PR #4206) sharded across 256 "
        "sets to eliminate single-key contention. Exposes pointer-chasing cache misses, "
        "O(log N) rank arithmetic, and per-member ordered-index memory overhead.",
        wl_lib.ZSET + wl_lib.ZSET_32G,
    ),
    (
        "snapshots",
        "Snapshots",
        "4 GB prefilled read, write, and mixed workloads with a live background BGSAVE "
        "triggered mid-run to measure QPS drop, latency spikes, and Copy-on-Write overhead.",
        "Compares OS fork() Copy-on-Write snapshots (Valkey/Redis — fork stall + 4 KiB page "
        "faults doubling dirty RSS) against forkless bucket-versioned snapshots (Dragonfly — "
        "zero fork pause, bounded extra RAM, modest per-write hook cost).",
        wl_lib.SNAPSHOT + wl_lib.SNAPSHOT_2G,
    ),
    (
        "mixed-kv",
        "Mixed KV & Writes",
        "Mixed read/write KV, hot-key contention, counters, 32-pair MSET batches, split "
        "reader/writer isolation, and 50-SET MULTI/EXEC transactions.",
        "Exercises core engine concurrency: mixed read/write locking, skewed hot-key "
        "contention, multi-key batching, reader isolation under concurrent writers, and "
        "atomic multi-key transactions.",
        wl_lib.STANDARD + ["ycsb_a"] + wl_lib.SPLIT + wl_lib.TXN,
    ),
    (
        "frameworks",
        "Frameworks",
        "End-to-end production application load tests (BullMQ, Asynq, Feast) "
        "driven by multi-process / multi-thread supervisors.",
        "Replaces synthetic uniform traffic with real client libraries: heavy EVALSHA Lua "
        "state machines (BullMQ, Asynq) and batched HMGET online feature serving (Feast).",
        wl_lib.FRAMEWORKS,
    ),
]

CATEGORIES = [(title, wls) for _, title, _, _, wls in THEMES]

CSS = """
html { scroll-behavior: smooth; }
body { font: 15px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
       color: #1f2937; background: #ffffff; margin: 0; padding: 0; }
.topbar { border-bottom: 1px solid #e5e7eb; background: #f8fafc; }
.hero { max-width: 1160px; margin: 0 auto; padding: 36px 24px 28px; }
.eyebrow { font-size: 12.5px; font-weight: 600; color: #2563eb; text-transform: uppercase;
           letter-spacing: 0.06em; margin-bottom: 8px; }
.hero h1 { margin: 0 0 10px; font-size: 34px; font-weight: 700; color: #0f172a;
           letter-spacing: -0.025em; }
.hero .lead { color: #475569; max-width: 780px; margin: 0 0 18px; font-size: 15.5px; }
.hero-actions { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.pill { background: #fff; border: 1px solid #cbd5e1; border-radius: 999px;
        padding: 4px 12px; font-size: 13px; color: #334155; }
.btn-link { text-decoration: none; background: #0f172a; color: #fff; border-radius: 999px;
            padding: 5px 14px; font-size: 13px; font-weight: 500; }
.btn-link:hover { background: #1e293b; }
.tabbar { position: sticky; top: 0; z-index: 100; background: rgba(255, 255, 255, 0.94);
          backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
          border-bottom: 1px solid #e2e8f0; box-shadow: 0 1px 4px rgba(15, 23, 42, 0.05); }
.tabbar-inner { max-width: 1160px; margin: 0 auto; padding: 0 24px; display: flex; gap: 4px;
                overflow-x: auto; scrollbar-width: none; }
.tabbar-inner::-webkit-scrollbar { display: none; }
.tabbar a { text-decoration: none; color: #475569; font-size: 13.5px; font-weight: 500;
            padding: 13px 14px; white-space: nowrap; border-bottom: 2.5px solid transparent;
            transition: color 0.15s, border-color 0.15s; }
.tabbar a:hover { color: #0f172a; }
.tabbar a.active { color: #1d4ed8; border-bottom-color: #2563eb; font-weight: 600; }
.wrap { max-width: 1160px; margin: 0 auto; padding: 12px 24px 72px; }
section.mc-sec { padding-top: 28px; margin-bottom: 24px; scroll-margin-top: 64px;
                 border-bottom: 1px solid #e5e7eb; padding-bottom: 28px; }
section.mc-sec:last-child { border-bottom: none; }
section.mc-sec h2 { font-size: 23px; font-weight: 700; color: #0f172a; margin: 0 0 14px;
                    letter-spacing: -0.015em; }
section.mc-sec h3 { font-size: 15.5px; font-weight: 600; color: #1e293b; margin: 20px 0 6px; }
.info-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
             gap: 14px; margin: 14px 0 20px; }
.info-card { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px;
             padding: 14px 16px; }
.info-card .label { font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.05em;
                    color: #64748b; font-weight: 600; margin-bottom: 4px; }
.info-card .val { font-size: 14.5px; color: #0f172a; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
         gap: 14px; margin: 16px 0 8px; }
.kpi { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px 18px; }
.kpi .k { font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; color: #64748b; }
.kpi .v { font-size: 28px; font-weight: 700; margin: 4px 0 2px; color: #0f172a; }
.kpi .d { font-size: 13px; color: #475569; }
table { border-collapse: collapse; width: 100%; background: #fff; border: 1px solid #e2e8f0;
        border-radius: 10px; overflow: hidden; margin: 12px 0 18px; font-size: 13.5px; }
th, td { padding: 9px 12px; border-bottom: 1px solid #f1f5f9; text-align: left; }
th { background: #f8fafc; font-weight: 600; color: #334155; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
tr.cat td { background: #f1f5f9; font-weight: 700; color: #0f172a; padding-top: 10px; }
.up { color: #15803d; font-weight: 600; }
.down { color: #b91c1c; font-weight: 600; }
.cell-up { background: #f0fdf4; }
.cell-down { background: #fef2f2; }
.na { color: #94a3b8; font-style: italic; }
.takeaway { background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 10px;
            padding: 14px 18px; margin: 14px 0 18px; font-size: 14px; color: #1e3a8a; }
.takeaway ul { margin: 6px 0 0; padding-left: 20px; }
.why { color: #475569; font-size: 14px; margin: 4px 0 14px; max-width: 880px; }
.badge { display: inline-block; font-size: 11px; padding: 1px 6px; border-radius: 4px;
         margin-left: 4px; font-weight: 600; }
.sat { background: #fef3c7; color: #92400e; }
.cl { background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; }
.cell-cl { background: #fff7ed; }
.cn { background: #e0f2fe; color: #075985; }
.sub { display: block; font-size: 11.5px; color: #64748b; margin-top: 2px; font-weight: 400; }
.chart-box { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px;
             padding: 12px; margin: 14px 0; }
.chart-title { font-size: 15.5px; font-weight: 600; color: #0f172a;
               margin: 2px 4px 6px; user-select: text; }
.js-plotly-plot .plotly, .js-plotly-plot .plotly svg { user-select: text !important;
                                                       -webkit-user-select: text !important; }
.js-plotly-plot .gtitle, .js-plotly-plot .xtitle, .js-plotly-plot .ytitle,
.js-plotly-plot .annotation-text, .js-plotly-plot .xtick text,
.js-plotly-plot .ytick text, .js-plotly-plot .legendtext {
  user-select: text !important; -webkit-user-select: text !important;
  pointer-events: auto !important; cursor: text;
}
.note { color: #475569; font-size: 14px; background: #f8fafc; border-left: 3px solid #2563eb;
        padding: 10px 14px; border-radius: 6px; margin: 12px 0 18px; }
code { background: #f1f5f9; padding: 1px 5px; border-radius: 4px; font-size: 12.5px; }
details.spec-toggle { margin-top: 20px; border: 1px solid #cbd5e1; border-radius: 10px;
                      background: #f8fafc; overflow: hidden; }
details.spec-toggle > summary { cursor: pointer; list-style: none; padding: 12px 16px;
                                font-size: 15.5px; font-weight: 600; color: #1e293b;
                                display: flex; align-items: center; gap: 10px;
                                user-select: none; }
details.spec-toggle > summary::-webkit-details-marker { display: none; }
details.spec-toggle > summary:hover { background: #eff6ff; color: #1d4ed8; }
details.spec-toggle > summary::before { content: "\\25B6"; display: inline-flex;
                                        align-items: center; justify-content: center;
                                        width: 22px; height: 22px; border-radius: 6px;
                                        background: #e2e8f0; color: #1e293b; font-size: 11px;
                                        transition: transform 0.15s ease; }
details.spec-toggle[open] > summary::before { transform: rotate(90deg);
                                              background: #dbeafe; color: #1d4ed8; }
details.spec-toggle > summary .spec-hint { margin-left: auto; font-size: 12.5px;
                                           font-weight: 500; color: #64748b; }
details.spec-toggle > table { margin: 0; border: none; border-top: 1px solid #e2e8f0;
                              border-radius: 0; }
"""

SCROLL_SPY_JS = """<script>
(() => {
  const tabs = Array.from(document.querySelectorAll('.tabbar a'));
  const secs = tabs.map(a => document.querySelector(a.getAttribute('href'))).filter(Boolean);
  if (!tabs.length || !secs.length) return;
  const setActive = (id) => {
    tabs.forEach(a => a.classList.toggle('active', a.getAttribute('href') === '#' + id));
  };
  setActive(secs[0].id);
  const io = new IntersectionObserver((entries) => {
    const visible = entries.filter(e => e.isIntersecting)
                           .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
    if (visible.length) setActive(visible[0].target.id);
  }, { rootMargin: '-72px 0px -65% 0px', threshold: 0 });
  secs.forEach(s => io.observe(s));
  tabs.forEach(a => a.addEventListener('click', () => setActive(a.getAttribute('href').slice(1))));
})();
</script>"""


def _fmt_bytes(b):
    if b is None or b != b:
        return "–"
    for unit, scale in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if abs(b) >= scale:
            return f"{b / scale:.2f} {unit}"
    return f"{int(b)} B"




def _fmt_ops(v):
    if v is None or v != v:
        return "–"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 10_000:
        return f"{v / 1_000:.1f}K"
    return f"{v:,.0f}"


def _rel_badge(val, base):
    if not base or val is None or val != val or base != base:
        return ""
    pct = (val / base - 1.0) * 100.0
    cls = "up" if pct > 8.0 else ("down" if pct < -8.0 else "")
    return f" <span class='{cls}'>({pct:+.1f}%)</span>"




def _load_sidecar(run_dir, tag, suffix):
    path = run_dir / "memory" / f"{tag}{suffix}"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _load_time_series(json_path):
    """Extract 1-second (sec, qps, max_ms) points from memtier Time-Serie."""
    if not json_path.exists():
        return None
    try:
        data = json.loads(json_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    totals = (data.get("ALL STATS") or {}).get("Totals") or {}
    ts = totals.get("Time-Serie") or {}
    duration = int((data.get("configuration") or {}).get("test_time") or 0)
    pts = []
    for k, v in ts.items():
        try:
            sec = int(k)
        except ValueError:
            continue

        # Skip second 0 (connection setup) and partial tail second (>= duration).
        if sec < 1 or (duration > 1 and sec >= duration):
            continue
        count = v.get("Count")
        if count is None:
            continue
        pts.append((sec, float(count), v.get("Max Latency")))
    pts.sort(key=lambda p: p[0])
    return pts or None


def _parse_top_commands(info_path, limit=6):
    """Return top data/framework commands from INFO ALL # Commandstats."""
    if not info_path.exists():
        return ""
    skip = {"ping", "flushall", "info", "dbsize", "command", "client", "hello", "select"}
    cmds = []
    for line in info_path.read_text(errors="replace").splitlines():
        m = re.match(r"^cmdstat_([^:]+):calls=(\d+),", line)
        if m and m.group(1) not in skip:
            cmds.append((int(m.group(2)), m.group(1)))
    cmds.sort(reverse=True)
    return ", ".join(c for _, c in cmds[:limit])


def _extract_server_config(exp, run_label, server):
    """Extract flags, protocol args, and threading note from manifest.txt."""
    text = amr.manifest(exp)
    flags = ""
    section = text.partition("\nbinaries:\n")[2]
    for line in section.splitlines():
        if line.startswith(f"{run_label}:") and " flags:" in line:
            flags = line.split(" flags:", 1)[1].strip()
            break
    proto_args = ""
    for line in text.splitlines():
        if line.startswith("protocol server args:"):
            proto_args = line.split(":", 1)[1].strip()
            break
    dfly_common = (
        "--tcp_backlog=1024 --interpreter_per_thread=32 "
        "--pipeline_queue_limit=100000 --pubsub_slow_subscriber_timeout_ms=100"
    )
    if server in ("valkey", "redis"):
        threading = "--io-threads N (I/O threads = workers; single main execution thread)"
        base_flags = "--save '' --appendonly no --tcp-backlog 1024"
    elif server in ("dragonfly", "dragonfly-lattice"):
        threading = "--proactor_threads N (shared-nothing multi-threaded shards)"
        base_flags = f"{dfly_common} --dbfilename= (enabled only for BGSAVE workloads)"
    else:
        threading, base_flags = "N workers", ""
    seen = set()
    parts = []
    for chunk in (base_flags, proto_args, flags):
        for tok in chunk.split():
            if tok.startswith("--") and tok in seen:
                continue
            if tok.startswith("--"):
                seen.add(tok)
            parts.append(tok)
    combined = " ".join(parts)
    return dict(server=server, threading=threading, flags=combined)


def _read_diagnostics(path):
    if not path.is_file():
        return []
    try:
        rows = [json.loads(line) for line in path.read_text().splitlines() if line]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("expected JSON objects")
        return rows
    except (OSError, ValueError) as exc:
        print(f"Cannot read diagnostics {path}: {exc}", file=sys.stderr)
        return []


def _distribution(rows, field):
    values = sorted(v for row in rows if isinstance(row.get(field), list)
                    for v in row[field] if type(v) in (int, float) and 0 <= v < math.inf)
    if not values:
        return None
    return dict(count=len(values), min=values[0], p50=st.median(values),
                p95=values[math.ceil(0.95 * len(values)) - 1])


def _summarize_diagnostics(sources):
    """Compare private fields locally; publish only numeric summaries and fixed warnings."""
    if not any(directory.is_dir() for runs in sources.values() for directory, _, _ in runs):
        return {}
    hosts, loads, cells, warnings = {}, {}, [], set()
    for (label, wl, w), runs in sorted(sources.items()):
        before, after, loaded = [], [], []
        for directory, tag, load in runs:
            if directory not in hosts:
                hosts[directory] = {}
                for side in ("client", "server"):
                    rows = _read_diagnostics(directory / f"{side}.json")
                    hosts[directory][side] = rows[0] if rows else {}
            loads.setdefault((wl, w), set()).add(load)
            for suffix, dest in (("before.json", before), ("after.json", after),
                                 ("loaded.jsonl", loaded)):
                rows = _read_diagnostics(directory / f"{tag}.{suffix}")
                fields = ("rtt_us",) if dest is loaded else ("ping_us", "tcp_us")
                if not all(any(r.get(key) for r in rows) for key in fields):
                    warnings.add("Some latency probes are unavailable.")
                dest.extend(rows)
        # These counters are cumulative for each live connection; never sum across polls.
        retrans = [r["retrans"] for r in loaded if type(r.get("retrans")) is int]
        cells.append(dict(label=label, workload=wl, workers=w,
                          before_tcp_us=_distribution(before, "tcp_us"),
                          after_tcp_us=_distribution(after, "tcp_us"),
                          before_ping_us=_distribution(before, "ping_us"),
                          after_ping_us=_distribution(after, "ping_us"),
                          polls=len(loaded), min_rtt_us=_distribution(loaded, "min_rtt_us"),
                          srtt_us=_distribution(loaded, "rtt_us"),
                          rttvar_us=_distribution(loaded, "rttvar_us"),
                          peak_retrans=max(retrans, default=None)))
    for side in ("client", "server"):
        for key in ("boot_hash", "kernel", "architecture", "cpu_model", "affinity",
                    "driver", "mtu", "rx_queues", "tx_queues", "coalescing"):
            values = {json.dumps(h[side][key], sort_keys=True) for h in hosts.values()
                      if h[side].get(key) is not None}
            if len(values) > 1:
                field = "boot" if key == "boot_hash" else key.replace("_", " ")
                warnings.add(f"{side.title()} {field} differs across runs.")
        if any(not h[side].get("boot_hash") for h in hosts.values()):
            warnings.add(f"{side.title()} boot information is incomplete.")
    if any(len(values) > 1 for values in loads.values()):
        warnings.add("Load or CPU pinning differs for the same workload and worker count.")
    # Compare typical baselines, not individual handshake outliers.
    baselines = []
    for label in {c["label"] for c in cells}:
        for phase in ("before_tcp_us", "after_tcp_us"):
            medians = [c[phase]["p50"] for c in cells if c["label"] == label and c[phase]]
            if medians:
                baselines.append(st.median(medians))
    if baselines and max(baselines) - min(baselines) >= max(20, 0.2 * min(baselines)):
        warnings.add("Idle TCP RTT differs by at least 20 us and 20% across builds or phases.")
    return dict(warnings=sorted(warnings), measurements=cells)


def _diagnostics_table(diagnostics, ref_w):
    if not diagnostics:
        return ""
    rows = []
    for cell in diagnostics["measurements"]:
        if cell["workers"] != ref_w:
            continue
        values = [html.escape(cell["workload"]), html.escape(cell["label"])]
        for field in ("before_tcp_us", "after_tcp_us", "before_ping_us", "after_ping_us",
                      "min_rtt_us", "srtt_us", "rttvar_us"):
            metric = cell[field]
            values.append(f"{metric['p50']:.1f}" if metric else "N/A")
        rows.append("<tr>" + "".join(f"<td>{v}</td>" for v in values) + "</tr>")
    return (f"<details><summary>Network diagnostics at {ref_w} workers (medians, µs)</summary>"
            "<p>Idle TCP is the handshake RTT. PING uses one connection at pipeline depth 1. "
            "Loaded values are kernel estimates across sampled sockets. See JSON for all worker "
            "counts, sample counts and p95.</p><table><thead><tr><th>Workload</th><th>Store</th>"
            "<th>TCP before</th><th>TCP after</th><th>PING before</th><th>PING after</th>"
            "<th>Loaded min RTT</th><th>Smoothed RTT</th><th>RTT variation</th></tr></thead>"
            "<tbody>" + "".join(rows) + "</tbody></table></details>")


def collect_card_data(specs, out_dir):
    """Collect run summaries, snapshot data, command coverage, and server configs."""
    labels, agg, versions = [], {}, {}
    snap_by_key, snap_series = {}, {}
    server_configs, cmd_coverage, host_info = {}, {}, {}
    diagnostics = {}

    for spec in specs:
        label, rest = spec.split("=", 1)
        dirs_expr, run_label = rest.rsplit(":", 1)
        labels.append(label)
        merged = {}
        for piece in dirs_expr.split(","):
            matches = sorted(glob.glob(piece)) or [piece]
            for exp_str in matches:
                exp = Path(exp_str)
                part = amr.collect(label, exp, run_label, out_dir)
                protocol = tuple(re.findall(r"^(?:duration: \d+|rate: .*)", amr.manifest(exp), re.M))
                for key, runs in part.items():
                    if key[0].removesuffix("64") not in wl_lib.WORKLOADS:
                        continue
                    merged.setdefault(key, []).extend(runs)
                    for r in runs:
                        versions.setdefault(label, set()).add(r["version"])
                        cfg = _extract_server_config(exp, run_label, r["server"])
                        server_configs.setdefault(label, []).append(cfg)
                        run_dir = exp / key[0] / f"{r['round']}-{run_label}"
                        tag = f"{r['server']}_t{key[1]}"
                        load = protocol + tuple(r[k] for k in (
                            "threads", "conns", "pipeline", "cli_mask", "srv_mask",
                            "w_threads", "w_conns", "w_pipeline", "w_mask"))
                        diagnostics.setdefault((label, *key), []).append(
                            (run_dir / "diagnostics", tag, load))
                        snap = _load_sidecar(run_dir, tag, ".snapshot.json")
                        if snap:
                            snap_by_key.setdefault((label, key[0], key[1]), []).append(snap)
                            pts = _load_time_series(run_dir / f"{tag}.json")
                            if pts:
                                snap_series.setdefault((label, key[0], key[1]), []).append(pts)
                        if key[0] not in cmd_coverage:
                            top = _parse_top_commands(run_dir / f"{tag}.info.txt")
                            if top:
                                cmd_coverage[key[0]] = top
                        if r.get("srv_mask"):
                            host_info.setdefault("srv_masks", set()).add(r["srv_mask"])
                        if r.get("cli_mask"):
                            host_info.setdefault("cli_masks", set()).add(r["cli_mask"])
                        if r.get("memtier_version") and r["memtier_version"] != "not recorded":
                            host_info["memtier_version"] = r["memtier_version"]
        if not merged:
            raise SystemExit(f"No completed runs matched label {label} ({spec})")
        for (wl, w), runs in merged.items():
            agg[(label, wl, w)] = amr.aggregate(runs)
    # Deduplicate server_configs per label while preserving order.
    dedup_cfgs = {}
    for lb, cfgs in server_configs.items():
        seen_c, out_c = set(), []
        for c in cfgs:
            sig = (c["server"], c["threading"], c["flags"])
            if sig not in seen_c:
                seen_c.add(sig)
                out_c.append(c)
        dedup_cfgs[lb] = out_c
    meta = dict(
        server_configs=dedup_cfgs, cmd_coverage=cmd_coverage,
        host_info=host_info, snap_series=snap_series,
        diagnostics=_summarize_diagnostics(diagnostics),
    )
    return labels, agg, versions, snap_by_key, meta


def _pick_ref_worker(agg, all_workers, requested):
    if requested and requested in all_workers:
        return requested
    return max(all_workers)


def _category_for(wl):
    for cat, names in CATEGORIES:
        if wl in names:
            return cat
    return "Other Workloads"


def _wl_ref_worker(agg, labels, wl, ref_w):
    """Use ref_w if present for wl, else highest available worker count <= ref_w."""
    if any((lb, wl, ref_w) in agg for lb in labels):
        return ref_w
    ws = sorted({w for (lb, wname, w) in agg if wname == wl and lb in labels})
    if not ws:
        return ref_w
    below = [w for w in ws if w <= ref_w]
    return below[-1] if below else ws[-1]


def _geomean_ratio(agg, labels, wls, ref_w):
    base = labels[0]
    out = {}
    for label in labels[1:]:
        ratios = []
        for wl in wls:
            w = _wl_ref_worker(agg, labels, wl, ref_w)
            a = agg.get((label, wl, w))
            b = agg.get((base, wl, w))
            if a and b and a["ops"] > 0 and b["ops"] > 0:
                ratios.append(a["ops"] / b["ops"])
        out[label] = math.exp(st.mean(math.log(r) for r in ratios)) if ratios else None
    return out


PLOTLY_BASIC_SCRIPT = (
    '<script charset="utf-8" src="https://cdn.plot.ly/plotly-basic-4.1.1.min.js" '
    'integrity="sha256-mXhOOr+wexQqFeUhpDnm2a3c6ts/eVU/0kxyd08GSbo=" '
    'crossorigin="anonymous"></script>'
)


def _render_chart(fig, div_id, title_text, first_chart):
    prefix = PLOTLY_BASIC_SCRIPT if first_chart else ""
    title_html = f"<div class='chart-title'>{html.escape(title_text)}</div>" if title_text else ""
    plot_html = fig.to_html(full_html=False, include_plotlyjs=False, div_id=div_id)
    return prefix + title_html + plot_html


def build_scaling_chart(cat_name, cat_wls, labels, agg, workers, first_chart):
    present = [wl for wl in cat_wls if any((lb, wl, w) in agg for lb in labels for w in workers)]
    if not present or len(workers) < 2:
        return ""
    cols = min(3, len(present))
    rows = math.ceil(len(present) / cols)
    vertical_spacing = min(0.18, 0.8 / (rows - 1)) if rows > 1 else 0.0
    fig = make_subplots(rows=rows, cols=cols, subplot_titles=present,
                        horizontal_spacing=0.08, vertical_spacing=vertical_spacing)
    for idx, wl in enumerate(present):
        r, c = divmod(idx, cols)
        for li, label in enumerate(labels):
            xs = [w for w in workers if (label, wl, w) in agg]
            if not xs:
                continue
            ys = [agg[(label, wl, w)]["ops"] for w in xs]
            fig.add_trace(go.Scatter(
                x=[str(w) for w in xs], y=ys, name=label, legendgroup=label,
                showlegend=(idx == 0), mode="lines+markers",
                line=dict(color=amr.COLORS[li % len(amr.COLORS)]),
            ), row=r + 1, col=c + 1)
        fig.update_yaxes(rangemode="tozero", row=r + 1, col=c + 1)
        fig.update_xaxes(title_text="workers" if r == rows - 1 else "", row=r + 1, col=c + 1)
    fig.update_layout(
        height=290 * rows + 45, margin=dict(l=45, r=20, t=36, b=45),
        legend=dict(orientation="h", y=-0.12),
    )
    return _render_chart(
        fig,
        "scale-" + "".join(ch for ch in cat_name.lower() if ch.isalnum()),
        f"{cat_name} — Throughput Scaling (ops/s)",
        first_chart,
    )


def build_slo_charts(sweep_data, labels, first_chart, only_wls=None, div_id="chart-slo-frontier"):
    if not sweep_data:
        return ""
    curves = sweep_data.get("curves") or {}
    slo_ms = sweep_data.get("slo_p99_ms", 1.0)
    wls = sorted(wl for wl in curves if only_wls is None or wl in only_wls)
    if not wls:
        return ""
    cols = min(2, len(wls))
    rows = math.ceil(len(wls) / cols)
    fig = make_subplots(rows=rows, cols=cols, subplot_titles=wls,
                        horizontal_spacing=0.1, vertical_spacing=0.2)
    for idx, wl in enumerate(wls):
        r, c = divmod(idx, cols)
        for li, label in enumerate(labels):
            by_w = curves[wl].get(label) or {}
            if not by_w:
                continue
            w_key = sorted(by_w, key=int)[-1]
            pts = sorted(by_w[w_key], key=lambda p: p["ops"])
            fig.add_trace(go.Scatter(
                x=[p["ops"] for p in pts], y=[p["p99"] for p in pts],
                name=f"{label} (w={w_key})", legendgroup=label, showlegend=(idx == 0),
                mode="lines+markers", line=dict(color=amr.COLORS[li % len(amr.COLORS)]),
                text=[p["load"] for p in pts],
            ), row=r + 1, col=c + 1)
        fig.add_hline(y=slo_ms, line_dash="dash", line_color="#dc2626", row=r + 1, col=c + 1)
        fig.update_xaxes(title_text="Throughput (ops/s)", row=r + 1, col=c + 1)
        fig.update_yaxes(title_text="p99 latency (ms)", rangemode="tozero", row=r + 1, col=c + 1)
    fig.update_layout(
        height=320 * rows + 50, margin=dict(l=55, r=25, t=38, b=50),
        legend=dict(orientation="h", y=-0.12),
    )
    return _render_chart(
        fig, div_id,
        f"Throughput vs. p99 Latency Frontier (dashed line = {slo_ms} ms SLO)",
        first_chart,
    )


def build_overview_bar_chart(active_themes, labels, agg, ref_w, first_chart):
    """Grouped bar chart of geometric-mean throughput speedup by theme (vs baseline)."""
    if len(labels) < 2 or not active_themes:
        return ""
    base = labels[0]
    theme_names = [t[1] for t in active_themes]
    fig = go.Figure()
    for li, lb in enumerate(labels[1:], 1):
        vals, texts = [], []
        for _, _, _, _, wls in active_themes:
            r = _geomean_ratio(agg, [base, lb], wls, ref_w).get(lb)
            vals.append(round(r, 2) if r else 0.0)
            texts.append(f"{r:.2f}x" if r else "N/A")
        fig.add_trace(go.Bar(
            x=theme_names, y=vals, name=lb,
            text=texts, textposition="outside",
            marker_color=amr.COLORS[li % len(amr.COLORS)],
        ))
    fig.add_hline(y=1.0, line_dash="dash", line_color="#64748b",
                  annotation_text=f"1.0x ({base} baseline)", annotation_position="top left")
    fig.update_layout(
        yaxis_title="Relative Throughput (x baseline)",
        barmode="group", height=330, margin=dict(l=55, r=25, t=24, b=50),
        legend=dict(orientation="h", y=-0.2),
    )
    return _render_chart(
        fig, "chart-overview-themes",
        f"Throughput Speedup by Theme vs. {base} (Geometric Mean at {ref_w} Workers)",
        first_chart,
    )


def build_theme_bar_chart(tid, ttitle, wls, labels, agg, ref_w, first_chart):
    """Side-by-side Throughput & p99 Latency bar comparison at ref_workers for one theme."""
    present = [
        (wl, _wl_ref_worker(agg, labels, wl, ref_w))
        for wl in wls
        if any((lb, wl, _wl_ref_worker(agg, labels, wl, ref_w)) in agg for lb in labels)
    ]
    if not present:
        return ""
    x_names = [f"{wl} ({w}w)" if w != ref_w else wl for wl, w in present]
    fig = make_subplots(
        rows=1, cols=2, horizontal_spacing=0.12,
        subplot_titles=(f"Throughput at {ref_w} Workers (ops/s)",
                        f"p99 Latency at {ref_w} Workers (ms, lower is better)"),
    )
    for li, lb in enumerate(labels):
        color = amr.COLORS[li % len(amr.COLORS)]
        ops_y = [agg[(lb, wl, w)]["ops"] if (lb, wl, w) in agg else None
                 for wl, w in present]
        p99_y = [
            agg[(lb, wl, w)]["p99"]
            if (lb, wl, w) in agg and agg[(lb, wl, w)]["p99"] == agg[(lb, wl, w)]["p99"]
            else None
            for wl, w in present
        ]
        fig.add_trace(go.Bar(
            x=x_names, y=ops_y, name=lb, legendgroup=lb, marker_color=color,
            text=[_fmt_ops(v) if v is not None else "" for v in ops_y], textposition="outside",
        ), row=1, col=1)
        fig.add_trace(go.Bar(
            x=x_names, y=p99_y, name=lb, legendgroup=lb, showlegend=False, marker_color=color,
            text=[f"{v:.2f}" if v is not None else "N/A" for v in p99_y], textposition="outside",
        ), row=1, col=2)
    fig.update_yaxes(rangemode="tozero")
    fig.update_layout(
        barmode="group", height=335, margin=dict(l=50, r=25, t=36, b=75),
        legend=dict(orientation="h", y=-0.25),
    )
    return _render_chart(
        fig, f"chart-bar-{tid}",
        f"{ttitle} — Head-to-Head at {ref_w} Workers",
        first_chart,
    )


def build_snapshot_timeline_chart(wls, labels, snap_by_key, snap_series_by_key, ref_w,
                                  first_chart):
    """Per-second Throughput and Max Latency curves showing BGSAVE dips and recovery."""
    present = [
        wl for wl in wls
        if any(snap_series_by_key.get((lb, wl, ref_w)) for lb in labels)
    ]
    if not present:
        return ""
    rows = len(present)
    titles = []
    for wl in present:
        titles.append(f"{wl} — Throughput over Time (ops/s)")
        titles.append(f"{wl} — Max Latency over Time (ms)")
    vertical_spacing = min(0.16, 0.8 / (rows - 1)) if rows > 1 else 0.0
    fig = make_subplots(
        rows=rows, cols=2, subplot_titles=titles,
        horizontal_spacing=0.10, vertical_spacing=vertical_spacing,
    )
    for row_idx, wl in enumerate(present, 1):
        trig_markers = []
        max_sec = 0
        for li, lb in enumerate(labels):
            rounds = snap_series_by_key.get((lb, wl, ref_w)) or []
            if not rounds:
                continue
            by_sec_qps, by_sec_lat = {}, {}
            for pts in rounds:
                for sec, qps, lat in pts:
                    by_sec_qps.setdefault(sec, []).append(qps)
                    if lat is not None:
                        by_sec_lat.setdefault(sec, []).append(float(lat))
            secs = sorted(by_sec_qps)
            if not secs:
                continue
            max_sec = max(max_sec, secs[-1])
            qps_y = [st.median(by_sec_qps[s]) for s in secs]
            lat_y = [st.median(by_sec_lat[s]) if s in by_sec_lat else None for s in secs]

            snaps = snap_by_key.get((lb, wl, ref_w)) or []
            trigs = [
                float(s["snapshot"]["trigger_offset_s"])
                for s in snaps
                if (s.get("snapshot") or {}).get("trigger_offset_s") is not None
            ]
            comps = [
                float(s["snapshot"]["complete_offset_s"])
                for s in snaps
                if (s.get("snapshot") or {}).get("complete_offset_s") is not None
            ]
            befs = [
                float(s["before"]["avg_qps"])
                for s in snaps
                if (s.get("before") or {}).get("avg_qps")
            ]
            trig = st.median(trigs) if trigs else None
            comp = st.median(comps) if comps else None
            bef_avg = st.median(befs) if befs else None
            if trig is not None:
                trig_markers.append(trig)

            color = amr.COLORS[li % len(amr.COLORS)]
            qps_text = []
            for s, q in zip(secs, qps_y):
                rel = f" ({(q / bef_avg - 1.0) * 100.0:+.1f}% vs pre)" if bef_avg else ""
                qps_text.append(f"t={s}s: {_fmt_ops(q)} ops/s{rel}")
            lb_esc = html.escape(lb)
            fig.add_trace(go.Scatter(
                x=secs, y=qps_y, name=lb, legendgroup=lb, showlegend=(row_idx == 1),
                mode="lines+markers", marker=dict(size=4),
                line=dict(color=color, width=2),
                text=qps_text, hovertemplate="%{text}<extra>" + lb_esc + "</extra>",
            ), row=row_idx, col=1)
            fig.add_trace(go.Scatter(
                x=secs, y=lat_y, name=lb, legendgroup=lb, showlegend=False,
                mode="lines+markers", marker=dict(size=4),
                line=dict(color=color, width=2),
                hovertemplate="t=%{x}s: %{y:.2f} ms<extra>" + lb_esc + "</extra>",
            ), row=row_idx, col=2)

            if trig is not None:
                end_x = min(comp, float(secs[-1])) if comp is not None else float(secs[-1])
                if end_x > trig:
                    for col in (1, 2):
                        fig.add_vrect(
                            x0=trig, x1=end_x, fillcolor=color, opacity=0.09,
                            line_width=0, layer="below", row=row_idx, col=col,
                        )
                if comp is not None and comp <= float(secs[-1]):
                    for col in (1, 2):
                        fig.add_vline(
                            x=comp, line_dash="dot", line_color=color,
                            line_width=1.3, row=row_idx, col=col,
                        )
        if trig_markers:
            trig_line = st.median(trig_markers)
            for col in (1, 2):
                kw = {}
                if row_idx == 1 and col == 1:
                    kw = dict(annotation_text="BGSAVE start", annotation_position="top right")
                fig.add_vline(
                    x=trig_line, line_dash="dash", line_color="#475569",
                    line_width=1.5, row=row_idx, col=col, **kw,
                )
        fig.update_yaxes(rangemode="tozero", row=row_idx, col=1)
        fig.update_yaxes(rangemode="tozero", row=row_idx, col=2)
        if row_idx == rows:
            fig.update_xaxes(title_text="Elapsed time (s)", row=row_idx, col=1)
            fig.update_xaxes(title_text="Elapsed time (s)", row=row_idx, col=2)

    fig.update_layout(
        height=290 * rows + 60, margin=dict(l=55, r=25, t=38, b=55),
        legend=dict(orientation="h", y=-0.08),
    )
    return _render_chart(
        fig, "chart-snapshot-timeline",
        f"Per-Second Throughput & Max Latency During BGSAVE ({ref_w} Workers; "
        "shaded band = each store's snapshot window, dotted line = completion)",
        first_chart,
    )






MIN_MEMORY_DATASET_BYTES = 1024**3








def _theme_narrative(ttitle, wls, labels, agg, ref_w):
    """Auto-generate a concise data-backed takeaway sentence for one theme."""
    base = labels[0]
    lines = []
    for lb in labels[1:]:
        pairs = []
        for wl in wls:
            w = _wl_ref_worker(agg, labels, wl, ref_w)
            a, b = agg.get((lb, wl, w)), agg.get((base, wl, w))
            if a and b and a["ops"] > 0 and b["ops"] > 0:
                pairs.append((wl, a["ops"] / b["ops"], a["p99"], b["p99"]))
        if not pairs:
            continue
        gm = math.exp(st.mean(math.log(p[1]) for p in pairs))
        best = max(pairs, key=lambda p: p[1])
        lat_note = (
            f", p99 {best[2]:.2f} vs. {best[3]:.2f} ms"
            if best[2] == best[2] and best[3] == best[3]
            else ""
        )
        lines.append(
            f"<b>{html.escape(lb)}</b> averages <b>{gm:.2f}x</b> throughput vs. "
            f"{html.escape(base)} across {len(pairs)} {html.escape(ttitle.lower())} "
            f"workload(s) at {ref_w} workers (peak <b>{best[1]:.2f}x</b> on "
            f"<code>{html.escape(best[0])}</code>{lat_note})."
        )
    return " ".join(lines)


def _scorecard_rows(wls, labels, base, agg, ref_w, machine_scorecard):
    rows = []
    for wl in wls:
        w = _wl_ref_worker(agg, labels, wl, ref_w)
        b_cell = agg.get((base, wl, w))
        w_badge = f" <span class='badge cn'>{w}w</span>" if w != ref_w else ""
        row = [f"<td><code>{html.escape(wl)}</code>{w_badge}</td>"]
        machine_scorecard[wl] = {}
        for lb in labels:
            a = agg.get((lb, wl, w))
            if not a:
                row += ["<td class='num na'>N/A</td>", "<td class='num na'>–</td>"]
                continue
            rel = _rel_badge(a["ops"], b_cell["ops"]) if (lb != base and b_cell) else ""
            tint = ""
            if lb != base and b_cell and b_cell["ops"] > 0:
                pct = (a["ops"] / b_cell["ops"] - 1.0) * 100.0
                tint = " cell-up" if pct > 8.0 else (" cell-down" if pct < -8.0 else "")
            cli_busy = round(a["cli_busy"], 1) if a["cli_busy"] == a["cli_busy"] else None
            cli_idle = (
                round(a["cli_idle_min"], 1) if a["cli_idle_min"] == a["cli_idle_min"] else None
            )
            cli_host_busy = (
                round(a["cli_host_busy"], 1)
                if a.get("cli_host_busy") == a.get("cli_host_busy")
                and a.get("cli_host_busy") is not None
                else None
            )
            badges = []
            if a["saturated"]:
                badges.append("<span class='badge sat'>srv ≥95%</span>")
            if a["client_limited"]:
                tip = []
                if cli_busy is not None:
                    tip.append(f"worker {cli_busy:.0f}%")
                if cli_host_busy is not None:
                    tip.append(f"host avg {cli_host_busy:.0f}%")
                if cli_idle is not None:
                    tip.append(f"min idle {cli_idle:.0f}%")
                tip_attr = f" title='Client saturated ({', '.join(tip)})'" if tip else ""
                badges.append(f"<span class='badge cl'{tip_attr}>cli-lim</span>")
                tint = " cell-cl"
            elif a["client_near"]:
                badges.append("<span class='badge cn'>cli &gt;80%</span>")
            if a.get("short_drain"):
                badges.append("<span class='badge cl'>short &lt;10s</span>")
            srv_sum = round(a["srv_sum"], 1) if a["srv_sum"] == a["srv_sum"] else None
            ops_core = (
                round(a["ops_per_core"], 1)
                if a.get("ops_per_core") == a.get("ops_per_core")
                and a.get("ops_per_core") is not None
                else None
            )
            sub_parts = []
            if srv_sum and srv_sum > 0 and ops_core is not None:
                sub_parts.append(
                    f"{srv_sum / 100.0:.2f} srv cores &middot; {_fmt_ops(ops_core)}/core"
                )
            if a["client_limited"]:
                c_pct = cli_host_busy if cli_host_busy is not None else cli_busy
                if c_pct is not None:
                    sub_parts.append(f"client {c_pct:.0f}% busy")
            eff_sub = (
                f"<span class='sub'>{' &middot; '.join(sub_parts)}</span>"
                if sub_parts else ""
            )
            row.append(f"<td class='num{tint}'><b>{_fmt_ops(a['ops'])}</b>{rel}"
                       f"{''.join(badges)}{eff_sub}</td>")
            p50_v = round(a["p50"], 3) if a["p50"] == a["p50"] else None
            p99_v = round(a["p99"], 3) if a["p99"] == a["p99"] else None
            p999_v = round(a["p999"], 3) if a["p999"] == a["p999"] else None
            ds_p99_v = (
                round(a["ds_p99"], 3)
                if a.get("ds_p99") == a.get("ds_p99") and a.get("ds_p99") is not None
                else None
            )
            lat_cell = (
                f"{a['p99']:.2f} / {a['p999']:.2f} ms"
                if p99_v is not None and p999_v is not None
                else "<span class='na'>N/A</span>"
            )
            if ds_p99_v is not None and (p99_v is None or abs(ds_p99_v - p99_v) > 0.01):
                lat_cell += f"<span class='sub'>ds p99: {ds_p99_v:.2f} ms</span>"
            row.append(f"<td class='num'>{lat_cell}</td>")
            srv_busy = round(a["srv_busy"], 1) if a["srv_busy"] == a["srv_busy"] else None
            machine_scorecard[wl][lb] = {
                "ops_per_sec": round(a["ops"], 1),
                "p50_ms": p50_v,
                "p99_ms": p99_v,
                "p999_ms": p999_v,
                "ds_p99_ms": ds_p99_v,
                "srv_busy_pct": srv_busy,
                "srv_sum_pct": srv_sum,
                "ops_per_srv_core": ops_core,
                "cli_busy_pct": cli_busy,
                "cli_host_busy_pct": cli_host_busy,
                "cli_idle_min_pct": cli_idle,
                "ref_workers": w,
                "saturated": a["saturated"],
                "client_limited": a["client_limited"],
                "short_drain": bool(a.get("short_drain")),
            }
        rows.append("<tr>" + "".join(row) + "</tr>")
    return "".join(rows)


def render_card(out_dir, title, labels, agg, versions, snap_by_key,
                ref_workers=None, sweep_data=None, notes="", meta=None):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    meta = meta or {}
    server_configs = meta.get("server_configs") or {}
    cmd_coverage = meta.get("cmd_coverage") or {}
    host_info = meta.get("host_info") or {}
    snap_series = meta.get("snap_series") or {}
    unavailable = meta.get("unavailable") or {}
    diagnostics = meta.get("diagnostics") or {}
    warnings = " ".join(diagnostics.get("warnings", []))
    all_workers = sorted({w for (_, _, w) in agg})
    all_wls = sorted({wl for (_, wl, _) in agg})
    ref_w = _pick_ref_worker(agg, all_workers, ref_workers)
    base = labels[0]

    geomean = _geomean_ratio(agg, labels, all_wls, ref_w)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    pills = [
        f"<span class='pill'><b>{html.escape(lb)}</b>: "
        f"{html.escape('N/A' if lb in unavailable else ', '.join(sorted(versions.get(lb, {'?'}))))}"
        "</span>"
        for lb in labels
    ]
    pills.append(f"<span class='pill'>Ref workers: {ref_w}</span>")
    pills.append(f"<span class='pill'>Workloads: {len(all_wls)}</span>")

    kpis = []
    for lb in labels[1:]:
        gm = geomean.get(lb)
        if gm is not None:
            kpis.append(
                f"<div class='kpi'><div class='k'>{html.escape(lb)}"
                f"</div><div class='v'>{gm:.2f}x</div>"
                f"<div class='d'>Geometric mean throughput vs. {html.escape(base)} "
                f"at {ref_w}w</div></div>"
            )
    kpis.append(
        f"<div class='kpi'><div class='k'>Worker Counts Tested</div>"
        f"<div class='v'>{', '.join(map(str, all_workers))}</div>"
        f"<div class='d'>Baseline: {html.escape(base)}</div></div>"
    )

    # Group present workloads into self-contained thematic sections.
    active_themes = []
    seen = set()
    for tid, ttitle, tdesc, twhy, twls in THEMES:
        present = [wl for wl in twls if wl in all_wls]
        if present:
            active_themes.append((tid, ttitle, tdesc, twhy, present))
            seen.update(present)
    extra = [wl for wl in all_wls if wl not in seen]
    if extra:
        active_themes.append(("other", "Other Workloads", "Additional evaluated workloads.",
                              "Custom workloads outside the standard card themes.", extra))

    score_hdr = "".join(
        f"<th class='num'>{html.escape(lb)} ops/s</th>"
        f"<th class='num'>{html.escape(lb)} p99 / p99.9</th>"
        for lb in labels
    )

    # Executive overview summary table & TL;DR bullets (one row per theme, linking to section).
    overview_rows = []
    tldr_items = []
    for tid, ttitle, _, _, wls in active_themes:
        tgm = _geomean_ratio(agg, labels, wls, ref_w)
        cells = [
            f"<td><a href='#{tid}' style='color:#1d4ed8;font-weight:600;"
            f"text-decoration:none'>{html.escape(ttitle)}</a></td>",
            f"<td class='num'>{len(wls)}</td>",
        ]
        for lb in labels[1:]:
            r = tgm.get(lb)
            if r is None:
                cells.append("<td class='num na'>–</td>")
            else:
                cls = "up" if r > 1.08 else ("down" if r < 0.92 else "")
                tint = " cell-up" if r > 1.08 else (" cell-down" if r < 0.92 else "")
                cells.append(f"<td class='num{tint}'><span class='{cls}'>{r:.2f}x</span></td>")
                tldr_items.append(
                    f"<li><b>{html.escape(ttitle)}</b>: {html.escape(lb)} achieves "
                    f"<b>{r:.2f}x</b> geometric-mean throughput vs. {html.escape(base)} "
                    f"across {len(wls)} workload(s) at {ref_w} workers.</li>"
                )
        overview_rows.append("<tr>" + "".join(cells) + "</tr>")

    first_chart = True
    overview_chart = build_overview_bar_chart(active_themes, labels, agg, ref_w, first_chart)
    if overview_chart:
        first_chart = False

    # Build thematic sections (each with context, takeaway, bar chart, table & scaling curves).
    machine_scorecard = {}
    machine_snapshot = {}
    theme_sections = []

    for tid, ttitle, tdesc, twhy, wls in active_themes:
        narr = _theme_narrative(ttitle, wls, labels, agg, ref_w)
        sec = [
            f"<section class='mc-sec' id='{tid}'>",
            f"<h2>{html.escape(ttitle)}</h2>",
            f"<p><b>Scope:</b> {html.escape(tdesc)}</p>",
            f"<p class='why'><b>Why it matters:</b> {html.escape(twhy)}</p>",
        ]
        if any(wl in wl_lib.ASYNQ for wl in wls):
            sec.append(f"<p class='why'>{html.escape(wl_lib.ASYNQ_METRIC_NOTE)}</p>")
        if narr:
            sec.append(f"<div class='takeaway'><b>Key finding:</b> {narr}</div>")

        bar_html = build_theme_bar_chart(tid, ttitle, wls, labels, agg, ref_w, first_chart)
        if bar_html:
            sec.append(f"<div class='chart-box'>{bar_html}</div>")
            first_chart = False

        sec += [
            f"<h3>Detailed Scorecard at {ref_w} Server Workers</h3>",
            "<table><thead><tr><th>Workload</th>" + score_hdr + "</tr></thead><tbody>",
            _scorecard_rows(wls, labels, base, agg, ref_w, machine_scorecard),
            "</tbody></table>",
        ]

        # Snapshot theme embeds the BGSAVE timeline plus before/during/after & CoW breakdown.
        if tid == "snapshots":
            tl_html = build_snapshot_timeline_chart(
                wls, labels, snap_by_key, snap_series, ref_w, first_chart,
            )
            srows = []
            for wl in wls:
                for lb in labels:
                    snaps = snap_by_key.get((lb, wl, ref_w))
                    if not snaps:
                        continue
                    s = snaps[0]
                    machine_snapshot.setdefault(wl, {})[lb] = s
                    sn = s.get("snapshot") or {}
                    bef, dur = s.get("before") or {}, s.get("during") or {}
                    chg = s.get("qps_change_during_pct")
                    srows.append(
                        f"<tr><td><code>{html.escape(wl)}</code></td>"
                        f"<td>{html.escape(lb)}</td>"
                        f"<td class='num'>{_fmt_ops(bef.get('avg_qps'))}</td>"
                        f"<td class='num'>{_fmt_ops(dur.get('avg_qps'))}"
                        f"{f' ({chg:+.1f}%)' if chg is not None else ''}</td>"
                        f"<td class='num'>{_fmt_ops(dur.get('min_1s_qps'))}</td>"
                        f"<td class='num'>{dur.get('max_latency_ms') or '–'} ms</td>"
                        f"<td class='num'>{sn.get('duration_s') or '–'} s</td>"
                        f"<td class='num'>{_fmt_bytes(sn.get('rdb_last_cow_size'))}</td></tr>"
                    )
            if tl_html or srows:
                sec.append(f"<h3>Background Snapshot Impact (BGSAVE, {ref_w} Workers)</h3>")
            if tl_html:
                sec.append(f"<div class='chart-box'>{tl_html}</div>")
                first_chart = False
            if srows:
                sec += [
                    "<table><thead><tr><th>Workload</th><th>Store</th>"
                    "<th class='num'>Before QPS</th><th class='num'>During Avg QPS</th>"
                    "<th class='num'>Worst 1s QPS</th><th class='num'>During Max Spike</th>"
                    "<th class='num'>Duration</th><th class='num'>CoW Memory</th>"
                    "</tr></thead><tbody>",
                    "".join(srows), "</tbody></table>",
                ]

        # SLO frontier chart for any workloads of this theme present in sweep_data.
        if sweep_data:
            slo_html = build_slo_charts(
                sweep_data, labels, first_chart, only_wls=set(wls),
                div_id=f"chart-slo-{tid}",
            )
            if slo_html:
                sec.append(f"<div class='chart-box'>{slo_html}</div>")
                first_chart = False

        # Core scaling chart for this theme.
        ch = build_scaling_chart(ttitle, wls, labels, agg, all_workers, first_chart)
        if ch:
            sec.append(f"<div class='chart-box'>{ch}</div>")
            first_chart = False

        sec.append("</section>")
        theme_sections.append("".join(sec))

    spec_rows = []
    for wl in all_wls:
        load_strs = []
        for lb in labels:
            a = agg.get((lb, wl, ref_w))
            if a and a.get("load"):
                load_strs.append(a["load"])
                break
        load_col = load_strs[0] if load_strs else "–"
        cmds_col = cmd_coverage.get(wl, "–")
        spec_rows.append(
            f"<tr><td><code>{html.escape(wl)}</code></td>"
            f"<td>{html.escape(_category_for(wl))}</td>"
            f"<td><code>{html.escape(load_col)}</code></td>"
            f"<td><code>{html.escape(cmds_col)}</code></td>"
            f"<td>{html.escape(wl_lib.spec(wl) or 'custom workload')}</td></tr>"
        )

    srv_cfg_rows = []
    for lb in labels:
        if lb in unavailable:
            srv_cfg_rows.append(
                f"<tr><td><b>{html.escape(lb)}</b></td><td>N/A</td>"
                "<td>Unsupported</td>"
                f"<td><code>{html.escape(unavailable[lb])}</code></td></tr>"
            )
            continue
        cfgs = server_configs.get(lb) or []
        vers = ", ".join(sorted(versions.get(lb, {"?"})))
        if not cfgs:
            srv_cfg_rows.append(
                f"<tr><td><b>{html.escape(lb)}</b></td><td>{html.escape(vers)}</td>"
                "<td>–</td><td>–</td></tr>"
            )
            continue
        for c in cfgs:
            srv_cfg_rows.append(
                f"<tr><td><b>{html.escape(lb)}</b></td>"
                f"<td>{html.escape(vers)}</td>"
                f"<td><code>{html.escape(c['threading'])}</code></td>"
                f"<td><code>{html.escape(c['flags'])}</code></td></tr>"
            )

    env_items = []
    if host_info.get("srv_masks"):
        env_items.append(
            f"<li><b>Server CPU pinning:</b> "
            f"<code>{html.escape(', '.join(sorted(host_info['srv_masks'])))}</code></li>"
        )
    if host_info.get("cli_masks"):
        masks = sorted(amr.cpu_ranges(m) for m in host_info["cli_masks"] if m)
        if masks:
            env_items.append(
                f"<li><b>Client CPU pinning:</b> "
                f"<code>{html.escape(', '.join(masks))}</code></li>"
            )
    if host_info.get("memtier_version"):
        env_items.append(
            f"<li><b>memtier_benchmark:</b> "
            f"<code>{html.escape(host_info['memtier_version'])}</code></li>"
        )
    # Floating sticky tabs: Overview, each active theme, and Methodology.
    tabs = [("overview", "Overview")]
    for tid, ttitle, _, _, _ in active_themes:
        tabs.append((tid, ttitle))
    tabs.append(("methodology", "Methodology"))
    tab_links = "".join(f"<a href='#{sid}'>{html.escape(lbl)}</a>" for sid, lbl in tabs)

    ver_str = "; ".join(
        f"{lb}: {'N/A' if lb in unavailable else ', '.join(sorted(versions.get(lb, {'?'})))}"
        for lb in labels
    )
    info_cards = [
        f"<div class='info-card'><div class='label'>Stores Compared</div>"
        f"<div class='val'>{', '.join(html.escape(lb) for lb in labels)}</div></div>",
        f"<div class='info-card'><div class='label'>Versions &amp; Builds</div>"
        f"<div class='val'>{html.escape(ver_str)}</div></div>",
        f"<div class='info-card'><div class='label'>Worker Counts</div>"
        f"<div class='val'>{', '.join(map(str, all_workers))} (ref: {ref_w})</div></div>",
        f"<div class='info-card'><div class='label'>Coverage</div>"
        f"<div class='val'>{len(all_wls)} workloads across {len(active_themes)} themes"
        f"</div></div>",
    ]
    ov_hdr = "".join(
        f"<th class='num'>{html.escape(lb)}</th>"
        for lb in labels[1:]
    )

    parts = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>",
        "<div class='topbar'><div class='hero'>",
        f"<div class='eyebrow'>Datastore Card &middot; Published {now_iso}</div>",
        f"<h1>{html.escape(title)}</h1>",
        "<p class='lead'>Standardized Datastore Card comparing throughput, tail latency "
        "(p99 / p99.9), core scaling, background snapshots, and production "
        "frameworks across in-memory datastores.</p>",
        "<div class='hero-actions'>"
        + "".join(pills)
        + "<a class='btn-link' href='card.json'>View JSON</a></div>",
        "</div></div>",
        f"<nav class='tabbar' aria-label='Card sections'><div class='tabbar-inner'>"
        f"{tab_links}</div></nav>",
        "<div class='wrap'>",
        "<section class='mc-sec' id='overview'>",
        "<h2>Overview &amp; Executive Summary</h2>",
        f"<div class='info-grid'>{''.join(info_cards)}</div>",
        f"<div class='cards'>{''.join(kpis)}</div>",
        (f"<div class='note'><b>Comparability:</b> {html.escape(warnings)}</div>" if warnings else ""),
        (f"<div class='note'>{notes}</div>" if notes else ""),
        (f"<div class='takeaway'><b>TL;DR Highlights</b><ul>{''.join(tldr_items)}</ul></div>"
         if tldr_items else ""),
        (f"<div class='chart-box'>{overview_chart}</div>" if overview_chart else ""),
        f"<h3>Summary by Theme vs. {html.escape(base)} (at {ref_w} Server Workers)</h3>",
        "<table><thead><tr><th>Theme</th><th class='num'>Workloads</th>"
        + ov_hdr + "</tr></thead><tbody>",
        "".join(overview_rows), "</tbody></table></section>",
        "".join(theme_sections),
    ]
    parts += [
        "<section class='mc-sec' id='methodology'>",
        "<h2>Methodology &amp; Limitations</h2>",
        "<h3>Server Configuration &amp; Threading Model</h3>",
        "<table><thead><tr><th>Store</th><th>Version</th><th>Threading / Workers</th>"
        "<th>Server Flags</th></tr></thead><tbody>",
        "".join(srv_cfg_rows), "</tbody></table>",
        ("<h3>Test Environment</h3><ul>" + "".join(env_items) + "</ul>" if env_items else ""),
        _diagnostics_table(diagnostics, ref_w),
        "<h3>Guardrails &amp; Flags</h3>",
        "<p class='note'>Values are medians across interleaved rounds. Prefill runs to 100% "
        "completion outside the timed measurement window. Cells flagged <code>srv ≥95%</code> "
        "indicate a saturated server worker (including Valkey's single main execution thread "
        "or <code>io_thd_*</code>, and Dragonfly's <code>Proactor*</code> threads); "
        "<code>cli-lim</code> indicates client saturation (client thread ≥90% CPU or client "
        "CPU ≤5% idle). Deltas are highlighted outside ±8% against the baseline store. "
        "<code>N/A</code> denotes workloads not supported or not run on a store.</p>",
        "<details class='spec-toggle'><summary>"
        "Workload Specifications &amp; Observed Commands"
        f"<span class='spec-hint'>{len(spec_rows)} workloads</span></summary>"
        "<table><thead><tr><th>Workload</th><th>Theme</th>"
        "<th>Load (t/c/p)</th><th>Top Commands (INFO)</th><th>Specification</th></tr>"
        "</thead><tbody>", "".join(spec_rows), "</tbody></table></details></section>",
        "</div>", SCROLL_SPY_JS, "</body></html>\n",
    ]

    (out / "card.html").write_text("".join(parts))
    card_json = {
        "title": title,
        "generated_at": now_iso,
        "ref_workers": ref_w,
        "workers": all_workers,
        "labels": labels,
        "versions": {lb: sorted(versions.get(lb, set())) for lb in labels},
        "server_configs": server_configs,
        "unavailable": unavailable,
        "diagnostics": diagnostics or None,
        "command_coverage": cmd_coverage,
        "metric_semantics": {
            wl: {
                "throughput": "handler_invocations",
                "latency": None if wl == "asynq_bulk_drain" else "enqueue_to_handler_pickup",
                "acknowledged_completions_observed": False,
            }
            for wl in all_wls if wl in wl_lib.ASYNQ
        },
        "geomean_vs_base": geomean,
        "scorecard": machine_scorecard,
        "snapshot": machine_snapshot,
        "sweep": sweep_data,
    }
    (out / "card.json").write_text(json.dumps(card_json, indent=2) + "\n")
    return card_json


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--title", default="In-Memory Datastore Card")
    parser.add_argument("--ref-workers", type=int, default=None)
    parser.add_argument("--sweep", default="", help="Optional sweep.json from slo_sweep.sh")
    parser.add_argument("--notes", default="", help="Optional HTML note fragment")
    parser.add_argument(
        "--unavailable",
        action="append",
        default=[],
        metavar="LABEL=REASON",
        help="Include a backend as N/A when the supplied build cannot run card workloads",
    )
    parser.add_argument("out_dir")
    parser.add_argument("specs", nargs="+", help="LABEL=EXPERIMENT_DIRS:RUN_LABEL ...")
    args = parser.parse_args(argv)

    sweep_data = json.loads(Path(args.sweep).read_text()) if args.sweep else None
    labels, agg, versions, snap_map, meta = collect_card_data(
        args.specs, Path(args.out_dir)
    )
    meta["unavailable"] = {}
    for spec in args.unavailable:
        label, sep, reason = spec.partition("=")
        if not sep or not label or not reason:
            parser.error("--unavailable requires LABEL=REASON")
        if label in labels:
            parser.error(f"--unavailable label {label!r} already has results")
        labels.append(label)
        meta["unavailable"][label] = reason
    render_card(
        args.out_dir, args.title, labels, agg, versions, snap_map,
        ref_workers=args.ref_workers, sweep_data=sweep_data, notes=args.notes, meta=meta,
    )
    print(f"Wrote {Path(args.out_dir) / 'card.html'} and card.json")


if __name__ == "__main__":
    sys.exit(main())

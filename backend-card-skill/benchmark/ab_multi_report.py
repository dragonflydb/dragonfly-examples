#!/usr/bin/env python3
"""One HTML page comparing several servers measured with ab.sh experiments.

Usage: ab_multi_report.py [--binaries TSV] [--notes HTML] [--summary HTML] [--workloads "A B"]
                          [--planned "A B"] OUT_DIR TITLE LABEL=EXPERIMENT_DIRS:RUN_LABEL ...
The first LABEL is the base for "change vs" columns. RUN_LABEL is the ab.sh variant label
(the r<round>-<RUN_LABEL> directories). EXPERIMENT_DIRS is one ab.sh experiment directory or
a comma-separated list; globs are allowed (their workloads are merged, a workload in two
directories is an error). Throughput is Count / configured seconds; per (workload, workers)
the page shows the median over rounds and the [min-max] range.
Each LABEL must match at least one completed run.
Server CPU: pidstat averages; "busiest" is the busiest worker thread (Proactor* for Dragonfly,
valkey-server/redis-server and io_thd_* for Valkey/Redis) and "sum" the whole process.
memtier CPU: busiest client thread and the process sum. A run is client-limited when a
memtier thread averages >= 90% CPU or a client CPU it ran on is <= 5% idle; a server is
saturated when its busiest worker averages >= 95% CPU. A cell is "client > 80%" when it is
not client-limited, its server is not saturated and its busiest memtier thread (median of
the rounds) is above 80% CPU, the limit calibrate.sh accepts: the load generator was close
to its limit while the server had headroom.
Split workloads (GET readers and SET writers as two memtier processes, see workloads.py) get
their own charts and tables; the report lists workloads in the library's report order.
--binaries: TSV label, server, path, sha256, version, flags (shown in the header).
The experiments table names each label's server version from INFO or the binary path.
--notes, --summary: HTML fragments for the header and the results summary.
--planned: workloads still expected; listed in the contents before they have data.
"""
import argparse
import glob
import hashlib
import html
import json
import os
import re
import shlex
import statistics as st
import sys
from datetime import datetime, timezone
from pathlib import Path

import plotly.graph_objects as go
from plotly.subplots import make_subplots

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import workloads as wl_lib  # noqa: E402  (the benchmark library: order, specs, split layout)

COLORS = ["#0072b2", "#e69f00", "#009e73", "#cc79a7", "#56b4e9", "#d55e00"]
CLIENT_THREAD_LIMIT = 90.0
CLIENT_IDLE_LIMIT = 5.0

# The busiest memtier thread calibrate.sh accepts (CALIB_CLIENT_MAX).
CLIENT_NEAR_LIMIT = 80.0
SERVER_SATURATED = 95.0
NAN = float("nan")
SPLIT_KEYS = ("get_ops", "set_ops", "w_p50", "w_p99", "w_p999")


def nmax(a, b):
    return b if a != a else a if b != b else max(a, b)


def nmin(a, b):
    return b if a != a else a if b != b else min(a, b)


def pidstat_rows(path):
    """Yields (tgid, tid, name, %cpu) from the CPU section's Average lines."""
    if not path.exists():
        return
    for line in path.read_text(errors="replace").splitlines():
        f = line.split()
        if len(f) == 11 and f[0] == "Average:" and f[1] != "UID":
            yield f[2], f[3], f[10].removeprefix("|__"), float(f[8])


def worker_thread(server, name):
    if server in ("valkey", "redis"):
        return name in ("valkey-server", "redis-server") or name.startswith("io_thd")
    return name.startswith("Proactor")


def server_cpu(path, server):
    rows = list(pidstat_rows(path))
    workers = [cpu for tgid, tid, name, cpu in rows if tid != "-" and worker_thread(server, name)]
    total = [cpu for tgid, tid, name, cpu in rows if tid == "-"]
    return dict(srv_busy=max(workers, default=float("nan")),
                srv_workers=len(workers), srv_sum=total[0] if total else sum(workers))


def client_cpu(path, host_path):
    rows = list(pidstat_rows(path))
    threads = [cpu for tgid, tid, name, cpu in rows if tid != "-" and tgid == "-"]
    total = [cpu for tgid, tid, name, cpu in rows if tid == "-"]
    idle = []
    if host_path.exists():
        for line in host_path.read_text(errors="replace").splitlines():
            f = line.split()
            if len(f) >= 12 and f[0] == "Average:" and f[1].isdigit():
                idle.append(float(f[-1]))
    host_busy = (100.0 - st.mean(idle)) if idle else float("nan")
    return dict(cli_busy=max(threads, default=float("nan")),
                cli_sum=total[0] if total else sum(threads),
                cli_idle_min=min(idle, default=float("nan")),
                cli_host_busy=host_busy)


def commands(run_dir):
    """Maps json tag -> (threads, conns, pipeline, client cpus) from commands.txt.

    A split run has two lines: the readers and the corresponding writer run.
    """
    out = {}
    path = run_dir / "commands.txt"
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        args = shlex.split(line)
        if not args:
            continue
        get = lambda flag: args[args.index(flag) + 1] if flag in args else ""
        cpus = ""
        if args[0] == "taskset":
            cpus, args = args[2], args[3:]
        elif "--cpuset-cpus" in args:
            cpus = get("--cpuset-cpus")
        tag = Path(get("--json-out-file")).name.removesuffix(".json")
        out[tag] = (get("-t"), get("-c"), get("--pipeline"), cpus)
    return out


def _num(val):
    return NAN if val is None else float(val)


def memtier(path):
    data = json.loads(path.read_text())
    t = data["ALL STATS"]["Totals"]
    pl = t["Percentile Latencies"]
    series = t.get("Time-Serie", {})
    after = [float(v["Max Latency"]) for k, v in series.items()
             if int(k) >= 1 and v.get("Max Latency") is not None]
    mx = _num(t.get("Max Latency"))
    fw = data.get("framework_stats") or {}
    ds = fw.get("datastore_latency_ms") or {}
    ds_p99 = _num(ds.get("p99")) if ds.get("count", 0) else NAN
    elapsed_s = _num(fw.get("elapsed_seconds"))
    short_drain = (
        fw.get("mode") == "drain" and elapsed_s == elapsed_s and elapsed_s < 10.0
    )
    return dict(ops=t["Count"] / data["configuration"]["test_time"], p50=_num(pl.get("p50.00")),
                p99=_num(pl.get("p99.00")), p999=_num(pl.get("p99.90")), max=mx,
                max1=max(after) if after else mx, ds_p99=ds_p99, short_drain=short_drain)


def memtier_version(run):
    """Return the recorded memtier version, or indicate that it was not recorded."""
    path = run / "memtier_version.txt"
    if not path.exists():
        return "not recorded"
    m = re.search(r"(?:v=|memtier_benchmark )(\d+\.\d+\.\d+)", path.read_text())
    return m[1] if m else path.read_text().strip()[:40] or "?"


SERVER_NAMES = dict(
    dragonfly="Dragonfly",
    **{"dragonfly-lattice": "Dragonfly-Lattice"},
    valkey="Valkey",
    redis="Redis",
)


def manifest_binary(text, run_label):
    """The binary path recorded for RUN_LABEL in an ab.sh/local_ab.sh manifest, or ""."""
    section = text.partition("\nbinaries:\n")[2]
    for line in section.splitlines():
        f = line.split()
        if len(f) >= 3 and f[0] == f"{run_label}:":
            return f[2]
    return ""


def server_version(run, server, binary):
    """Return the version reported in INFO or encoded in the binary path."""
    name = SERVER_NAMES.get(server, server)
    info_server = "dragonfly" if server == "dragonfly-lattice" else server
    for info in sorted(run.glob(f"{server}_t*.info.txt")):
        m = re.search(rf"^{info_server}_version:(\S+)", info.read_text(errors="replace"), re.M)
        if m:
            return f"{name} {m[1]}"
    m = re.search(rf"{server}-(v?\d[\w.]*)", binary)
    return f"{name} {m[1]}" if m else f"{name} (version not recorded)"


def collect(label, exp, run_label, out_dir):
    """Returns {(workload, workers): [run dict, ...]} for one label."""
    res = {}
    binary = manifest_binary(manifest(exp), run_label)
    for status in sorted(exp.glob(f"*/r*-{run_label}/STATUS")):
        run = status.parent
        if not status.read_text().startswith("COMPLETE"):
            continue
        cmds = commands(run)
        slot = (run / "slot.txt").read_text() if (run / "slot.txt").exists() else ""
        srv_mask = re.search(r"server_cpus=(\S*)", slot)
        for js in sorted(run.glob("*_t*.json")):
            m = re.fullmatch(
                r"(dragonfly|dragonfly-lattice|valkey|redis)_t(\d+)", js.name[:-5]
            )
            if not m:
                continue
            server, w = m[1], int(m[2])
            tag = js.name[:-5]
            r = dict(label=label, server=server, round=run.name.split("-", 1)[0],
                     run=os.path.relpath(run / "report.html", out_dir),
                     has_report=(run / "report.html").exists(),
                     date=status.read_text().split(" at ", 1)[-1].strip(),
                     srv_mask=srv_mask[1] if srv_mask else "", exp=str(exp),
                     memtier_version=memtier_version(run),
                     version=server_version(run, server, binary))
            r.update(memtier(js))
            r.update(server_cpu(run / f"{tag}.server-cpu.txt", server))
            r.update(client_cpu(run / f"{tag}.client-cpu.txt", run / f"{tag}.client-host-cpu.txt"))
            t, c, p, cpus = cmds.get(tag, ("", "", "", ""))
            r.update(threads=t, conns=c, pipeline=p, cli_mask=cpus, split=False, w_threads="",
                     w_conns="", w_pipeline="", w_mask="", w_max=NAN, w_max1=NAN,
                     **{k: NAN for k in SPLIT_KEYS})
            writer = run / f"{tag}.writer.json"
            if writer.exists():
                # Split run: js holds the readers (GET), writer the writers (SET). Throughput
                # is their sum; client load covers both memtier processes.
                wr = memtier(writer)
                wc = client_cpu(run / f"{tag}.writer.client-cpu.txt",
                                run / f"{tag}.writer.client-host-cpu.txt")
                wt, wn, wp, wcpus = cmds.get(f"{tag}.writer", ("", "", "", ""))
                r.update(split=True, get_ops=r["ops"], set_ops=wr["ops"],
                         ops=r["ops"] + wr["ops"], w_p50=wr["p50"], w_p99=wr["p99"],
                         w_p999=wr["p999"], w_max=wr["max"], w_max1=wr["max1"],
                         w_threads=wt, w_conns=wn, w_pipeline=wp, w_mask=wcpus,
                         cli_busy=nmax(r["cli_busy"], wc["cli_busy"]),
                         cli_sum=r["cli_sum"] + wc["cli_sum"],
                         cli_idle_min=nmin(r["cli_idle_min"], wc["cli_idle_min"]),
                         cli_host_busy=nmax(r["cli_host_busy"], wc["cli_host_busy"]))
            r["client_limited"] = (r["cli_busy"] >= CLIENT_THREAD_LIMIT or
                                   r["cli_idle_min"] <= CLIENT_IDLE_LIMIT or
                                   r["cli_host_busy"] >= CLIENT_THREAD_LIMIT)
            res.setdefault((run.parent.name, w), []).append(r)
    return res


def med(rs, key):
    vals = [r[key] for r in rs if r[key] == r[key]]
    return st.median(vals) if vals else float("nan")


def nanmax(values):
    values = [v for v in values if v == v]
    return max(values) if values else NAN


def aggregate(rs):
    a = {k: med(rs, k) for k in ("ops", "p50", "p99", "p999", "ds_p99", "srv_busy", "srv_sum",
                                 "cli_busy", "cli_sum", "cli_idle_min", "cli_host_busy")
         + SPLIT_KEYS}
    split = [r for r in rs if r["split"]]
    srv_cores = a["srv_sum"] / 100.0 if (a["srv_sum"] == a["srv_sum"] and a["srv_sum"] > 0) else NAN
    ops_per_core = a["ops"] / srv_cores if (srv_cores == srv_cores and srv_cores > 0) else NAN
    a.update(n=len(rs), ops_min=min(r["ops"] for r in rs), ops_max=max(r["ops"] for r in rs),
             max=nanmax(r["max"] for r in rs), max1=nanmax(r["max1"] for r in rs),
             client_limited=any(r["client_limited"] for r in rs),
             short_drain=any(r.get("short_drain") for r in rs),
             ops_per_core=ops_per_core,
             saturated=a["srv_busy"] >= SERVER_SATURATED, runs=rs,
             load="/".join(dict.fromkeys(f"{r['threads']}/{r['conns']}/{r['pipeline']}"
                                         for r in rs)),
             cli_mask=",".join(sorted({r["cli_mask"] for r in rs})),
             srv_mask=",".join(sorted({r["srv_mask"] for r in rs})),
             split=bool(split), w_max=nanmax(r["w_max"] for r in rs),
             w_max1=nanmax(r["w_max1"] for r in rs),
             w_load="/".join(dict.fromkeys(f"{r['w_threads']}x{r['w_conns']}" for r in split)),
             w_mask=",".join(sorted({r["w_mask"] for r in split})))
    a["client_near"] = (not a["client_limited"] and not a["saturated"]
                        and a["cli_busy"] > CLIENT_NEAR_LIMIT)
    return a


def fmt(x, spec=",.0f"):
    return "–" if x != x else format(x, spec)


def cpu_ranges(mask):
    """'0,1,2,3,8' -> '0-3,8'; a mask that does not parse is returned unchanged."""
    cpus = set()
    try:
        for part in mask.split(","):
            lo, _, hi = part.partition("-")
            cpus.update(range(int(lo), int(hi or lo) + 1))
    except ValueError:
        return mask
    groups = []
    for c in sorted(cpus):
        if groups and c == groups[-1][1] + 1:
            groups[-1][1] = c
        else:
            groups.append([c, c])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in groups)


def chart(wl, labels, agg, workers, metric, load_js):
    split = any(a["split"] for (_, name, _), a in agg.items() if name == wl)
    if metric == "throughput":
        titles = ["Total throughput (GET+SET, ops/s)" if split else "Throughput (ops/s)"]
    elif metric == "latency":
        titles = (["Readers' GET p99 (ms)", "Writers' SET p99 (ms)"] if split
                  else ["p99 latency (ms)"])
    else:
        titles = ["Busiest server worker thread (%CPU)"]
    titles = [f"{html.escape(wl)}: {title}" for title in titles]
    cols = len(titles)
    fig = make_subplots(rows=1, cols=cols, horizontal_spacing=0.07, subplot_titles=titles)
    for i, label in enumerate(labels):
        xs = [w for w in workers if (label, wl, w) in agg]
        a = [agg[label, wl, w] for w in xs]
        color = COLORS[i % len(COLORS)]
        common = dict(x=[str(w) for w in xs], name=label, legendgroup=label,
                      line=dict(color=color), mode="lines+markers")
        if metric == "throughput":
            fig.add_trace(go.Scatter(y=[x["ops"] for x in a], error_y=dict(
                type="data", visible=True, symmetric=False,
                array=[x["ops_max"] - x["ops"] for x in a],
                arrayminus=[x["ops"] - x["ops_min"] for x in a]), **common), row=1, col=1)
        elif metric == "latency":
            for col, key in enumerate(["p99", "w_p99"] if split else ["p99"], 1):
                fig.add_trace(go.Scatter(y=[x[key] for x in a], showlegend=col == 1,
                                        **common), row=1, col=col)
        else:
            fig.add_trace(go.Scatter(y=[x["srv_busy"] for x in a], **common), row=1, col=1)
    for col in range(1, cols + 1):
        fig.update_xaxes(title_text="server workers", type="category", row=1, col=col)
    fig.update_yaxes(rangemode="tozero")
    if metric == "server-cpu":
        fig.update_yaxes(range=[0, 105], row=1, col=1)
    fig.update_layout(height=380, margin=dict(l=40, r=20, t=50, b=40),
                      legend=dict(orientation="h", y=-0.2))

    # The first chart loads plotly.js from the CDN, so report.html is one small portable file.
    return fig.to_html(full_html=False, include_plotlyjs="cdn" if load_js else False,
                       div_id=f"chart-{metric}-{wl}")


def rel_span(value, base_value):
    """Change vs the base label, coloured outside the ±8% display threshold."""
    if not base_value or value != value or base_value != base_value:
        return ""
    d = (value / base_value - 1) * 100
    cls = "up" if d > 8 else "down" if d < -8 else ""
    return f"<span class='{cls}'>{d:+.1f}%</span>"


def flag_spans(a):
    flags = []
    if a["saturated"]:
        flags.append("<span class='sat'>server ≥95%</span>")
    if a["client_limited"]:
        flags.append("<span class='cl'>client-limited</span>")
    if a["client_near"]:
        flags.append("<span class='cn'>client &gt;80%</span>")
    return " ".join(flags)


def run_links(a):
    return " ".join(
        f"<a href='{html.escape(r['run'])}'>{r['round']}</a>" if r["has_report"] else
        f"<a href='{html.escape(os.path.dirname(r['run']))}/'>{r['round']}</a>"
        for r in sorted(a["runs"], key=lambda r: r["round"]))


def table_split(wl, labels, agg, workers, base):
    """Split workloads: GET readers and SET writers are separate memtier processes."""
    head = ("<tr><th rowspan='2'>workers</th><th rowspan='2'>server</th>"
            "<th rowspan='2'>total ops/s (GET+SET, median)</th><th rowspan='2'>range</th>"
            f"<th rowspan='2'>vs {html.escape(base)}</th>"
            "<th colspan='2'>ops/s (vs base)</th><th colspan='4'>readers: GET latency (ms)</th>"
            "<th colspan='4'>writers: SET latency (ms)</th><th colspan='2'>server CPU %</th>"
            "<th colspan='3'>memtier (both processes)</th>"
            "<th rowspan='2'>load: readers t/c/p, writers t×c</th><th rowspan='2'>flags</th>"
            "<th rowspan='2'>runs</th></tr>"
            "<tr><th>GET</th><th>SET</th><th>p50</th><th>p99</th><th>p99.9</th>"
            "<th>max after 1st s</th><th>p50</th><th>p99</th><th>p99.9</th>"
            "<th>max after 1st s</th><th>busiest</th><th>sum</th><th>busiest %</th>"
            "<th>sum %</th><th>min idle %</th></tr>")
    rows = [head]
    for w in workers:
        b = agg.get((base, wl, w))
        for i, label in enumerate(labels):
            a = agg.get((label, wl, w))
            if not a:
                continue
            rel = rel_span(a["ops"], b["ops"]) if b and label != base else ""
            get_rel = rel_span(a["get_ops"], b["get_ops"]) if b and label != base else ""
            set_rel = rel_span(a["set_ops"], b["set_ops"]) if b and label != base else ""
            sep = " class='grp'" if i == 0 else ""
            rows.append(
                f"<tr{sep}><td>{w if i == 0 else ''}</td><td>{html.escape(label)}</td>"
                f"<td class='n'>{fmt(a['ops'])}</td>"
                f"<td class='n small'>{fmt(a['ops_min'])}–{fmt(a['ops_max'])}</td>"
                f"<td class='n'>{rel}</td>"
                f"<td class='n'>{fmt(a['get_ops'])} {get_rel}</td>"
                f"<td class='n'>{fmt(a['set_ops'])} {set_rel}</td>"
                f"<td class='n'>{fmt(a['p50'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['p99'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['p999'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['max1'], '.2f')}</td>"
                f"<td class='n'>{fmt(a['w_p50'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['w_p99'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['w_p999'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['w_max1'], '.2f')}</td>"
                f"<td class='n'>{fmt(a['srv_busy'], '.1f')}</td>"
                f"<td class='n'>{fmt(a['srv_sum'], '.0f')}</td>"
                f"<td class='n'>{fmt(a['cli_busy'], '.1f')}</td>"
                f"<td class='n'>{fmt(a['cli_sum'], '.0f')}</td>"
                f"<td class='n'>{fmt(a['cli_idle_min'], '.1f')}</td>"
                f"<td class='n'>{html.escape(a['load'])}, {html.escape(a['w_load'])}</td>"
                f"<td>{flag_spans(a)}</td><td>{run_links(a)}</td></tr>")
    return "<div class='wide'><table>" + "\n".join(rows) + "</table></div>"


def table(wl, labels, agg, workers, base):
    if any(a["split"] for (_, name, _), a in agg.items() if name == wl):
        return table_split(wl, labels, agg, workers, base)
    head = ("<tr><th>workers</th><th>server</th><th>ops/s (median)</th><th>range</th>"
            f"<th>vs {html.escape(base)}</th><th>p50</th><th>p99</th><th>p99.9</th>"
            "<th>max after 1st s</th><th>max</th><th>srv busiest %</th><th>srv sum %</th>"
            "<th>memtier busiest %</th><th>memtier sum %</th><th>client min idle %</th>"
            "<th>load t/c/p</th><th>flags</th><th>runs</th></tr>")
    rows = [head]
    for w in workers:
        b = agg.get((base, wl, w))
        for i, label in enumerate(labels):
            a = agg.get((label, wl, w))
            if not a:
                continue
            rel = rel_span(a["ops"], b["ops"]) if b and label != base else ""
            sep = " class='grp'" if i == 0 else ""
            rows.append(
                f"<tr{sep}><td>{w if i == 0 else ''}</td><td>{html.escape(label)}</td>"
                f"<td class='n'>{fmt(a['ops'])}</td>"
                f"<td class='n small'>{fmt(a['ops_min'])}–{fmt(a['ops_max'])}</td>"
                f"<td class='n'>{rel}</td><td class='n'>{fmt(a['p50'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['p99'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['p999'], '.3f')}</td>"
                f"<td class='n'>{fmt(a['max1'], '.2f')}</td>"
                f"<td class='n small'>{fmt(a['max'], '.2f')}</td>"
                f"<td class='n'>{fmt(a['srv_busy'], '.1f')}</td>"
                f"<td class='n'>{fmt(a['srv_sum'], '.0f')}</td>"
                f"<td class='n'>{fmt(a['cli_busy'], '.1f')}</td>"
                f"<td class='n'>{fmt(a['cli_sum'], '.0f')}</td>"
                f"<td class='n'>{fmt(a['cli_idle_min'], '.1f')}</td>"
                f"<td class='n'>{html.escape(a['load'])}</td><td>{flag_spans(a)}</td>"
                f"<td>{run_links(a)}</td></tr>")
    return "<table>" + "\n".join(rows) + "</table>"


def manifest(exp):
    path = exp / "manifest.txt"
    return path.read_text() if path.exists() else ""


def parse_manifest(text):
    """Returns (table, {(workload, workers): (threads, conns, pipeline)}); table is the
    (path, sha256) of the load table or None."""
    m = re.search(r"^load table: (\S+) sha256=(\S+)", text, re.M)
    rows = {}
    for line in text.splitlines():
        f = line.split()
        if line.startswith("  ") and len(f) == 5 and f[1].isdigit():
            rows[f[0], int(f[1])] = tuple(f[2:])
    return ((m[1], m[2]) if m else None), rows


def expand(paths):
    """Experiment directories of one label: comma-separated paths, globs allowed."""
    out = []
    for part in paths.split(","):
        part = os.path.expanduser(part.strip())
        hits = sorted(glob.glob(part)) if re.search(r"[*?\[]", part) else [part]
        for hit in hits:
            if Path(hit).is_dir():
                out.append(Path(hit).resolve())
            elif hits == [part]:
                print(f"warning: {part} is not a directory", file=sys.stderr)
    return out


def load_table_rows(paths, workloads):
    """Rows of calibrate.sh tables as {workload: [row dict, ...]}; the first table that has a
    workload wins."""
    out = {}
    for path in paths:
        if not Path(path).exists():
            continue
        lines = [line for line in Path(path).read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        cols = lines[0].split("\t")
        mine = {}
        for line in lines[1:]:
            r = dict(zip(cols, line.split("\t")))
            if "server_busy" not in r:
                r["server_busy"] = r.get("srv_busy")
            if "client_busy" not in r:
                r["client_busy"] = r.get("cli_busy")
            if r["workload"] in workloads:
                mine.setdefault(r["workload"], []).append(r)
        for wl, rows in mine.items():
            out.setdefault(wl, rows)
    return out


def workload_order(names):
    order = list(wl_lib.SUITE) + [w for w in wl_lib.WORKLOADS if w not in wl_lib.SUITE]
    return sorted(names, key=lambda w: (order.index(w) if w in order else len(order), w))


def is_split(wl):
    return "writer" in wl_lib.WORKLOADS.get(wl.removesuffix("64"), {})


def overview(workloads, labels, agg, workers, base):
    """Two matrices: throughput of every server and the change vs the base label."""
    def cls(wl, w):
        cells = [agg.get((l, wl, w), {}) for l in labels]
        if any(c.get("client_limited") for c in cells):
            return " cl"
        return " cn" if any(c.get("client_near") for c in cells) else ""

    head = "<tr><th rowspan='2'>workload</th>" + "".join(
        f"<th colspan='{len(labels)}'>{w} workers</th>" for w in workers) + "</tr>"
    head += "<tr>" + "".join(f"<th>{html.escape(l)}</th>" for w in workers for l in labels)
    head += "</tr>"
    rows = [head]
    for wl in workloads:
        cells = []
        for w in workers:
            for l in labels:
                a = agg.get((l, wl, w))
                cells.append(f"<td class='n{cls(wl, w)}'>{a['ops'] / 1e6:.2f}</td>" if a
                             else "<td class='n small'>–</td>")
        rows.append(f"<tr><td><a href='#{wl}'>{wl}</a></td>{''.join(cells)}</tr>")
    abs_table = "<table>" + "\n".join(rows) + "</table>"

    others = [l for l in labels if l != base]
    head = "<tr><th rowspan='2'>workload</th>" + "".join(
        f"<th colspan='{len(others)}'>{w} workers</th>" for w in workers) + "</tr>"
    head += "<tr>" + "".join(f"<th>{html.escape(l)}</th>" for w in workers for l in others)
    head += "</tr>"
    rows = [head]
    for wl in workloads:
        cells = []
        for w in workers:
            b = agg.get((base, wl, w))
            for l in others:
                a = agg.get((l, wl, w))
                rel = rel_span(a["ops"], b["ops"]) if a and b else ""
                cells.append(f"<td class='n{cls(wl, w)}'>{rel or '–'}</td>")
        rows.append(f"<tr><td><a href='#{wl}'>{wl}</a></td>{''.join(cells)}</tr>")
    rel_table = "<table>" + "\n".join(rows) + "</table>"
    return abs_table, rel_table


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--binaries")
    ap.add_argument("--notes")
    ap.add_argument("--summary")
    ap.add_argument("--workloads", help="space-separated workloads to include (default: all)")
    ap.add_argument("--planned", help="space-separated workloads still expected; listed in the "
                    "contents even before they have data")
    ap.add_argument("out_dir")
    ap.add_argument("title")
    ap.add_argument("specs", nargs="+")
    args = ap.parse_args()
    out = Path(args.out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    labels, exps, data = [], {}, {}
    for spec in args.specs:
        label, rest = spec.split("=", 1)
        dirs, run_label = rest.rsplit(":", 1)
        labels.append(label)
        exps[label] = expand(dirs)
        data[label] = {}
        for exp in exps[label]:
            for key, rs in collect(label, exp, run_label, out).items():
                if key in data[label]:
                    raise SystemExit(f"{label}: {key[0]} workers={key[1]} is in both "
                                     f"{data[label][key][0]['exp']} and {exp}")
                data[label][key] = rs
        if not data[label]:
            raise SystemExit(f"{label}: no completed runs matched {run_label!r} in {dirs}")
        if args.workloads:
            keep = set(args.workloads.split())
            data[label] = {k: v for k, v in data[label].items() if k[0] in keep}
    base = labels[0]
    agg = {(label, wl, w): aggregate(rs) for label in labels for (wl, w), rs in data[label].items()}
    workloads = workload_order({k[1] for k in agg})
    planned = workload_order(set(workloads) | set((args.planned or "").split()))
    workers = sorted({k[2] for k in agg})

    manifests = {exp: manifest(exp) for label in labels for exp in exps[label]}
    parsed = {exp: parse_manifest(text) for exp, text in manifests.items()}
    table_paths = sorted({t[0] for t, _ in parsed.values() if t})
    table_sha = {}
    for t, _ in parsed.values():
        if t:
            table_sha.setdefault(t[0], set()).add(t[1])
    loads = load_table_rows(table_paths, workloads)

    # The same load must have been used for every server: compare the manifests' rows and the
    # commands that actually ran.
    problems = []
    rows_seen = {}
    for exp, (_, rows) in parsed.items():
        for key, load in rows.items():
            rows_seen.setdefault(key, {}).setdefault(load, []).append(exp.name)
    for (wl, w), by_load in sorted(rows_seen.items()):
        if len(by_load) > 1 and (not args.workloads or wl in args.workloads.split()):
            problems.append(f"{wl} workers={w}: manifests disagree: " + "; ".join(
                f"{'/'.join(load)} in {', '.join(names)}" for load, names in by_load.items()))
    for wl in workloads:
        for w in workers:
            ran = {(r["threads"], r["conns"], r["pipeline"]) for label in labels
                   for r in data[label].get((wl, w), [])}
            if len(ran) > 1:
                problems.append(f"{wl} workers={w}: runs used different loads: "
                                + "; ".join("/".join(load) for load in sorted(ran)))
    for path, shas in table_sha.items():
        digest = hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else ""
        if len(shas) > 1 or (digest and {digest} != shas):
            problems.append(f"load table {path}: sha256 in the manifests {sorted(shas)}, "
                            f"file now {digest or 'missing'}")

    parts = ["<!DOCTYPE html><html><head><meta charset='utf-8'>",
             f"<title>{html.escape(args.title)}</title>",
             "<style>body{font-family:system-ui,sans-serif;margin:24px;max-width:1500px}"
             "table{border-collapse:collapse;font-size:13px;margin:8px 0}"
             "td,th{border:1px solid #ccc;padding:3px 6px}th{background:#f3f3f3}"
             "td.n{text-align:right;font-variant-numeric:tabular-nums}.small{color:#666}"
             "tr.grp td{border-top:2px solid #888}.up{color:#080;font-weight:600}"
             ".down{color:#c00;font-weight:600}.sat{background:#fde2b8;padding:0 3px}"
             ".cl{background:#f8c4c4;padding:0 3px}.cn{background:#e3d5f3;padding:0 3px}"
             "pre{background:#f7f7f7;padding:8px;"
             "font-size:12px;overflow-x:auto}h2{margin-top:36px;border-bottom:1px solid #ddd}"
             ".note{background:#eef5ff;border-left:4px solid #4a7fd6;padding:8px 12px}"
             ".wide{overflow-x:auto}h3{margin:18px 0 4px}details ul{margin:4px 0}"
             "details.graph-section>summary{margin-top:36px;border-bottom:1px solid #ddd;"
             "cursor:pointer}details.graph-section>summary h2{display:inline;margin:0;border:0}"
             "</style></head><body>",
             f"<h1>{html.escape(args.title)}</h1>",
             "<p class='small'>Generated "
             f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}"
             f" by ab_multi_report.py. Base for “vs” columns: <b>{html.escape(base)}</b>.</p>"]
    if args.notes:
        parts.append(Path(args.notes).read_text())

    if args.binaries:
        parts.append("<h2>Binaries</h2><table><tr><th>label</th><th>server</th><th>path</th>"
                     "<th>sha256 (executable)</th><th>version</th><th>flags</th></tr>")
        for line in Path(args.binaries).read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                cells = (line.split("\t") + [""] * 6)[:6]
                parts.append("<tr>" + "".join(f"<td><code>{html.escape(c)}</code></td>"
                                              for c in cells) + "</tr>")
        parts.append("</table>")

    parts.append("<h2>Experiments, CPU masks and dates</h2><table><tr><th>label</th>"
                 "<th>server version</th>"
                 "<th>experiments</th><th>server CPUs (observed)</th>"
                 "<th>memtier CPUs (observed)</th><th>memtier version</th><th>runs</th>"
                 "<th>first run finished</th><th>last run finished</th></tr>")
    for label in labels:
        rs = [r for v in data[label].values() for r in v]
        srv = ",".join(sorted({r["srv_mask"] for r in rs}))
        cli = sorted({cpu_ranges(r["cli_mask"]) for r in rs}, key=lambda m: (len(m), m))
        wcli = sorted({cpu_ranges(r["w_mask"]) for r in rs if r["w_mask"]},
                      key=lambda m: (len(m), m))
        cpus = " | ".join(cli) + (f"; split writers: {' | '.join(wcli)}" if wcli else "")
        dates = sorted({r["date"] for r in rs})
        versions = ", ".join(sorted({r["memtier_version"] for r in rs}))
        server_versions = ", ".join(sorted({r["version"] for r in rs}))
        used = sorted({r["exp"] for r in rs})
        listing = "".join(f"<li><code>{html.escape(os.path.relpath(e, out))}/</code></li>"
                          for e in used)
        parts.append(f"<tr><td>{html.escape(label)}</td>"
                     f"<td>{html.escape(server_versions)}</td>"
                     f"<td>{len(used)} <details><summary>list</summary><ul>{listing}</ul>"
                     f"</details></td>"
                     f"<td>{html.escape(srv)}</td><td>{html.escape(cpus)}</td>"
                     f"<td>{html.escape(versions)}</td>"
                     f"<td>{len({(r['round'], r['run']) for r in rs})} round dirs</td>"
                     f"<td>{html.escape(dates[0] if dates else '')}</td>"
                     f"<td>{html.escape(dates[-1] if dates else '')}</td></tr>")
    parts.append("</table>")
    by_exp = {}
    for label in labels:
        for exp in exps[label]:
            by_exp.setdefault(exp, []).append(label)
    parts.append(f"<details><summary>manifest.txt of every experiment ({len(by_exp)})"
                 "</summary>")
    for exp, names in by_exp.items():
        parts.append(f"<p><b><code>{html.escape(os.path.relpath(exp, out))}/manifest.txt</code>"
                     f"</b> (labels: {html.escape(', '.join(names))})</p>"
                     f"<pre>{html.escape(manifests[exp])}</pre>")
    parts.append("</details>")

    load_parts = ["<h2>Load table</h2>"]
    if problems:
        load_parts.append("<p class='down'>WARNING: the servers did not all get the same load, "
                          "or a table changed after the runs:</p><ul>" + "".join(
                              f"<li>{html.escape(p)}</li>" for p in problems) + "</ul>")
    if table_paths:
        load_parts.append("<table><tr><th>load table (calibrate.sh table.tsv)</th><th>sha256</th>"
                          "<th>workloads</th></tr>")
        for t in table_paths:
            digest = (hashlib.sha256(Path(t).read_bytes()).hexdigest() if Path(t).exists()
                      else "? (file missing)")
            wls = workload_order({wl for tab, rows in parsed.values() if tab and tab[0] == t
                                  for (wl, _) in rows})
            load_parts.append(f"<tr><td><code>{html.escape(t)}</code></td><td><code>{digest}</code>"
                              f"</td><td>{html.escape(' '.join(wls))}</td></tr>")
        load_parts.append("</table>")
    else:
        load_parts.append("<p class='down'>WARNING: no experiment recorded a load table.</p>")
    if loads:
        load_parts.append("<table><tr><th>workload</th>" +
                          "".join(f"<th>{w} workers: t/c/p (calibration ops/s, busiest %)</th>"
                                  for w in workers) + "</tr>")
        for wl in workloads:
            by_w = {int(r["workers"]): r for r in loads.get(wl, [])}
            cells = []
            for w in workers:
                r = by_w.get(w)
                extra = (f" <span class='small'>({float(r['ops']):,.0f}, "
                         f"{r['server_busy']}%)</span>" if r and "ops" in r else "")
                a = agg.get((base, wl, w))
                writers = (f"<br><span class='small'>writers {html.escape(a['w_load'])} "
                           f"(t×c)</span>" if a and a["split"] else "")
                cells.append(f"<td>{r['threads']}/{r['conns']}/{r['pipeline']}{extra}{writers}"
                             "</td>" if r else "<td>–</td>")
            load_parts.append(f"<tr><td>{wl}</td>{''.join(cells)}</tr>")
        load_parts.append("</table><p class='small'>t/c/p = memtier threads / connections per "
                          "thread / pipeline. In parentheses: the calibration baseline's "
                          "throughput and busiest worker CPU at that load; for split workloads, "
                          "reader and writer throughput are combined.</p>")

    if args.summary:
        parts.append("<h2>Summary</h2>" + Path(args.summary).read_text())

    def versions_of(wl):
        return sorted({r["memtier_version"] for label in labels
                       for (name, _), rs in data[label].items() if name == wl for r in rs})

    def coverage(label, wl):
        got = [w for w in workers if (label, wl, w) in agg]
        if not got:
            return "<td class='small'>pending</td>"
        rounds = "/".join(map(str, sorted({agg[label, wl, w]["n"] for w in got})))
        cls = "" if len(got) == len(workers) else " class='sat'"
        return (f"<td{cls}>{' '.join(map(str, got))} <span class='small'>({rounds} "
                "rounds)</span></td>")

    abs_table, rel_table = overview(workloads, labels, agg, workers, base)
    parts.append("<h2>Overview</h2><h3>Throughput (million ops/s, median of the rounds)</h3>"
                 + abs_table +
                 "<p class='small'>Green/red: more than ±8% from the base, a display threshold "
                 "rather than a statistical equivalence test. Red cell background: at least "
                 "one run in the "
                 "cell was client-limited, so the number is not a clean server comparison. "
                 "Purple cell background: no run was client-limited, but the busiest memtier "
                 "thread averaged above 80% CPU while the server's busiest worker was below "
                 "95%, so the offered load was close to what the client can generate and the "
                 "cell does not show the server's capacity. "
                 "Split workloads show GET+SET ops/s. Interleaving depends on how the source "
                 "experiments were run.</p>")

    parts.append("<details><summary>Contents</summary><table><tr><th>workload</th>"
                 "<th>what it does</th>"
                 "<th>memtier</th>" + "".join(f"<th>{html.escape(l)}: workers with data</th>"
                                               for l in labels) + "</tr>")
    for wl in planned:
        name = f"<a href='#{wl}'>{wl}</a>" if wl in workloads else wl
        parts.append(f"<tr><td>{name}</td><td>{html.escape(wl_lib.spec(wl))}</td>"
                     f"<td>{html.escape(', '.join(versions_of(wl)))}</td>"
                     + "".join(coverage(l, wl) for l in labels) + "</tr>")
    parts.append("</table></details>")

    parts.append("<h2 id='throughput'>Throughput</h2>")
    for wl in workloads:
        parts.append(f"<h3 id='{wl}'>{wl}</h3>")
        parts.append(f"<p class='small'>{html.escape(wl_lib.spec(wl))}. memtier "
                     f"{html.escape(', '.join(versions_of(wl)))}.</p>")
        cells = [a for (_, name, _), a in agg.items() if name == wl]
        if is_split(wl):
            rcpus = " | ".join(sorted({cpu_ranges(a["cli_mask"]) for a in cells
                                       if a["cli_mask"]}, key=lambda m: (len(m), m)))
            wcpus = " | ".join(sorted({cpu_ranges(a["w_mask"]) for a in cells
                                       if a["w_mask"]}, key=lambda m: (len(m), m)))
            parts.append(
                "<p class='note'>Split workload: the readers (GET only) and the writers (SET "
                "only) are two memtier processes (reader CPUs: "
                f"{html.escape(rcpus or 'not recorded')}, "
                f"writer CPUs: {html.escape(wcpus or 'not recorded')}), so in-order "
                "pipelined replies cannot hide one class's stalls. Total ops/s is GET + SET. "
                "The writers' threads × connections are listed in the load column.</p>")
        spec_pipeline = wl_lib.WORKLOADS.get(wl.removesuffix("64"), {}).get("pipeline")
        pipelines = {r["pipeline"] for a in cells for r in a["runs"]}
        if spec_pipeline and pipelines != {str(spec_pipeline)}:
            parts.append(f"<p class='note'>The library defines {wl} with pipeline "
                         f"{spec_pipeline}; the runs shown here used pipeline "
                         f"{', '.join(sorted(pipelines))}.</p>")
        if wl_lib.WORKLOADS.get(wl.removesuffix("64"), {}).get("zipf"):
            parts.append("<p class='note'>Zipf key distribution (memtier "
                         "<code>--key-pattern Z:Z</code> with the exponent named in the "
                         "specification above) needs memtier ≥ 2.2.0. "
                         "Memtier versions in these runs: "
                         f"{html.escape(', '.join(versions_of(wl)))}.</p>")
        sat = [w for w in workers if any(agg.get((l, wl, w), {}).get("saturated")
                                         for l in labels)]
        cl = [f"{l} @ {w}" for w in workers for l in labels
              if agg.get((l, wl, w), {}).get("client_limited")]
        if sat:
            parts.append(f"<p class='note'>At {', '.join(map(str, sat))} workers at least "
                         "one server's busiest worker thread averaged ≥95% CPU. Where a server "
                         "is at 100% CPU, differences in throughput and latency reflect CPU per "
                         "command and queueing, not service latency.</p>")
        if cl:
            parts.append(f"<p class='note'>Client-limited (memtier thread ≥90% CPU or a client "
                         f"CPU ≤5% idle): {html.escape(', '.join(cl))}.</p>")
        near = [f"{l} @ {w}" for w in workers for l in labels
                if agg.get((l, wl, w), {}).get("client_near")]
        if near:
            parts.append("<p class='note'>Load generator close to its limit (busiest memtier "
                         "thread above 80% CPU, the limit calibration accepts, while the "
                         "server's busiest worker was below 95%): "
                         f"{html.escape(', '.join(near))}. The server had headroom at that "
                         "load, so these cells do not show its capacity.</p>")
        parts.append(chart(wl, labels, agg, workers, "throughput", wl == workloads[0]))
        parts.append("<details><summary>Detailed results</summary>"
                     + table(wl, labels, agg, workers, base) + "</details>")

    for metric, title in (("latency", "Latency"),
                          ("server-cpu", "Busiest Server Thread")):
        parts.append(f"<details class='graph-section' id='{metric}'>"
                     f"<summary><h2>{title}</h2></summary>")
        for wl in workloads:
            parts.append(f"<h3>{wl}</h3>")
            parts.append(f"<p class='small'>{html.escape(wl_lib.spec(wl))}.</p>")
            parts.append(chart(wl, labels, agg, workers, metric, False))
        parts.append("</details>")

    parts.append("<script>document.querySelectorAll('details.graph-section').forEach(section => {"
                 "section.addEventListener('toggle', () => {"
                 "if (section.open) section.querySelectorAll('.plotly-graph-div')"
                 ".forEach(chart => Plotly.Plots.resize(chart));"
                 "});});</script>")

    parts.extend(load_parts)
    parts.append(f"<h2>Change vs {html.escape(base)}</h2>" + rel_table)

    parts.append("<h2>Method</h2><ul>"
                 "<li>Throughput = memtier Count / configured test time; per cell the median of "
                 "the rounds (with 2 rounds, their mean). Error bars show the min–max range; "
                 "with one run they have zero length.</li>"
                 "<li>Latencies in ms from memtier's totals; p50/p99/p99.9 are medians over "
                 "rounds; max is the largest over rounds; “max after 1st s” skips the first "
                 "second, whose maxima come from connection setup.</li>"
                 "<li>Server CPU from <code>pidstat -t</code> on the server during the "
                 "measurement: busiest worker thread (Proactor* for Dragonfly, "
                 "the main and I/O threads for Valkey) "
                 "and the process sum (100 = one CPU), shown as medians over rounds."
                 "</li><li>memtier CPU from <code>pidstat -t</code> on the client: busiest "
                 "thread and the process sum; client min idle is the least idle client CPU "
                 "used by memtier (mpstat).</li>"
                 "<li>Flags: <span class='sat'>server ≥95%</span> = busiest server worker "
                 "averaged ≥95% CPU; <span class='cl'>client-limited</span> = a memtier "
                 "thread ≥90% CPU or a client CPU ≤5% idle in any run of the cell; "
                 "<span class='cn'>client &gt;80%</span> = not client-limited, server below "
                 "95%, busiest memtier thread above 80% CPU (the limit calibration accepts).</li>"
                 "<li>Runs links open each run's report.html (or its directory when the "
                 "per-run report is missing).</li>"
                 "<li>Split workloads (readers and writers as two memtier processes): total "
                 "ops/s is GET + SET; the latency columns are per class; memtier CPU is the "
                 "busiest thread of either process and the sum of both.</li></ul></body></html>")
    tmp = out / "report.html.tmp"
    tmp.write_text("\n".join(parts))
    tmp.replace(out / "report.html")
    print(out / "report.html")


if __name__ == "__main__":
    main()

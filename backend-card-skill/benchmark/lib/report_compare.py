#!/usr/bin/env python3
"""Build report.html for one runner.sh run: summary tables, scaling charts, per-run
latency charts (via plot_memtier_latency.py on PATH) and embedded INFO/server logs."""
import html
import importlib.util
import re
import shutil
import sys
from pathlib import Path

import plotly.graph_objects as go
from plotly.subplots import make_subplots


def load_plotter():
    path = shutil.which("plot_memtier_latency.py")
    if not path:
        sys.exit("plot_memtier_latency.py not found on PATH")
    spec = importlib.util.spec_from_file_location("plot_memtier_latency", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pml = load_plotter()
SERVERS = ["dragonfly", "dragonfly-lattice", "valkey", "redis"]
COLORS = {
    "dragonfly": "#2ca02c",
    "dragonfly-lattice": "#66c2a5",
    "valkey": "#1f77b4",
    "redis": "#d62728",
}
SERVER_PATTERN = r"(dragonfly|dragonfly-lattice|valkey|redis)"


def read(p):
    return p.read_text(errors="replace") if p.exists() else ""


def workload_operation(data):
    cfg = data["configuration"]
    stats = data["ALL STATS"]
    if "Msets" in stats:
        return "MSET"
    if "Transactions" in stats:
        return "MULTI/EXEC"
    if "zset" in cfg:
        return cfg["zset"]["op"].upper()
    if "framework_stats" in data:
        return data["framework_stats"]["framework"].upper()
    return f"SET:GET {cfg['ratio']}"


def totals(data):
    """Aggregate ops/sec, latency stats from the 'Totals' section of memtier JSON."""
    t = data["ALL STATS"]["Totals"]
    p = t["Percentile Latencies"]
    avg = t["Latency"] if "Latency" in t else t.get("Average Latency")
    return {"ops": t["Ops/sec"], "avg": 0.0 if avg is None else avg,
            "p50": 0.0 if p.get("p50.00") is None else p["p50.00"],
            "p99": 0.0 if p.get("p99.00") is None else p["p99.00"],
            "p999": 0.0 if p.get("p99.90") is None else p["p99.90"],
            "max": 0.0 if t.get("Max Latency") is None else t["Max Latency"]}


def collect(out):
    runs = {}
    for f in sorted(out.glob("*_t*.json")):
        m = re.fullmatch(rf"{SERVER_PATTERN}_t(\d+)", f.stem)
        if not m:
            continue
        data = pml.load_json_data(f)
        runs[(m[1], int(m[2]))] = (f.stem, data, totals(data))
    return runs


def scaling_chart(runs, threads):
    fig = make_subplots(rows=1, cols=3, subplot_titles=(
        "Throughput (ops/sec)", "Avg latency (ms)", "p99 latency (ms)"))
    for s in SERVERS:
        xs = [n for n in threads if (s, n) in runs]
        for col, key in enumerate(["ops", "avg", "p99"], 1):
            fig.add_scatter(x=xs, y=[runs[(s, n)][2][key] for n in xs], name=s,
                            mode="lines+markers", line={"color": COLORS[s]},
                            showlegend=col == 1, legendgroup=s, row=1, col=col)
    fig.update_xaxes(title_text="server threads", type="category")
    fig.update_layout(height=420)
    return fig.to_html(full_html=False, include_plotlyjs=True)


def timeseries_chart(runs, n):
    """Ops/sec per second for both servers at thread count n."""
    fig = go.Figure()
    for s in SERVERS:
        if (s, n) not in runs:
            continue
        ts = runs[(s, n)][1]["ALL STATS"]["Totals"].get("Time-Serie")
        if not ts:
            continue
        secs = sorted(ts, key=int)
        fig.add_scatter(x=[int(k) for k in secs], y=[ts[k].get("Count") for k in secs],
                        name=s, line={"color": COLORS[s]})
    fig.update_layout(title=f"Ops/sec over time, {n} threads", height=320,
                      xaxis_title="second")
    return fig.to_html(full_html=False, include_plotlyjs=False)


def table(runs, threads):
    rows = ["<table><tr><th>Threads</th><th>Server</th><th>Ops/sec</th><th>Avg ms</th>"
            "<th>p50 ms</th><th>p99 ms</th><th>p99.9 ms</th><th>Max ms</th></tr>"]
    for n in threads:
        for s in SERVERS:
            if (s, n) not in runs:
                continue
            t = runs[(s, n)][2]
            rows.append(f"<tr><td>{n}</td><td>{s}</td><td>{t['ops']:,.0f}</td>"
                        f"<td>{t['avg']:.3f}</td><td>{t['p50']:.3f}</td><td>{t['p99']:.3f}</td>"
                        f"<td>{t['p999']:.3f}</td><td>{t['max']:.3f}</td></tr>")
    return "\n".join(rows) + "</table>"


def ratio_table(runs, threads):
    base = SERVERS[0]
    others = [s for s in SERVERS[1:] if any(k[0] == s for k in runs)]
    rows = ["<table><tr><th>Threads</th>" + "".join(
        f"<th>{base} ops/sec vs {o}</th><th>p99 vs {o}</th>" for o in others) + "</tr>"]
    f = lambda x, y: f"{(x - y) / y * 100:+.1f}%" if y else "n/a"
    for n in threads:
        if (base, n) not in runs:
            continue
        a = runs[(base, n)][2]
        cells = "".join(
            f"<td>{f(a['ops'], runs[(o, n)][2]['ops'])}</td>"
            f"<td>{f(a['p99'], runs[(o, n)][2]['p99'])}</td>" if (o, n) in runs
            else "<td>-</td><td>-</td>" for o in others)
        rows.append(f"<tr><td>{n}</td>{cells}</tr>")
    return "\n".join(rows) + "</table>"


def contention_section(out):
    experiments = []
    for path in sorted((out / "contention").glob("mset*_range*")):
        match = re.fullmatch(r"mset(\d+)_range(\d+)(?:_r(\d+))?", path.name)
        if match:
            experiments.append((path, int(match[1]), int(match[2]), match[3], collect(path)))
    if not experiments:
        return []
    experiments.sort(key=lambda item: (item[1], item[2], int(item[3] or 0)))

    parts = ["<h2>MSET contention experiments</h2>",
             "<p>All rates are complete MSET commands/sec. Pair rates count attempted "
             "key/value pairs, including duplicates. The key upper bound is inclusive "
             "(memtier's default lower bound is 0). "
             "Exploratory sweeps and repeated confirmations are labeled separately.</p>",
             "<h3>Confirmation protocol</h3><pre>"
             f"{html.escape(read(out / 'confirmation-methodology.txt'))}</pre>",
             "<table><tr><th>Pairs/command</th><th>Key upper bound</th><th>Round</th>"
             "<th>Workers</th><th>Server</th><th>Commands/sec</th><th>Pairs/sec</th>"
             "<th>p99 ms</th><th>p99.9 ms</th><th>Max ms</th></tr>"]
    for path, width, maximum, repeat, runs in experiments:
        for (server, workers), (stem, _, stats) in sorted(runs.items()):
            url = f"contention/{path.name}/report.html"
            parts.append(
                f"<tr><td>{width}</td><td>{maximum:,}</td>"
                f"<td><a href='{url}'>{repeat or 'exploration'}</a></td>"
                f"<td>{workers}</td><td>{server}</td><td>{stats['ops']:,.0f}</td>"
                f"<td>{stats['ops'] * width:,.0f}</td><td>{stats['p99']:.3f}</td>"
                f"<td>{stats['p999']:.3f}</td><td>{stats['max']:.3f}</td></tr>")
    parts.append("</table>")
    fig = make_subplots(rows=1, cols=2, subplot_titles=(
        "MSET throughput vs command width", "MSET p99 vs command width"))
    for server in SERVERS:
        for maximum in sorted({item[2] for item in experiments}):
            points = []
            for _, width, bound, repeat, runs in experiments:
                if bound == maximum and repeat is None:
                    for (name, _), (_, _, stats) in runs.items():
                        if name == server:
                            points.append((width, stats))
            if not points:
                continue
            points.sort(key=lambda point: point[0])
            for col, key in enumerate(("ops", "p99"), 1):
                fig.add_scatter(x=[point[0] for point in points],
                                y=[point[1][key] for point in points],
                                name=f"{server}, keys 0..{maximum}",
                                mode="lines+markers", showlegend=col == 1,
                                line={"color": COLORS[server],
                                      "dash": "solid" if maximum < 1000 else "dash"},
                                row=1, col=col)
    fig.update_xaxes(title_text="key/value pairs per MSET", type="log")
    fig.update_yaxes(type="log")
    fig.update_layout(height=450)
    parts.append(fig.to_html(full_html=False, include_plotlyjs=False))
    parts += ["<h3>Contention findings</h3><pre>",
              html.escape(read(out / "contention-findings.txt")), "</pre>"]
    profiles = sorted((out / "profiles").glob("*.txt"))
    if profiles:
        parts.append("<h3>Separate diagnostic profiles</h3><ul>")
        for path in profiles:
            parts.append(f"<li><a href='profiles/{path.name}'>{path.name}</a></li>")
        parts.append("</ul>")
    return parts


def main():
    out = Path(sys.argv[1])
    runs = collect(out)
    if not runs:
        sys.exit(f"no *_t<N>.json files in {out}")
    threads = sorted({n for _, n in runs})

    latency_charts = set()
    for stem, data, _ in runs.values():
        if pml.get_latency_operations(data["ALL STATS"]):
            pml.plot_latency_chart_interactive(data, str(out / f"{stem}_latency.html"),
                                               open_browser=False)
            latency_charts.add(stem)

    sample = next(iter(runs.values()))[1]
    cfg = sample["configuration"]
    operation = workload_operation(sample)
    asynq_note = ""
    if sample.get("framework_stats", {}).get("framework") == "asynq":
        asynq_note = (
            "<p>Asynq throughput counts handler invocations before acknowledgement; "
            "steady-state latency is enqueue-to-handler-pickup. "
            "Acknowledged task completion is not measured.</p>"
        )
    parts = ["<html><head><meta charset='utf-8'>"
             "<title>Dragonfly vs Valkey</title><style>"
             "body{font-family:sans-serif;margin:2em;max-width:1300px}"
             "table{border-collapse:collapse;margin:1em 0}"
             "td,th{border:1px solid #ccc;padding:4px 10px;text-align:right}"
             "th{background:#eee}pre{background:#f6f6f6;padding:8px;overflow:auto;"
             "max-height:400px}iframe{width:100%;height:520px;border:1px solid #ddd}"
             "</style></head><body>",
             "<h1>Dragonfly vs Valkey</h1>",
             f"<p>Workload: {html.escape(operation)}, "
             f"memtier threads {cfg['threads']}, "
             f"clients/thread {cfg['clients']}, pipeline {cfg['pipeline']}. "
             "Dragonfly: <code>--proactor_threads N</code>; "
             "Valkey: <code>--io-threads N</code>; "
             "Valkey executes commands on one thread; its I/O thread count is not "
             "equivalent to execution workers.</p>",
             asynq_note,
             "<h2>Methodology and findings</h2><pre>"
             f"{html.escape(read(out / 'methodology.txt'))}</pre>",
             f"<pre>{html.escape(read(out / 'valkey_version.txt'))}"
             f"{html.escape(read(out / 'server_info.txt'))}</pre>",
             "<h2>Scaling</h2>", scaling_chart(runs, threads),
             "<h2>Results</h2>", table(runs, threads),
             "<h2>Dragonfly relative to the others</h2>", ratio_table(runs, threads)]
    parts += contention_section(out)
    if (out / "legacy" / "report.html").exists():
        parts.append("<p><a href='legacy/report.html'>Legacy identical-seed report</a> "
                     "(different methodology; do not compare rows directly).</p>")
    if (out / "mset-scaling22" / "report.html").exists():
        parts.append("<h2>MSET scaling through 22 physical CPUs</h2>"
                     "<p><a href='mset-scaling22/report.html'>100K/1M-key comparison: "
                     "Dragonfly scaling, with client CPU diagnostics</a></p>")
    if (out / "mset-100k-investigation" / "report.html").exists():
        parts.append("<p><a href='mset-100k-investigation/report.html'>100K-key bottleneck: "
                     "client concurrency controls, CPU profiles and "
                     "segment-lock granularity</a></p>")
    if (out / "spinlock-tactics" / "report.html").exists():
        parts.append("<p><a href='spinlock-tactics/report.html'>256-segment non-yielding "
                     "spinlock experiments: throughput and CPU time per command</a></p>")
    if (out / "mset-scaling500k" / "report.html").exists():
        parts.append("<p><a href='mset-scaling500k/report.html'>500K-key MSET32 comparison "
                     "at 1, 8 and 22 workers, with client/server CPU diagnostics</a></p>")
    parts.append("<h2>Throughput over time</h2>")
    parts += [timeseries_chart(runs, n) for n in threads]
    parts.append("<h2>Per-run details</h2>")
    for n in threads:
        for s in SERVERS:
            if (s, n) not in runs:
                continue
            stem = runs[(s, n)][0]
            parts.append(f"<details><summary>{s}, {n} threads</summary>")
            if stem in latency_charts:
                parts.append(f"<iframe src='{stem}_latency.html'></iframe>")
            else:
                parts.append("<p>Per-second latency data is unavailable.</p>")
            parts += ["<h4>INFO</h4><pre>"
                      f"{html.escape(read(out / f'{stem}.info.txt'))}</pre>",
                      "<h4>Server log (tail)</h4><pre>"
                      f"{html.escape(read(out / f'{stem}.server.log'))}</pre></details>"]
            links = []
            for suffix in ("perf.txt", "perf-errors.txt", "raw-perf-location.txt", "pidstat.txt",
                           "server-cpu.txt", "client-cpu.txt", "client-host-cpu.txt"):
                name = f"{stem}.{suffix}"
                if (out / name).exists():
                    links.append(f"<a href='{name}'>{suffix}</a>")
            if (out / f"{stem}.metrics").is_dir():
                links.append(f"<a href='{stem}.metrics/'>Per-second metrics</a>")
            if links:
                parts.append("<p>" + " | ".join(links) + "</p>")
    parts += ["<h2>Commands</h2>",
              f"<pre>{html.escape(read(out / 'commands.txt'))}</pre></body></html>"]
    temporary = out / "report.html.tmp"
    temporary.write_text("\n".join(parts))
    temporary.replace(out / "report.html")
    print(f"Report: {out / 'report.html'}")


if __name__ == "__main__":
    main()

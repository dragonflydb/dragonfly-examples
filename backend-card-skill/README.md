# Backend Card Skill

This folder contains a portable copy of the backend-card instructions and only the scripts and
drivers needed to run their supported workloads. Historical calibration values are retained;
host identifiers have been replaced with hardware profile labels (`c3-profile`, `c7g4xl-cpu16`,
`c7g8xl-cpu32`), without location or instance identifiers. The c7g8xl profile covers the full card
at 2–32 workers; other profiles are partial. Always confirm hardware match and check workload
coverage before using a table.

Remote A/B runs support native or `docker://` targets for Valkey, Redis, Dragonfly, and
Dragonfly-Lattice. Benchmark containers and Docker builds always use host networking.
Each workload is capability-checked against the running target's `COMMAND` inventory before
prefill. Unavailable builds may be included in cards as explicit `N/A` rows.
Local `local_ab.sh` rejects snapshot workloads; run them remotely with `ab.sh`.

Memtier workloads require memtier_benchmark 2.5.0 or newer. Install the Python dependencies with
`python3 -m pip install -r requirements.txt`. Before remote runs, fetch the Dragonfly latency
plotter as described in [`SKILL.md`](SKILL.md), which also covers workflow and guardrails.
Benchmark output belongs under `$BENCH_ROOT`, not in this repository.

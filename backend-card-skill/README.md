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

### Comparing runs across restarts

Each new run keeps private `diagnostics/` sidecars. The client and server snapshots record
kernel, CPU model and affinity, a hash of the boot ID, and the route interface's driver, MTU,
queue counts and interrupt coalescing settings. Local runs use loopback. For full diagnostics
use Linux with Python 3, `lscpu`, `ip` and `ethtool` on both hosts and `ss` on the controller.

For each worker count, `*.before.json` and `*.after.json` contain five TCP handshake RTTs
from Linux `TCP_INFO` and 20 serial `PING` times on one connection, outside the timed load.
`*.loaded.jsonl` samples established client sockets to the benchmark address and port every
five seconds, starting half a second after launch or configured warmup. It sends no extra
requests during the workload. Each poll records elapsed time, minimum RTT, smoothed RTT,
RTT variation (all in microseconds), and the sum of live sockets' cumulative retransmissions.

`card.json` groups samples by workload, worker count and store under `diagnostics`.
Latency summaries pool observations across rounds; `peak_retrans` is the highest observed
sum, not a sum over polls. Missing measurements are `null`, not zero. The HTML methodology
shows reference-worker medians. The card warns about differences in host configuration,
boot, load or pinning, and when median idle TCP RTT differs by **both** 20 µs and 20% or
more across stores or before/after phases. These warnings flag comparisons to investigate,
not proof of a regression. Only summaries and warnings are published, never boot hashes.

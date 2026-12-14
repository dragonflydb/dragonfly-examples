---
name: backend-card
description: Run cross-backend datastore benchmarks and build a standardized Datastore Card.
---

# Datastore Card

This bundle lives in `backend-card-skill/`; its scripts are under `benchmark/` (`$B`). Use it
for cross-backend comparisons and card generation. Remote per-run reports require the upstream
plotter fetched during preflight.

## Scope and included workloads

- `python3 $B/lib/workloads.py list --read-only`: 2 GB prefilled GET/MGET workloads with varied
  hit rates and Zipf access.
- `--zset`: 256 sorted sets with 1M 20-byte members per set; requires at least 64 GB RAM. On
  32–48 GB hosts, use the `zset_256x100k_*` variants (about 2–3 GB).
- `--snapshot`: 4 GB read/write/mixed runs with BGSAVE at 10 seconds. On hosts with at most
  16 GB RAM, use the 2 GB variants. Reports include before/during/after throughput, latency
  spikes, snapshot duration, and `rdb_last_cow_size`.
- `--frameworks`: BullMQ, Asynq, and Feast workloads; all three drivers are included.
  Asynq throughput counts handler invocations before acknowledgement; its steady-state latency
  measures enqueue-to-handler-pickup, not acknowledged completion.
- `--card`: the above groups plus standard, split, and transaction workloads.

The card reports throughput, p99/p99.9 latency, scaling, framework results, and snapshot
impact. It intentionally excludes dataset memory-footprint comparisons. Remote A/B runs support
Valkey, Redis, Dragonfly, and Dragonfly-Lattice server targets.

## Host, controller, and job safety

- Before a run, explicitly choose local or remote execution. Remote runs require `BENCH_HOST`;
  never infer local execution and never put a real host, address, key, or private path in this
  repository.
- For remote runs, keep the controller (`job.sh`, `ab.sh`, and `card_report.py`) on the machine
  holding this checkout and `$BENCH_ROOT`. `runner.sh` connects to `BENCH_HOST` to start servers.
  Do not SSH to the server just to start the controller.
- Local `local_ab.sh` supports synthetic workloads except snapshots. Use remote `ab.sh` for
  snapshot workloads and full cards that include framework drivers.
- Launch long runs through `bash $B/job.sh start NAME -- CMD`, one at a time; queue with
  `JOB_AFTER=NAME`. Immediately after `start` returns, attach a waiter:
  `bash $B/job.sh wait NAME; bash $B/job.sh status NAME`. Never build during a run.
- For long runs, report an expected completion timestamp.
- Remote SSH defaults to the current username and SSH config. Set `BENCH_USER` or
  `BENCH_SSH_KEY` only in the environment when needed; never save credentials in files.

## Preflight and fairness

1. Inspect CPU and memory on the selected server with `nproc` and `free -h`. Set explicit,
   valid `SERVER_CPUS`, `CLIENT_CPUS`, `CLIENT_THREADS`, and, for split workloads,
   `SPLIT_WRITER_CPUS`. Never assume a fixed CPU count.
2. Select a host-matched load table. Run `python3 $B/loads.py profiles` and inspect the
   matching tables. Check coverage for the exact workload and worker matrix:
   `python3 $B/loads.py check WORKLOAD... --workers W [W ...] --table PATH`.
   It must print `complete: yes`. The retained tables are historical and may be partial; missing
   calibration rows are errors. Do not silently substitute another profile or uncalibrated load.
   If no suitable table exists, ask whether to proceed uncalibrated or calibrate separately.
3. Determine the worker matrix from available server CPUs: powers of two starting at 2 through
   the largest supported value. Do not silently omit the largest supported point. Keep the same
   matrix for each backend; record workload-specific worker caps separately. Ensure client
   threads/CPUs cover the largest server worker count and obtain confirmation before starting.
4. Pre-build the client drivers before starting a job:
   ```bash
   source "$B/lib/common.sh"
   zset_bench_bin
   bullmq_bench_target
   asynq_bench_target
   feast_bench_target
   ```
   Select `MEMTIER_BIN` explicitly; memtier 2.5.0 or newer is required. Zipf workloads also
   require a build whose `--help` includes `--key-zipf-exp`.
   Before remote runs, install `requirements.txt` on the controller and fetch the pinned
   Dragonfly latency plotter. Keep it on `PATH` when launching or restarting jobs:
   ```bash
   python3 -m pip install -r "$B/../requirements.txt"
   mkdir -p "$BENCH_ROOT/bins"
   plotter="$BENCH_ROOT/bins/plot_memtier_latency.py"
   curl -fsSL \
     https://raw.githubusercontent.com/dragonflydb/dragonfly/0cf24d3c132621b6d31df74ac05e5bd9061e46ac/tools/plot_memtier_latency.py \
     -o "$plotter.tmp" &&
     printf '%s  %s\n' ae57546b945f9e265d294012c9dd725da45eb4c05f1d887e3ff199d5f0b65257 \
       "$plotter.tmp" | sha256sum -c - &&
     chmod 755 "$plotter.tmp" &&
     mv "$plotter.tmp" "$plotter" &&
     export PATH="$BENCH_ROOT/bins:$PATH"
   ```
   Stop if the download or checksum check fails.
5. Treat the target's `COMMAND` response as the capability source of truth. `runner.sh` saves
   `redis-cli --json ... COMMAND` as `<server>_t<workers>.commands.json` and runs
   `python3 $B/lib/workloads.py check-commands WORKLOAD FILE` before prefill. A missing required
   command fails the job; do not infer support from READMEs, startup banners, or another build.
   Inspect `python3 $B/lib/workloads.py commands WORKLOAD` when preparing an experiment.
6. Use identical workers, duration, rounds, and load mode for each backend. Standard runs use
   `ROUNDS=2 DURATION=30`; snapshot runs use `DURATION=60`. Transaction, ZSet, and framework
   workloads use fixed loads. Size large ZSets only when server memory is sufficient.

## Backend configuration

- Valkey may use a native binary or a Docker image pinned to an immutable digest; use TCP
  backlog 1024.
- Dragonfly runners apply the shared backlog, interpreter, connection-migration, pipeline-queue,
  and pub/sub defaults. For BullMQ and Asynq, pass
  `--cluster_mode=emulated --lock_on_hashtags` where required and record exact flags.
- Dragonfly-Lattice is a shared-everything Dragonfly variant where connections execute directly
  against one shared per-database table rather than hopping to a key-owning shard. Run its
  workload groups that pass the live `COMMAND` capability probe, including structured,
  scripting, snapshot, and framework workloads when advertised by the target. Never derive
  support from the startup banner or older documentation.
- Unsupported workloads should be reported as N/A.
- Framework drivers default to cached native builds when their runtimes are installed; set
  `FRAMEWORK_RUNTIME=docker` to force Docker.
- Valkey/Redis accept native server paths or pinned `docker://` images. Dragonfly-family
  targets accept the same; all benchmark Docker containers and builds use `--network=host`.
- A backend that supports only part of the card should run only documented commands; missing
  results are N/A. Use `card_report.py --unavailable "Label=reason"` only when no card workload
  can run at all.

## Run and publish

For remote runs, use `ab.sh`; for local synthetic runs, use `local_ab.sh`. Keep each backend's
experiment in a separate directory and use the same selected workload list:

```bash
BENCH_HOST="$BENCH_HOST" LOAD_TABLE="$LOAD_TABLE" \
  VARIANTS="vk=$VALKEY_SERVER" SERVER=valkey WORKERS="2 4 8 16" \
  ROUNDS=2 DURATION=30 bash "$B/job.sh" start card-vk -- \
  bash "$B/ab.sh" card-vk $(python3 "$B/lib/workloads.py" list --read-only)
```

Use `DURATION=60` for snapshots. Queue backend runs with `JOB_AFTER=NAME`. SLO sweeps are
optional and use `slo_sweep.sh` on memtier workloads.

Generate `card.html` and `card.json` with:

```bash
python3 "$B/card_report.py" --title "Valkey vs Dragonfly — Datastore Card" \
  --ref-workers 16 \
  "$BENCH_ROOT/comparisons/datastore-card" \
  "Valkey=$BENCH_ROOT/experiments/card-vk*:vk" \
  "Dragonfly=$BENCH_ROOT/experiments/card-df*:df" \
  "Dragonfly-Lattice=$BENCH_ROOT/experiments/card-lattice*:lattice"
```

Reports are static; serve them with `python3 -m http.server` or `serve.sh`. Verify any shared
URL from outside the serving host before distributing it.

## Reporting guardrails

- Check the card's comparability warnings and network diagnostics before attributing a gap
  to code. If a host rebooted or idle RTT shifted, rerun the same binary under matched load.
  Keep `diagnostics/` private; only publish the card summaries. Missing probes are not zeros.
- Check `srv ≥95%` and `cli-lim` indicators. Do not attribute client-limited cells to datastore
  capacity.
- For read-only and ZSet workloads, report throughput and p99/p99.9. For snapshots, report
  before/during/after QPS, worst-second throughput, maximum latency spike, snapshot duration,
  and CoW size.
- Include server versions, flags, worker counts, measurement dates, and non-identifying hardware
  topology. Never publish hostnames, IPs, private paths, cloud identifiers, or credentials.

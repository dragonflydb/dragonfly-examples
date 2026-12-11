#!/usr/bin/env bash
# Sweeps offered client load to trace Throughput vs. p99 Latency curves and find
# max sustainable throughput under a p99 latency SLO for the Datastore Card.
# Usage: VARIANTS="LABEL=BIN[|flags] ..." slo_sweep.sh NAME WORKLOAD [WORKLOAD...]
# Env: SERVER (valkey|redis|dragonfly|dragonfly-lattice), WORKERS (16), DURATION (15),
#   SWEEP_CONNS ("1 2 4 6 8 12 16 24"), SWEEP_PIPELINE (10), SLO_P99_MS (1.0).
# Results: $BENCH_ROOT/sweeps/NAME/{sweep.json,<workload>/<label>/w<W>/c<C>p<P>/}
# Resumable: completed steps (STATUS=COMPLETE) are skipped. Run under job.sh.
{
set -euo pipefail
source "$(dirname "$(readlink -f "$0")")/lib/common.sh"
require_host
require_job "$0"
NAME=${1:?usage: VARIANTS="LABEL=BIN[|flags] ..." slo_sweep.sh NAME WORKLOAD...}
shift
WORKLOADS=${*:?at least one workload required}
SERVER=${SERVER:-valkey}
WORKERS=${WORKERS:-16}
DURATION=${DURATION:-15}
SWEEP_CONNS=${SWEEP_CONNS:-1 2 4 6 8 12 16 24}
SWEEP_PIPELINE=${SWEEP_PIPELINE:-10}
SLO_P99_MS=${SLO_P99_MS:-1.0}
OUT=$BENCH_ROOT/sweeps/$NAME
require_persistent "$OUT"
remote_protocol
BASE_DF_ARGS=${DF_EXTRA_ARGS:-}
BASE_VK_ARGS=${VK_EXTRA_ARGS:-}
BASE_REDIS_ARGS=${REDIS_EXTRA_ARGS:-}

for wl in $WORKLOADS; do
  load_workload "$wl"
  if [ "${BENCH_DRIVER:-memtier}" != memtier ]; then
    echo "slo_sweep.sh supports only memtier workloads; $wl uses driver $BENCH_DRIVER" >&2
    exit 1
  fi
done
require_memtier_capabilities "${MEMTIER_BIN:-memtier_benchmark}" $WORKLOADS

declare -A BIN=() ARGS=() IDENTITY=()
names=()
for spec in ${VARIANTS:?VARIANTS is required}; do
  n=${spec%%=*} rest=${spec#*=}
  BIN[$n]=${rest%%|*} ARGS[$n]=
  [ "$rest" = "${rest#*|}" ] || ARGS[$n]=${rest#*|}
  ARGS[$n]=${ARGS[$n]//,/ }
  names+=("$n")
done

mkdir -p "$OUT/manifests"
for n in "${names[@]}"; do
  target=${BIN[$n]}
  server_family "$SERVER" >/dev/null
  if [[ $target == docker://* ]]; then
    image_id=$(server_image_id "$SERVER" "${target#docker://}")
    BIN[$n]=docker://$image_id
    IDENTITY[$n]="$image_id  $target"
  else
    IDENTITY[$n]=$(rsh sha256sum "$target")
  fi
  flags=${ARGS[$n]}
  if [ "$SERVER" = valkey ] && [ -n "$BASE_VK_ARGS" ]; then
    flags=$BASE_VK_ARGS${flags:+ $flags}
  elif [ "$SERVER" = redis ] && [ -n "$BASE_REDIS_ARGS" ]; then
    flags=$BASE_REDIS_ARGS${flags:+ $flags}
  elif [ "$(server_family "$SERVER")" = dragonfly ] && [ -n "$BASE_DF_ARGS" ]; then
    flags=$BASE_DF_ARGS${flags:+ $flags}
  fi
  mfile=$OUT/manifests/$n.txt
  sig=$(printf '%s\n' \
    "server: $SERVER" "host: $BENCH_HOST" "duration: $DURATION" \
    "server_cpus: $SERVER_CPUS" "client_cpus: $CLIENT_CPUS" \
    "client_threads: $CLIENT_THREADS" "backlog: $TCP_BACKLOG" \
    "binary: ${IDENTITY[$n]}" "flags: $flags")
  if [ -f "$mfile" ]; then
    if [ "$(cat "$mfile")" != "$sig" ]; then
      echo "$OUT label '$n' has results from a different binary/flags/config; use a new NAME" >&2
      exit 1
    fi
  else
    printf '%s\n' "$sig" > "$mfile"
  fi
done

for wl in $WORKLOADS; do
  load_workload "$wl"
  for v in "${names[@]}"; do
    for w in $WORKERS; do
      threads=$((w * 2))
      ((threads <= CLIENT_THREADS)) || threads=$CLIENT_THREADS
      cpus=$(first_cpus "$CLIENT_CPUS" "$threads")
      for c in $SWEEP_CONNS; do
        step=$OUT/$wl/$v/w$w/c${c}p${SWEEP_PIPELINE}
        if grep -qs '^COMPLETE' "$step/STATUS"; then continue; fi
        require_free_space "${MIN_FREE_GB:-2}"
        rm -rf "$step"; mkdir -p "$step"
        CLIENT_THREADS=$threads CLIENT_THREADS_PER_WORKER= CLIENT_CPUS=$cpus \
          CLIENT_CONNECTIONS=$c CLIENT_PIPELINE=$SWEEP_PIPELINE WORKLOAD_PIPELINE= \
          LOAD_TABLE= DF_EXTRA_ARGS="$BASE_DF_ARGS ${ARGS[$v]}" \
          VK_EXTRA_ARGS="$BASE_VK_ARGS ${ARGS[$v]}" \
          REDIS_EXTRA_ARGS="$BASE_REDIS_ARGS ${ARGS[$v]}" \
          bash "$BENCH_LIB/runner.sh" -S "$SERVER" -T "$w" -t "$DURATION" \
          "$(server_flag "$SERVER")" "${BIN[$v]}" -o "$step" > "$step/runner.log" 2>&1 || {
            tail -20 "$step/runner.log"; exit 1; }
        echo "$(date +%T) sweep $wl $v w$w c=$c p=$SWEEP_PIPELINE done"
      done
    done
  done
done

python3 - "$OUT" "$SLO_P99_MS" "$BENCH_DIR" <<'PY'
import json, re, sys
from pathlib import Path

out, slo_ms, bench_dir = Path(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
sys.path.insert(0, bench_dir)
import ab_multi_report as amr  # noqa: E402

curves = {}
for status in sorted(out.glob("*/*/w*/*/STATUS")):
    if not status.read_text().startswith("COMPLETE"):
        continue
    step = status.parent
    wl, label, w_dir, load_dir = step.parts[-4:]
    w = int(w_dir[1:])
    js, step_srv = None, None
    for cand in sorted(step.glob(f"*_t{w}.json")):
        m_srv = re.fullmatch(r"(dragonfly|dragonfly-lattice|valkey|redis)_t(\d+)", cand.stem)
        if m_srv and int(m_srv[2]) == w:
            js, step_srv = cand, m_srv[1]
            break
    if js is None:
        continue
    m = amr.memtier(js)
    sc = amr.server_cpu(step / f"{step_srv}_t{w}.server-cpu.txt", step_srv)
    cc = amr.client_cpu(step / f"{step_srv}_t{w}.client-cpu.txt",
                        step / f"{step_srv}_t{w}.client-host-cpu.txt")
    cli_lim = (cc["cli_busy"] >= amr.CLIENT_THREAD_LIMIT
               or cc["cli_idle_min"] <= amr.CLIENT_IDLE_LIMIT)
    pt = dict(load=load_dir, server=step_srv, ops=m["ops"], p50=m["p50"], p99=m["p99"],
              p999=m["p999"], max1=m["max1"], srv_busy=sc["srv_busy"], cli_busy=cc["cli_busy"],
              client_limited=cli_lim, saturated=sc["srv_busy"] >= amr.SERVER_SATURATED)
    curves.setdefault(wl, {}).setdefault(label, {}).setdefault(str(w), []).append(pt)

summary = {"slo_p99_ms": slo_ms, "curves": {}, "slo_max_ops": {}}
for wl, by_label in curves.items():
    for label, by_w in by_label.items():
        for w, pts in by_w.items():
            pts.sort(key=lambda x: x["ops"])
            summary["curves"].setdefault(wl, {}).setdefault(label, {})[w] = pts
            under = [p for p in pts if p["p99"] <= slo_ms and not p["client_limited"]]
            best = max(under, key=lambda x: x["ops"]) if under else None
            summary["slo_max_ops"].setdefault(wl, {}).setdefault(label, {})[w] = best

(out / "sweep.json").write_text(json.dumps(summary, indent=2) + "\n")
print(f"Wrote {out / 'sweep.json'}")
PY
exit
}

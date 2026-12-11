#!/usr/bin/env bash
# Interleaved A/B of server binaries or flags on the remote host with the suite protocol.
# Usage: VARIANTS="LABEL=REMOTE_BINARY[|flag,flag] ..." ab.sh NAME [workload...]
#   Flags are comma-separated and appended to the server command line. The first label is the
#   base. Default workloads: the suite.
#   REMOTE_BINARY is a native binary path or docker://IMAGE; images are pinned by ID.
#   VK_EXTRA_ARGS supplies common Valkey flags, followed by each variant's flags.
# Env: SERVER (dragonfly, dragonfly-lattice, valkey, redis), WORKERS (2 4 8 16 32), ROUNDS (2),
#   DURATION (30), the suite.sh protocol overrides and runner.sh RATE_LIMIT_TOTAL /
#   WRITER_RATE_LIMIT_TOTAL (fixed offered load; set WORKERS to one count per experiment).
#   LOAD_TABLE (default = loads.tsv, or a calibrate.sh table.tsv) gives every label the same
#   per-worker client load. Transaction workloads (txn_*) run txn_bench.go with a fixed load
#   (workloads.py load) on every label instead; see README.md.
# Results: $BENCH_ROOT/experiments/NAME/{manifest.txt,summary.txt,<workload>/r<round>-<label>/}
# with runner.sh artifacts. Rounds alternate the label order (ABBA...). Resumable: runs whose
# STATUS is COMPLETE are skipped; the binaries must match manifest.txt. Run it under job.sh.
# Use this for causal A/B tests that need interleaving; use suite.sh to archive a build.
{
set -euo pipefail
source "$(dirname "$(readlink -f "$0")")/lib/common.sh"
require_host
require_job "$0"
NAME=${1:?usage: VARIANTS=\"LABEL=BIN[|flags] ...\" ab.sh NAME [workload...]}
shift
SERVER=${SERVER:-dragonfly}
OUT=$BENCH_ROOT/experiments/$NAME
require_persistent "$OUT"
remote_protocol
BASE_DF_ARGS=${DF_EXTRA_ARGS:-}
BASE_VK_ARGS=${VK_EXTRA_ARGS:-}
BASE_REDIS_ARGS=${REDIS_EXTRA_ARGS:-}
declare -A BIN=() ARGS=()
names=()
for spec in ${VARIANTS:?VARIANTS is required}; do
  n=${spec%%=*} rest=${spec#*=}
  BIN[$n]=${rest%%|*} ARGS[$n]=
  [ "$rest" = "${rest#*|}" ] || ARGS[$n]=${rest#*|}
  ARGS[$n]=${ARGS[$n]//,/ }
  names+=("$n")
done
WORKLOADS=${*:-$(python3 "$BENCH_LIB/workloads.py" list --suite)}
require_memtier_capabilities "${MEMTIER_BIN:-memtier_benchmark}" $WORKLOADS
if has_txn $WORKLOADS; then
  TXN_BENCH_BIN=$(txn_bench_bin)
  export TXN_BENCH_BIN
fi
if has_driver zset $WORKLOADS; then
  ZSET_BENCH_BIN=$(zset_bench_bin)
  export ZSET_BENCH_BIN
fi
if has_driver bullmq $WORKLOADS; then
  BULLMQ_BENCH_TARGET=$(bullmq_bench_target)
  export BULLMQ_BENCH_TARGET
fi
if has_driver asynq $WORKLOADS; then
  ASYNQ_BENCH_TARGET=$(asynq_bench_target)
  export ASYNQ_BENCH_TARGET
fi
if has_driver feast $WORKLOADS; then
  FEAST_BENCH_TARGET=$(feast_bench_target)
  export FEAST_BENCH_TARGET
fi
binary_lines=()
for n in "${names[@]}"; do
  target=${BIN[$n]}
  server_family "$SERVER" >/dev/null
  if [[ $target == docker://* ]]; then
    image_id=$(server_image_id "$SERVER" "${target#docker://}")
    BIN[$n]=docker://$image_id
    identity="$image_id  $target"
  else
    identity=$(rsh sha256sum "$target")
  fi
  flags=${ARGS[$n]}
  if [ "$SERVER" = valkey ] && [ -n "$BASE_VK_ARGS" ]; then
    flags=$BASE_VK_ARGS${flags:+ $flags}
  elif [ "$SERVER" = redis ] && [ -n "$BASE_REDIS_ARGS" ]; then
    flags=$BASE_REDIS_ARGS${flags:+ $flags}
  elif [ "$(server_family "$SERVER")" = dragonfly ] && [ -n "$BASE_DF_ARGS" ]; then
    flags=$BASE_DF_ARGS${flags:+ $flags}
  fi
  binary_lines+=("$n: $identity flags: $flags")
done
binaries=$(printf '%s\n' "${binary_lines[@]}")
mkdir -p "$OUT"
if [ -f "$OUT/manifest.txt" ]; then
  if [ "$(sed -n '/^binaries:/,$p' "$OUT/manifest.txt" | tail -n +2)" != "$binaries" ]; then
    echo "$OUT has results from other binaries or flags; use a new NAME" >&2
    exit 1
  fi
else
  {
    echo "date: $(date -Is)"; echo "server: $SERVER host: $BENCH_HOST"
    if [ -n "${LOAD_TABLE:-}" ]; then
      split_note=${SPLIT_WRITER_CPUS:+ split_writer_cpus=$SPLIT_WRITER_CPUS}
      echo "client: per (workload, workers) from the load table, memtier on CPUs 0..threads-1" \
        "client_cpus=$CLIENT_CPUS$split_note server_cpus=$SERVER_CPUS backlog=$TCP_BACKLOG"
    else
      echo "client: threads=$CLIENT_THREADS per_worker=${CLIENT_THREADS_PER_WORKER:-fixed}" \
        "cpus=$CLIENT_CPUS conns=$CLIENT_CONNECTIONS" \
        "pipeline=$CLIENT_PIPELINE server_cpus=$SERVER_CPUS backlog=$TCP_BACKLOG"
    fi
    echo "duration: ${DURATION:-30} rounds: ${ROUNDS:-2} workers: $WORKERS"
    [ -z "${RATE_LIMIT_TOTAL:-}${WRITER_RATE_LIMIT_TOTAL:-}" ] ||
      echo "rate: main=${RATE_LIMIT_TOTAL:-} writers=${WRITER_RATE_LIMIT_TOTAL:-} req/s"
    [ -z "${LOAD_TABLE:-}" ] ||
      { echo "load table: $LOAD_TABLE sha256=$(sha256sum < "$LOAD_TABLE" | cut -d' ' -f1)"
        echo "  workload workers threads conns pipeline"
        awk -v wls=" $WORKLOADS " -v ws=" $WORKERS " '!/^#/ && index(wls, " " $1 " ") &&
          index(ws, " " $2 " ") { print "  " $1, $2, $3, $4, $5 }' "$LOAD_TABLE"; }
    if [ -n "${TXN_BENCH_BIN:-}" ]; then
      read -r per_worker txn_conns _ <<< "$(python3 "$BENCH_LIB/workloads.py" load txn_1k10 1)"
      echo "txn workloads: txn_bench sha256=$(sha256sum < "$TXN_BENCH_BIN" | cut -d' ' -f1)" \
        "fixed load: $per_worker threads/worker up to $CLIENT_THREADS, $txn_conns conns," \
        "pipeline 1; no load table"
    fi
    case $SERVER in
      valkey) protocol_args=$BASE_VK_ARGS ;;
      redis) protocol_args=$BASE_REDIS_ARGS ;;
      *) protocol_args=$BASE_DF_ARGS ;;
    esac
    echo "protocol server args: $protocol_args"
    echo "binaries:"; echo "$binaries"
  } > "$OUT/manifest.txt"
fi
reversed=()
for ((i = ${#names[@]} - 1; i >= 0; i--)); do reversed+=("${names[$i]}"); done
for wl in $WORKLOADS; do
  load_workload "$wl"
  for ((r = 0; r < ${ROUNDS:-2}; r++)); do
    order=("${names[@]}")
    ((r % 2 == 0)) || order=("${reversed[@]}")
    for v in "${order[@]}"; do
      o=$OUT/$wl/r$r-$v
      if grep -qs '^COMPLETE' "$o/STATUS"; then continue; fi
      require_free_space "${MIN_FREE_GB:-2}"
      rm -rf "$o"; mkdir -p "$o"
      DF_EXTRA_ARGS="$BASE_DF_ARGS ${ARGS[$v]}" \
        VK_EXTRA_ARGS="$BASE_VK_ARGS ${ARGS[$v]}" \
        REDIS_EXTRA_ARGS="$BASE_REDIS_ARGS ${ARGS[$v]}" \
        bash "$BENCH_LIB/runner.sh" -S "$SERVER" -T "$WORKERS" -t "${DURATION:-30}" \
        "$(server_flag "$SERVER")" "${BIN[$v]}" -o "$o" > "$o/runner.log" 2>&1 || {
          tail -20 "$o/runner.log"; exit 1; }
      echo "$(date +%T) $wl r$r $v done"
    done
  done
done
python3 "$BENCH_LIB/ab_summary.py" "$OUT" "${names[0]}" | tee "$OUT/summary.txt"
echo "ALL DONE $(date -Is)"
exit
}

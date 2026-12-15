#!/usr/bin/env bash
# Interleaved local A/B of Dragonfly binaries or flags on this host, no network hop.
# Usage: local_ab.sh NAME ROUNDS "WORKERS" "WORKLOADS" LABEL=BINARY[|server flags]...
# Results: $BENCH_ROOT/experiments/NAME/{manifest.txt,summary.txt,
#   r<round>/<workload>/t<workers>/<label>/{memtier*.json,command.txt,layout.txt,DONE,...}}.
# Resumable: rerunning the same command skips runs with DONE. The binaries' checksums must
# match manifest.txt, so a resumed experiment never mixes builds. Run it under job.sh.
# Default layout pins server workers to CPUs 0..workers-1 and client drivers to the remaining
# host CPUs. Override SERVER_CPUS / CLIENT_CPUS to customize pinning. LOAD_TABLE selects
# per-workload/per-worker threads, connections and pipeline. Without it, CLIENT_THREADS /
# CLIENT_CONNECTIONS / CLIENT_TOTAL_CONNS set a common load.
# Every run starts a fresh server; prefill uses PREFILL_KEY_MAXIMUM before measuring hot keys.
# Snapshot workloads require the remote runner; this script rejects them before starting any run.
# Transaction workloads (txn_*) run txn_bench.go (TXN_BENCH_BIN, else built once) instead of
# memtier. They use LOAD_TABLE when present, otherwise workloads.py's fixed load, on the first
# client CPUs after prefill; txn_bench writes memtier-compatible memtier.json.
# SERVER_BASE_FLAGS defaults to "--tcp_backlog=1024 --interpreter_per_thread=32
# --pipeline_queue_limit=100000 --pubsub_slow_subscriber_timeout_ms=100".
# TEST_TIME (20), PORT (7400).
{
set -euo pipefail
source "$(dirname "$(readlink -f "$0")")/lib/common.sh"
require_job "$0"
NAME=${1:?usage: local_ab.sh NAME ROUNDS WORKERS WORKLOADS LABEL=BIN[|flags]...}
ROUNDS=$2 WORKERS=$3 WORKLOADS=$4
shift 4
for wl in $WORKLOADS; do
  load_workload "$wl"
  if [ "$SNAPSHOT_TRIGGER" = 1 ]; then
    echo "Snapshot workload $wl is not supported by local_ab.sh; use remote ab.sh instead." >&2
    exit 1
  fi
done
OUT_ROOT=$BENCH_ROOT/experiments/$NAME
require_persistent "$OUT_ROOT"
require_free_space "${MIN_FREE_GB:-2}"
LOAD_TABLE=${LOAD_TABLE:-}
if [ -n "$LOAD_TABLE" ] && [ ! -f "$LOAD_TABLE" ]; then
  echo "LOAD_TABLE not found: $LOAD_TABLE" >&2
  exit 1
fi
LOAD_TABLE_SHA256=none
[ -z "$LOAD_TABLE" ] || LOAD_TABLE_SHA256=$(sha256sum "$LOAD_TABLE" | awk '{print $1}')
LABELS=() BINS=() FLAGS=()
for a in "$@"; do
  LABELS+=("${a%%=*}"); rest=${a#*=}; BINS+=("${rest%%|*}")
  if [[ $rest == *"|"* ]]; then FLAGS+=("${rest#*|}"); else FLAGS+=(""); fi
done
SERVER_CPUS=${SERVER_CPUS:-} CLIENT_CPUS=${CLIENT_CPUS:-}
CLIENT_THREADS=${CLIENT_THREADS:-} CLIENT_CONNECTIONS=${CLIENT_CONNECTIONS:-}
CLIENT_TOTAL_CONNS=${CLIENT_TOTAL_CONNS:-400}
CLIENT_PIPELINE=${CLIENT_PIPELINE:-10} TEST_TIME=${TEST_TIME:-20} PORT=${PORT:-7400}
MEMTIER_BIN=${MEMTIER_BIN:-memtier_benchmark}
DEFAULT_SERVER_BASE_FLAGS="--tcp_backlog=1024 --interpreter_per_thread=32"
DEFAULT_SERVER_BASE_FLAGS+=" --pipeline_queue_limit=100000 --pubsub_slow_subscriber_timeout_ms=100"
SERVER_BASE_FLAGS=${SERVER_BASE_FLAGS:-$DEFAULT_SERVER_BASE_FLAGS}
require_memtier_capabilities "$MEMTIER_BIN" $WORKLOADS
TXN_BIN=
if has_txn $WORKLOADS; then
  TXN_BIN=$(txn_bench_bin)
fi
ZSET_BIN=
if has_driver zset $WORKLOADS; then
  ZSET_BIN=$(zset_bench_bin)
fi
mkdir -p "$OUT_ROOT"
binaries=$(for i in "${!LABELS[@]}"; do
  echo "${LABELS[$i]}: $(sha256sum "${BINS[$i]}") flags: ${FLAGS[$i]}"
done)
if [ -f "$OUT_ROOT/manifest.txt" ]; then
  if [ "$(sed -n "/^binaries:/,\$p" "$OUT_ROOT/manifest.txt" | tail -n +2)" != "$binaries" ]; then
    echo "$OUT_ROOT has results from other binaries or flags; use a new NAME" >&2
    exit 1
  fi
  if ! grep -Fxq "load_table_sha256: $LOAD_TABLE_SHA256" "$OUT_ROOT/manifest.txt"; then
    echo "$OUT_ROOT has results from another load table; use a new NAME" >&2
    exit 1
  fi
  echo "resumed: $(date -Is)" >> "$OUT_ROOT/resumed.txt"
else
  {
    echo "date: $(date -Is)"; echo "host: $(hostname)"; lscpu | grep -E "Model name|^CPU\(s\)"
    echo "server_cpus: ${SERVER_CPUS:-auto} client_cpus: ${CLIENT_CPUS:-auto}"
    echo "client: threads=${CLIENT_THREADS:-auto} conns=${CLIENT_CONNECTIONS:-auto}" \
      "total_conns=$CLIENT_TOTAL_CONNS pipeline=$CLIENT_PIPELINE"
    echo "load_table_sha256: $LOAD_TABLE_SHA256"
    echo "test_time: $TEST_TIME rounds: $ROUNDS workers: $WORKERS workloads: $WORKLOADS"
    echo "server flags: $SERVER_BASE_FLAGS"
    if has_driver memtier $WORKLOADS; then "$MEMTIER_BIN" --version | head -1; fi
    [ -z "$TXN_BIN" ] || echo "txn_bench: $(sha256sum "$TXN_BIN")"
    [ -z "$ZSET_BIN" ] || echo "zset_bench: $(sha256sum "$ZSET_BIN")"
    echo "binaries:"; echo "$binaries"
  } > "$OUT_ROOT/manifest.txt"
  [ -z "$LOAD_TABLE" ] || cp "$LOAD_TABLE" "$OUT_ROOT/load-table.tsv"
fi

layout() { # workers: sets S_CPUS, C_CPUS, C_THREADS and C_CONNS
  local n=$1 total
  S_CPUS=$SERVER_CPUS C_CPUS=$CLIENT_CPUS
  if [ -z "$S_CPUS" ] || [ -z "$C_CPUS" ]; then
    total=$(nproc)
    [ "$n" -lt "$total" ] || { echo "workers ($n) must be < host CPUs ($total)" >&2; exit 1; }
    [ -n "$S_CPUS" ] || S_CPUS="0-$((n - 1))"
    [ -n "$C_CPUS" ] || C_CPUS="$n-$((total - 1))"
  fi
  C_THREADS=${CLIENT_THREADS:-$(taskset -c "$C_CPUS" nproc)}
  C_CONNS=${CLIENT_CONNECTIONS:-$((CLIENT_TOTAL_CONNS / C_THREADS))}
  C_PIPELINE=${WORKLOAD_PIPELINE:-$CLIENT_PIPELINE}
}

table_load() { # workload workers -> sets C_THREADS, C_CONNS and C_PIPELINE; fails without a row
  local row
  row=$(awk -F '\t' -v name="$1" -v workers="$2" \
    '$1 == name && $2 == workers { print $3, $4, $5; exit }' "$LOAD_TABLE")
  [ -n "$row" ] || return 1
  read -r C_THREADS C_CONNS C_PIPELINE <<< "$row"
}

server_pid=
rtt_pid=
stop_server() {
  stop_rtt_sampler
  [ -n "$server_pid" ] || return 0
  kill "$server_pid" 2>/dev/null || true
  wait "$server_pid" 2>/dev/null || true
  server_pid=
}
trap stop_server EXIT

memtier_cmd() { # cpus threads conns json side -> sets CMD
  memtier_command 127.0.0.1 "$PORT" "$1" "$2" "$3" "$C_PIPELINE" "$TEST_TIME" "$4" "$5"
  CMD=("${MEMTIER_CMD[@]}")
}

run_one() { # round label bin workers flags
  local out=$OUT_ROOT/r$1/$wl/t$4/$2 sflags
  if [ -e "$out/DONE" ]; then
    if [ "$prefill" = 1 ] && [ "$PREFILL_KEY_MAXIMUM" != "$keys" ]; then
      if [ ! -f "$out/prefill-dbsize.txt" ] ||
          [ "$(cat "$out/prefill-dbsize.txt")" != "$((PREFILL_KEY_MAXIMUM + 1))" ]; then
        echo "$out has incompatible prefill; use a new experiment NAME" >&2
        exit 1
      fi
    fi
    return
  fi
  rm -rf "$out"; mkdir -p "$out"
  read -r -a sflags <<< "$SERVER_BASE_FLAGS $5"
  layout "$4"
  load_source=${LOAD_TABLE:-none}
  if [ -n "$txn" ]; then
    if [ -n "$LOAD_TABLE" ] && table_load "$wl" "$4"; then
      if [ "$C_PIPELINE" != 1 ]; then
        echo "Transaction workload $wl requires pipeline 1 in $LOAD_TABLE" >&2
        exit 1
      fi
    else

      # Without a table row, transactions use their fixed load.
      load_source=fixed
      read -r C_THREADS C_CONNS _ <<< \
        "$(python3 "$BENCH_LIB/workloads.py" load "$wl" "$4" "$(taskset -c "$C_CPUS" nproc)")"
    fi
    C_PIPELINE=1
    C_CPUS=$(first_cpus "$C_CPUS" "$C_THREADS")
  elif [ "$driver" = zset ]; then
    load_source=fixed
    read -r C_THREADS C_CONNS C_PIPELINE <<< \
      "$(python3 "$BENCH_LIB/workloads.py" load "$wl" "$4" "$(taskset -c "$C_CPUS" nproc)")"
    C_CPUS=$(first_cpus "$C_CPUS" "$C_THREADS")
  elif [ -n "$LOAD_TABLE" ] && ! table_load "$wl" "$4"; then
    echo "No load for $wl with $4 workers in $LOAD_TABLE" >&2
    exit 1
  fi
  echo "server_cpus=$S_CPUS client_cpus=$C_CPUS threads=$C_THREADS conns=$C_CONNS" \
    "pipeline=$C_PIPELINE load_table=$load_source" \
    > "$out/layout.txt"
  taskset -c "$S_CPUS" "$3" --logtostderr --port "$PORT" --proactor_threads "$4" \
    "${sflags[@]}" > "$out/server.log" 2>&1 < /dev/null &
  server_pid=$!
  for _ in $(seq 100); do
    [ "$(redis-cli -p "$PORT" ping 2>/dev/null)" = PONG ] && break
    sleep 0.1
  done
  if [ -n "$txn" ]; then
    taskset -c "$C_CPUS" "$TXN_BIN" -address "127.0.0.1:$PORT" -keyspace $((keys + 1)) \
      -prefill-keyspace $((PREFILL_KEY_MAXIMUM + 1)) -prefill-only \
      > "$out/prefill.txt" 2>&1
    verify_prefill 127.0.0.1 "$PORT" "$out/prefill-dbsize.txt" "$out"
  elif [ "$driver" = zset ]; then
    taskset -c "$C_CPUS" "$ZSET_BIN" -address "127.0.0.1:$PORT" -sets "${ZSET_SETS:-256}" \
      -members "${ZSET_MEMBERS:-100000}" -member-bytes "${ZSET_MEMBER_BYTES:-20}" \
      -op "${ZSET_OP:-zadd_update}" -window "${ZSET_WINDOW:-100}" \
      -fill-order "${ZSET_FILL_ORDER:-random}" -t 16 -prefill-only \
      > "$out/prefill.txt" 2>&1
    redis-cli -p "$PORT" dbsize > "$out/prefill-dbsize.txt"
  elif [ "$prefill" = 1 ]; then
    memtier_prefill_command 127.0.0.1 "$PORT" "$C_CPUS"
    { printf '%q ' "${MEMTIER_CMD[@]}"; echo; } > "$out/prefill-command.txt"
    "${MEMTIER_CMD[@]}" > "$out/prefill.txt" 2>&1
    verify_prefill 127.0.0.1 "$PORT" "$out/prefill-dbsize.txt" "$out"
    initialize_hot_keys 127.0.0.1 "$PORT" "$out/prefill-integer-keys.txt"
  fi
  local diag=$out/diagnostics
  capture_hosts "$diag"
  idle_probe 127.0.0.1 "$PORT" "$diag/local.before.json"
  start_rtt_sampler 127.0.0.1 "$PORT" "$diag/local.loaded.jsonl"
  pidstat -t -u -p "$server_pid" 1 "$TEST_TIME" > "$out/server-cpu.txt" 2>&1 &
  local pstat=$! writers=() rcmd
  if [ "$split" = 1 ]; then
    local cpus=() part nw nr rcpus wcpus wtotal
    for part in ${C_CPUS//,/ }; do
      if [[ $part == *-* ]]; then cpus+=($(seq "${part%-*}" "${part#*-}")); else cpus+=("$part"); fi
    done
    if [ -n "$LOAD_TABLE" ]; then
      wtotal=$(((WRITER_THREADS * WRITER_CONNECTIONS * C_THREADS * C_CONNS + 200) / 400))
      ((wtotal >= 1)) || wtotal=1
      nw=$(((wtotal + C_CONNS - 1) / C_CONNS))
      ((nw <= WRITER_THREADS)) || nw=$WRITER_THREADS
      nr=$C_THREADS
      if ((nr + nw > ${#cpus[@]})); then
        echo "Insufficient client CPUs for calibrated split load $wl: $nr + $nw" >&2
        exit 1
      fi
      wconns=$(((wtotal + nw / 2) / nw))
      rconns=$C_CONNS
      rcpus=$(IFS=,; echo "${cpus[*]:0:nr}")
      wcpus=$(IFS=,; echo "${cpus[*]:nr:nw}")
    else
      nw=$(((${#cpus[@]} + 1) / 3)) nr=$((${#cpus[@]} - (${#cpus[@]} + 1) / 3))
      rcpus=$(IFS=,; echo "${cpus[*]:0:nr}") wcpus=$(IFS=,; echo "${cpus[*]:nr}")
      rconns=$((CLIENT_TOTAL_CONNS * 4 / 5 / nr)) wconns=$((CLIENT_TOTAL_CONNS / 5 / nw))
    fi
    echo "split: get_cpus=$rcpus x$rconns write_cpus=$wcpus x$wconns" >> "$out/layout.txt"
    memtier_cmd "$rcpus" "$nr" "$rconns" "$out/memtier-get.json" main
    rcmd=("${CMD[@]}")
    memtier_cmd "$wcpus" "$nw" "$wconns" "$out/memtier-set.json" writer
    { printf '%q ' "${rcmd[@]}"; echo; printf '%q ' "${CMD[@]}"; echo; } > "$out/command.txt"
    "${CMD[@]}" > "$out/memtier-set.txt" 2>&1 &
    writers+=($!)
  elif [ -n "$txn" ]; then
    rcmd=(taskset -c "$C_CPUS" "$TXN_BIN" -address "127.0.0.1:$PORT" -t "$C_THREADS"
          -c "$C_CONNS" --pipeline 1 -duration "${TEST_TIME}s" -keyspace $((keys + 1))
          -keys "$txn" -prefill-keyspace $((PREFILL_KEY_MAXIMUM + 1)) -prefill=false
          --json-out-file "$out/memtier.json")
    { printf '%q ' "${rcmd[@]}"; echo; } > "$out/command.txt"
  elif [ "$driver" = zset ]; then
    rcmd=(taskset -c "$C_CPUS" "$ZSET_BIN" -address "127.0.0.1:$PORT" -t "$C_THREADS"
          -c "$C_CONNS" --pipeline "$C_PIPELINE" -duration "${TEST_TIME}s"
          -sets "${ZSET_SETS:-256}" -members "${ZSET_MEMBERS:-100000}"
          -member-bytes "${ZSET_MEMBER_BYTES:-20}" -op "${ZSET_OP:-zadd_update}"
          -window "${ZSET_WINDOW:-100}" -fill-order "${ZSET_FILL_ORDER:-random}"
          -prefill=false --json-out-file "$out/memtier.json")
    { printf '%q ' "${rcmd[@]}"; echo; } > "$out/command.txt"
  else
    memtier_cmd "$C_CPUS" "$C_THREADS" "$C_CONNS" "$out/memtier.json" main
    rcmd=("${CMD[@]}")
    { printf '%q ' "${rcmd[@]}"; echo; } > "$out/command.txt"
  fi
  "${rcmd[@]}" > "$out/memtier.txt" 2>&1 || { tail -5 "$out/memtier.txt"; exit 1; }
  for j in "${writers[@]}"; do wait "$j" || { tail -5 "$out/memtier-set.txt"; exit 1; }; done
  stop_rtt_sampler
  wait "$pstat" || true
  curl -s "localhost:$PORT/metrics" > "$out/metrics.prom" || true
  idle_probe 127.0.0.1 "$PORT" "$diag/local.after.json"
  stop_server
  touch "$out/DONE"
  echo "$(date +%T) r$1 $wl t$4 $2 $(python3 "$BENCH_LIB/ab_summary.py" --one "$out")"
}

n=${#LABELS[@]}
for ((r = 0; r < ROUNDS; ++r)); do
  for wl in $WORKLOADS; do
    load_workload "$wl"
    split=0 prefill=$PREFILL keys=$KEY_MAXIMUM txn=$TXN_KEYS driver=$BENCH_DRIVER
    [ -z "$WRITER_CPUS" ] || split=1
    for w in $WORKERS; do
      # Rotate the order by round so no binary always runs first.
      for ((k = 0; k < n; ++k)); do
        i=$(((k + r) % n))
        run_one "$r" "${LABELS[$i]}" "${BINS[$i]}" "$w" "${FLAGS[$i]}"
      done
    done
  done
done
python3 "$BENCH_LIB/ab_summary.py" "$OUT_ROOT" "${LABELS[0]}" | tee "$OUT_ROOT/summary.txt"
echo "ALL DONE $(date -Is)"
exit
}

#!/usr/bin/env bash
# Runs one memtier case against one server on the remote host, for several worker counts.
# Per worker count: start server -> FLUSHALL -> [prefill] -> memtier (+ writer) -> INFO, logs,
# CPU and network counters -> stop. Usually called by suite.sh or ab.sh, not directly.
# Usage: runner.sh -o OUT_DIR [-S "valkey dragonfly"] [-T "1 8 22"]
#                  [-t SECONDS] [-r RATIO] [-d DRAGONFLY_BIN]
#                  [-v VALKEY_SERVER_BIN|docker://IMAGE]
#                  [-H HOST] [-u USER] [-i SSH_KEY]
# OUT_DIR must be persistent (see common.sh). OUT_DIR/STATUS ends as COMPLETE, FAILED or
# INTERRUPTED. Refuses to run outside job.sh unless BENCH_ATTACHED_OK=1. One run per remote
# host (lock under $BENCH_ROOT/locks; a second run waits BENCH_LOCK_WAIT=60 s, then exits 3).
# Remote /tmp holds only server pidfiles and logs; logs are copied back.
#
# Client: CLIENT_THREADS, CLIENT_CPUS, CLIENT_CONNECTIONS (per thread), CLIENT_PIPELINE,
#   WORKLOAD_PIPELINE (overrides CLIENT_PIPELINE). CLIENT_THREADS_PER_WORKER=R runs
#   min(R x workers, CLIENT_THREADS) memtier threads on the first that many CLIENT_CPUS and
#   scales split-mode writers (threads and connections) by the same factor.
#   LOAD_TABLE=table.tsv (calibrate.sh) instead takes threads, connections and pipeline per
#   worker count for $WORKLOAD; every A/B side must use the same table. Split-mode writers
#   then keep the share of the readers' connections that they have in the 40 x 10 protocol
#   (WRITER_THREADS x WRITER_CONNECTIONS per 400 reader connections), on the fewest threads
#   (at most WRITER_THREADS) that keep each at a reader thread's connections or fewer.
#   WRITERS_BY_SHARE=1 sizes them the same way without a table (calibrate.sh probes).
#   Server: PIN_SERVER=1 with SERVER_CPUS,
#   TCP_BACKLOG (1024; 256 overflows with hundreds of connections and adds ~200 ms SYN
#   retransmits), DF_EXTRA_ARGS / VK_EXTRA_ARGS appended to the server command.
#   Valkey/Redis use Docker by default; -v selects a native binary or Docker image. Dragonfly
#   accepts a native binary or Docker image through -d. Docker images must be pinned before a
#   run by ab.sh.
# Workload (normally from workloads.py env): KEY_MAXIMUM, PREFILL_KEY_MAXIMUM (defaults to
#   KEY_MAXIMUM when PREFILL=1; setting it lower yields hit rate = (prefill+1)/(max+1), higher
#   prefills background keys), RATIO, MSET_KEYS, MGET_KEYS, BENCH_COMMAND, KEY_PATTERN,
#   KEY_ZIPF_EXP, MEMTIER_EXTRA, DATA_SIZE, KEY_PREFIX, PREFILL=1 (write every key once after
#   FLUSHALL; PREFILL_THREADS/CONNECTIONS/PIPELINE default to 20/1/100), PREFILL_ZERO_HOT_KEYS.
#   Split mode: WRITER_CPUS runs a concurrent writer memtier with
#   WRITER_THREADS x WRITER_CONNECTIONS sending SET; the main memtier
#   becomes GET-only. Writer output is <tag>.writer.*. Requires PROFILE_CLIENT=1.
#   CAPTURE_MEMORY=1 (default) records idle/prefilled/post_run INFO memory + /proc/PID/status
#   checkpoints to memory/<tag>.json.
# Transactions: TXN_KEYS=N runs txn_bench.go (TXN_BENCH_BIN, else built by common.sh) instead
#   of memtier: MULTI, 50 SETs over N distinct keys of 0..KEY_MAXIMUM, EXEC. Every key is
#   prefilled first (txn_bench -prefill-only). The load is fixed per workload (workloads.py
#   load), not by LOAD_TABLE or CLIENT_THREADS_PER_WORKER; <tag>.json is memtier-compatible
#   (one request per transaction). RATE_LIMIT_TOTAL is not supported.
# memtier: MEMTIER_BIN (default memtier_benchmark from PATH) selects the binary; its version is
#   saved as memtier_version.txt. Memtier >= 2.5.0 is required; Zipf also needs
#   --key-zipf-exp. The run stops before starting a server if either check fails.
# Fixed offered load: RATE_LIMIT_TOTAL (main memtier) and WRITER_RATE_LIMIT_TOTAL (split
#   writers) are requests/s per side, spread evenly over its connections (memtier
#   --rate-limiting is per connection). memtier times requests from their actual send and
#   drops budget it could not send, so a stalled server shows a lower achieved rate, not
#   higher latency: compare the achieved rate with the target.
# Diagnostics: PROFILE_CLIENT=1 (memtier pidstat + mpstat), PROFILE_SERVER_CPU=1 (server
#   pidstat).
set -euo pipefail

# Parse the whole script before running it, so editing it cannot break a running benchmark.
{
source "$(dirname "$(readlink -f "$0")")/common.sh"
require_host

SRV_HOST=$BENCH_HOST
SRV_USER=$BENCH_USER
SSH_KEY=$BENCH_SSH_KEY
THREAD_LIST="1 8 22"
TEST_TIME=30
RATIO=${RATIO:-1:1}
OUT_DIR=""
VK_PORT=6382
DF_PORT=6383
REDIS_PORT=6384
DF_BIN=/opt/benchmark/dragonfly
DF_IMAGE=
KV_BIN=
VK_IMAGE=${VK_IMAGE:-valkey/valkey:latest}
REDIS_IMAGE=${REDIS_IMAGE:-redis:latest}
DF_IMAGE_OVERRIDE=
KV_IMAGE_OVERRIDE=
VK_INSTANCE="$$_$RANDOM"
SERVER_CONTAINER="bench_server_$VK_INSTANCE"
VK_PIDFILE="/tmp/bench_vk_$VK_INSTANCE.pid"
REDIS_PIDFILE="/tmp/bench_redis_$VK_INSTANCE.pid"
VK_LOGFILE="/tmp/bench_vk_$VK_INSTANCE.log"
REDIS_LOGFILE="/tmp/bench_redis_$VK_INSTANCE.log"
SERVER_CONTAINER_STARTED=0
SERVERS="valkey dragonfly"
while getopts "H:u:i:T:t:r:o:S:d:v:" opt; do
  case $opt in
    H) SRV_HOST=$OPTARG ;;
    u) SRV_USER=$OPTARG ;;
    i) SSH_KEY=$OPTARG ;;
    T) THREAD_LIST=$OPTARG ;;
    t) TEST_TIME=$OPTARG ;;
    r) RATIO=$OPTARG ;;
    o) OUT_DIR=$OPTARG ;;
    S) SERVERS=$OPTARG ;;
    d)
      [ -n "$OPTARG" ] || { echo "Dragonfly-family target must not be empty" >&2; exit 1; }
      if [[ $OPTARG == docker://* ]]; then
        DF_BIN=
        DF_IMAGE_OVERRIDE=${OPTARG#docker://}
      else
        DF_BIN=$OPTARG
        DF_IMAGE_OVERRIDE=
      fi
      ;;
    v)
      [ -n "$OPTARG" ] || { echo "Valkey/Redis target must not be empty" >&2; exit 1; }
      if [[ $OPTARG == docker://* ]]; then
        KV_BIN=
        KV_IMAGE_OVERRIDE=${OPTARG#docker://}
      else
        KV_BIN=$OPTARG
        KV_IMAGE_OVERRIDE=
      fi
      ;;
    *) echo "see header for usage"; exit 1 ;;
  esac
done
printf -v DF_BIN_CMD '%q' "$DF_BIN"
printf -v KV_BIN_CMD '%q' "$KV_BIN"
[ -n "$OUT_DIR" ] || { echo "runner.sh: -o OUT_DIR is required" >&2; exit 1; }
require_persistent "$OUT_DIR"
require_job "$0"
if [ -n "${WORKLOAD_MAX_WORKERS:-}" ]; then
  filtered_threads=""
  for n in $THREAD_LIST; do
    if ((n <= WORKLOAD_MAX_WORKERS)); then
      filtered_threads+="${filtered_threads:+ }$n"
    fi
  done
  THREAD_LIST=${filtered_threads:-$WORKLOAD_MAX_WORKERS}
fi
table_load() { # workers -> "threads conns pipeline" from LOAD_TABLE for $WORKLOAD
  awk -F'\t' -v wl="$WORKLOAD" -v n="$1" \
    '$1 == wl && $2 == n { print $3, $4, $5; found = 1 } END { exit !found }' \
    "$LOAD_TABLE"
}
TXN_KEYS=${TXN_KEYS:-}
BENCH_DRIVER=${BENCH_DRIVER:-}
if [ -z "$BENCH_DRIVER" ]; then
  BENCH_DRIVER=$([ -n "$TXN_KEYS" ] && echo txn || echo memtier)
fi
case "$BENCH_DRIVER" in
  memtier|txn|zset|bullmq|asynq|feast) ;;
  *) echo "Unsupported benchmark driver: $BENCH_DRIVER" >&2; exit 1 ;;
esac
if [ "$BENCH_DRIVER" = txn ]; then
  [ -z "${RATE_LIMIT_TOTAL:-}" ] || { echo "txn workloads have no rate limiting" >&2; exit 1; }
  TXN_BIN=$(txn_bench_bin)
elif [ "$BENCH_DRIVER" = zset ]; then
  [ -z "${RATE_LIMIT_TOTAL:-}" ] || { echo "zset workloads have no rate limiting" >&2; exit 1; }
  ZSET_BIN=$(zset_bench_bin)
elif [ "$BENCH_DRIVER" = bullmq ]; then
  [ -z "${RATE_LIMIT_TOTAL:-}" ] || { echo "bullmq workloads have no rate limiting" >&2; exit 1; }
  FRAMEWORK_TARGET=$(bullmq_bench_target)
elif [ "$BENCH_DRIVER" = asynq ]; then
  [ -z "${RATE_LIMIT_TOTAL:-}" ] || { echo "asynq workloads have no rate limiting" >&2; exit 1; }
  FRAMEWORK_TARGET=$(asynq_bench_target)
elif [ "$BENCH_DRIVER" = feast ]; then
  [ -z "${RATE_LIMIT_TOTAL:-}" ] || { echo "feast workloads have no rate limiting" >&2; exit 1; }
  FRAMEWORK_TARGET=$(feast_bench_target)
elif [ -n "${LOAD_TABLE:-}" ]; then
  for n in $THREAD_LIST; do
    table_load "$n" > /dev/null ||
      { echo "no calibrated load for $WORKLOAD workers=$n in $LOAD_TABLE" >&2; exit 1; }
  done
fi
MEMTIER_BIN=${MEMTIER_BIN:-memtier_benchmark}
if [ "$BENCH_DRIVER" = memtier ]; then
  needs_zipf=0
  [ -z "${KEY_ZIPF_EXP:-}" ] || needs_zipf=1
  require_memtier_binary "$MEMTIER_BIN" "$needs_zipf"
fi
# Cleanup stops every server recorded in this run's remote pidfiles, so a concurrent run on the
# same host would kill this run's server. Take the lock before installing the cleanup trap; child
# processes inherit it, so it is released only when the last of them exits.
LOCK_DIR=${BENCH_LOCK_DIR:-$BENCH_ROOT/locks}
mkdir -p "$LOCK_DIR"
exec 9>>"$LOCK_DIR/remote-$SRV_HOST.lock"
if ! flock -w "${BENCH_LOCK_WAIT:-60}" 9; then
  echo "Another benchmark holds $LOCK_DIR/remote-$SRV_HOST.lock; refusing to share" \
    "$SRV_HOST. Queue this run with JOB_AFTER=NAME job.sh start instead." >&2
  exit 3
fi
mkdir -p "$OUT_DIR"
CLIENT_THREADS=${CLIENT_THREADS:-$(nproc)}
CLIENT_THREADS_PER_WORKER=${CLIENT_THREADS_PER_WORKER:-}
CLIENT_CONNECTIONS=${CLIENT_CONNECTIONS:-10}
CLIENT_PIPELINE=${WORKLOAD_PIPELINE:-${CLIENT_PIPELINE:-10}}
CLIENT_CPUS=${CLIENT_CPUS:-}
MSET_KEYS=${MSET_KEYS:-0}
MGET_KEYS=${MGET_KEYS:-0}
KEY_MAXIMUM=${KEY_MAXIMUM:-10000000}
PREFILL_KEY_MAXIMUM=${PREFILL_KEY_MAXIMUM:-}
CAPTURE_MEMORY=${CAPTURE_MEMORY:-1}
SNAPSHOT_TRIGGER=${SNAPSHOT_TRIGGER:-0}
SNAPSHOT_DELAY=${SNAPSHOT_DELAY:-10}

for server in $SERVERS; do
  server_family "$server" >/dev/null
done

rsh() {
  local target=$SRV_HOST
  local -a ssh_args=(-o BatchMode=yes -o ConnectTimeout=10)
  [ -z "$SRV_USER" ] || target="$SRV_USER@$SRV_HOST"
  [ -z "$SSH_KEY" ] || ssh_args+=(-i "$SSH_KEY")
  ssh "${ssh_args[@]}" "$target" "$@"
}

set_status() { echo "$* at $(date -Is)" > "$OUT_DIR/STATUS"; }

# Ignore repeated signals (job.sh signals the whole process group) so cleanup can finish.
on_signal() { # name number
  trap '' TERM INT HUP
  set_status "INTERRUPTED by SIG$1 during ${tag:-setup}"
  exit $((128 + $2))
}

on_exit() {
  local rc=$?
  if [ "$rc" != 0 ] && ! grep -q '^INTERRUPTED' "$OUT_DIR/STATUS" 2>/dev/null; then
    set_status "FAILED with exit $rc during ${tag:-setup}"
  fi
  stop_servers
}

rtt_pid=""
stop_servers() {
  stop_rtt_sampler
  if [ -n "${client_pid:-}" ]; then
    kill "$client_pid" 2>/dev/null || true
    wait "$client_pid" 2>/dev/null || true
    client_pid=""
  fi
  if [ -n "${fw_container:-}" ]; then
    docker rm -f "$fw_container" >/dev/null 2>&1 || true
    fw_container=""
  fi
  if [ -n "${writer_pid:-}" ]; then
    kill "$writer_pid" 2>/dev/null || true
    wait "$writer_pid" 2>/dev/null || true
    writer_pid=""
  fi
  if [ -n "${snapshot_pid:-}" ]; then
    kill "$snapshot_pid" 2>/dev/null || true
    wait "$snapshot_pid" 2>/dev/null || true
    snapshot_pid=""
  fi
  if [ -n "${server_stats_pid:-}" ]; then
    wait "$server_stats_pid" || echo "Server CPU monitor failed during cleanup" >&2
    server_stats_pid=""
  fi
  local pidfiles="/tmp/bench_df.pid /tmp/bench_lattice.pid"
  if [ -n "$KV_BIN" ]; then
    pidfiles+=" $VK_PIDFILE $REDIS_PIDFILE"
  fi
  if [ "$SERVER_CONTAINER_STARTED" = 1 ]; then
    rsh "docker rm -f $SERVER_CONTAINER >/dev/null" || {
      echo "Failed to remove server container $SERVER_CONTAINER" >&2
      return 1
    }
    SERVER_CONTAINER_STARTED=0
  fi
  rsh "pidfiles='$pidfiles'"';
       for f in $pidfiles; do
         [ -f "$f" ] || continue
         pid=$(cat "$f")
         kill "$pid" 2>/dev/null || true
         for _ in $(seq 120); do
           state=$(ps -p "$pid" -o stat=)
           if [ -z "$state" ] || [[ "$state" = Z* ]]; then
             rm -f "$f"
             break
           fi
           sleep 0.25
         done
         if [ -f "$f" ]; then
           echo "Server PID $pid did not stop within 30 seconds" >&2
           exit 1
         fi
       done'
}
trap 'on_signal TERM 15' TERM
trap 'on_signal INT 2' INT
trap 'on_signal HUP 1' HUP
trap on_exit EXIT
set_status "RUNNING setup"

start_server() { # name threads -> sets port
  local name=$1 n=$2
  local pin="" family container_image=""
  local dfly_common="--bind=0.0.0.0 --interpreter_per_thread=32 \
--pipeline_queue_limit=100000 --pubsub_slow_subscriber_timeout_ms=100"
  family=$(server_family "$name")
  [ "${PIN_SERVER:-0}" = 1 ] && pin="taskset -c ${SERVER_CPUS:-0-$((n - 1))}"
  if [ "$family" = dragonfly ]; then
    local df_snap="--dbfilename="
    if [ "${SNAPSHOT_TRIGGER:-0}" = 1 ]; then
      rsh "rm -rf /tmp/bench_snap_${name} && mkdir -p /tmp/bench_snap_${name}"
      df_snap="--dir /tmp/bench_snap_${name} --dbfilename dump"
    fi
    container_image=${DF_IMAGE_OVERRIDE:-$DF_IMAGE}
    if [ -n "$container_image" ]; then
      local cpuset=""
      [ "${PIN_SERVER:-0}" = 1 ] && cpuset="--cpuset-cpus=${SERVER_CPUS:-0-$((n - 1))}"
      rsh "docker create --name $SERVER_CONTAINER --network=host $cpuset \
           -v /tmp/bench_snap_${name}:/tmp/bench_snap_${name} $container_image \
           --logtostderr --port $DF_PORT --proactor_threads $n \
           --tcp_backlog=${TCP_BACKLOG:-1024} $dfly_common $df_snap ${DF_EXTRA_ARGS:-}" >/dev/null
      SERVER_CONTAINER_STARTED=1
      rsh docker start "$SERVER_CONTAINER" >/dev/null
    else
      local df_pidfile=/tmp/bench_df.pid df_logfile=/tmp/bench_df.log
      [ "$name" = dragonfly ] || { df_pidfile=/tmp/bench_lattice.pid; df_logfile=/tmp/bench_lattice.log; }
      rsh "setsid nohup $pin $DF_BIN_CMD --logtostderr --port $DF_PORT --proactor_threads $n \
           --tcp_backlog=${TCP_BACKLOG:-1024} $dfly_common $df_snap ${DF_EXTRA_ARGS:-} \
           >$df_logfile 2>&1 </dev/null & echo \$! >$df_pidfile"
    fi
    port=$DF_PORT
  elif [ "$family" = valkey ]; then
    local kv_port=$VK_PORT kv_executable=valkey-server kv_pidfile=$VK_PIDFILE
    local kv_logfile=$VK_LOGFILE kv_extra_args=${VK_EXTRA_ARGS:-}
    local kv_image=${KV_IMAGE_OVERRIDE:-$VK_IMAGE}
    if [ "$name" = redis ]; then
      kv_port=$REDIS_PORT
      kv_executable=redis-server
      kv_pidfile=$REDIS_PIDFILE
      kv_logfile=$REDIS_LOGFILE
      kv_extra_args=${REDIS_EXTRA_ARGS:-}
      kv_image=${KV_IMAGE_OVERRIDE:-$REDIS_IMAGE}
    fi
    if [ -n "$KV_BIN" ]; then
      local kv_snap=""
      if [ "${SNAPSHOT_TRIGGER:-0}" = 1 ]; then
        rsh "rm -rf /tmp/bench_snap_${name} && mkdir -p /tmp/bench_snap_${name}"
        kv_snap="--dir /tmp/bench_snap_${name} --dbfilename dump.rdb"
      fi
      rsh "setsid nohup $pin $KV_BIN_CMD --port $kv_port --io-threads $n --save '' \
           --appendonly no --protected-mode no --tcp-backlog ${TCP_BACKLOG:-1024} \
           $kv_snap $kv_extra_args >$kv_logfile 2>&1 </dev/null & echo \$! >$kv_pidfile"
    else
      local cpuset=""
      [ "${PIN_SERVER:-0}" = 1 ] && cpuset="--cpuset-cpus=${SERVER_CPUS:-0-$((n - 1))}"
      local snap_args=() snap_mount=()
      if [ "${SNAPSHOT_TRIGGER:-0}" = 1 ]; then
        rsh "rm -rf /tmp/bench_snap_${name} && mkdir -p /tmp/bench_snap_${name}"
        snap_args=(--dir "/tmp/bench_snap_${name}" --dbfilename dump.rdb)
        snap_mount=(-v "/tmp/bench_snap_${name}:/tmp/bench_snap_${name}")
      fi
      rsh "docker create --name $SERVER_CONTAINER --network=host $cpuset ${snap_mount[*]} $kv_image \
           $kv_executable --port $kv_port --io-threads $n --save '' --appendonly no \
           --protected-mode no --tcp-backlog ${TCP_BACKLOG:-1024} ${snap_args[*]} \
           $kv_extra_args" >/dev/null
      SERVER_CONTAINER_STARTED=1
      rsh docker start "$SERVER_CONTAINER" >/dev/null
    fi
    port=$kv_port
  else
    echo "Unknown server: $name" >&2
    return 1
  fi
}

wait_ready() { # port
  for _ in $(seq 30); do
    [ "$(redis-cli -h "$SRV_HOST" -p "$1" ping 2>/dev/null)" = PONG ] && return 0
    sleep 1
  done
  echo "server on port $1 did not become ready" >&2
  return 1
}

collect_logs() { # name file
  if [ "$SERVER_CONTAINER_STARTED" = 1 ]; then
    rsh "docker logs --tail 200 $SERVER_CONTAINER 2>&1" > "$2" || true
  elif [ "$1" = dragonfly ]; then
    rsh "tail -n 200 /tmp/bench_df.log" > "$2" || true
  elif [ "$1" = dragonfly-lattice ]; then
    rsh "tail -n 200 /tmp/bench_lattice.log" > "$2" || true
  elif [ -n "$KV_BIN" ]; then
    local logfile=$VK_LOGFILE
    [ "$1" = valkey ] || logfile=$REDIS_LOGFILE
    rsh "tail -n 200 $logfile" > "$2" || true
  else
    echo "No log source for $1" > "$2"
  fi
}

resolve_server_pid() { # name -> sets server_pid
  local name=$1 pidfile
  server_pid=""
  if [ "$(server_family "$name")" = valkey ]; then
    if [ -n "$KV_BIN" ]; then
      [ "$name" = valkey ] && server_pid=$(rsh cat "$VK_PIDFILE") ||
        server_pid=$(rsh cat "$REDIS_PIDFILE")
    else
      server_pid=$(rsh docker top "$SERVER_CONTAINER" -eo pid,comm |
        awk '$2 == "valkey-server" || $2 == "redis-server" { print $1 }')
    fi
    if [[ ! $server_pid =~ ^[0-9]+$ ]] || [ "$server_pid" -le 0 ]; then
      echo "Invalid $name server PID: $server_pid" >&2
      server_pid=""
      return 1
    fi
  else
    case "$name" in
      dragonfly) pidfile=/tmp/bench_df.pid ;;
      dragonfly-lattice) pidfile=/tmp/bench_lattice.pid ;;
      *) echo "Server PID resolution is unsupported for $name" >&2; return 1 ;;
    esac
    if [ -n "$DF_IMAGE_OVERRIDE" ] || [ -n "$DF_IMAGE" ]; then
      server_pid=$(rsh docker top "$SERVER_CONTAINER" -eo pid,comm |
        awk '$2 == "dragonfly" || $2 == "dragonfly-x" { print $1 }')
    else
      server_pid=$(rsh cat "$pidfile")
    fi
    if [[ ! $server_pid =~ ^[0-9]+$ ]] || [ "$server_pid" -le 0 ]; then
      echo "Invalid $name server PID: $server_pid" >&2
      server_pid=""
      return 1
    fi
  fi
}

capture_memory() { # tag phase port pid [existing_info_file]
  [ "${CAPTURE_MEMORY:-1}" = 1 ] || return 0
  [ -f "$BENCH_LIB/memory_snapshot.py" ] || return 0
  local tag=$1 phase=$2 port=$3 pid=$4 existing_info=${5:-}
  local mem_dir="$OUT_DIR/memory"
  local info_file="$existing_info"
  local info_tmp="" proc_tmp=""
  mkdir -p "$mem_dir"
  if [ -z "$info_file" ]; then
    info_tmp="$mem_dir/.$tag.$phase.info"
    info_file="$info_tmp"
    {
      redis-cli -h "$SRV_HOST" -p "$port" info memory 2>/dev/null || true
      redis-cli -h "$SRV_HOST" -p "$port" info keyspace 2>/dev/null || true
    } > "$info_tmp"
  fi
  if [ -n "$pid" ]; then
    proc_tmp="$mem_dir/.$tag.$phase.proc"
    rsh "cat /proc/$pid/status 2>/dev/null || true" > "$proc_tmp" || true
    python3 "$BENCH_LIB/memory_snapshot.py" "$mem_dir/$tag.json" "$phase" \
      --info-file "$info_file" --proc-status-file "$proc_tmp"
  else
    python3 "$BENCH_LIB/memory_snapshot.py" "$mem_dir/$tag.json" "$phase" \
      --info-file "$info_file"
  fi
  [ -z "$info_tmp" ] || rm -f "$info_tmp"
  [ -z "$proc_tmp" ] || rm -f "$proc_tmp"
}

ensure_dragonfly() { # downloads the latest release on the server if DF_BIN is missing
  rsh "[ -x $DF_BIN ]" && return 0
  local tag dir asset arch
  tag=$(gh release view -R dragonflydb/dragonfly --json tagName -q .tagName)
  dir=$(dirname "$DF_BIN")
  arch=$(rsh uname -m)
  case $arch in
    aarch64|arm64) asset=dragonfly-aarch64.tar.gz ;;
    x86_64|amd64) asset=dragonfly-x86_64.tar.gz ;;
    *) echo "No Dragonfly release asset for architecture $arch" >&2; return 1 ;;
  esac
  echo "Downloading dragonfly $tag to $dir"
  rsh "mkdir -p $dir && curl -sSL https://github.com/dragonflydb/dragonfly/releases/download/\
$tag/$asset | tar xz -C $dir"
}
case " $SERVERS " in
  *" dragonfly "*) [ -n "${DF_IMAGE_OVERRIDE:-$DF_IMAGE}" ] || ensure_dragonfly ;;
esac

stop_servers
case " $SERVERS " in
  *" valkey "*)
    if [ -n "$KV_BIN" ]; then
      rsh "$KV_BIN_CMD --version" | tee "$OUT_DIR/valkey_version.txt"
    else
      image_ref=${KV_IMAGE_OVERRIDE:-$VK_IMAGE}
      VK_IMAGE=$(server_image_id valkey "$image_ref")
      printf '%s  %s\n' "$VK_IMAGE" "$image_ref" > "$OUT_DIR/valkey_image.txt"
      rsh docker run --rm --network=host "$VK_IMAGE" valkey-server --version |
        tee "$OUT_DIR/valkey_version.txt"
    fi
    ;;
  *" redis "*)
    if [ -n "$KV_BIN" ]; then
      rsh "$KV_BIN_CMD --version" | tee "$OUT_DIR/redis_version.txt"
    else
      image_ref=${KV_IMAGE_OVERRIDE:-$REDIS_IMAGE}
      REDIS_IMAGE=$(server_image_id redis "$image_ref")
      printf '%s  %s\n' "$REDIS_IMAGE" "$image_ref" > "$OUT_DIR/redis_image.txt"
      rsh docker run --rm --network=host "$REDIS_IMAGE" redis-server --version |
        tee "$OUT_DIR/redis_version.txt"
    fi
    ;;
  *" dragonfly "*)
    if [ -n "${DF_IMAGE_OVERRIDE:-$DF_IMAGE}" ]; then
      image_ref=${DF_IMAGE_OVERRIDE:-$DF_IMAGE}
      DF_IMAGE=$(server_image_id dragonfly "$image_ref")
      printf '%s  %s\n' "$DF_IMAGE" "$image_ref" > "$OUT_DIR/dragonfly_image.txt"
      rsh docker run --rm --network=host "$DF_IMAGE" --version |
        tee "$OUT_DIR/dragonfly_version.txt"
    else
      rsh "$DF_BIN_CMD --version" | tee "$OUT_DIR/dragonfly_version.txt"
    fi
    ;;
  *" dragonfly-lattice "*)
    if [ -n "${DF_IMAGE_OVERRIDE:-$DF_IMAGE}" ]; then
      image_ref=${DF_IMAGE_OVERRIDE:-$DF_IMAGE}
      DF_IMAGE=$(server_image_id dragonfly-lattice "$image_ref")
      printf '%s  %s\n' "$DF_IMAGE" "$image_ref" > "$OUT_DIR/dragonfly-lattice_image.txt"
      rsh docker run --rm --network=host "$DF_IMAGE" --version |
        tee "$OUT_DIR/dragonfly-lattice_version.txt"
    else
      rsh "$DF_BIN_CMD --version" | tee "$OUT_DIR/dragonfly-lattice_version.txt"
    fi
    ;;
esac
echo "server_cpus=${SERVER_CPUS:-} client_cpus=${CLIENT_CPUS:-}" > "$OUT_DIR/slot.txt"
rsh "uname -r; nproc" > "$OUT_DIR/server_info.txt"
{ for server in $SERVERS; do
    case $server in
      valkey|redis|dragonfly|dragonfly-lattice)
        [ -s "$OUT_DIR/${server}_version.txt" ] && cat "$OUT_DIR/${server}_version.txt"
        ;;
    esac
  done; } >> "$OUT_DIR/server_info.txt"
rsh "uname -a; lscpu -p=CPU,Core,Socket" > "$OUT_DIR/server_host.txt"
capture_hosts "$OUT_DIR/diagnostics" "$SRV_HOST"
if [ "$BENCH_DRIVER" = memtier ]; then
  "$MEMTIER_BIN" --version 2>&1 | head -1 > "$OUT_DIR/memtier_version.txt"
fi
[ "$BENCH_DRIVER" != txn ] || sha256sum "$TXN_BIN" > "$OUT_DIR/txn_bench_version.txt"
[ "$BENCH_DRIVER" != zset ] || sha256sum "$ZSET_BIN" > "$OUT_DIR/zset_bench_version.txt"
is_framework_driver() {
  case "${1:-}" in
    bullmq|asynq|feast) return 0 ;;
    *) return 1 ;;
  esac
}
if is_framework_driver "$BENCH_DRIVER"; then
  echo "$FRAMEWORK_TARGET" > "$OUT_DIR/${BENCH_DRIVER}_version.txt"
fi

framework_cmd() { # driver cpus args... -> sets FW_CMD (and FW_CONTAINER_NAME for Docker)
  local drv=$1 pin_cpus=$2
  shift 2
  FW_CONTAINER_NAME=""
  if [[ $FRAMEWORK_TARGET == docker://* ]]; then
    local image=${FRAMEWORK_TARGET#docker://}
    FW_CONTAINER_NAME="bench-fw-${drv}-$$-${RANDOM}"
    FW_CMD=(docker run --rm --name "$FW_CONTAINER_NAME" --network=host)
    [ -z "$pin_cpus" ] || FW_CMD+=(--cpuset-cpus "$pin_cpus")
    FW_CMD+=(-v "$OUT_DIR:$OUT_DIR" "$image" "$@")
  else
    case "$drv" in
      bullmq) FW_CMD=(node "$FRAMEWORK_TARGET" "$@") ;;
      feast)
        if [[ $FRAMEWORK_TARGET == *.py ]]; then
          FW_CMD=(python3 "$FRAMEWORK_TARGET" "$@")
        else
          FW_CMD=("$FRAMEWORK_TARGET" "$@")
        fi
        ;;
      asynq) FW_CMD=("$FRAMEWORK_TARGET" "$@") ;;
      *) echo "Unknown framework driver: $drv" >&2; return 1 ;;
    esac
    [ -z "$pin_cpus" ] || FW_CMD=(taskset -c "$pin_cpus" "${FW_CMD[@]}")
  fi
}

trigger_snapshot() { # tag port pid
  local tag=$1 port=$2 pid=$3
  local delay=${SNAPSHOT_DELAY:-10}
  local meta="$OUT_DIR/memory/$tag.snapshot-meta.json"
  mkdir -p "$OUT_DIR/memory"
  local t_run_start t_trig t_end info in_prog status cow completed=0
  t_run_start=$(python3 -c 'import time; print(time.monotonic())')
  sleep "$delay"
  t_trig=$(python3 -c 'import time; print(time.monotonic())')
  redis-cli -h "$SRV_HOST" -p "$port" bgsave >/dev/null 2>&1 || true
  sleep 0.5
  capture_memory "$tag" during_snapshot "$port" "$pid"
  local deadline
  deadline=$(python3 -c "import time; print(time.monotonic() + max(90, $TEST_TIME + 30))")
  while python3 -c "import sys, time; sys.exit(0 if time.monotonic() < $deadline else 1)"; do
    info=$(redis-cli -h "$SRV_HOST" -p "$port" info persistence 2>/dev/null || true)
    in_prog=$(printf '%s\n' "$info" | awk -F: '/^(rdb_bgsave_in_progress|saving):/ {
      gsub(/\r/, "", $2); if ($2 == "1") print "1"
    }')
    if [ -z "$in_prog" ]; then
      completed=1
      break
    fi
    sleep 0.2
  done
  t_end=$(python3 -c 'import time; print(time.monotonic())')
  info=$(redis-cli -h "$SRV_HOST" -p "$port" info persistence 2>/dev/null || true)
  status=$(printf '%s\n' "$info" | awk -F: '/^rdb_last_bgsave_status:/ {
    gsub(/\r/, "", $2); print $2; exit
  }')
  cow=$(printf '%s\n' "$info" | awk -F: '/^rdb_last_cow_size:/ {
    gsub(/\r/, "", $2); print $2; exit
  }')
  python3 - "$meta" "$t_run_start" "$t_trig" "$t_end" "$completed" "$status" "$cow" <<'PY'
import json, sys
meta, t0, tt, te, done, status, cow = sys.argv[1:]
t0, tt, te = float(t0), float(tt), float(te)
out = {
    "trigger_offset_s": round(tt - t0, 3),
    "complete_offset_s": round(te - t0, 3) if done == "1" else None,
    "duration_s": round(te - tt, 3) if done == "1" else None,
    "completed": done == "1",
    "status": status or ("ok" if done == "1" else "unknown"),
    "rdb_last_cow_size": int(cow) if cow.isdigit() else None,
}
with open(meta, "w") as f:
    json.dump(out, f, indent=2)
PY
}

for name in $SERVERS; do
  for n in $THREAD_LIST; do
    tag="${name}_t${n}"
    echo "== $tag =="
    set_status "RUNNING $tag"
    start_server "$name" "$n"
    wait_ready "$port"
    redis-cli --json -h "$SRV_HOST" -p "$port" command > "$OUT_DIR/$tag.commands.json"
    if ! python3 "$BENCH_LIB/workloads.py" check-commands \
        "$WORKLOAD" "$OUT_DIR/$tag.commands.json"; then
      echo "Target $name failed COMMAND capability probe for $WORKLOAD" >&2
      exit 1
    fi
    redis-cli -h "$SRV_HOST" -p "$port" flushall >/dev/null
    server_pid=""
    if [ "${PROFILE_SERVER_CPU:-0}" = 1 ] || [ "${CAPTURE_MEMORY:-1}" = 1 ]; then
      if ! resolve_server_pid "$name"; then
        [ "${PROFILE_SERVER_CPU:-0}" = 1 ] && exit 1
        server_pid=""
      fi
    fi
    capture_memory "$tag" idle "$port" "$server_pid"
    if [ "$BENCH_DRIVER" = txn ]; then
      address=$SRV_HOST:$port
      [[ $SRV_HOST != *:* ]] || address=[$SRV_HOST]:$port
      pre=("$TXN_BIN" -address "$address" -keyspace $((KEY_MAXIMUM + 1))
           -prefill-keyspace $((${PREFILL_KEY_MAXIMUM:-$KEY_MAXIMUM} + 1)) -prefill-only)
      [ -n "$CLIENT_CPUS" ] && pre=(taskset -c "$CLIENT_CPUS" "${pre[@]}")
      "${pre[@]}" > "$OUT_DIR/$tag.prefill.txt" 2>&1
      verify_prefill "$SRV_HOST" "$port" "$OUT_DIR/$tag.prefill-dbsize.txt" "$tag"
      capture_memory "$tag" prefilled "$port" "$server_pid"
    elif [ "$BENCH_DRIVER" = zset ]; then
      address=$SRV_HOST:$port
      [[ $SRV_HOST != *:* ]] || address=[$SRV_HOST]:$port
      pre=("$ZSET_BIN" -address "$address" -sets "${ZSET_SETS:-256}"
           -members "${ZSET_MEMBERS:-1000000}" -member-bytes "${ZSET_MEMBER_BYTES:-20}"
           -op "${ZSET_OP:-zrangebyscore}" -window "${ZSET_WINDOW:-100}"
           -fill-order "${ZSET_FILL_ORDER:-random}" -t "${PREFILL_THREADS:-16}"
           -prefill-threads "${PREFILL_THREADS:-16}"
           -prefill-pipeline "${PREFILL_PIPELINE:-8}"
           -prefill-batch-size "${PREFILL_BATCH_SIZE:-500}" -prefill-only)
      [ -n "$CLIENT_CPUS" ] && pre=(taskset -c "$CLIENT_CPUS" "${pre[@]}")
      "${pre[@]}" > "$OUT_DIR/$tag.prefill.txt" 2>&1
      redis-cli -h "$SRV_HOST" -p "$port" dbsize > "$OUT_DIR/$tag.prefill-dbsize.txt"
      capture_memory "$tag" prefilled "$port" "$server_pid"
    elif [ "$BENCH_DRIVER" = feast ]; then
      fw_pre=(--host "$SRV_HOST" --port "$port" --entities "${FRAMEWORK_ENTITIES:-500000}"
              -t "${PREFILL_THREADS:-8}" --payload-bytes "${FRAMEWORK_PAYLOAD_BYTES:-256}"
              --prefill-only)
      [ -z "${FRAMEWORK_FEATURES:-}" ] || fw_pre+=(--features "$FRAMEWORK_FEATURES")
      framework_cmd feast "$CLIENT_CPUS" "${fw_pre[@]}"
      "${FW_CMD[@]}" > "$OUT_DIR/$tag.prefill.txt" 2>&1
      redis-cli -h "$SRV_HOST" -p "$port" dbsize > "$OUT_DIR/$tag.prefill-dbsize.txt"
      capture_memory "$tag" prefilled "$port" "$server_pid"
    elif is_framework_driver "$BENCH_DRIVER" && [ "${FRAMEWORK_MODE:-}" = drain ]; then
      fw_pre=(--host "$SRV_HOST" --port "$port" --mode drain
              --queues "${FRAMEWORK_QUEUES:-16}" -t "${FRAMEWORK_QUEUES:-16}"
              --jobs "${FRAMEWORK_JOBS:-200000}"
              --payload-bytes "${FRAMEWORK_PAYLOAD_BYTES:-1024}" --prefill-only)
      [ -z "${FRAMEWORK_BULK_SIZE:-}" ] || fw_pre+=(--bulk-size "$FRAMEWORK_BULK_SIZE")
      [ "${FRAMEWORK_RESULTS:-0}" != 1 ] || fw_pre+=(--results)
      framework_cmd "$BENCH_DRIVER" "$CLIENT_CPUS" "${fw_pre[@]}"
      "${FW_CMD[@]}" > "$OUT_DIR/$tag.prefill.txt" 2>&1
      redis-cli -h "$SRV_HOST" -p "$port" dbsize > "$OUT_DIR/$tag.prefill-dbsize.txt"
      capture_memory "$tag" prefilled "$port" "$server_pid"
    elif [ "${PREFILL:-0}" = 1 ]; then
      memtier_prefill_command "$SRV_HOST" "$port" "$CLIENT_CPUS"
      "${MEMTIER_CMD[@]}" > "$OUT_DIR/$tag.prefill.txt" 2>&1
      verify_prefill "$SRV_HOST" "$port" "$OUT_DIR/$tag.prefill-dbsize.txt" "$tag"
      initialize_hot_keys "$SRV_HOST" "$port" "$OUT_DIR/$tag.prefill-integer-keys.txt"
      capture_memory "$tag" prefilled "$port" "$server_pid"
    fi
    threads=$CLIENT_THREADS cpus=$CLIENT_CPUS w_cpus=${WRITER_CPUS:-}
    w_threads=${WRITER_THREADS:-1} w_conns=${WRITER_CONNECTIONS:-$CLIENT_CONNECTIONS}
    if [ -n "$CLIENT_THREADS_PER_WORKER" ]; then
      threads=$((n * CLIENT_THREADS_PER_WORKER))
      ((threads <= CLIENT_THREADS)) || threads=$CLIENT_THREADS
      [ -z "$cpus" ] || cpus=$(first_cpus "$CLIENT_CPUS" "$threads")
      if [ -n "$w_cpus" ]; then

        # Writer settings describe CLIENT_THREADS readers; scale them by the same factor so
        # writers keep their share of connections.
        w_total=$(((w_threads * w_conns * threads + CLIENT_THREADS / 2) / CLIENT_THREADS))
        w_threads=$(((w_threads * threads + CLIENT_THREADS / 2) / CLIENT_THREADS))
        ((w_threads >= 1)) || w_threads=1
        ((w_total >= w_threads)) || w_total=$w_threads
        w_conns=$(((w_total + w_threads / 2) / w_threads))
        w_cpus=$(first_cpus "$WRITER_CPUS" "$w_threads")
      fi
    fi
    conns=$CLIENT_CONNECTIONS pipeline=$CLIENT_PIPELINE
    if [ "$BENCH_DRIVER" != memtier ]; then
      if [ -f "$BENCH_LIB/workloads.py" ] && [ -n "${WORKLOAD:-}" ]; then
        read -r threads conns pipeline <<< \
          "$(python3 "$BENCH_LIB/workloads.py" load "$WORKLOAD" "$n" "$CLIENT_THREADS")"
      else
        pipeline=$([ "$BENCH_DRIVER" = zset ] && echo 10 || echo 1)
      fi
      [ -z "${FRAMEWORK_THREADS:-}" ] || threads=$FRAMEWORK_THREADS
      [ -z "${FRAMEWORK_CONCURRENCY:-}" ] || conns=$FRAMEWORK_CONCURRENCY
      [ -z "$cpus" ] || cpus=$(first_cpus "$CLIENT_CPUS" "$threads")
    elif [ -n "${LOAD_TABLE:-}" ]; then
      read -r threads conns pipeline <<< "$(table_load "$n")"
      [ -z "$cpus" ] || cpus=$(first_cpus "$CLIENT_CPUS" "$threads")
    fi
    if [ -n "$w_cpus" ] && { [ -n "${LOAD_TABLE:-}" ] || [ "${WRITERS_BY_SHARE:-0}" = 1 ]; }; then

      # The reference writers serve 40 x 10 reader connections; keep their share of this
      # load's reader connections, with at most as many connections per thread as a reader.
      ref_threads=${WRITER_THREADS:-1} ref_conns=${WRITER_CONNECTIONS:-$CLIENT_CONNECTIONS}
      w_total=$(((ref_threads * ref_conns * threads * conns + 200) / 400))
      ((w_total >= 1)) || w_total=1
      w_threads=$(((w_total + conns - 1) / conns))
      ((w_threads <= ref_threads)) || w_threads=$ref_threads
      w_conns=$(((w_total + w_threads / 2) / w_threads))
      w_cpus=$(first_cpus "$WRITER_CPUS" "$w_threads")
    fi
    wcmd=()
    FW_CONTAINER_NAME=""
    if [ "$BENCH_DRIVER" = txn ]; then

      # memtier's flag spellings for -t, -c, --pipeline and --json-out-file, so the reports
      # parse commands.txt the same way.
      cmd=("$TXN_BIN" -address "$address" -t "$threads" -c "$conns" --pipeline "$pipeline"
           -duration "${TEST_TIME}s" -keyspace $((KEY_MAXIMUM + 1)) -keys "$TXN_KEYS"
           -prefill-keyspace $((${PREFILL_KEY_MAXIMUM:-$KEY_MAXIMUM} + 1)) -prefill=false
           --json-out-file "$OUT_DIR/$tag.json")
    elif [ "$BENCH_DRIVER" = zset ]; then
      cmd=("$ZSET_BIN" -address "$address" -t "$threads" -c "$conns" --pipeline "$pipeline"
           -duration "${TEST_TIME}s" -sets "${ZSET_SETS:-256}"
           -members "${ZSET_MEMBERS:-1000000}" -member-bytes "${ZSET_MEMBER_BYTES:-20}"
           -op "${ZSET_OP:-zrangebyscore}" -window "${ZSET_WINDOW:-100}"
           -fill-order "${ZSET_FILL_ORDER:-random}" -prefill=false
           --json-out-file "$OUT_DIR/$tag.json")
    elif [ "$BENCH_DRIVER" = feast ]; then
      fw_args=(--host "$SRV_HOST" --port "$port" --mode "${FRAMEWORK_MODE:-reads}"
               --entities "${FRAMEWORK_ENTITIES:-500000}" -t "$threads" -c "$conns"
               --pipeline "$pipeline" --duration "$TEST_TIME"
               --warmup "${FRAMEWORK_WARMUP:-3}"
               --payload-bytes "${FRAMEWORK_PAYLOAD_BYTES:-256}"
               --no-prefill --json-out-file "$OUT_DIR/$tag.json")
      [ -z "${FRAMEWORK_FEATURES:-}" ] || fw_args+=(--features "$FRAMEWORK_FEATURES")
      framework_cmd feast "$cpus" "${fw_args[@]}"
      cmd=("${FW_CMD[@]}")
    elif is_framework_driver "$BENCH_DRIVER"; then
      fw_args=(--host "$SRV_HOST" --port "$port" --mode "${FRAMEWORK_MODE:-steady}"
               --queues "${FRAMEWORK_QUEUES:-1}" -t "$threads" -c "$conns"
               --pipeline "$pipeline" --duration "$TEST_TIME"
               --warmup "${FRAMEWORK_WARMUP:-3}"
               --payload-bytes "${FRAMEWORK_PAYLOAD_BYTES:-256}"
               --json-out-file "$OUT_DIR/$tag.json")
      if [ "${FRAMEWORK_MODE:-steady}" = drain ]; then
        fw_args+=(--no-prefill --jobs "${FRAMEWORK_JOBS:-200000}")
      elif [ "${FRAMEWORK_MODE:-steady}" = delayed ]; then
        fw_args+=(--delay-min-ms "${FRAMEWORK_DELAY_MIN_MS:-50}"
                  --delay-max-ms "${FRAMEWORK_DELAY_MAX_MS:-500}")
      fi
      [ "${FRAMEWORK_RESULTS:-0}" != 1 ] || fw_args+=(--results)
      framework_cmd "$BENCH_DRIVER" "$cpus" "${fw_args[@]}"
      cmd=("${FW_CMD[@]}")
    else
      memtier_command "$SRV_HOST" "$port" "$cpus" "$threads" "$conns" "$pipeline" \
        "$TEST_TIME" "$OUT_DIR/$tag.json" main "${RATE_LIMIT_TOTAL:-}"
      cmd=("${MEMTIER_CMD[@]}")
      if [ -n "${WRITER_CPUS:-}" ]; then
        memtier_command "$SRV_HOST" "$port" "$w_cpus" "$w_threads" "$w_conns" "$pipeline" \
          "$TEST_TIME" "$OUT_DIR/$tag.writer.json" writer "${WRITER_RATE_LIMIT_TOTAL:-}"
        wcmd=("${MEMTIER_CMD[@]}")
      fi
    fi
    if [ -n "$cpus" ] && [ "$BENCH_DRIVER" != memtier ] &&
        ! is_framework_driver "$BENCH_DRIVER"; then
      cmd=(taskset -c "$cpus" "${cmd[@]}")
    fi
    diag="$OUT_DIR/diagnostics/$tag"
    idle_probe "$SRV_HOST" "$port" "$diag.before.json"
    rsh "nstat -az TcpExtListenOverflows TcpExtListenDrops TcpRetransSegs" \
      > "$OUT_DIR/$tag.net-before.txt"
    printf '%q ' "${cmd[@]}" >> "$OUT_DIR/commands.txt"
    printf '\n' >> "$OUT_DIR/commands.txt"
    if [ ${#wcmd[@]} -gt 0 ]; then
      [ "${PROFILE_CLIENT:-0}" = 1 ] || { echo "split mode requires PROFILE_CLIENT=1" >&2; exit 1; }
      printf '%q ' "${wcmd[@]}" >> "$OUT_DIR/commands.txt"
      printf '\n' >> "$OUT_DIR/commands.txt"
    fi
    server_stats_pid=""
    if [ "${PROFILE_SERVER_CPU:-0}" = 1 ]; then
      rsh pidstat -u -w -t -p "$server_pid" 1 "$TEST_TIME" > "$OUT_DIR/$tag.server-cpu.txt" &
      server_stats_pid=$!
    fi
    snapshot_pid=""
    if [ "${SNAPSHOT_TRIGGER:-0}" = 1 ]; then
      trigger_snapshot "$tag" "$port" "$server_pid" &
      snapshot_pid=$!
    fi
    warmup=0
    if is_framework_driver "$BENCH_DRIVER" && [ "${FRAMEWORK_MODE:-}" != drain ]; then
      warmup=${FRAMEWORK_WARMUP:-3}
    fi
    start_rtt_sampler "$SRV_HOST" "$port" "$diag.loaded.jsonl" "$warmup"
    if [ "${PROFILE_CLIENT:-0}" = 1 ]; then
      command -v pidstat >/dev/null
      command -v mpstat >/dev/null
      writer_pid=""
      if [ ${#wcmd[@]} -gt 0 ]; then
        "${wcmd[@]}" > "$OUT_DIR/$tag.writer.log" 2>&1 &
        writer_pid=$!
        pidstat -u -t -p "$writer_pid" 1 "$TEST_TIME" \
          > "$OUT_DIR/$tag.writer.client-cpu.txt" &
        writer_stats_pid=$!
        mpstat -P "$w_cpus" 1 "$TEST_TIME" > "$OUT_DIR/$tag.writer.client-host-cpu.txt" &
        writer_host_pid=$!
      fi
      fw_container=${FW_CONTAINER_NAME:-}
      "${cmd[@]}" > "$OUT_DIR/$tag.log" 2>&1 &
      client_pid=$!
      if [ -n "$fw_container" ] && [ -f "$BENCH_LIB/sample_container_cpu.py" ]; then
        python3 "$BENCH_LIB/sample_container_cpu.py" "$fw_container" "$TEST_TIME" \
          "$OUT_DIR/$tag.client-cpu.txt" &
      else
        pidstat -u -t -p "$client_pid" 1 "$TEST_TIME" > "$OUT_DIR/$tag.client-cpu.txt" &
      fi
      client_stats_pid=$!
      mpstat -P "${cpus:-ALL}" 1 "$TEST_TIME" > "$OUT_DIR/$tag.client-host-cpu.txt" &
      host_stats_pid=$!
      wait "$client_pid"
      client_pid=""
      fw_container=""
      stop_rtt_sampler
      wait "$client_stats_pid"
      wait "$host_stats_pid"
      cat "$OUT_DIR/$tag.log"
      if [ -n "$writer_pid" ]; then
        wait "$writer_pid"
        writer_pid=""
        wait "$writer_stats_pid"
        wait "$writer_host_pid"
        cat "$OUT_DIR/$tag.writer.log"
      fi
    else
      "${cmd[@]}" | tee "$OUT_DIR/$tag.log"
      stop_rtt_sampler
    fi
    if [ -n "$server_stats_pid" ]; then
      wait "$server_stats_pid"
      server_stats_pid=""
    fi
    if [ -n "$snapshot_pid" ]; then
      wait "$snapshot_pid" || true
      snapshot_pid=""
    fi
    rsh "nstat -az TcpExtListenOverflows TcpExtListenDrops TcpRetransSegs" \
      > "$OUT_DIR/$tag.net-after.txt"
    redis-cli -h "$SRV_HOST" -p "$port" info all > "$OUT_DIR/$tag.info.txt" || true
    capture_memory "$tag" post_run "$port" "$server_pid" "$OUT_DIR/$tag.info.txt"
    idle_probe "$SRV_HOST" "$port" "$diag.after.json"
    if [ "${SNAPSHOT_TRIGGER:-0}" = 1 ] && [ -f "$BENCH_LIB/snapshot_summary.py" ] &&
        [ -f "$OUT_DIR/memory/$tag.snapshot-meta.json" ]; then
      python3 "$BENCH_LIB/snapshot_summary.py" "$OUT_DIR/$tag.json" \
        "$OUT_DIR/memory/$tag.snapshot-meta.json" "$OUT_DIR/memory/$tag.snapshot.json" \
        --memory-json "$OUT_DIR/memory/$tag.json"
    fi
    collect_logs "$name" "$OUT_DIR/$tag.server.log"
    stop_servers
  done
done

set_status COMPLETE
python3 "$BENCH_LIB/report_compare.py" "$OUT_DIR" ||
  echo "Per-run report failed; results are complete" >&2

# Replace embedded plotly.js with a shared asset (see slim_plotly.py).
python3 "$BENCH_LIB/slim_plotly.py" "$OUT_DIR" >/dev/null ||
  echo "WARNING: slim_plotly.py failed" >&2
if [ -n "$(find "$OUT_DIR" -name '*.html' -size +1M -print -quit)" ]; then
  echo "WARNING: HTML over 1 MB in $OUT_DIR (embedded plotly.js?); run slim_plotly.py" >&2
fi
echo "Output directory: $OUT_DIR"
exit
}

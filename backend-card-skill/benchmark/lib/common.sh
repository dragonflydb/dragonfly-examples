# Sourced by the benchmark scripts: archive location, remote host and storage checks.
# Results must survive reboots. Everything goes under BENCH_ROOT (default
# ~/benchmarks/backend-card); volatile locations such as /tmp and tmpfs are refused.
BENCH_LIB=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BENCH_DIR=$(dirname "$BENCH_LIB")
BENCH_ROOT=${BENCH_ROOT:-$HOME/benchmarks/backend-card}

BENCH_HOST=${BENCH_HOST:-}
BENCH_USER=${BENCH_USER:-${USER:-}}
BENCH_SSH_KEY=${BENCH_SSH_KEY:-}
export BENCH_ROOT BENCH_HOST BENCH_USER BENCH_SSH_KEY

require_host() { # exits unless BENCH_HOST names the remote benchmark server
  if [ -z "$BENCH_HOST" ]; then
    echo "Set BENCH_HOST to the remote benchmark server's address" >&2
    exit 1
  fi
}

rsh() {
  local target=$BENCH_HOST
  local -a ssh_args=(-o BatchMode=yes -o ConnectTimeout=10)
  [ -z "$BENCH_USER" ] || target="$BENCH_USER@$BENCH_HOST"
  [ -z "$BENCH_SSH_KEY" ] || ssh_args+=(-i "$BENCH_SSH_KEY")
  ssh "${ssh_args[@]}" "$target" "$@"
}

require_persistent() { # dir: exits unless dir is on a filesystem that survives reboots
  local path existing fstype
  path=$(realpath -m "$1")
  existing=$path
  while [ ! -e "$existing" ]; do existing=$(dirname "$existing"); done
  fstype=$(df --output=fstype "$existing" | tail -1)
  case $path in
    /tmp | /tmp/* | /var/tmp/* | /dev/shm/* | /run/*) fstype=volatile ;;
  esac
  if [ "$fstype" = tmpfs ] || [ "$fstype" = volatile ]; then
    echo "$1 does not survive reboots; store results under BENCH_ROOT ($BENCH_ROOT)" >&2
    exit 1
  fi
}

require_free_space() { # GiB: exits if BENCH_ROOT has less free space
  local free_kb
  mkdir -p "$BENCH_ROOT"
  free_kb=$(df --output=avail -k "$BENCH_ROOT" | tail -1)
  if [ "$free_kb" -lt $(($1 * 1024 * 1024)) ]; then
    echo "Only $((free_kb / 1024)) MiB free under $BENCH_ROOT; need $1 GiB" >&2
    exit 1
  fi
}

require_job() { # script: a detached job survives the caller's shell; attached runs do not
  if [ -z "${BENCH_JOB:-}" ] && [ "${BENCH_ATTACHED_OK:-0}" != 1 ]; then
    echo "Refusing to run attached: it would die with the caller's shell. Use" >&2
    echo "  bash $BENCH_DIR/job.sh start NAME -- bash $1 ARGS..." >&2
    echo "or set BENCH_ATTACHED_OK=1 for a short smoke test." >&2
    exit 2
  fi
}

capture_hosts() { # private diagnostics directory, peer (omit for loopback)
  local dir=$1
  mkdir -p "$dir"
  python3 "$BENCH_LIB/diagnostics.py" host "${2:-127.0.0.1}" > "$dir/client.json" ||
    echo "Client diagnostics unavailable" >&2
  if [ -n "${2:-}" ]; then
    rsh python3 - host < "$BENCH_LIB/diagnostics.py" > "$dir/server.json" ||
      echo "Server diagnostics unavailable" >&2
  else
    cp "$dir/client.json" "$dir/server.json"
  fi
}

idle_probe() { # host port file
  python3 "$BENCH_LIB/diagnostics.py" idle "$1" "$2" > "$3" ||
    echo "Idle diagnostics unavailable" >&2
}

start_rtt_sampler() { # host port file [warmup seconds]
  python3 "$BENCH_LIB/diagnostics.py" sample "$1" "$2" "${4:-0}" > "$3" &
  rtt_pid=$!
}

stop_rtt_sampler() {
  [ -n "${rtt_pid:-}" ] || return 0
  kill -TERM "$rtt_pid" 2>/dev/null || :
  wait "$rtt_pid" || echo "TCP diagnostics interrupted or unavailable" >&2
  rtt_pid=""
}

load_workload() { # name: exports runner.sh settings from workloads.py
  local settings
  settings=$(python3 "$BENCH_LIB/workloads.py" env "$1") || exit 1
  eval "$settings"
}

require_memtier_binary() { # binary needs_zipf
  local bin=$1 needs_zipf=$2 help version major minor patch suffix
  command -v "$bin" >/dev/null || {
    echo "MEMTIER_BIN is not executable: $bin" >&2
    return 1
  }
  if ! version=$("$bin" --version 2>&1); then
    echo "Cannot determine memtier version for $bin: $version" >&2
    return 1
  fi
  version=${version%%$'\n'*}
  if [[ ! $version =~ (^|[[:space:]])(memtier_benchmark[[:space:]]+v?|v=)([0-9]+)\.([0-9]+)\.([0-9]+)([-+][[:alnum:].-]+)?($|[[:space:]]) ]]; then
    echo "Cannot parse memtier version for $bin: $version; need memtier >= 2.5.0" >&2
    return 1
  fi
  major=$((10#${BASH_REMATCH[3]}))
  minor=$((10#${BASH_REMATCH[4]}))
  patch=$((10#${BASH_REMATCH[5]}))
  suffix=${BASH_REMATCH[6]}
  if ((major < 2 || (major == 2 && minor < 5))) ||
      { ((major == 2 && minor == 5 && patch == 0)) && [[ $suffix == -* ]]; }; then
    echo "$bin is $version; memtier >= 2.5.0 is required" >&2
    return 1
  fi
  if [ "$needs_zipf" = 1 ]; then
    help=$("$bin" --help 2>&1) || true
    if [[ $help != *--key-zipf-exp* ]]; then
      echo "selected Zipf workload needs --key-zipf-exp; $bin is $version. Set MEMTIER_BIN." >&2
      return 1
    fi
  fi
  echo "memtier: $version"
}

require_memtier_capabilities() { # binary workload...
  local bin=$1 workload settings needs_memtier=0 needs_zipf=0
  shift
  for workload in "$@"; do
    settings=$(python3 "$BENCH_LIB/workloads.py" env "$workload") || return 1
    if [[ $settings == *"export BENCH_DRIVER=memtier"* ]]; then
      needs_memtier=1
      [[ $settings == *"export KEY_ZIPF_EXP=''"* ]] || needs_zipf=1
    fi
  done
  [ "$needs_memtier" = 0 ] || require_memtier_binary "$bin" "$needs_zipf"
}

memtier_command() { # host port cpus threads conns pipeline seconds output side [total rate]
  local host=$1 port=$2 cpus=$3 threads=$4 conns=$5 pipeline=$6 seconds=$7 output=$8
  local side=$9 rate=${10:-} pattern custom=0 command i
  MEMTIER_CMD=("${MEMTIER_BIN:-memtier_benchmark}" --hide-histogram --distinct-client-seed
    -s "$host" -p "$port" -t "$threads" -c "$conns" --pipeline "$pipeline"
    --test-time "$seconds" --key-maximum "${KEY_MAXIMUM:-10000000}"
    --json-out-file "$output")
  [ -z "${DATA_SIZE:-}" ] || MEMTIER_CMD+=(-d "$DATA_SIZE")
  [ -z "${KEY_PREFIX:-}" ] || MEMTIER_CMD+=(--key-prefix "$KEY_PREFIX")
  if [ -z "${WRITER_CPUS:-}" ] && {
      [ -n "${BENCH_COMMAND:-}" ] || [ "${MSET_KEYS:-0}" -gt 0 ] ||
        [ "${MGET_KEYS:-0}" -gt 0 ]; }; then
    custom=1
  fi
  [ "$custom" = 1 ] || [ -z "${KEY_PATTERN:-}" ] ||
    MEMTIER_CMD+=(--key-pattern "$KEY_PATTERN")
  [ -z "${KEY_ZIPF_EXP:-}" ] || MEMTIER_CMD+=(--key-zipf-exp "$KEY_ZIPF_EXP")
  # shellcheck disable=SC2206
  [ -z "${MEMTIER_EXTRA:-}" ] || MEMTIER_CMD+=($MEMTIER_EXTRA)
  pattern=${KEY_PATTERN:-}
  pattern=${pattern%%:*}
  pattern=${pattern:-R}
  if [ -n "${WRITER_CPUS:-}" ]; then
    case $side in
      main) MEMTIER_CMD+=(--ratio 0:1) ;;
      writer) MEMTIER_CMD+=(--ratio 1:0) ;;
      *) echo "Invalid memtier side: $side" >&2; return 1 ;;
    esac
  elif [ -n "${BENCH_COMMAND:-}" ]; then
    MEMTIER_CMD+=(--command "$BENCH_COMMAND" --command-key-pattern "$pattern")
  elif [ "${MSET_KEYS:-0}" -gt 0 ]; then
    command=MSET
    for ((i = 0; i < MSET_KEYS; ++i)); do command+=" __key__ __data__"; done
    MEMTIER_CMD+=(--command "$command" --command-key-pattern "$pattern")
  elif [ "${MGET_KEYS:-0}" -gt 0 ]; then
    command=MGET
    for ((i = 0; i < MGET_KEYS; ++i)); do command+=" __key__"; done
    MEMTIER_CMD+=(--command "$command" --command-key-pattern "$pattern")
  else
    MEMTIER_CMD+=(--ratio "${RATIO:-1:1}")
  fi
  [ -z "$rate" ] ||
    MEMTIER_CMD+=(--rate-limiting "$(((rate + threads * conns - 1) / (threads * conns)))")
  [ -z "$cpus" ] || MEMTIER_CMD=(taskset -c "$cpus" "${MEMTIER_CMD[@]}")
}

memtier_prefill_command() { # host port cpus -> MEMTIER_CMD
  local host=$1 port=$2 cpus=$3
  MEMTIER_CMD=("${MEMTIER_BIN:-memtier_benchmark}" --hide-histogram --distinct-client-seed
    -s "$host" -p "$port" -t "${PREFILL_THREADS:-20}" -c "${PREFILL_CONNECTIONS:-1}"
    --pipeline "${PREFILL_PIPELINE:-100}"
    --key-maximum "${PREFILL_KEY_MAXIMUM:-$KEY_MAXIMUM}" --requests allkeys)
  if [ -n "${PREFILL_COMMAND:-}" ]; then
    MEMTIER_CMD+=(--command "$PREFILL_COMMAND" --command-key-pattern P)
  else
    MEMTIER_CMD+=(--ratio 1:0 --key-pattern P:P)
    [ -z "${DATA_SIZE:-}" ] || MEMTIER_CMD+=(-d "$DATA_SIZE")
  fi
  [ -z "${KEY_PREFIX:-}" ] || MEMTIER_CMD+=(--key-prefix "$KEY_PREFIX")
  [ -z "$cpus" ] || MEMTIER_CMD=(taskset -c "$cpus" "${MEMTIER_CMD[@]}")
}

verify_prefill() { # host port dbsize-file description
  local host=$1 port=$2 file=$3 description=$4 expected
  redis-cli -h "$host" -p "$port" dbsize > "$file"
  expected=$(( ${PREFILL_KEY_MAXIMUM:-$KEY_MAXIMUM} + 1 ))
  if [ "$(cat "$file")" != "$expected" ]; then
    echo "Incomplete prefill for $description; expected $expected keys" >&2
    return 1
  fi
}

initialize_hot_keys() { # host port output-file
  [ "${PREFILL_ZERO_HOT_KEYS:-0}" = 1 ] || return 0
  local host=$1 port=$2 output=$3 prefix=${KEY_PREFIX:-memtier-} key
  local -a zero=(mset)
  for ((key = 0; key <= KEY_MAXIMUM; key++)); do zero+=("${prefix}${key}" 0); done
  redis-cli -h "$host" -p "$port" "${zero[@]}" > /dev/null
  echo "initialized integer keys 0..$KEY_MAXIMUM with prefix $prefix" > "$output"
}

remote_protocol() { # exports the protocol shared by ab.sh and slo_sweep.sh
  # Default scales client threads with worker count: min(2 x workers, CLIENT_THREADS), one per
  # client CPU, so low worker counts are not buried under full-host load. Setting
  # CLIENT_THREADS_PER_WORKER= (empty) uses fixed CLIENT_THREADS. LOAD_TABLE sets the client
  # load per worker count instead: "default" is loads.tsv, or a calibrated table.tsv.
  [ "${LOAD_TABLE:-}" != default ] || LOAD_TABLE=$BENCH_DIR/loads.tsv
  if [ -n "${LOAD_TABLE:-}" ]; then
    LOAD_TABLE=$(readlink -f "$LOAD_TABLE")
    [ -s "$LOAD_TABLE" ] || { echo "LOAD_TABLE $LOAD_TABLE is missing" >&2; exit 1; }
    export LOAD_TABLE CLIENT_THREADS_PER_WORKER=
  fi
  local host_cpus
  host_cpus=$(nproc)
  export CLIENT_THREADS_PER_WORKER=${CLIENT_THREADS_PER_WORKER-2}
  export CLIENT_THREADS=${CLIENT_THREADS:-$host_cpus}
  export CLIENT_CPUS=${CLIENT_CPUS:-0-$((host_cpus - 1))}
  export CLIENT_CONNECTIONS=${CLIENT_CONNECTIONS:-10}
  export CLIENT_PIPELINE=${CLIENT_PIPELINE:-10}
  export PIN_SERVER=1 SERVER_CPUS=${SERVER_CPUS:-} TCP_BACKLOG=${TCP_BACKLOG:-1024}
  export PROFILE_CLIENT=1 PROFILE_SERVER_CPU=1
  WORKERS=${WORKERS:-2 4 8 16 32}
}

txn_bench_bin() { # echoes TXN_BENCH_BIN, else builds txn_bench.go once per source version
  if [ -n "${TXN_BENCH_BIN:-}" ]; then
    [ -x "$TXN_BENCH_BIN" ] || { echo "TXN_BENCH_BIN $TXN_BENCH_BIN is missing" >&2; return 1; }
    echo "$TXN_BENCH_BIN"
    return
  fi
  local bin
  bin=$BENCH_ROOT/bins/txn_bench-$(sha256sum "$BENCH_DIR/txn_bench.go" | cut -c1-12)
  if [ ! -x "$bin" ]; then
    command -v go >/dev/null || { echo "txn workloads need Go 1.21+ on PATH" >&2; return 1; }
    mkdir -p "$BENCH_ROOT/bins"
    (cd "$BENCH_DIR" && go build -o "$bin.tmp.$$" txn_bench.go) >&2 || return 1
    mv "$bin.tmp.$$" "$bin"
  fi
  echo "$bin"
}

zset_bench_bin() { # echoes ZSET_BENCH_BIN, else builds zset_bench.go once per source version
  if [ -n "${ZSET_BENCH_BIN:-}" ]; then
    [ -x "$ZSET_BENCH_BIN" ] || { echo "ZSET_BENCH_BIN $ZSET_BENCH_BIN is missing" >&2; return 1; }
    echo "$ZSET_BENCH_BIN"
    return
  fi
  local bin
  bin=$BENCH_ROOT/bins/zset_bench-$(sha256sum "$BENCH_DIR/zset_bench.go" | cut -c1-12)
  if [ ! -x "$bin" ]; then
    command -v go >/dev/null || { echo "zset workloads need Go 1.21+ on PATH" >&2; return 1; }
    mkdir -p "$BENCH_ROOT/bins"
    (cd "$BENCH_DIR" && go build -o "$bin.tmp.$$" zset_bench.go) >&2 || return 1
    mv "$bin.tmp.$$" "$bin"
  fi
  echo "$bin"
}

has_txn() { # workload...: true if any is a transaction workload (runs txn_bench)
  has_driver txn "$@"
}

has_driver() { # driver workload...: true if any workload uses driver
  [ -f "$BENCH_LIB/workloads.py" ] || return 1
  local want=$1 wl settings
  shift
  for wl in "$@"; do
    settings=$(python3 "$BENCH_LIB/workloads.py" env "$wl") || exit 1
    [[ $settings != *"BENCH_DRIVER=${want}"* ]] || return 0
  done
  return 1
}

bullmq_bench_target() { # echoes native script path or docker://IMAGE for BullMQ driver
  if [ -n "${BULLMQ_BENCH_TARGET:-}" ]; then
    echo "$BULLMQ_BENCH_TARGET"
    return
  fi
  local src=$BENCH_DIR/frameworks/bullmq
  local hash runtime=${FRAMEWORK_RUNTIME:-auto}
  hash=$(sha256sum "$src/package.json" "$src/package-lock.json" \
    "$src/histogram.mjs" "$src/bullmq_bench.mjs" | sha256sum | cut -c1-12)
  if [ "$runtime" = auto ]; then
    if command -v node >/dev/null && command -v npm >/dev/null &&
        [ "$(node -p 'Number(process.versions.node.split(".")[0])')" -ge 20 ]; then
      runtime=native
    else
      runtime=docker
    fi
  fi
  if [ "$runtime" = docker ]; then
    framework_docker_target bullmq Dockerfile package.json package-lock.json \
      histogram.mjs bullmq_bench.mjs
    return
  fi
  local dir=$BENCH_ROOT/bins/bullmq-$hash
  if [ ! -f "$dir/.ready" ]; then
    mkdir -p "$BENCH_ROOT/bins"
    local tmp="$dir.tmp.$$"
    rm -rf "$tmp"
    mkdir -p "$tmp"
    cp "$src/package.json" "$src/package-lock.json" "$src/histogram.mjs" "$src/bullmq_bench.mjs" \
      "$tmp/"
    (cd "$tmp" && npm ci --omit=dev --no-audit --no-fund) >&2 || { rm -rf "$tmp"; return 1; }
    touch "$tmp/.ready"
    mv "$tmp" "$dir" 2>/dev/null || rm -rf "$tmp"
  fi
  echo "$dir/bullmq_bench.mjs"
}

framework_docker_target() { # name files... -> echoes docker://bench-<name>:<hash>
  local name=$1 src=$BENCH_DIR/frameworks/$1 hash image
  shift
  hash=$(cd "$src" && sha256sum "$@" | sha256sum | cut -c1-12)
  image="bench-$name:$hash"
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    docker build --network=host -q -t "$image" "$src" >&2 || return 1
  fi
  echo "docker://$image"
}

asynq_bench_target() { # echoes native binary path or docker://IMAGE for Asynq Go driver
  if [ -n "${ASYNQ_BENCH_TARGET:-}" ]; then
    echo "$ASYNQ_BENCH_TARGET"
    return
  fi
  local src=$BENCH_DIR/frameworks/asynq hash runtime=${FRAMEWORK_RUNTIME:-auto}
  hash=$(cd "$src" && sha256sum go.mod go.sum main.go | sha256sum | cut -c1-12)
  if [ "$runtime" = auto ]; then
    command -v go >/dev/null && runtime=native || runtime=docker
  fi
  if [ "$runtime" = docker ]; then
    framework_docker_target asynq Dockerfile go.mod go.sum main.go
    return
  fi
  local bin=$BENCH_ROOT/bins/asynq_bench-$hash
  if [ ! -x "$bin" ]; then
    mkdir -p "$BENCH_ROOT/bins"
    (cd "$src" && go build -o "$bin.tmp.$$" main.go) >&2 || return 1
    mv "$bin.tmp.$$" "$bin"
  fi
  echo "$bin"
}

feast_bench_target() { # echoes native Rust binary path or docker://IMAGE for Feast driver
  if [ -n "${FEAST_BENCH_TARGET:-}" ]; then
    echo "$FEAST_BENCH_TARGET"
    return
  fi
  local src=$BENCH_DIR/frameworks/feast/rust hash runtime=${FRAMEWORK_RUNTIME:-auto}
  hash=$(cd "$src" && sha256sum Cargo.toml Cargo.lock src/main.rs | sha256sum | cut -c1-12)
  if [ "$runtime" = auto ]; then
    command -v cargo >/dev/null && runtime=native || runtime=docker
  fi
  if [ "$runtime" = docker ]; then
    local image="bench-feast-rs:$hash"
    if ! docker image inspect "$image" >/dev/null 2>&1; then
      docker build --network=host -q -t "$image" "$src" >&2 || return 1
    fi
    echo "docker://$image"
    return
  fi
  local bin=$BENCH_ROOT/bins/feast_bench-$hash
  if [ ! -x "$bin" ]; then
    mkdir -p "$BENCH_ROOT/bins"
    local target_dir=$BENCH_ROOT/bins/feast-cargo-target
    (cd "$src" && CARGO_TARGET_DIR="$target_dir" cargo build --release --quiet) >&2 || return 1
    cp "$target_dir/release/feast_bench" "$bin.tmp.$$"
    mv "$bin.tmp.$$" "$bin"
  fi
  echo "$bin"
}

expand_cpus() { # cpu list such as 0-10,22-32 -> one CPU per line
  local part
  for part in ${1//,/ }; do
    if [[ $part == *-* ]]; then seq "${part%-*}" "${part#*-}"; else echo "$part"; fi
  done
}
first_cpus() { # mask count -> the first count CPUs of mask, comma-separated

  # awk reads all input; head would exit early and SIGPIPE expand_cpus under pipefail.
  expand_cpus "$1" | awk -v n="$2" 'NR <= n' | paste -sd,
}

server_image_id() { # server image -> immutable Docker image ID on the remote host
  local server=$1 image=$2 id
  if [[ ! $image =~ ^[[:alnum:]][[:alnum:]._/+:@-]*$ ]]; then
    echo "Invalid $server Docker image reference: $image" >&2
    return 1
  fi
  if [[ ! $image =~ ^sha256:[0-9a-f]{64}$ ]]; then
    rsh docker pull -q "$image" >&2 || return 1
  fi
  id=$(rsh docker image inspect --format '{{.Id}}' "$image") || return 1
  if [[ ! $id =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "Invalid Docker image ID for $image: $id" >&2
    return 1
  fi
  printf '%s\n' "$id"
}

valkey_image_id() { server_image_id valkey "$1"; }

server_family() { # server: valkey-family or dragonfly-family
  case $1 in
    valkey|redis) echo valkey ;;
    dragonfly|dragonfly-lattice) echo dragonfly ;;
    *) echo "Unsupported server: $1" >&2; return 1 ;;
  esac
}

server_flag() { # server: the runner.sh option that takes this server's binary
  case $1 in
    valkey|redis) echo -v ;;
    dragonfly|dragonfly-lattice) echo -d ;;
    *) echo "Unsupported server: $1" >&2; return 1 ;;
  esac
}

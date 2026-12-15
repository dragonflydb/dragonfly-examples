#!/usr/bin/env bash
# Optional: serves the archive (or DIR) over HTTP so reports can be opened remotely. Reports
# are static files and also work when opened directly; nothing else depends on this server.
# A reboot stops it; run start again. State and log: $BENCH_ROOT/.serve/.
# Usage: serve.sh start [DIR] [PORT]   (default DIR=$BENCH_ROOT, PORT=8000; replaces a previous
#                                       server on PORT)
#        serve.sh status [PORT] | stop [PORT]
set -euo pipefail
source "$(dirname "$(readlink -f "$0")")/lib/common.sh"
STATE=$BENCH_ROOT/.serve
mkdir -p "$STATE"
pidfile() { echo "$STATE/http_$1.pid"; }
running() { [ -f "$(pidfile "$1")" ] && kill -0 "$(cat "$(pidfile "$1")")" 2>/dev/null; }
case ${1:-} in
  start)
    dir=$(realpath "${2:-$BENCH_ROOT}")
    port=${3:-8000}
    running "$port" && kill "$(cat "$(pidfile "$port")")"
    setsid nohup python3 -m http.server "$port" --directory "$dir" \
      > "$STATE/http_$port.log" 2>&1 < /dev/null &
    echo $! > "$(pidfile "$port")"
    sleep 1
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/")
    echo "Serving $dir on port $port (local check: HTTP $code)"
    echo "Configure an externally reachable URL and firewall separately if sharing."
    ;;
  status)
    port=${2:-8000}
    if running "$port"; then echo "serving on port $port"
    else echo "not serving on $port"; fi
    ;;
  stop)
    port=${2:-8000}
    running "$port" && kill "$(cat "$(pidfile "$port")")"
    rm -f "$(pidfile "$port")"
    echo stopped
    ;;
  *) sed -n 2,8p "$0"; exit 1 ;;
esac

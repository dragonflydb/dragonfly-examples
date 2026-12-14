#!/usr/bin/env python3
"""Private host and TCP measurements. The host probe also runs over SSH via stdin."""
import hashlib
import json
import os
import platform
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path


def warn(probe, error):
    print(f"Diagnostics: {probe} unavailable: {error}", file=sys.stderr)


def output(*args):
    return subprocess.check_output(args, text=True, timeout=2, env=dict(os.environ, LC_ALL="C"))


def optional(probe, fn):
    try:
        return fn()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        warn(probe, exc)
        return None


def address(host, port=0):
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][0]


def host_info(peer):
    def device():
        route = output("ip", "-o", "route", "get", address(peer))
        match = re.search(r"\bdev (\S+)", route)
        if not match:
            raise ValueError("no route device")
        return match[1]

    def fields(command, pattern):
        return dict(re.findall(pattern, output(*command), re.MULTILINE))

    info = {
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "cpu_model": optional("CPU model", lambda: fields(
            ["lscpu"], r"^(Model name):\s*(.+)$").get("Model name")),
        "affinity": sorted(os.sched_getaffinity(0)),
        "boot_hash": optional("boot ID", lambda: hashlib.sha256(
            Path("/proc/sys/kernel/random/boot_id").read_bytes()).hexdigest()),
    }
    dev = optional("route", device) if peer else None
    if dev:
        net = Path("/sys/class/net") / dev
        info["mtu"] = optional("MTU", lambda: int((net / "mtu").read_text()))
        for kind in ("rx", "tx"):
            info[kind + "_queues"] = len(list((net / "queues").glob(kind + "-*"))) or None
        if dev != "lo":
            info["driver"] = optional("NIC driver", lambda: fields(
                ["ethtool", "-i", dev], r"^(driver|version): (.+)$"))
            info["coalescing"] = optional("NIC coalescing", lambda: fields(
                ["ethtool", "-c", dev], r"^(Adaptive RX|(?:rx|tx)-(?:usecs|frames)):\s*(.+)$"))
    return info


def handshake_rtt(sock):
    # Use the kernel estimate before sending data, not connect() wall time (which includes DNS).
    if sys.platform.startswith("linux") and hasattr(socket, "TCP_INFO"):
        # Linux struct tcp_info: tcpi_rtt is a native u32 in microseconds.
        info = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 72)
        if len(info) >= 72:
            return struct.unpack_from("=I", info, 68)[0]
    return None


def idle(host, port):
    tcp, ping = [], []

    try:
        for i in range(5):
            with socket.create_connection((host, port), timeout=1) as sock:
                rtt = optional("TCP_INFO", lambda: handshake_rtt(sock))
                if rtt:
                    tcp.append(rtt)
                if i:
                    continue
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with sock.makefile("rb") as stream:
                    for _ in range(20):
                        start = time.monotonic_ns()
                        sock.sendall(b"*1\r\n$4\r\nPING\r\n")
                        if stream.readline(64) != b"+PONG\r\n":
                            raise ValueError("expected PONG")
                        ping.append(round((time.monotonic_ns() - start) / 1000, 1))
    except (OSError, ValueError) as exc:
        warn("idle probe", exc)
    return {"tcp_us": tcp, "ping_us": ping}


def parse_ss(text):
    """One observation per socket, without retaining addresses or socket identifiers."""
    rtt, variation, minimum = [], [], []
    retrans = 0
    for line in text.splitlines():
        match = re.search(r"\brtt:([\d.]+)/([\d.]+)", line)
        if not match:
            continue
        rtt.append(round(float(match[1]) * 1000))
        variation.append(round(float(match[2]) * 1000))
        if match := re.search(r"\bminrtt:([\d.]+)", line):
            minimum.append(round(float(match[1]) * 1000))
        # ss omits retrans when zero. The second number is cumulative for this socket.
        if match := re.search(r"\bretrans:\d+/(\d+)", line):
            retrans += int(match[1])
    return {"rtt_us": rtt, "rttvar_us": variation, "min_rtt_us": minimum,
            "retrans": retrans if rtt else None}


def sample(host, port, warmup):
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    start = time.monotonic()
    peer = optional("TCP peer", lambda: address(host, port))
    if not peer:
        return
    delay = warmup + 0.5
    while not stop.wait(delay):
        text = optional("TCP socket statistics", lambda: output(
            "ss", "-HtinO", "state", "established", "dst", peer, "dport", "=", f":{port}"))
        if text is None:
            break
        row = parse_ss(text)
        row["elapsed_s"] = round(time.monotonic() - start, 3)
        print(json.dumps(row), flush=True)
        delay = 5


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode == "host":
        peer = args[0] if args else os.environ.get("SSH_CONNECTION", "").partition(" ")[0]
        print(json.dumps(host_info(peer)))
    elif mode == "idle":
        print(json.dumps(idle(args[0], int(args[1]))))
    elif mode == "sample":
        sample(args[0], int(args[1]), float(args[2]))
    else:
        raise SystemExit(f"Unknown diagnostics mode: {mode}")

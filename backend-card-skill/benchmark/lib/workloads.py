#!/usr/bin/env python3
"""Workload library and archive location shared by every benchmark script.

Usage: workloads.py list [--suite|--read-only|--zset|--snapshot|--frameworks|--card]
                                     names (--suite: default 19-workload A/B suite;
                                     --read-only: 2 GB prefilled read-only GET/MGET suite;
                                     --zset: 256-set sorted-set ZRANGEBYSCORE/ZRANK/ZCOUNT suite;
                                     --snapshot: 2 GB reads/writes under BGSAVE snapshot suite;
                                     --frameworks: BullMQ, Asynq, and Feast framework workloads;
                                     --card-synthetic / --card: synthetic / full Datastore Card)
       workloads.py env NAME         shell assignments for runner.sh (eval them)
       workloads.py spec NAME        one-line description of what differs from the protocol
       workloads.py commands NAME    commands that NAME requires from the target server
       workloads.py check-commands NAME COMMAND_JSON
                                     fail if COMMAND_JSON omits a required command
       workloads.py args NAME [writer]  memtier workload arguments, one per line;
                                     split workloads: readers by default, or the writer side
       workloads.py load NAME WORKERS [MAX_THREADS]
                                     "threads conns pipeline" of a fixed-load workload (txn)

A trailing "64" on any name (e.g. mset_wide64) uses 64-byte values and a key prefix sized so
that keys with the most common digit count are 64 characters. Servers that embed short strings
or integers inline (Dragonfly) must then allocate, which makes comparisons fairer.
Key ranges are inclusive: keys=1 means keys 0 and 1.
"""
import os
import json
import shlex
import sys
from pathlib import Path

# Results must survive reboots: never default to /tmp. Override with BENCH_ROOT.
ROOT = Path(os.environ.get("BENCH_ROOT") or Path.home() / "benchmarks/backend-card")

# Fields: keys (key maximum), prefill_keys (inclusive prefill maximum, default: keys; setting
# prefill_keys < keys yields hit-rate = (prefill_keys+1)/(keys+1), > keys prefills background),
# ratio (SET:GET), pairs (MSET pairs), mget (MGET keys), data (value bytes), command (custom
# memtier command), pattern/zipf (key distribution), extra (more memtier args), pipeline
# (overrides the protocol's), prefill (write every key once before measuring), writer (split
# mode, below).
# Split workloads run GET-only readers on CLIENT_CPUS plus a concurrent writer memtier on
# SPLIT_WRITER_CPUS (defaulting to the last writer.threads CPUs of the client host; when scaling
# threads per worker both sides shrink together, keeping the writers' connection share, e.g.
# CLIENT_CPUS=0-11 SPLIT_WRITER_CPUS=12-15), so that in-order pipelined replies cannot hide one
# class's stalls. Locally, local_ab.sh gives writers 1/3 of the client CPUs and 1/5 of the
# connections instead. Split workloads are always prefilled.
# Transaction workloads (txn=N) run txn_bench.go instead of memtier: MULTI, 50 SETs over N
# distinct keys sampled from keys 0..keys, EXEC; 64-byte keys and values; the client prefills
# every key. One transaction is in flight per connection. The default load is fixed per workload
# (TXN_LOAD: threads per server worker, capped by the client threads, and connections per thread;
# pipeline 1); local_ab.sh can override it with a LOAD_TABLE row.
# Wide 65-field hash benchmark modeling Feast online_read StringMap HMGET:
# 21 non-SSO 73B strings (i % 3 == 2) + 44 8B fields + _ts = 65 fields (~3.2 GiB for 750K keys).
_HMGET65_FIELDS = [f"f{i}" for i in range(64)] + ["_ts"]
_HMGET65_PREFILL_CMD = " ".join(
    ["HSET", "__key__", "_ts", "1700000000"]
    + [tok for i in range(64) for tok in (f"f{i}", "v" * 73 if i % 3 == 2 else "12345678")]
)
_HMGET65_CMD = "HMGET __key__ " + " ".join(_HMGET65_FIELDS)

WORKLOADS = {
    # 2 GB prefilled read-only workloads (16M x 128B or 2M x 1KiB values) to exceed CPU LLC
    # and avoid hot-cache skewness.
    "get_2g_hit100": dict(
        spec="GET only, ~100% hit rate over 16M prefilled keys (128B values, ~2 GB)",
        keys=15_999_999, prefill_keys=15_999_999, ratio="0:1", data=128),
    "get_2g_hit80": dict(
        spec="GET only, 80% hit rate (16M prefilled keys in 0..20M, 128B values, ~2 GB)",
        keys=19_999_999, prefill_keys=15_999_999, ratio="0:1", data=128),
    "get_2g_hit50": dict(
        spec="GET only, 50% hit rate (16M prefilled keys in 0..32M, 128B values, ~2 GB)",
        keys=31_999_999, prefill_keys=15_999_999, ratio="0:1", data=128),
    "get_2g_hit10": dict(
        spec="GET only, 10% hit rate (16M prefilled keys in 0..160M, 128B values, ~2 GB)",
        keys=159_999_999, prefill_keys=15_999_999, ratio="0:1", data=128),
    "get_2g_zipf": dict(
        spec="GET only, zipf(0.99), ~100% hit rate over 16M prefilled keys (128B values, ~2 GB)",
        keys=15_999_999, prefill_keys=15_999_999, ratio="0:1", data=128,
        pattern="Z:Z", zipf=0.99),
    "get_2g_512_hit50": dict(
        spec="GET only, 50% hit rate over 4M prefilled keys (512B values, ~2 GB)",
        keys=7_999_999, prefill_keys=3_999_999, ratio="0:1", data=512),
    "mget32_2g_hit100": dict(
        spec="MGET of 32 keys, ~100% hit rate over 16M prefilled keys (128B values, ~2 GB)",
        keys=15_999_999, prefill_keys=15_999_999, mget=32, data=128),
    "mget32_2g_hit80": dict(
        spec="MGET of 32 keys, 80% hit rate (16M prefilled keys in 0..20M, 128B values, ~2 GB)",
        keys=19_999_999, prefill_keys=15_999_999, mget=32, data=128),
    "mget32_2g_hit50": dict(
        spec="MGET of 32 keys, 50% hit rate (16M prefilled keys in 0..32M, 128B values, ~2 GB)",
        keys=31_999_999, prefill_keys=15_999_999, mget=32, data=128),
    "mget32_2g_512_hit50": dict(
        spec="MGET of 32 keys, 50% hit rate over 4M prefilled keys (512B values, ~2 GB)",
        keys=7_999_999, prefill_keys=3_999_999, mget=32, data=512),
    "mget100_2g_hit50": dict(
        spec="MGET of 100 keys, 50% hit rate over 16M prefilled keys (128B values, ~2 GB)",
        keys=31_999_999, prefill_keys=15_999_999, mget=100, data=128),
    # Reads / writes under background snapshot (BGSAVE at t=10s over 4 GB prefilled table).
    "snapshot_reads_4g": dict(
        spec="GET only over 32M prefilled 128B keys (~4 GB) with BGSAVE triggered at t=10s",
        keys=31_999_999, prefill_keys=31_999_999, ratio="0:1", data=128,
        snapshot=True, snapshot_delay=10),
    "snapshot_writes_4g": dict(
        spec="SET only overwriting 32M prefilled 128B keys (~4 GB) with BGSAVE at t=10s",
        keys=31_999_999, prefill_keys=31_999_999, ratio="1:0", data=128,
        snapshot=True, snapshot_delay=10),
    "snapshot_mixed_4g": dict(
        spec="SET:GET 1:1 over 32M prefilled 128B keys (~4 GB) with BGSAVE triggered at t=10s",
        keys=31_999_999, prefill_keys=31_999_999, ratio="1:1", data=128,
        snapshot=True, snapshot_delay=10),
    "snapshot_reads_2g": dict(
        spec="GET only over 16M prefilled 128B keys (~2 GB) with BGSAVE triggered at t=10s",
        keys=15_999_999, prefill_keys=15_999_999, ratio="0:1", data=128,
        snapshot=True, snapshot_delay=10),
    "snapshot_writes_2g": dict(
        spec="SET only overwriting 16M prefilled 128B keys (~2 GB) with BGSAVE at t=10s",
        keys=15_999_999, prefill_keys=15_999_999, ratio="1:0", data=128,
        snapshot=True, snapshot_delay=10),
    "snapshot_mixed_2g": dict(
        spec="SET:GET 1:1 over 16M prefilled 128B keys (~2 GB) with BGSAVE triggered at t=10s",
        keys=15_999_999, prefill_keys=15_999_999, ratio="1:1", data=128,
        snapshot=True, snapshot_delay=10),
    "mixed_balanced": dict(spec="SET:GET 1:1, random keys 0..10M", keys=10_000_000),
    "mixed_reads": dict(spec="SET:GET 1:10, random keys 0..10M", keys=10_000_000, ratio="1:10"),
    "mixed_hot": dict(spec="SET:GET 1:1, 1000 hot keys (0..999) after prefilling 1M keys",
                      keys=999, prefill=True, prefill_keys=999_999),
    "set_hot": dict(spec="SET only, 1000 keys (0..999)", keys=999, ratio="1:0",
                    prefill=True, prefill_keys=999_999),
    "mset_hot": dict(spec="MSET of 32 random pairs, 1000 keys (0..999)", keys=999,
                     pairs=32, prefill=True, prefill_keys=999_999),
    "mset_dense": dict(spec="MSET of 32 random pairs, keys 0..100K", keys=100_000, pairs=32),
    "mset_500k": dict(spec="MSET of 32 random pairs, keys 0..500K", keys=500_000, pairs=32),
    "mset_wide": dict(spec="MSET of 32 random pairs, keys 0..1M", keys=1_000_000, pairs=32),
    "incrby_hot": dict(spec="INCRBY, 1000 keys (0..999)", keys=999,
                       command="INCRBY __key__ 1", prefill=True, prefill_keys=999_999),
    "incrby_wide": dict(spec="INCRBY, random keys 0..1M", keys=1_000_000,
                        command="INCRBY __key__ 1"),
    "hmget65_750k": dict(
        spec="HMGET of 65 fields over 750K prefilled hashes (~3.2 GiB, 21x73B + 44x8B)",
        keys=749_999, prefill=True, prefill_keys=749_999, prefix="feast:",
        command=_HMGET65_CMD, prefill_command=_HMGET65_PREFILL_CMD,
        pipeline=32, prefill_pipeline=32),
    "split_hot_rheavy": dict(
        spec="readers GET 1000 keys (0..999); writers SET the same keys with 20 connections "
             "(~5% of connections)",
        keys=999, prefill_keys=999_999, writer=dict(threads=2, conns=10)),
    "split_zipf": dict(
        spec="readers GET zipf(0.99, as in YCSB) over keys 0..1M; writers SET with the same "
             "distribution and 100 connections (80/20 connections)",
        keys=1_000_000, pattern="Z:Z", zipf=0.99,
        writer=dict(threads=4, conns=25)),
    "ycsb_a": dict(spec="SET:GET 1:1 (YCSB workload A), zipf(0.99) over prefilled keys 0..1M",
                   keys=1_000_000, pattern="Z:Z", zipf=0.99, prefill=True),
    "txn_1k10": dict(spec="MULTI/EXEC of 50 SETs over 10 distinct keys of 0..999", keys=999,
                     txn=10, prefill_keys=999_999),
    "txn_1k50": dict(spec="MULTI/EXEC of 50 SETs on 50 distinct keys of 0..999", keys=999,
                     txn=50, prefill_keys=999_999),
    "txn_500k10": dict(spec="MULTI/EXEC of 50 SETs over 10 distinct keys of 0..500K",
                       keys=499_999, txn=10),
    "txn_500k50": dict(spec="MULTI/EXEC of 50 SETs on 50 distinct keys of 0..500K",
                       keys=499_999, txn=50),
    # Sorted-set heavy queries (Valkey PR #4206 / fbtree benchmark: ZRANGEBYSCORE, ZRANK,
    # ZCOUNT, ZADD update). 256 sets avoid single-key/shard contention; 256x1M (~256M items,
    # ~23-28 GB RAM) requires >=64 GB server RAM; 256x100K (~25.6M items, ~3 GB RAM) fits 32 GB.
    "zset_256x1m_zrangebyscore": dict(
        spec="ZRANGEBYSCORE 100-item scan across 256 sets x 1M 20B members (pipeline 10)",
        driver="zset", op="zrangebyscore", sets=256, members=1_000_000, member_bytes=20,
        window=100, fill_order="random", keys=255, prefill=True, fixed_load=(2, 8, 10)),
    "zset_256x1m_zrank": dict(
        spec="ZRANK point lookup across 256 sets x 1M 20B members (pipeline 10)",
        driver="zset", op="zrank", sets=256, members=1_000_000, member_bytes=20,
        window=100, fill_order="random", keys=255, prefill=True, fixed_load=(2, 8, 10)),
    "zset_256x1m_zcount": dict(
        spec="ZCOUNT 100K-score range across 256 sets x 1M 20B members (pipeline 10)",
        driver="zset", op="zcount", sets=256, members=1_000_000, member_bytes=20,
        window=100_000, fill_order="random", keys=255, prefill=True, fixed_load=(2, 8, 10)),
    "zset_256x1m_zadd_update": dict(
        spec="ZADD score update (all hits) across 256 sets x 1M 20B members (pipeline 10)",
        driver="zset", op="zadd_update", sets=256, members=1_000_000, member_bytes=20,
        window=100, fill_order="random", keys=255, prefill=True, fixed_load=(2, 8, 10)),
    "zset_256x100k_zrangebyscore": dict(
        spec="ZRANGEBYSCORE 100-item scan across 256 sets x 100K 20B members (~3 GB, p10)",
        driver="zset", op="zrangebyscore", sets=256, members=100_000, member_bytes=20,
        window=100, fill_order="random", keys=255, prefill=True, fixed_load=(2, 8, 10)),
    "zset_256x100k_zrank": dict(
        spec="ZRANK point lookup across 256 sets x 100K 20B members (~3 GB, p10)",
        driver="zset", op="zrank", sets=256, members=100_000, member_bytes=20,
        window=100, fill_order="random", keys=255, prefill=True, fixed_load=(2, 8, 10)),
    "zset_256x100k_zcount": dict(
        spec="ZCOUNT 10K-score range across 256 sets x 100K 20B members (~3 GB, p10)",
        driver="zset", op="zcount", sets=256, members=100_000, member_bytes=20,
        window=10_000, fill_order="random", keys=255, prefill=True, fixed_load=(2, 8, 10)),
    "zset_256x100k_zadd_update": dict(
        spec="ZADD score update (all hits) across 256 sets x 100K 20B members (~3 GB, p10)",
        driver="zset", op="zadd_update", sets=256, members=100_000, member_bytes=20,
        window=100, fill_order="random", keys=255, prefill=True, fixed_load=(2, 8, 10)),
    # Framework load tests (BullMQ v5 via node:worker_threads).
    # Frameworks use all available client CPUs (full_client=True) regardless of server worker count
    # so heavy runtimes are not artificially throttled at low server worker counts.
    "bullmq_steady_q1": dict(
        spec="BullMQ steady-state: 1 hot queue ({q0}), 256B payload, removeOnComplete",
        driver="bullmq", mode="steady", queues=1, payload_bytes=256, warmup=3,
        keys=0, fixed_load=(2, 16), full_client=True),
    "bullmq_steady_q16": dict(
        spec="BullMQ steady-state: 16 hash-tagged queues ({q0..q15}), 256B payload",
        driver="bullmq", mode="steady", queues=16, payload_bytes=256, warmup=3,
        keys=15, fixed_load=(2, 16), full_client=True),
    "bullmq_bulk_drain": dict(
        spec="BullMQ backlog burst: prefill 1.25M x 2KiB jobs (~2.6 GB) via addBulk on 16 queues",
        driver="bullmq", mode="drain", queues=16, payload_bytes=2048, jobs=1_250_000,
        bulk_size=100, warmup=0, keys=15, prefill=True, fixed_load=(2, 16), full_client=True),
    "bullmq_delayed_q16": dict(
        spec="BullMQ delayed jobs: 16 queues, random 50..500ms delay (ZSet promotion)",
        driver="bullmq", mode="delayed", queues=16, payload_bytes=256, delay_min_ms=50,
        delay_max_ms=500, warmup=3, keys=15, fixed_load=(2, 32), full_client=True),
    # Framework load tests (Asynq Go: non-GIL/GVL Lua + Hash/List/ZSet queue ceiling).
    "asynq_steady_q1": dict(
        spec="Asynq (Go) steady-state: 1 hot queue ({q0}), 256B payload",
        driver="asynq", mode="steady", queues=1, payload_bytes=256, warmup=3,
        keys=0, fixed_load=(2, 32), full_client=True),
    "asynq_steady_q16": dict(
        spec="Asynq (Go) steady-state: 16 hash-tagged queues ({q0..q15}), 256B payload",
        driver="asynq", mode="steady", queues=16, payload_bytes=256, warmup=3,
        keys=15, fixed_load=(2, 32), full_client=True),
    "asynq_bulk_drain": dict(
        spec="Asynq (Go) backlog burst: prefill 1.25M x 2KiB tasks (~2.6 GB) on 16 queues, drain",
        driver="asynq", mode="drain", queues=16, payload_bytes=2048, jobs=1_250_000,
        warmup=0, keys=15, prefill=True, fixed_load=(2, 32), full_client=True),
    # Framework load tests (Feast online feature store: Rust v3 wire client, pipelined HMGET/HSET).
    "feast_online_reads": dict(
        spec="Feast online reads: 750K entities x 64 features (~3-4 GB), batch=32 HMGET lookups",
        driver="feast", mode="reads", entities=750_000, features=64, payload_bytes=1536, warmup=3,
        keys=749_999, prefill=True, fixed_load=(2, 32), full_client=True),
    "feast_online_rw": dict(
        spec="Feast online R/W: 750K entities x 64 features (~3-4 GB), batch=32 reads + writes",
        driver="feast", mode="rw", entities=750_000, features=64, payload_bytes=1536, warmup=3,
        keys=749_999, prefill=True, fixed_load=(2, 32), full_client=True),
    # Local diagnostics (rc50 / hot-read investigations); not in the default remote suite.
    "reads_hot": dict(spec="SET:GET 1:4, 1000 keys (0..999), pipeline 30", keys=999, ratio="1:4",
                      pipeline=30),
    "reads_hot1": dict(spec="SET:GET 1:4, 1000 keys (0..999), pipeline 1", keys=999, ratio="1:4",
                       pipeline=1),
    "zipf": dict(spec="SET:GET 1:4, zipf(1.5) over keys 0..1M, pipeline 30", keys=1_000_000,
                 ratio="1:4", pattern="Z:Z", zipf=1.5, pipeline=30),
    "reads_skew": dict(
        spec="SET:GET 1:4, Gaussian (sd 3) around key 500K in a prefilled 1M table "
             "(~12 hot keys in different segments), pipeline 30",
        keys=999_999, ratio="1:4", pattern="G:G",
        extra=["--key-median=500000", "--key-stddev=3"], pipeline=30, prefill=True),
    "reads_skew_np": dict(spec="reads_skew without prefill (~30 keys in 16 segments)",
                          keys=999_999, ratio="1:4", pattern="G:G",
                          extra=["--key-median=500000", "--key-stddev=3"], pipeline=30),
}
READ_ONLY_GET = [
    "get_2g_hit100", "get_2g_hit80", "get_2g_hit50", "get_2g_hit10", "get_2g_zipf",
    "get_2g_512_hit50",
]
READ_ONLY_MGET = [
    "mget32_2g_hit100", "mget32_2g_hit80", "mget32_2g_hit50", "mget32_2g_512_hit50",
    "mget100_2g_hit50",
]
READ_ONLY = READ_ONLY_GET + READ_ONLY_MGET
STANDARD = ["mixed_balanced", "mixed_reads", "mixed_hot", "mset_hot", "mset_dense", "mset_500k",
            "mset_wide", "incrby_hot", "incrby_wide", "hmget65_750k", "set_hot64",
            "mixed_balanced64", "mset_500k64", "mset_wide64"]
SPLIT = ["split_hot_rheavy", "split_zipf"]
TXN = ["txn_1k10", "txn_1k50", "txn_500k10", "txn_500k50"]
ZSET = ["zset_256x1m_zrangebyscore", "zset_256x1m_zrank", "zset_256x1m_zcount",
        "zset_256x1m_zadd_update"]
ZSET_32G = ["zset_256x100k_zrangebyscore", "zset_256x100k_zrank", "zset_256x100k_zcount",
            "zset_256x100k_zadd_update"]
ZSET_AB = ["zset_256x100k_zadd_update"]
SNAPSHOT = ["snapshot_reads_4g", "snapshot_writes_4g", "snapshot_mixed_4g"]
SNAPSHOT_2G = ["snapshot_reads_2g", "snapshot_writes_2g", "snapshot_mixed_2g"]
BULLMQ = ["bullmq_steady_q1", "bullmq_steady_q16", "bullmq_bulk_drain", "bullmq_delayed_q16"]
ASYNQ = ["asynq_steady_q1", "asynq_steady_q16", "asynq_bulk_drain"]
ASYNQ_METRIC_NOTE = (
    "Asynq throughput counts handler invocations before acknowledgement; steady-state latency "
    "is enqueue-to-handler-pickup. Acknowledged task completion is not measured."
)
FEAST = ["feast_online_reads", "feast_online_rw"]
FRAMEWORKS = BULLMQ + ASYNQ + FEAST
SUITE = STANDARD + SPLIT + TXN + ZSET_AB
CARD_SYNTHETIC = READ_ONLY + ZSET + SNAPSHOT + STANDARD + SPLIT + TXN
CARD = CARD_SYNTHETIC + FRAMEWORKS
TXN_LOAD = (2, 8)  # client threads per server worker, connections per thread


def get(name):
    base = name.removesuffix("64")
    if base not in WORKLOADS:
        raise SystemExit(f"unknown workload {name}; see workloads.py list")
    w = dict(WORKLOADS[base], name=name, ratio=WORKLOADS[base].get("ratio", "1:1"))
    w.setdefault("driver", "txn" if "txn" in w else "memtier")
    if base != name and "txn" in w:
        raise SystemExit(f"{base} already uses 64-byte keys and values; drop the 64 suffix")
    if base != name and w["driver"] != "memtier":
        raise SystemExit(f"{base} is a {w['driver']} workload; drop the 64 suffix")
    if base != name and ("data" in w or "prefill_command" in w):
        raise SystemExit(f"{base} already sets fixed value sizes; drop the 64 suffix")
    if base != name:
        w.update(data=64, prefix="k" * (64 - len(str(w["keys"] - 1))))
    if "writer" in w or w.get("prefill_keys") is not None:
        w["prefill"] = True
    return w


def matches(name, protocol):
    """Reject removed workloads and archived runs with mismatched key/prefill/driver settings."""
    w = WORKLOADS.get(name.removesuffix("64"))
    if not w:
        return False
    driver = w.get("driver", "txn" if "txn" in w else "memtier")
    if driver in ("bullmq", "asynq", "feast"):
        fw = protocol.get("framework") or {}
        return (protocol.get("client") == driver and fw.get("mode") == w["mode"]
                and fw.get("queues") == w.get("queues")
                and fw.get("entities") == w.get("entities")
                and fw.get("payload_bytes") == w["payload_bytes"]
                and fw.get("jobs") == w.get("jobs")
                and bool(fw.get("results", False)) == bool(w.get("results", False)))
    if driver == "zset":
        zs = protocol.get("zset") or {}
        return (protocol.get("client") == "zset_bench" and zs.get("op") == w["op"]
                and zs.get("sets") == w["sets"] and zs.get("members_per_set") == w["members"]
                and zs.get("window") == w["window"]
                and zs.get("fill_order") == w["fill_order"])
    old = protocol.get("key_zipf_exp")
    if not (protocol.get("key_minimum", 0) == 0 and protocol.get("key_maximum") == w["keys"]
            and float(old or 0) == float(w.get("zipf") or 0)):
        return False
    if w.get("prefill_keys") is not None:
        if not protocol.get("prefill") or protocol.get("prefill_key_maximum") != w["prefill_keys"]:
            return False
    if w.get("mget") and protocol.get("mget_keys") != w["mget"]:
        return False
    if w.get("data") is not None and protocol.get("data_size") != w["data"]:
        return False
    if w.get("snapshot") and not protocol.get("snapshot"):
        return False
    return True


def spec(name):
    base = name.split()[0]
    text = WORKLOADS.get(base.removesuffix("64"), {}).get("spec", "")
    if base in ASYNQ:
        text += "; " + ASYNQ_METRIC_NOTE
    if base.endswith("64") and base.removesuffix("64") in WORKLOADS:
        text += "; 64-character keys, 64-byte values"
    return text


def fixed_load(name, workers, max_threads=40):
    """(threads, conns, pipeline) for a fixed-load workload (txn, zset, framework), else None."""
    w = get(name)
    if "txn" in w:
        per_worker, conns = TXN_LOAD
        return min(per_worker * workers, max_threads), conns, 1
    if "fixed_load" in w:
        fl = w["fixed_load"]
        per_worker, conns = fl[0], fl[1]
        pipe = fl[2] if len(fl) > 2 else 1
        threads = max_threads if w.get("full_client") else min(per_worker * workers, max_threads)
        return threads, conns, pipe
    return None


def required_commands(name):
    """Return the server command inventory required by a workload."""
    w = get(name)
    driver = w["driver"]
    commands = {"COMMAND", "DBSIZE", "FLUSHALL", "INFO", "PING"}
    if w.get("prefill"):
        prefill = w.get("prefill_command") or "SET"
        commands.add(prefill.split()[0].upper())
    if w.get("snapshot"):
        commands.add("BGSAVE")
    if driver == "txn":
        commands.update(("EXEC", "MULTI", "SET"))
    elif driver == "zset":
        commands.update(("ZADD", {
            "zrangebyscore": "ZRANGEBYSCORE",
            "zrank": "ZRANK",
            "zcount": "ZCOUNT",
            "zadd_update": "ZADD",
        }[w["op"]]))
    elif driver == "bullmq":
        commands.update((
            "DEL", "EVAL", "EVALSHA", "EXISTS", "EXPIRE", "GET", "HDEL", "HEXISTS",
            "HGET", "HGETALL", "HMGET", "HSET", "INCR", "LLEN", "LPOP", "LPUSH",
            "LRANGE", "LREM", "MULTI", "EXEC", "RPOP", "RPUSH", "SADD", "SCARD",
            "SCRIPT", "SET", "SMEMBERS", "SREM", "ZADD", "ZCARD", "ZCOUNT",
            "ZRANGE", "ZRANGEBYSCORE", "ZREM", "ZREMRANGEBYSCORE",
        ))
    elif driver == "asynq":
        commands.update((
            "DEL", "EVAL", "EVALSHA", "EXISTS", "EXPIRE", "HDEL", "HGET", "HGETALL",
            "HSET", "LPUSH", "LRANGE", "LREM", "RPOP", "SCRIPT", "SADD", "SMEMBERS",
            "SREM", "ZADD", "ZCARD", "ZRANGE", "ZRANGEBYSCORE", "ZREM",
            "ZREMRANGEBYSCORE",
        ))
    elif driver == "feast":
        commands.update(("HMGET", "HSET"))
    else:
        if w.get("command"):
            commands.add(w["command"].split()[0].upper())
        elif w.get("pairs"):
            commands.add("MSET")
        elif w.get("mget"):
            commands.add("MGET")
        else:
            if w["ratio"].split(":")[0] != "0":
                commands.add("SET")
            if w["ratio"].split(":")[1] != "0":
                commands.add("GET")
        if w.get("writer"):
            commands.update(("GET", "SET"))
    return sorted(commands)


def command_inventory(path):
    """Extract command and subcommand names from redis-cli --json COMMAND output."""
    data = json.loads(Path(path).read_text())
    found = set()

    def visit(entries):
        for entry in entries:
            if not isinstance(entry, list) or not entry or not isinstance(entry[0], str):
                continue
            found.add(entry[0].upper())
            if len(entry) > 9 and isinstance(entry[9], list):
                visit(entry[9])

    visit(data)
    return found


def check_commands(name, path):
    available = command_inventory(path)
    missing = sorted(set(required_commands(name)) - available)
    if missing:
        raise SystemExit(
            f"{name} is not supported by the target: missing commands {', '.join(missing)}"
        )


def env(name):
    w = get(name)
    writer = w.get("writer", {})

    # SPLIT_WRITER_CPUS names the writers' CPUs explicitly (split workloads only). A separate
    # variable survives load_workload exporting WRITER_CPUS="" for another workload. When unset,
    # reserve the last writer.threads CPUs of the client host.
    if writer:
        w_cpus = os.environ.get("SPLIT_WRITER_CPUS")
        if not w_cpus:
            total = os.cpu_count() or 4
            w_threads = min(int(writer["threads"]), total)
            w_cpus = f"{max(0, total - w_threads)}-{total - 1}"
        writer = dict(writer, cpus=w_cpus)
    prefill = bool(w.get("prefill") or w.get("prefill_keys") or "txn" in w)
    out = dict(
        WORKLOAD=name, BENCH_DRIVER=w["driver"],
        KEY_MAXIMUM=w["keys"], PREFILL_KEY_MAXIMUM=w.get("prefill_keys", w["keys"]),
        RATIO=w["ratio"], MSET_KEYS=w.get("pairs", 0), MGET_KEYS=w.get("mget", 0),
        BENCH_COMMAND=w.get("command", ""), KEY_PATTERN=w.get("pattern", ""),
        PREFILL_COMMAND=w.get("prefill_command", ""),
        PREFILL_PIPELINE=w.get("prefill_pipeline", ""),
        KEY_ZIPF_EXP=w.get("zipf", ""), MEMTIER_EXTRA=" ".join(w.get("extra", [])),
        DATA_SIZE=w.get("data", ""), KEY_PREFIX=w.get("prefix", ""),
        PREFILL=int(prefill),
        PREFILL_ZERO_HOT_KEYS=int(bool(w.get("prefill") and
                                       w.get("command", "").startswith("INCRBY"))),
        WRITER_CPUS=writer.get("cpus", ""),
        WRITER_THREADS=writer.get("threads", ""), WRITER_CONNECTIONS=writer.get("conns", ""),
        WORKLOAD_PIPELINE=w.get("pipeline", ""),
        WORKLOAD_MAX_WORKERS=w.get("max_workers", ""),
        TXN_KEYS=w.get("txn", ""),
        FRAMEWORK_MODE=w.get("mode", ""), FRAMEWORK_QUEUES=w.get("queues", ""),
        FRAMEWORK_PAYLOAD_BYTES=w.get("payload_bytes", ""),
        FRAMEWORK_JOBS=w.get("jobs", ""), FRAMEWORK_BULK_SIZE=w.get("bulk_size", ""),
        FRAMEWORK_WARMUP=w.get("warmup", ""),
        FRAMEWORK_DELAY_MIN_MS=w.get("delay_min_ms", ""),
        FRAMEWORK_DELAY_MAX_MS=w.get("delay_max_ms", ""),
        FRAMEWORK_RESULTS=int(bool(w.get("results"))),
        FRAMEWORK_ENTITIES=w.get("entities", ""),
        FRAMEWORK_FEATURES=w.get("features", ""),
        SNAPSHOT_TRIGGER=int(bool(w.get("snapshot"))),
        SNAPSHOT_DELAY=w.get("snapshot_delay", ""),
        ZSET_OP=w.get("op", ""), ZSET_SETS=w.get("sets", ""),
        ZSET_MEMBERS=w.get("members", ""), ZSET_MEMBER_BYTES=w.get("member_bytes", ""),
        ZSET_WINDOW=w.get("window", ""), ZSET_FILL_ORDER=w.get("fill_order", ""),
    )
    return "\n".join(f"export {k}={shlex.quote(str(v))}" for k, v in out.items())


def memtier_args(name, side="main"):
    w = get(name)
    if w["driver"] != "memtier":
        raise SystemExit(f"{name} runs {w['driver']}, not memtier")
    split = "writer" in w
    a = [f"--key-maximum={w['keys']}"]
    if w.get("data"):
        a += [f"--data-size={w['data']}"]
    if w.get("prefix"):
        a += [f"--key-prefix={w['prefix']}"]
    if w.get("pipeline"):
        a.append(f"--pipeline={w['pipeline']}")
    pairs = None if split else w.get("pairs")
    mget = None if split else w.get("mget")
    command = w.get("command")
    if pairs:
        command = "MSET" + " __key__ __data__" * pairs
    elif mget:
        command = "MGET" + " __key__" * mget
    if command:
        # Arbitrary commands take only --command-key-pattern (and --key-zipf-exp if Z).
        cmd_pat = (w.get("pattern") or "R").split(":")[0]
        out = a + [f"--command={command}", f"--command-key-pattern={cmd_pat}"]
        if w.get("zipf"):
            out.append(f"--key-zipf-exp={w['zipf']}")
        return out + w.get("extra", [])
    a.append("--ratio=" + ((w["ratio"] if not split else "0:1") if side == "main" else "1:0"))
    if w.get("pattern"):
        a.append(f"--key-pattern={w['pattern']}")
    if w.get("zipf"):
        a.append(f"--key-zipf-exp={w['zipf']}")
    return a + w.get("extra", [])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        if "--suite" in sys.argv:
            names = SUITE
        elif "--read-only" in sys.argv:
            names = READ_ONLY
        elif "--zset" in sys.argv:
            names = ZSET
        elif "--snapshot" in sys.argv:
            names = SNAPSHOT
        elif "--frameworks" in sys.argv:
            names = FRAMEWORKS
        elif "--card-synthetic" in sys.argv:
            names = CARD_SYNTHETIC
        elif "--card" in sys.argv:
            names = CARD
        else:
            names = list(WORKLOADS)
        print(" ".join(names))
    elif cmd == "env":
        print(env(sys.argv[2]))
    elif cmd == "load":
        load = fixed_load(sys.argv[2], int(sys.argv[3]),
                          int(sys.argv[4]) if len(sys.argv) > 4 else 40)
        if load is None:
            raise SystemExit(f"{sys.argv[2]} has no fixed load")
        print(*load)
    elif cmd == "args":
        print("\n".join(memtier_args(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "main")))
    elif cmd == "commands":
        print(" ".join(required_commands(sys.argv[2])))
    elif cmd == "check-commands":
        check_commands(sys.argv[2], sys.argv[3])
    elif cmd == "spec":
        print(spec(sys.argv[2]))
    else:
        raise SystemExit(__doc__)

# DragonflyDB Development Skills

> Give this file to Claude (or any LLM) as context when building applications with DragonflyDB.
> It encodes architecture knowledge, hard-won operational lessons, and optimal patterns
> so the AI doesn't fall into common Redis-assumption traps.
>
> **Verified against Dragonfly v2.1** (tag `v2.1`, released 2026-11-04).

## 1. What Is DragonflyDB

DragonflyDB is a modern, multi-threaded, in-memory data store that is API-compatible with Redis and Memcached. It is NOT Redis. Do not reason about Dragonfly using Redis internals — they share an API surface, not an implementation.

**License:** starting with v2.1, Dragonfly is distributed under the **Dragonfly Source-Available License (DSAL)**, replacing BUSL-1.1. Check DSAL terms before using v2.1+ in production or embedding it in a product.

**Key architectural differences from Redis:**
- **Multi-threaded, shared-nothing architecture.** Each thread manages its own shard of the keyspace. There is NO single-threaded event loop. Never reference an "event loop" when discussing Dragonfly.
- **Dashtable** — a novel hash table design with ~30% better memory efficiency than Redis's dict.
- **Uses `io_uring`** for async I/O by default (`--force_epoll` switches to epoll) — iowait metrics are meaningless for Dragonfly workloads.
- **Fibers, not callbacks** — each thread uses fibers for non-blocking, async operations.
- **Built-in multi-key atomicity** without the performance penalty of Redis's single-threaded model.

## 2. Connection & Client Setup

DragonflyDB works with any standard Redis client library (redis-py, ioredis, Jedis, go-redis, etc.). No special client needed.

```python
# Python example
import redis
r = redis.Redis(host='localhost', port=6379, decode_responses=True)
r.set('key', 'value')
```

```typescript
// Node.js (ioredis)
import Redis from 'ioredis';
const redis = new Redis({ host: 'localhost', port: 6379 });
await redis.set('key', 'value');
```

### Connection Best Practices
- **Use connection pooling.** Dragonfly handles many concurrent connections efficiently, but pooling reduces connection overhead.
- **Prefer pipelining for bulk operations.** Dragonfly's multi-threaded engine processes pipelined commands in parallel across threads — you get much better throughput than sequential calls.
- **TLS is supported.** Start with `--tls --tls_cert_file=... --tls_key_file=...`.
- **Idle timeout (v2.1):** if `timeout` is set, it now also closes connections that connected but never sent a byte. Pools that pre-open idle connections should send a `PING` or keep `timeout` at 0.
- **Default listen address (v2.1):** without `--bind`, Dragonfly listens on `::` on dual-stack hosts, serving IPv4 and IPv6 on one listener. Set `--bind` explicitly in production.

## 3. Data Patterns & Best Practices

### Cache-Aside (Lazy Loading)
The most common pattern. Check cache first, fall back to DB on miss, populate cache on read.

```python
def get_user(user_id: str) -> dict:
    cached = r.get(f"user:{user_id}")
    if cached:
        return json.loads(cached)
    user = db.query_user(user_id)
    r.setex(f"user:{user_id}", 3600, json.dumps(user))  # 1h TTL
    return user
```

### Batch Operations — Use Pipelines
Dragonfly processes pipelined commands across multiple threads in parallel. This is where you get the biggest performance wins vs Redis.

```python
pipe = r.pipeline()
for key in keys:
    pipe.get(key)
results = pipe.execute()
```

For writes:

```python
pipe = r.pipeline()
for item in items:
    pipe.setex(f"item:{item['id']}", 3600, json.dumps(item))
pipe.execute()
```

### MULTI/EXEC Transactions
`MULTI`/`EXEC` is always atomic in Dragonfly. There is no atomicity-mode flag (`--multi_exec_mode` does not exist). The only related tuning flag is `--multi_exec_squash` (default `true`), which batches single-shard commands inside a transaction for speed.

```python
pipe = r.pipeline(transaction=True)  # MULTI/EXEC
pipe.decrby("inventory:item1", 1)
pipe.rpush("orders:user1", order_json)
pipe.execute()  # atomic
```

**Tip:** Minimize commands inside transactions. Dragonfly's multi-threaded design means long transactions block the relevant shards.

### Lua Scripting
Dragonfly supports Lua scripting with one important difference:

**⚠️ Dragonfly enforces strict key declaration.** All keys accessed by a Lua script MUST be declared in the `KEYS` array. A script that touches an undeclared key fails with an "undeclared key" error — **on every call, by default**. Dragonfly does not auto-heal unless you opt in. Your options:
- Declare the keys (best).
- Add `--!df flags=allow-undeclared-keys` as the script's first line.
- Allow specific scripts by SHA: `--lua_undeclared_keys_shas=<sha1>,<sha2>`.
- Allow all scripts: `--default_lua_flags=allow-undeclared-keys` (affects every script; prefer the narrower options).
- Opt into auto-correction: `--lua_allow_undeclared_auto_correct=true` flags a script SHA after its first undeclared-key failure so later calls succeed (the first call still fails).

```python
# Correct — all keys declared
script = """
local current = redis.call('GET', KEYS[1])
if current then
    redis.call('SET', KEYS[2], current)
end
return current
"""
r.eval(script, 2, 'source_key', 'dest_key')
```

```python
# Wrong — accessing a key not in KEYS array
# Fails every time unless one of the options above is used
script = """
local key = 'dynamic:' .. ARGV[1]
return redis.call('GET', key)  -- undeclared key!
"""
```

**Queue frameworks (BullMQ, Sidekiq, etc.):** their Lua scripts may access dynamic keys. Dragonfly ships a built-in allow-list for a few known script SHAs (some Sidekiq, Sentry, django-cacheops and Magento scripts). Anything else, including BullMQ, needs one of the options above.
- **Sidekiq (v2.1):** `--shard_sidekiq_queues` (opt-in) shards Sidekiq queues and their Sidekiq Pro super_fetch private queues by queue name, so a queue and its private queues share a shard.

**Runaway scripts (v2.1):** `--lua_max_stall_ms=<ms>` (default 0 = off) aborts a script that has not written yet once it blocks its thread for longer than that.

### Pub/Sub
Works identically to Redis. Dragonfly's multi-threaded design handles high fan-out more efficiently.

```python
# Publisher
r.publish('events', json.dumps({'type': 'order', 'id': '123'}))

# Subscriber
pubsub = r.pubsub()
pubsub.subscribe('events')
for message in pubsub.listen():
    if message['type'] == 'message':
        handle_event(json.loads(message['data']))
```

### Streams
Redis Streams API is fully supported. Use for event sourcing, task queues, and log aggregation.

```python
# Producer
r.xadd('mystream', {'sensor': 'temp', 'value': '22.5'})

# Consumer group
r.xgroup_create('mystream', 'mygroup', id='0', mkstream=True)
messages = r.xreadgroup('mygroup', 'consumer1', {'mystream': '>'}, count=10)
```

**v2.1:** the auto-ID forms `*` and `<ms>-*` are accepted only by `XADD`; other commands reject them as explicit IDs. Blocking `XREAD`/`XREADGROUP` across several streams now returns every stream that is ready.

## 4. Memory Management

### Key Concepts
- `--maxmemory` — the memory limit.
- **Eviction is NOT Redis-style.** Dragonfly has no `maxmemory-policy` / `--eviction_policy` and no LRU/LFU/random variants. There are two modes:
  - default: no eviction — writes fail with an OOM error at the limit (`INFO` reports `maxmemory_policy:noeviction`).
  - `--cache_mode=true`: Dragonfly evicts entries itself as it nears `maxmemory`, using its own cache-aware algorithm (`INFO` reports `maxmemory_policy:eviction`).
- **RSS vs used_memory:** Dragonfly's actual RSS can be significantly higher than `used_memory` due to allocator overhead, replication buffers, and snapshot serialization. Size your nodes for RSS, not used_memory.

### TTL Best Practices
- **Always set TTLs on cache data.** Use `SETEX`/`SET EX` or `EXPIRE`.
- **Understand the TTL equilibrium:** With high-churn workloads (lots of writes + TTLs), steady-state key count is a balance between incoming writes and TTL expiry. Operational events (replication, failover) can temporarily shift this equilibrium.
- **Use `PTTL`/`TTL` to inspect expiry** — useful for debugging unexpected evictions.
- **v2.1:** `INFO` `expired_keys` / `evicted_keys` are now cumulative across `FLUSHDB`/`FLUSHALL` and reset only by `CONFIG RESETSTAT`.

```python
# Set with TTL
r.setex('session:abc', 1800, session_data)  # 30 min

# Set TTL on existing key
r.expire('session:abc', 1800)
```

### Avoid Memory Pitfalls
- **Don't store huge values (>1MB) without tiered storage.** Large values block the thread during serialization.
- **Use hash encoding for objects** instead of serialized JSON strings when you need partial reads:

```python
# Better — allows partial read/write
r.hset('user:123', mapping={'name': 'Owen', 'role': 'eng', 'score': '42'})
name = r.hget('user:123', 'name')

# Worse for partial access — must deserialize entire blob
r.set('user:123', json.dumps({'name': 'Owen', 'role': 'eng', 'score': 42}))
```

### Inspecting Key Size & Type
- `DBSIZE` — total key count; `SCAN cursor TYPE <type>` — iterate keys of one type (never use `KEYS *` in production).
- `TYPE key` — data type. `STRLEN`/`LLEN`/`HLEN`/`SCARD`/`ZCARD`/`XLEN` — cheap element counts per type.
- `MEMORY USAGE key [WITHOUTKEY]` — estimated bytes for a key. **Gotcha:** the Redis `SAMPLES` argument is ignored — it always walks the full structure, so it's exact but can be slow on huge aggregates.
- `DEBUG OBJECT key` — encoding, `serializedlength`, `refcount`, etc.
- `DEBUG OBJHIST` — size histograms by type; in v2.1 it also covers JSON, streams and sketches, and reports the data size of tiered values.
- **⚠️ The `OBJECT` command (`ENCODING`/`FREQ`/`IDLETIME`/`REFCOUNT`) is not supported in Dragonfly** (unlike Redis). Use `DEBUG OBJECT` for encoding and `MEMORY USAGE` for size instead.

## 5. Tiered Storage (SSD Data Tiering)

Dragonfly can offload values to NVMe/SSD, reducing RAM usage by 2-5x while maintaining sub-millisecond latency.

**How it works:**
- String values ≥ `--tiered_min_value_size` (default 64 bytes) are candidates for offloading to SSD
- Keys, metadata, and small values stay in RAM
- Reads transparently fetch from SSD when needed
- Writes, deletes, and expires are managed in-memory

**Enable with:**

```bash
dragonfly --tiered_prefix /mnt/nvme/dragonfly --tiered_max_file_size 100G
```

**Requirements:** Linux kernel ≥ 5.19, `io_uring` enabled, fast SSD/NVMe.

**When to use:** Large datasets that exceed available RAM but have a working set that fits in memory. Ideal for caching layers with long-tail access patterns.

**v2.1:** the external allocator uses about half the RAM for page descriptors (~64MB per TB of disk instead of ~128MB), an opt-in background repack scan reduces disk fragmentation, and several tiering crash/leak bugs were fixed. Upgrade if you run tiering on v2.0.

## 6. Cluster Mode

### Emulated Cluster Mode (Single Node)
A single Dragonfly instance emulates a Redis Cluster — useful for migrating apps that use Redis Cluster clients without code changes.

```bash
dragonfly --cluster_mode=emulated
```

- Supports `CLUSTER SLOTS`, `CLUSTER NODES`, etc.
- No actual horizontal scaling — one node handles everything
- A single Dragonfly node can often replace a multi-node Redis Cluster

### Multi-Node Cluster Mode
For datasets that truly need horizontal scaling beyond one machine (`--cluster_mode=yes`).

- 16,384 slots, hash-tag compatible
- Nodes don't self-manage — configuration is external (DragonflyDB Cloud handles this automatically)
- Use hash tags `{tag}` to co-locate related keys on the same shard:

```python
r.set('{user:123}:profile', profile_data)
r.set('{user:123}:sessions', session_data)
# Both land on the same shard — safe for MULTI/EXEC
```

### Per-Slot Stats
`DFLYCLUSTER GETSLOTINFO SLOTS <slot>[-<slot2>]...` returns per-slot `key_count`, `total_reads`, `total_writes`, and `memory_bytes` — useful for spotting hot/oversized slots. Only valid when cluster mode (emulated or real) is enabled. In v2.1, stats cover all databases, slots the node doesn't own are left out of the reply, and collection uses bounded memory.

```python
r.execute_command('DFLYCLUSTER', 'GETSLOTINFO', 'SLOTS', '0-100')
```

### Slot Migration (Rebalancing)
To move a slot range to another node — e.g. to relieve a hot node found via `GETSLOTINFO`, or when adding/removing nodes — real (non-emulated) cluster mode moves data via `DFLYCLUSTER CONFIG`, not the standard Redis `MIGRATE` command:

1. Push `DFLYCLUSTER CONFIG` to source and target with a `migrations` field:

   ```json
   "migrations": [{"slot_ranges": [{"start": 1000, "end": 8000}], "node_id": "target_node_id", "ip": "localhost", "port": 30001}]
   ```

2. This drives an internal `DFLYMIGRATE` handshake (`INIT` → per-shard `FLOW` → data transfer → `ACK`) that streams data to the target while the source keeps serving traffic.
3. Poll `DFLYCLUSTER SLOT-MIGRATION-STATUS` until `FINISHED`.
4. Push a follow-up `DFLYCLUSTER CONFIG` with updated `slot_ranges` to finalize — **this permanently erases the migrated slots' data from the source**. In v2.1 this flush covers every database and runs as a throttled background sweep.

Multiple migrations can run concurrently, but only one at a time between any given pair of nodes. DragonflyDB Cloud automates this whole workflow.

## 7. Replication & High Availability

Dragonfly supports master-replica replication compatible with Redis replication protocol.

**Key differences from Redis replication:**
- Full sync is multi-threaded and faster
- Dragonfly does NOT replicate ACLs — configure ACLs on each node independently
- During full sync, the master's write throughput may temporarily drop (serialization overhead). v2.1 reduces this: writes to buckets the snapshot hasn't reached yet skip forced early serialization, also with a second replica and for EXPIRE-family commands.
- `WAIT` honors its timeout in v2.1 (and no longer crashes the master against a stalled replica).

**HA pattern:**
- 1 master + 1 replica per shard
- Automated failover via control plane (DragonflyDB Cloud) or manual `REPLICAOF NO ONE`
- Clients should use Sentinel-aware or Cluster-aware clients for automatic failover handling

## 8. Observability & Monitoring

### Prometheus Metrics
Dragonfly exposes metrics at `/metrics` with the `dragonfly_` prefix.

**Key metrics to monitor:**

| Metric | What it tells you |
|---|---|
| `dragonfly_memory_used_bytes` | Current memory usage |
| `dragonfly_memory_max_bytes` | Maxmemory limit |
| `dragonfly_used_memory_rss_bytes` | Actual RSS (what the OS sees) |
| `dragonfly_connected_clients` | Client connections (by `listener` label: `main` / `other`) |
| `dragonfly_commands_total` | Command throughput (by `cmd` label) |
| `dragonfly_commands_duration_seconds` | Command latency (by `cmd` label) |
| `dragonfly_db_keys` | Key count per DB |
| `dragonfly_expired_keys_total` | TTL expiry rate |
| `dragonfly_evicted_keys_total` | Evictions (only with `--cache_mode`) |
| `dragonfly_uptime_in_seconds` | Process uptime (drops = restarts) |
| `dragonfly_pipeline_latency_seconds` | Pipeline latency — **v2.1 adds a `type` label (`read` / `other`)**; update dashboards and alerts that sum it |
| `dragonfly_save_in_progress` | Snapshot running (new in v2.1) |
| `dragonfly_rdb_serialize_total` | Snapshot serializations (new in v2.1) |
| `dragonfly_replica_disconnects_total{reason}` | Replica disconnects by reason (new in v2.1) |
| `dragonfly_io_threads`, `dragonfly_max_connected_clients_per_thread` | Connection balance across I/O threads (new in v2.1) |

**⚠️ Metric naming gotcha:** It's `dragonfly_memory_used_bytes`, NOT `dragonfly_used_memory_bytes` — yet RSS is `dragonfly_used_memory_rss_bytes`. The naming is not always intuitive — check the `/metrics` endpoint directly when in doubt.

### INFO Command
Standard Redis `INFO` command works. Useful for quick debugging:

```bash
redis-cli INFO memory
redis-cli INFO stats
redis-cli INFO replication
```

### Tracing
Dragonfly has no built-in OpenTelemetry exporter. Use Prometheus metrics, `SLOWLOG`, `MONITOR`, `LATENCY` and `INFO` for diagnostics.

## 9. Configuration Flags

Key flags to know when deploying:

```bash
# Memory
--maxmemory=8G                    # Memory limit
--cache_mode=true                 # Evict near maxmemory (default false = noeviction)

# Performance
--proactor_threads=0              # 0 = auto-detect (num CPUs)
--pipeline_squash=1               # Squash when more than N commands are queued (default 1; 0 disables)
--multi_exec_squash=true          # Optimize multi/exec (default)

# Persistence
--dir=/data
--dbfilename=dump                 # Snapshot name (default "dump-{timestamp}")
--snapshot_cron="*/30 * * * *"    # Cron-style schedule. --save_schedule is removed: setting it makes Dragonfly exit at startup
--aof=false                       # EXPERIMENTAL in v2.1: per-shard append-only file in --dir, replayed at startup

# Cluster
--cluster_mode=emulated           # or 'yes' for real cluster

# Tiered storage
--tiered_prefix=/mnt/nvme/df
--tiered_max_file_size=100G

# Lists (v2.1)
--list_compress_policy=...        # New list compression policy (supports edge_depth). --list_compress_dict_threshold is deprecated

# Lua (v2.1)
--lua_max_stall_ms=0              # Abort non-writing scripts that stall their thread longer than this

# Network
--bind=0.0.0.0                    # Unset = '::' on dual-stack hosts (IPv4 + IPv6) since v2.1
--port=6379
--requirepass=yourpassword
```

## 10. Migration from Redis

### What works out of the box:
- Redis commands for (json, strings, hashes, lists, sets, sorted sets, streams, pub/sub, Lua scripting)
- RDB file import — put `dump.rdb` in `--dir` and start with `--dbfilename=dump`
- Redis Cluster clients (with `--cluster_mode=emulated`)
- Sentinel-compatible clients

### What to watch for:
- **Lua scripts accessing undeclared keys** — fail on every call by default (see Section 3 for the flags that allow them)
- **ACLs are NOT replicated** — configure on each node separately
- **Eviction** — Redis `maxmemory-policy` settings don't carry over; use `--cache_mode` (Section 4)
- **No `OBJECT` command** — use `DEBUG OBJECT` / `MEMORY USAGE`
- **Module commands** — Dragonfly has native implementations of some Redis modules (Search, JSON, Bloom) but not all. Check compatibility.
- **`io_uring` dependency** — Dragonfly requires modern Linux. Not available on macOS for production (use Docker).

### Migration approaches:
1. **RDB import** — stop Redis, copy `dump.rdb`, start Dragonfly with it
2. **Live replication** — point Dragonfly as a replica of Redis (`REPLICAOF redis-host 6379`), let it sync, then cut over
3. **Dual-write** — write to both during transition (application-level)

## 11. Common Anti-Patterns to Avoid

❌ **Don't use `KEYS *` in production.** Use `SCAN` instead — it's non-blocking and paginated.

❌ **Don't assume single-threaded behavior.** Dragonfly processes commands concurrently across threads. Race conditions that are impossible in Redis (due to its event loop) may need explicit handling with `WATCH`/`MULTI`/`EXEC` or Lua scripts in Dragonfly.

❌ **Don't ignore RSS vs used_memory.** Size your infrastructure for RSS, which can be 1.5-3x `used_memory` depending on workload and replication state.

❌ **Don't run backups during full sync.** If a node is replicating (initial full sync), triggering a backup snapshot simultaneously can cause OOM — both operations consume significant memory.

❌ **Don't store everything as serialized objects stuffed into strings.** Use Redis data structures (json, hashes, sorted sets, lists) — they're more memory-efficient and allow partial operations.

❌ **Don't set maxmemory equal to physical RAM.** Leave headroom for RSS overhead, OS buffers, replication, and snapshots. A good rule: `maxmemory` ≤ 70-80% of available RAM.

❌ **Don't rely on `CONFIG SET requirepass` to add a password (v2.1).** It now replaces existing passwords, matching Valkey.

❌ **Don't ship a hand-edited ACL file without testing it (v2.1).** A broken ACL file now fails closed instead of being partly applied. ACL enforcement is also stricter (key permissions on read-write and source/destination commands, `CLIENT`/`MEMORY` admin subcommands), and `ACL LOG` is newest first.

## 12. Dragonfly-Specific Features

### Native JSON Support

```python
from redis.commands.json.path import Path
r.json().set('doc:1', Path.root_path(), {'name': 'Owen', 'scores': [1, 2, 3]})
r.json().get('doc:1', Path('.name'))
```

### Native Search
Full-text search built in (no separate module needed):

```bash
FT.CREATE idx ON HASH PREFIX 1 doc: SCHEMA title TEXT SORTABLE body TEXT
FT.SEARCH idx "dragonfly performance"
```

**New in v2.1:**
- **Index aliases:** `FT.ALIASADD`, `FT.ALIASUPDATE`, `FT.ALIASDEL`. Search commands, `FT.ALTER` and `FT.DROPINDEX` accept an alias. Aliases persist in snapshots and replicate on full sync.
- **Several attributes per field:** a HASH field or JSON path can be indexed under several aliases (e.g. as both `TEXT` and `TAG`).
- **Punctuation inside words** in queries, e.g. `@email:*example.com*`.
- `FT.CREATE` stores `INDEXMISSING`, `INDEXEMPTY` and `UNF`. `FT.INFO` output matches the reference format, and `percent_indexed` reports real build progress.
- `SORTBY` ties are ordered deterministically. BM25 scores no longer depend on shard count, so scores from a v2.0 deployment may change after upgrading.

**⚠️ RESP3 gotcha (still present in v2.1):** redis-py (5.x+) can default new connections to RESP3 (`HELLO 3`). Under RESP3, Dragonfly's `FT.SEARCH`/`FT.AGGREGATE` still reply with a flat RESP2-style top-level array (only each document's fields come back as a map), not the RESP3 map reply redis-py's RESP3 search-result parser expects, so `.search()`/`.aggregate()` over a RESP3 connection raises `AttributeError: 'list' object has no attribute 'items'`. `FT.INFO` is also a flat array under RESP3. Fix: pass `protocol=2` when constructing the client (or in `connection_args`/`connection_kwargs` for `redis.asyncio.Redis.from_url`/`redisvl`).

### Hybrid Search (`FT.HYBRID`)

Fuses full-text relevance and vector similarity in one command — distinct from `FT.SEARCH`'s own KNN-in-query-string trick, and easy to confuse with it:

```bash
FT.HYBRID idx SEARCH "wireless keyboard" VSIM @embedding $vec COMBINE LINEAR 4 ALPHA 0.5 BETA 0.5 PARAMS 2 vec <blob>
```

Full clause order: `SEARCH <query> [SCORER ..] [YIELD_SCORE_AS ..] VSIM @field $param [KNN <n> [K ..] [EF_RUNTIME ..] [SHARD_K_RATIO ..] | RANGE <radius> [EPSILON <e>]] [FILTER <expr>] [YIELD_SCORE_AS ..] [COMBINE LINEAR|RRF <n> ..] [LOAD ..] [LIMIT <offset> <count>] [PARAMS ..]`.

**⚠️ `VSIM` clause gotcha:** `VSIM`'s argument is a bare field reference plus the bound parameter name, as two separate tokens — `VSIM @field $param`. It is *not* `FT.SEARCH`'s `(*)=>[KNN n @field $var]` bracket expression; passing that form raises `VSIM field must start with @`. The two commands have different clause grammars even though both do KNN vector search.

**⚠️ Reply-shape gotcha, deeper than the RESP3 one above:** `FT.HYBRID`'s reply shape tracks the *client's* resolved protocol, not just the Dragonfly build. Pinning `protocol=2` (the RESP3 fix above) makes `FT.SEARCH`/`FT.AGGREGATE` behave, but for `FT.HYBRID` specifically, different redis-py major versions have been observed defaulting to different protocols, which flips the reply between a flat alternating-key-value list (`["total_results", N, "results", [...], "warnings", [...], ...]`) and a native dict with the same keys. Parse defensively for both shapes rather than assuming one from a single test environment.

**`FILTER` / `RANGE` (changed since 1.39):** on Dragonfly 1.39.0 these were parsed but did not restrict candidates. In v2.1 both are applied: `RANGE <radius> [EPSILON <e>]` (or the counted form `RANGE <n> RADIUS <r> [EPSILON <e>]`) runs an HNSW range query, and `FILTER <expr>` pre-filters vector candidates. **`RANGE` and `FILTER` cannot be combined** — Dragonfly returns `VSIM RANGE cannot be combined with FILTER`. If you still filter client-side as a workaround, re-test before removing it.

### Bloom Filters

```bash
BF.ADD myfilter "element1"
BF.EXISTS myfilter "element1"  # returns 1
BF.EXISTS myfilter "element2"  # returns 0 (probably)
```

### Client-side Caching
`CLIENT TRACKING` is supported. v2.1 adds `CLIENT TRACKINGINFO` and now sends invalidations when tracked keys expire or are evicted.

## 13. Behavior Changes in v2.1 Worth Knowing

- License changed from BUSL-1.1 to DSAL.
- RESP IoLoopV2 is the default connection I/O loop.
- Valkey's hash field-expiry format is the default.
- `TIME` replies with bulk strings (some strict clients parsed integers).
- Huffman encoding for compact objects and flat JSON storage were removed; some JSON flags were retired. Remove retired flags from startup configs.
- WITH_AWS build branches were removed from snapshot storage; S3 uploads are paced to `snapshot_egress_limit_bytes` (new `--s3_upload_traffic_mark`).
- Credentials (`CONFIG SET` values, `ACL SETUSER` tokens, `HELLO AUTH`) are redacted from logs, `SLOWLOG`, `MONITOR` and error replies.
- Expired keys are hidden during `CLIENT PAUSE` and write pauses.

## 14. Quick Reference Links

- **Docs:** https://www.dragonflydb.io/docs
- **GitHub:** https://github.com/dragonflydb/dragonfly
- **v2.1 Release Notes:** https://github.com/dragonflydb/dragonfly/releases/tag/v2.1
- **Command Reference:** https://www.dragonflydb.io/docs/command-reference
- **Configuration Flags:** https://www.dragonflydb.io/docs/managing-dragonfly/flags
- **Cluster Mode:** https://www.dragonflydb.io/docs/managing-dragonfly/cluster-mode
- **Tiered Storage:** https://www.dragonflydb.io/docs/managing-dragonfly/flags (look for `tiered_` flags)
- **Architecture Deep Dive:** https://github.com/dragonflydb/dragonfly/blob/main/docs/df-share-nothing.md

//! Native Rust Feast Redis online store benchmark driver.
//!
//! Implements the exact Feast v3 Redis online store wire protocol (entity key v3 serialization,
//! MurmurHash3_x86_32 feature field hashes, protobuf `feast.types.Value` and
//! `google.protobuf.Timestamp` payloads, pipelined HMGET reads, and HMGET+HSET writes) so that
//! 64-feature online serving benchmarks measure datastore performance rather than Python protobuf
//! CPU limits. Reports both end-to-end Feast latency and pure datastore round-trip latency.

use prost::Message;
use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::io;
use std::path::Path;
use std::sync::atomic::{AtomicI64, AtomicU64, AtomicU8, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpStream;

const PROJECT: &str = "bench_feast";
const FEATURE_VIEW: &str = "user_features";
const JOIN_KEY: &str = "user_id";
const VALUE_TYPE_STRING: u32 = 2;
const VALUE_TYPE_INT64: u32 = 4;

const LINEAR_LIMIT: usize = 1000;
const SUB_BINS: usize = 900;
const MAX_DECADES: usize = 7;
const TOTAL_BUCKETS: usize = LINEAR_LIMIT + MAX_DECADES * SUB_BINS + 1;

const PHASE_INIT: u8 = 0;
const PHASE_WARMUP: u8 = 1;
const PHASE_MEASURE: u8 = 2;
const PHASE_STOP: u8 = 3;

#[derive(Clone, PartialEq, Message)]
struct FeastValue {
    #[prost(string, optional, tag = "2")]
    string_val: Option<String>,
    #[prost(int64, optional, tag = "4")]
    int64_val: Option<i64>,
    #[prost(double, optional, tag = "5")]
    double_val: Option<f64>,
}

#[derive(Clone, PartialEq, Message)]
struct ProtoTimestamp {
    #[prost(int64, tag = "1")]
    seconds: i64,
    #[prost(int32, tag = "2")]
    nanos: i32,
}

#[derive(Clone)]
struct Config {
    host: String,
    port: u16,
    mode: String,
    entities: usize,
    features: usize,
    threads: usize,
    batch_size: usize,
    clients_per_thread: usize,
    pipeline: usize,
    duration: u64,
    warmup: u64,
    payload_bytes: usize,
    prefill_only: bool,
    no_prefill: bool,
    json_out_file: String,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            host: "127.0.0.1".to_string(),
            port: 6379,
            mode: "reads".to_string(),
            entities: 750_000,
            features: 64,
            threads: 4,
            batch_size: 32,
            clients_per_thread: 4,
            pipeline: 1,
            duration: 30,
            warmup: 3,
            payload_bytes: 1536,
            prefill_only: false,
            no_prefill: false,
            json_out_file: String::new(),
        }
    }
}

fn parse_args() -> Result<Config, String> {
    let mut cfg = Config::default();
    let args: Vec<String> = env::args().skip(1).collect();
    let mut i = 0;
    while i < args.len() {
        let flag = args[i].as_str();
        let next_val = |idx: &mut usize| -> Result<String, String> {
            *idx += 1;
            args.get(*idx)
                .cloned()
                .ok_or_else(|| format!("missing value for {flag}"))
        };
        match flag {
            "--host" => cfg.host = next_val(&mut i)?,
            "--port" => {
                cfg.port = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "--mode" => cfg.mode = next_val(&mut i)?,
            "--api" => {
                let _ = next_val(&mut i)?;
            }
            "--entities" => {
                cfg.entities = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "--features" => {
                cfg.features = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "-t" | "--threads" => {
                cfg.threads = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "-c" | "--concurrency" => {
                cfg.batch_size = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "--clients-per-thread" => {
                cfg.clients_per_thread = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "--pipeline" => {
                cfg.pipeline = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "--duration" => {
                cfg.duration = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "--warmup" => {
                cfg.warmup = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "--payload-bytes" => {
                cfg.payload_bytes = next_val(&mut i)?
                    .parse()
                    .map_err(|e| format!("{flag}: {e}"))?
            }
            "--prefill-only" => cfg.prefill_only = true,
            "--no-prefill" => cfg.no_prefill = true,
            "--json-out-file" => cfg.json_out_file = next_val(&mut i)?,
            other => return Err(format!("unknown argument: {other}")),
        }
        i += 1;
    }
    if cfg.mode != "reads" && cfg.mode != "rw" {
        return Err(format!("invalid --mode {}", cfg.mode));
    }
    if cfg.pipeline != 1 {
        return Err("--pipeline must be 1 for Feast".to_string());
    }
    if cfg.prefill_only && cfg.no_prefill {
        return Err("cannot set both --prefill-only and --no-prefill".to_string());
    }
    if cfg.entities == 0 || cfg.features == 0 || cfg.threads == 0 || cfg.batch_size == 0 {
        return Err("--entities, --features, -t, and -c must be > 0".to_string());
    }
    if cfg.clients_per_thread == 0 {
        return Err("--clients-per-thread must be > 0".to_string());
    }
    Ok(cfg)
}

/// MurmurHash3_x86_32 with seed 0, returning the 4 little-endian bytes Feast uses as HSET fields.
fn feast_mmh3(key: &str) -> [u8; 4] {
    let data = key.as_bytes();
    let len = data.len();
    let nblocks = len / 4;
    let c1: u32 = 0xcc9e2d51;
    let c2: u32 = 0x1b873593;
    let mut h1: u32 = 0;

    for i in 0..nblocks {
        let mut k1 = u32::from_le_bytes([
            data[i * 4],
            data[i * 4 + 1],
            data[i * 4 + 2],
            data[i * 4 + 3],
        ]);
        k1 = k1.wrapping_mul(c1);
        k1 = k1.rotate_left(15);
        k1 = k1.wrapping_mul(c2);

        h1 ^= k1;
        h1 = h1.rotate_left(13);
        h1 = h1.wrapping_mul(5).wrapping_add(0xe6546b64);
    }

    let tail = &data[nblocks * 4..];
    let mut k1: u32 = 0;
    if tail.len() == 3 {
        k1 ^= (tail[2] as u32) << 16;
    }
    if tail.len() >= 2 {
        k1 ^= (tail[1] as u32) << 8;
    }
    if !tail.is_empty() {
        k1 ^= tail[0] as u32;
        k1 = k1.wrapping_mul(c1);
        k1 = k1.rotate_left(15);
        k1 = k1.wrapping_mul(c2);
        h1 ^= k1;
    }

    h1 ^= len as u32;
    h1 ^= h1 >> 16;
    h1 = h1.wrapping_mul(0x85ebca6b);
    h1 ^= h1 >> 13;
    h1 = h1.wrapping_mul(0xc2b2ae35);
    h1 ^= h1 >> 16;
    h1.to_le_bytes()
}

/// Feast v3 Redis entity key: serialize_entity_key(v3) || project.encode("utf-8").
fn feast_redis_key(entity_id: i64, out: &mut Vec<u8>) {
    out.clear();
    out.extend_from_slice(&1u32.to_le_bytes());
    out.extend_from_slice(&VALUE_TYPE_STRING.to_le_bytes());
    out.extend_from_slice(&(JOIN_KEY.len() as u32).to_le_bytes());
    out.extend_from_slice(JOIN_KEY.as_bytes());
    out.extend_from_slice(&VALUE_TYPE_INT64.to_le_bytes());
    out.extend_from_slice(&8u32.to_le_bytes());
    out.extend_from_slice(&entity_id.to_le_bytes());
    out.extend_from_slice(PROJECT.as_bytes());
}

fn feature_field_keys(num_features: usize) -> Vec<Vec<u8>> {
    let mut keys = Vec::with_capacity(num_features + 1);
    for i in 0..num_features {
        keys.push(feast_mmh3(&format!("{FEATURE_VIEW}:f{i}")).to_vec());
    }
    keys.push(format!("_ts:{FEATURE_VIEW}").into_bytes());
    keys
}

struct XorShift64(u64);

impl XorShift64 {
    fn new(seed: u64) -> Self {
        Self(if seed == 0 { 0x9e3779b97f4a7c15 } else { seed })
    }

    #[inline]
    fn next_u64(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        self.0 = x;
        x
    }

    #[inline]
    fn randrange(&mut self, upper: usize) -> usize {
        (self.next_u64() as usize) % upper
    }
}

struct LatencyHistogram {
    buckets: Vec<u64>,
    count: u64,
    sum_ms: f64,
    max_ms: f64,
}

impl LatencyHistogram {
    fn new() -> Self {
        Self {
            buckets: vec![0; TOTAL_BUCKETS],
            count: 0,
            sum_ms: 0.0,
            max_ms: 0.0,
        }
    }

    fn val_to_bucket(us: f64) -> usize {
        if us <= 0.0 {
            return 0;
        }
        if us < LINEAR_LIMIT as f64 {
            return us as usize;
        }
        let mut scaled = us;
        let mut decade = 0usize;
        while scaled >= 1000.0 && decade < MAX_DECADES {
            scaled /= 10.0;
            decade += 1;
        }
        if decade > MAX_DECADES || (decade == MAX_DECADES && scaled >= 1000.0) {
            return TOTAL_BUCKETS - 1;
        }
        let idx = (scaled as isize - 100).clamp(0, (SUB_BINS - 1) as isize) as usize;
        LINEAR_LIMIT + (decade - 1) * SUB_BINS + idx
    }

    fn bucket_upper_us(bucket: usize) -> f64 {
        if bucket < LINEAR_LIMIT {
            return (bucket + 1) as f64;
        }
        if bucket >= TOTAL_BUCKETS - 1 {
            return 10f64.powi((MAX_DECADES + 3) as i32);
        }
        let offset = bucket - LINEAR_LIMIT;
        let decade = (offset / SUB_BINS) + 1;
        let sub = (offset % SUB_BINS) + 100;
        (sub + 1) as f64 * 10f64.powi(decade as i32)
    }

    fn record_ms(&mut self, ms: f64) {
        let val = if ms > 0.0 { ms } else { 0.0 };
        let b = Self::val_to_bucket(val * 1000.0);
        self.buckets[b] += 1;
        self.count += 1;
        self.sum_ms += val;
        if val > self.max_ms {
            self.max_ms = val;
        }
    }

    fn merge(&mut self, other: &LatencyHistogram) {
        for (dst, &src) in self.buckets.iter_mut().zip(other.buckets.iter()) {
            *dst += src;
        }
        self.count += other.count;
        self.sum_ms += other.sum_ms;
        if other.max_ms > self.max_ms {
            self.max_ms = other.max_ms;
        }
    }

    fn percentile_ms(&self, q: f64) -> f64 {
        if self.count == 0 {
            return 0.0;
        }
        let target = (self.count as f64 * q).ceil() as u64;
        let mut seen = 0u64;
        for (i, &v) in self.buckets.iter().enumerate() {
            seen += v;
            if seen >= target {
                return self.max_ms.min(Self::bucket_upper_us(i) / 1000.0);
            }
        }
        self.max_ms
    }

    fn summary_json(&self) -> String {
        let avg = if self.count > 0 {
            self.sum_ms / self.count as f64
        } else {
            0.0
        };
        format!(
            "{{\"count\": {}, \"avg\": {:.6}, \"p50\": {:.6}, \"p99\": {:.6}, \
             \"p999\": {:.6}, \"max\": {:.6}}}",
            self.count,
            avg,
            self.percentile_ms(0.5),
            self.percentile_ms(0.99),
            self.percentile_ms(0.999),
            self.max_ms
        )
    }
}

#[derive(Default)]
struct SecondBucket {
    count: u64,
    max_ms: f64,
}

struct WorkerMetrics {
    read_hist: LatencyHistogram,
    ds_hist: LatencyHistogram,
    write_hist: LatencyHistogram,
    per_second: BTreeMap<u64, SecondBucket>,
    read_count: u64,
    write_count: u64,
    errors: u64,
}

impl WorkerMetrics {
    fn new() -> Self {
        Self {
            read_hist: LatencyHistogram::new(),
            ds_hist: LatencyHistogram::new(),
            write_hist: LatencyHistogram::new(),
            per_second: BTreeMap::new(),
            read_count: 0,
            write_count: 0,
            errors: 0,
        }
    }
}

struct RespConn {
    reader: BufReader<tokio::net::tcp::OwnedReadHalf>,
    writer: tokio::net::tcp::OwnedWriteHalf,
    line_buf: Vec<u8>,
}

impl RespConn {
    async fn connect(host: &str, port: u16) -> io::Result<Self> {
        let stream = TcpStream::connect((host, port)).await?;
        stream.set_nodelay(true)?;
        let (read_half, write_half) = stream.into_split();
        Ok(Self {
            reader: BufReader::with_capacity(256 * 1024, read_half),
            writer: write_half,
            line_buf: Vec::with_capacity(256),
        })
    }

    async fn write_all(&mut self, buf: &[u8]) -> io::Result<()> {
        self.writer.write_all(buf).await?;
        Ok(())
    }

    async fn read_line(&mut self) -> io::Result<&[u8]> {
        self.line_buf.clear();
        let n = self.reader.read_until(b'\n', &mut self.line_buf).await?;
        if n < 2 || self.line_buf[n - 2] != b'\r' {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "malformed RESP line",
            ));
        }
        Ok(&self.line_buf[..n - 2])
    }

    async fn read_int(&mut self) -> io::Result<i64> {
        let line = self.read_line().await?;
        if line.is_empty() || line[0] != b':' {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!(
                    "expected integer reply, got {:?}",
                    String::from_utf8_lossy(line)
                ),
            ));
        }
        std::str::from_utf8(&line[1..])
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?
            .parse::<i64>()
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))
    }

    /// Reads one RESP array of bulk strings into `out_items` (reusing buffers).
    async fn read_bulk_array(&mut self, out_items: &mut Vec<Option<Vec<u8>>>) -> io::Result<()> {
        let line = self.read_line().await?;
        if line.is_empty() || line[0] != b'*' {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!(
                    "expected array reply, got {:?}",
                    String::from_utf8_lossy(line)
                ),
            ));
        }
        let count: isize = std::str::from_utf8(&line[1..])
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?
            .parse()
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        if count < 0 {
            out_items.clear();
            return Ok(());
        }
        let count = count as usize;
        if out_items.len() < count {
            out_items.resize_with(count, || None);
        } else {
            out_items.truncate(count);
        }
        let mut crlf = [0u8; 2];
        for slot in out_items.iter_mut() {
            let hdr = self.read_line().await?;
            if hdr.is_empty() || hdr[0] != b'$' {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!(
                        "expected bulk reply, got {:?}",
                        String::from_utf8_lossy(hdr)
                    ),
                ));
            }
            let len: isize = std::str::from_utf8(&hdr[1..])
                .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?
                .parse()
                .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
            if len < 0 {
                *slot = None;
                continue;
            }
            let len = len as usize;
            let buf = slot.get_or_insert_with(|| Vec::with_capacity(len));
            buf.resize(len, 0);
            self.reader.read_exact(buf).await?;
            self.reader.read_exact(&mut crlf).await?;
        }
        Ok(())
    }
}

#[inline]
fn append_bulk(dst: &mut Vec<u8>, bytes: &[u8]) {
    dst.push(b'$');
    let mut tmp = [0u8; 20];
    let s = format_usize(bytes.len(), &mut tmp);
    dst.extend_from_slice(s);
    dst.extend_from_slice(b"\r\n");
    dst.extend_from_slice(bytes);
    dst.extend_from_slice(b"\r\n");
}

#[inline]
fn append_array_hdr(dst: &mut Vec<u8>, count: usize) {
    dst.push(b'*');
    let mut tmp = [0u8; 20];
    let s = format_usize(count, &mut tmp);
    dst.extend_from_slice(s);
    dst.extend_from_slice(b"\r\n");
}

#[inline]
fn format_usize(mut n: usize, buf: &mut [u8; 20]) -> &[u8] {
    if n == 0 {
        buf[19] = b'0';
        return &buf[19..];
    }
    let mut i = 20;
    while n > 0 {
        i -= 1;
        buf[i] = b'0' + (n % 10) as u8;
        n /= 10;
    }
    &buf[i..]
}

fn append_hmget(dst: &mut Vec<u8>, redis_key: &[u8], fields: &[Vec<u8>]) {
    append_array_hdr(dst, 2 + fields.len());
    append_bulk(dst, b"HMGET");
    append_bulk(dst, redis_key);
    for f in fields {
        append_bulk(dst, f);
    }
}

fn append_hset_entity(
    dst: &mut Vec<u8>,
    redis_key: &[u8],
    field_keys: &[Vec<u8>],
    entity_id: i64,
    num_features: usize,
    str_val_proto: &[u8],
    ts_proto: &[u8],
    proto_scratch: &mut Vec<u8>,
) {
    append_array_hdr(dst, 2 + (num_features + 1) * 2);
    append_bulk(dst, b"HSET");
    append_bulk(dst, redis_key);
    append_bulk(dst, &field_keys[num_features]);
    append_bulk(dst, ts_proto);
    for i in 0..num_features {
        append_bulk(dst, &field_keys[i]);
        match i % 3 {
            0 => {
                proto_scratch.clear();
                let v = FeastValue {
                    string_val: None,
                    int64_val: None,
                    double_val: Some((entity_id + i as i64) as f64 * 0.5),
                };
                v.encode(proto_scratch).expect("encode double FeastValue");
                append_bulk(dst, proto_scratch);
            }
            1 => {
                proto_scratch.clear();
                let v = FeastValue {
                    string_val: None,
                    int64_val: Some(entity_id + i as i64),
                    double_val: None,
                };
                v.encode(proto_scratch).expect("encode int64 FeastValue");
                append_bulk(dst, proto_scratch);
            }
            _ => {
                append_bulk(dst, str_val_proto);
            }
        }
    }
}

fn make_string_value_proto(payload_bytes: usize, num_features: usize) -> Vec<u8> {
    let num_str = (num_features / 3).max(1);
    let str_len = (payload_bytes / num_str).max(8);
    let v = FeastValue {
        string_val: Some("v".repeat(str_len)),
        int64_val: None,
        double_val: None,
    };
    let mut out = Vec::with_capacity(str_len + 8);
    v.encode(&mut out).expect("encode string FeastValue");
    out
}

fn current_epoch_seconds() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as i64
}

async fn run_prefill(cfg: &Config, field_keys: Arc<Vec<Vec<u8>>>) -> Result<(), String> {
    let t0 = Instant::now();
    let workers = cfg.threads.clamp(1, 32);
    let base = cfg.entities / workers;
    let rem = cfg.entities % workers;
    let str_proto = Arc::new(make_string_value_proto(cfg.payload_bytes, cfg.features));
    let written = Arc::new(AtomicU64::new(0));
    let errors = Arc::new(AtomicU64::new(0));

    let mut handles = Vec::with_capacity(workers);
    let mut cursor = 0usize;
    for idx in 0..workers {
        let count = base + usize::from(idx < rem);
        if count == 0 {
            continue;
        }
        let start = cursor;
        cursor += count;
        let cfg = cfg.clone();
        let field_keys = Arc::clone(&field_keys);
        let str_proto = Arc::clone(&str_proto);
        let written = Arc::clone(&written);
        let errors = Arc::clone(&errors);
        handles.push(tokio::spawn(async move {
            let mut conn = match RespConn::connect(&cfg.host, cfg.port).await {
                Ok(c) => c,
                Err(e) => {
                    eprintln!("feast prefill worker {idx} connect error: {e}");
                    errors.fetch_add(1, Ordering::Relaxed);
                    return;
                }
            };
            let ts = ProtoTimestamp {
                seconds: current_epoch_seconds(),
                nanos: 0,
            };
            let mut ts_proto = Vec::new();
            ts.encode(&mut ts_proto).expect("encode timestamp");
            let mut key_buf = Vec::with_capacity(64);
            let mut proto_scratch = Vec::with_capacity(32);
            let mut req_buf = Vec::with_capacity(512 * 1024);
            let chunk = 128usize;
            let mut id = start;
            let end = start + count;
            while id < end {
                let sz = chunk.min(end - id);
                req_buf.clear();
                for offset in 0..sz {
                    feast_redis_key((id + offset) as i64, &mut key_buf);
                    append_hset_entity(
                        &mut req_buf,
                        &key_buf,
                        &field_keys,
                        (id + offset) as i64,
                        cfg.features,
                        &str_proto,
                        &ts_proto,
                        &mut proto_scratch,
                    );
                }
                if let Err(e) = conn.write_all(&req_buf).await {
                    eprintln!("feast prefill worker {idx} write error: {e}");
                    errors.fetch_add(1, Ordering::Relaxed);
                    return;
                }
                for _ in 0..sz {
                    if let Err(e) = conn.read_int().await {
                        eprintln!("feast prefill worker {idx} read error: {e}");
                        errors.fetch_add(1, Ordering::Relaxed);
                        return;
                    }
                }
                written.fetch_add(sz as u64, Ordering::Relaxed);
                id += sz;
            }
        }));
    }
    for h in handles {
        let _ = h.await;
    }
    let sec = t0.elapsed().as_secs_f64().max(0.001);
    let w = written.load(Ordering::Relaxed);
    let e = errors.load(Ordering::Relaxed);
    let ok = e == 0 && w as usize == cfg.entities;
    println!(
        "{{\"status\": \"{}\", \"prefilled_entities\": {}, \"target_entities\": {}, \
         \"features_per_entity\": {}, \"elapsed_seconds\": {:.3}, \"entities_per_sec\": {}, \
         \"errors\": {}}}",
        if ok { "PREFILL_COMPLETE" } else { "FAILED" },
        w,
        cfg.entities,
        cfg.features,
        sec,
        (w as f64 / sec).round() as u64,
        e
    );
    if ok {
        Ok(())
    } else {
        Err(format!("prefill failed: written={w}, errors={e}"))
    }
}

async fn reader_task(
    cfg: Config,
    idx: usize,
    field_keys: Arc<Vec<Vec<u8>>>,
    phase: Arc<AtomicU8>,
    origin: Instant,
    measure_start_ns: Arc<AtomicI64>,
    ready_count: Arc<AtomicU64>,
    sink: Arc<Mutex<Vec<WorkerMetrics>>>,
) {
    let mut metrics = WorkerMetrics::new();
    let mut conn = match RespConn::connect(&cfg.host, cfg.port).await {
        Ok(c) => c,
        Err(e) => {
            eprintln!("feast reader {idx} connect error: {e}");
            metrics.errors += 1;
            sink.lock().unwrap().push(metrics);
            return;
        }
    };
    ready_count.fetch_add(1, Ordering::Release);
    while phase.load(Ordering::Acquire) == PHASE_INIT {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }

    let mut rng = XorShift64::new(10_007u64.wrapping_add((idx as u64).wrapping_mul(7919)));
    let mut key_buf = Vec::with_capacity(64);
    let mut req_buf = Vec::with_capacity(cfg.batch_size * (cfg.features * 16 + 128));
    let mut reply_batch: Vec<Vec<Option<Vec<u8>>>> = (0..cfg.batch_size)
        .map(|_| Vec::with_capacity(cfg.features + 1))
        .collect();
    let mut entity_ids = vec![0usize; cfg.batch_size];

    loop {
        let cur_phase = phase.load(Ordering::Relaxed);
        if cur_phase == PHASE_STOP {
            break;
        }
        for slot in entity_ids.iter_mut() {
            *slot = rng.randrange(cfg.entities);
        }

        let t_total = Instant::now();
        req_buf.clear();
        for &eid in &entity_ids {
            feast_redis_key(eid as i64, &mut key_buf);
            append_hmget(&mut req_buf, &key_buf, &field_keys);
        }

        let t_ds = Instant::now();
        let io_res: io::Result<()> = async {
            conn.write_all(&req_buf).await?;
            for item_vec in reply_batch.iter_mut() {
                conn.read_bulk_array(item_vec).await?;
            }
            Ok(())
        }
        .await;
        let ds_ms = t_ds.elapsed().as_secs_f64() * 1e3;

        if let Err(e) = io_res {
            if phase.load(Ordering::Relaxed) != PHASE_STOP {
                metrics.errors += 1;
                eprintln!("feast reader {idx} io error: {e}");
            }
            break;
        }

        // Decode every returned Feast Value protobuf and Timestamp protobuf, matching
        // RedisOnlineStore._convert_redis_values_to_protobuf().
        let mut decoded_ok = true;
        let mut checksum: u64 = 0;
        for item_vec in &reply_batch {
            if item_vec.len() != cfg.features + 1 {
                decoded_ok = false;
                break;
            }
            for (fi, raw_opt) in item_vec.iter().enumerate() {
                if let Some(raw) = raw_opt {
                    if fi == cfg.features {
                        match ProtoTimestamp::decode(raw.as_slice()) {
                            Ok(ts) => checksum = checksum.wrapping_add(ts.seconds as u64),
                            Err(_) => {
                                decoded_ok = false;
                                break;
                            }
                        }
                    } else {
                        match FeastValue::decode(raw.as_slice()) {
                            Ok(val) => {
                                if let Some(iv) = val.int64_val {
                                    checksum = checksum.wrapping_add(iv as u64);
                                } else if let Some(dv) = val.double_val {
                                    checksum = checksum.wrapping_add(dv.to_bits());
                                } else if let Some(sv) = val.string_val {
                                    checksum = checksum.wrapping_add(sv.len() as u64);
                                }
                            }
                            Err(_) => {
                                decoded_ok = false;
                                break;
                            }
                        }
                    }
                }
            }
            if !decoded_ok {
                break;
            }
        }
        std::hint::black_box(checksum);
        let total_ms = t_total.elapsed().as_secs_f64() * 1e3;

        if !decoded_ok {
            if phase.load(Ordering::Relaxed) != PHASE_STOP {
                metrics.errors += 1;
                eprintln!("feast reader {idx} protobuf decode error");
            }
            continue;
        }

        if phase.load(Ordering::Relaxed) == PHASE_MEASURE {
            metrics.read_hist.record_ms(total_ms);
            metrics.ds_hist.record_ms(ds_ms);
            metrics.read_count += 1;
            let now_ns = origin.elapsed().as_nanos() as i64;
            let start_ns = measure_start_ns.load(Ordering::Relaxed);
            let sec = ((now_ns - start_ns).max(0) / 1_000_000_000) as u64;
            let b = metrics.per_second.entry(sec).or_default();
            b.count += 1;
            if total_ms > b.max_ms {
                b.max_ms = total_ms;
            }
        }
    }
    sink.lock().unwrap().push(metrics);
}

async fn writer_task(
    cfg: Config,
    idx: usize,
    field_keys: Arc<Vec<Vec<u8>>>,
    str_proto: Arc<Vec<u8>>,
    phase: Arc<AtomicU8>,
    ready_count: Arc<AtomicU64>,
    sink: Arc<Mutex<Vec<WorkerMetrics>>>,
) {
    let mut metrics = WorkerMetrics::new();
    let mut conn = match RespConn::connect(&cfg.host, cfg.port).await {
        Ok(c) => c,
        Err(e) => {
            eprintln!("feast writer {idx} connect error: {e}");
            metrics.errors += 1;
            sink.lock().unwrap().push(metrics);
            return;
        }
    };
    ready_count.fetch_add(1, Ordering::Release);
    while phase.load(Ordering::Acquire) == PHASE_INIT {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }

    let mut rng = XorShift64::new(20_011u64.wrapping_add((idx as u64).wrapping_mul(6151)));
    let ts_only = vec![field_keys[cfg.features].clone()];
    let mut key_buf = Vec::with_capacity(64);
    let mut proto_scratch = Vec::with_capacity(32);
    let mut req_buf = Vec::with_capacity(cfg.batch_size * (cfg.features * 32 + 128));
    let mut ts_replies: Vec<Vec<Option<Vec<u8>>>> =
        (0..cfg.batch_size).map(|_| Vec::with_capacity(1)).collect();
    let mut entity_ids = vec![0usize; cfg.batch_size];
    let mut ts_proto = Vec::with_capacity(16);

    loop {
        if phase.load(Ordering::Relaxed) == PHASE_STOP {
            break;
        }
        for slot in entity_ids.iter_mut() {
            *slot = rng.randrange(cfg.entities);
        }
        let t0 = Instant::now();

        // Step 1: pipelined HMGET _ts:<fv> (matching online_write_batch).
        req_buf.clear();
        for &eid in &entity_ids {
            feast_redis_key(eid as i64, &mut key_buf);
            append_hmget(&mut req_buf, &key_buf, &ts_only);
        }
        let step1: io::Result<()> = async {
            conn.write_all(&req_buf).await?;
            for item_vec in ts_replies.iter_mut() {
                conn.read_bulk_array(item_vec).await?;
            }
            Ok(())
        }
        .await;
        if let Err(e) = step1 {
            if phase.load(Ordering::Relaxed) != PHASE_STOP {
                metrics.errors += 1;
                eprintln!("feast writer {idx} ts check error: {e}");
            }
            break;
        }

        // Step 2: pipelined HSET for all entities in batch.
        let now_sec = current_epoch_seconds() + 1;
        ts_proto.clear();
        ProtoTimestamp {
            seconds: now_sec,
            nanos: 0,
        }
        .encode(&mut ts_proto)
        .expect("encode timestamp");
        req_buf.clear();
        for (slot_idx, &eid) in entity_ids.iter().enumerate() {
            if let Some(Some(raw)) = ts_replies[slot_idx].first() {
                let _ = ProtoTimestamp::decode(raw.as_slice());
            }
            feast_redis_key(eid as i64, &mut key_buf);
            append_hset_entity(
                &mut req_buf,
                &key_buf,
                &field_keys,
                eid as i64,
                cfg.features,
                &str_proto,
                &ts_proto,
                &mut proto_scratch,
            );
        }
        let step2: io::Result<()> = async {
            conn.write_all(&req_buf).await?;
            for _ in 0..entity_ids.len() {
                conn.read_int().await?;
            }
            Ok(())
        }
        .await;
        if let Err(e) = step2 {
            if phase.load(Ordering::Relaxed) != PHASE_STOP {
                metrics.errors += 1;
                eprintln!("feast writer {idx} hset error: {e}");
            }
            break;
        }
        let dt_ms = t0.elapsed().as_secs_f64() * 1e3;
        if phase.load(Ordering::Relaxed) == PHASE_MEASURE {
            metrics.write_hist.record_ms(dt_ms);
            metrics.write_count += 1;
        }
    }
    sink.lock().unwrap().push(metrics);
}

fn run_main() -> Result<(), String> {
    let cfg = parse_args()?;
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(cfg.threads)
        .enable_all()
        .build()
        .map_err(|e| format!("tokio runtime: {e}"))?;

    rt.block_on(async move {
        let field_keys = Arc::new(feature_field_keys(cfg.features));
        if cfg.prefill_only {
            return run_prefill(&cfg, field_keys).await;
        }
        if !cfg.no_prefill {
            run_prefill(&cfg, Arc::clone(&field_keys)).await?;
        }

        let total_sessions = cfg.threads * cfg.clients_per_thread;
        let (readers, writers) = if cfg.mode == "rw" {
            let w = (total_sessions / 4).max(1);
            let r = (total_sessions - w).max(1);
            (r, w)
        } else {
            (total_sessions, 0)
        };

        let phase = Arc::new(AtomicU8::new(PHASE_INIT));
        let origin = Instant::now();
        let measure_start_ns = Arc::new(AtomicI64::new(0));
        let ready_count = Arc::new(AtomicU64::new(0));
        let sink = Arc::new(Mutex::new(Vec::with_capacity(readers + writers)));
        let str_proto = Arc::new(make_string_value_proto(cfg.payload_bytes, cfg.features));

        let mut handles = Vec::with_capacity(readers + writers);
        for idx in 0..readers {
            handles.push(tokio::spawn(reader_task(
                cfg.clone(),
                idx,
                Arc::clone(&field_keys),
                Arc::clone(&phase),
                origin,
                Arc::clone(&measure_start_ns),
                Arc::clone(&ready_count),
                Arc::clone(&sink),
            )));
        }
        for idx in 0..writers {
            handles.push(tokio::spawn(writer_task(
                cfg.clone(),
                idx,
                Arc::clone(&field_keys),
                Arc::clone(&str_proto),
                Arc::clone(&phase),
                Arc::clone(&ready_count),
                Arc::clone(&sink),
            )));
        }

        let expected_ready = (readers + writers) as u64;
        let deadline = Instant::now() + Duration::from_secs(30);
        while ready_count.load(Ordering::Acquire) < expected_ready {
            if Instant::now() > deadline {
                phase.store(PHASE_STOP, Ordering::Release);
                return Err("timed out waiting for Feast Rust tasks to connect".to_string());
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }

        phase.store(PHASE_WARMUP, Ordering::Release);
        if cfg.warmup > 0 {
            tokio::time::sleep(Duration::from_secs(cfg.warmup)).await;
        }
        let start_ns = origin.elapsed().as_nanos() as i64;
        measure_start_ns.store(start_ns, Ordering::Release);
        phase.store(PHASE_MEASURE, Ordering::Release);
        let t_measure = Instant::now();
        tokio::time::sleep(Duration::from_secs(cfg.duration)).await;
        let elapsed_sec = t_measure.elapsed().as_secs_f64().max(0.001);
        phase.store(PHASE_STOP, Ordering::Release);

        for h in handles {
            let _ = h.await;
        }

        let mut read_hist = LatencyHistogram::new();
        let mut ds_hist = LatencyHistogram::new();
        let mut write_hist = LatencyHistogram::new();
        let mut time_series: BTreeMap<u64, SecondBucket> = BTreeMap::new();
        let mut read_count = 0u64;
        let mut write_count = 0u64;
        let mut errors = 0u64;

        for m in sink.lock().unwrap().iter() {
            read_count += m.read_count;
            write_count += m.write_count;
            errors += m.errors;
            read_hist.merge(&m.read_hist);
            ds_hist.merge(&m.ds_hist);
            write_hist.merge(&m.write_hist);
            for (&sec, sb) in &m.per_second {
                let dst = time_series.entry(sec).or_default();
                dst.count += sb.count;
                if sb.max_ms > dst.max_ms {
                    dst.max_ms = sb.max_ms;
                }
            }
        }
        if cfg.mode == "rw" && write_count == 0 {
            errors += 1;
            eprintln!("Feast rw mode recorded zero completed write batches");
        }

        let dur = cfg.duration as f64;
        let ops_per_sec = read_count as f64 / dur;
        let entities_per_sec = (read_count * cfg.batch_size as u64) as f64 / dur;
        let write_ops = write_count as f64 / dur;
        let ts_entries: Vec<String> = time_series
            .iter()
            .map(|(sec, sb)| {
                format!(
                    "\"{sec}\": {{\"Count\": {}, \"Max Latency\": {:.6}}}",
                    sb.count, sb.max_ms
                )
            })
            .collect();
        let avg = if read_hist.count > 0 {
            read_hist.sum_ms / read_hist.count as f64
        } else {
            0.0
        };
        let p50 = read_hist.percentile_ms(0.5);
        let p99 = read_hist.percentile_ms(0.99);
        let p999 = read_hist.percentile_ms(0.999);
        let ds_p99 = ds_hist.percentile_ms(0.99);

        let report_json = format!(
            "{{\n  \"configuration\": {{\n    \"threads\": {},\n    \"clients\": {},\n    \
             \"pipeline\": 1,\n    \"test_time\": {},\n    \"key_maximum\": {},\n    \
             \"mode\": \"{}\",\n    \"entities\": {},\n    \"features_per_entity\": {},\n    \
             \"clients_per_thread\": {}\n  }},\n  \"ALL STATS\": {{\n    \"Totals\": {{\n      \
             \"Count\": {},\n      \"Ops/sec\": {:.6},\n      \"Average Latency\": {:.6},\n      \
             \"Percentile Latencies\": {{\n        \"p50.00\": {:.6},\n        \
             \"p99.00\": {:.6},\n        \"p99.90\": {:.6}\n      }},\n      \
             \"Max Latency\": {:.6},\n      \"Time-Serie\": {{{}}}\n    }}\n  }},\n  \
             \"framework_stats\": {{\n    \"framework\": \"feast\",\n    \
             \"client_impl\": \"rust\",\n    \"feast_wire_version\": \"v3\",\n    \
             \"mode\": \"{}\",\n    \"entities\": {},\n    \"features_per_entity\": {},\n    \
             \"batch_size\": {},\n    \"readers\": {},\n    \"writers\": {},\n    \
             \"worker_threads\": {},\n    \"clients_per_thread\": {},\n    \
             \"elapsed_seconds\": {:.3},\n    \"read_batches\": {},\n    \
             \"read_batches_per_sec\": {:.6},\n    \"read_entities_per_sec\": {:.6},\n    \
             \"write_batches\": {},\n    \"write_batches_per_sec\": {:.6},\n    \
             \"errors\": {},\n    \"read_latency_ms\": {},\n    \
             \"datastore_latency_ms\": {},\n    \"write_latency_ms\": {}\n  }}\n}}\n",
            cfg.threads,
            cfg.batch_size,
            cfg.duration,
            cfg.entities - 1,
            cfg.mode,
            cfg.entities,
            cfg.features,
            cfg.clients_per_thread,
            read_count,
            ops_per_sec,
            avg,
            p50,
            p99,
            p999,
            read_hist.max_ms,
            ts_entries.join(", "),
            cfg.mode,
            cfg.entities,
            cfg.features,
            cfg.batch_size,
            readers,
            writers,
            cfg.threads,
            cfg.clients_per_thread,
            elapsed_sec,
            read_count,
            ops_per_sec,
            entities_per_sec,
            write_count,
            write_ops,
            errors,
            read_hist.summary_json(),
            ds_hist.summary_json(),
            write_hist.summary_json(),
        );

        if !cfg.json_out_file.is_empty() {
            let p = Path::new(&cfg.json_out_file);
            if let Some(parent) = p.parent() {
                if !parent.as_os_str().is_empty() {
                    fs::create_dir_all(parent).map_err(|e| format!("create_dir_all: {e}"))?;
                }
            }
            fs::write(p, &report_json).map_err(|e| format!("write {}: {e}", p.display()))?;
        }

        let ok = errors == 0 && read_count > 0;
        println!(
            "{{\"status\": \"{}\", \"mode\": \"{}\", \"read_batches\": {}, \
             \"batches_per_sec\": {}, \"entities_per_sec\": {}, \"write_batches\": {}, \
             \"p50_ms\": {:.3}, \"p99_ms\": {:.3}, \"p999_ms\": {:.3}, \
             \"ds_p99_ms\": {:.3}, \"max_ms\": {:.3}, \"errors\": {}}}",
            if ok { "COMPLETE" } else { "FAILED" },
            cfg.mode,
            read_count,
            ops_per_sec.round() as u64,
            entities_per_sec.round() as u64,
            write_count,
            p50,
            p99,
            p999,
            ds_p99,
            read_hist.max_ms,
            errors
        );
        if ok {
            Ok(())
        } else {
            Err(format!(
                "feast_bench failed: errors={errors}, read_count={read_count}"
            ))
        }
    })
}

fn main() {
    if let Err(e) = run_main() {
        eprintln!("{e}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn to_hex(bytes: &[u8]) -> String {
        bytes.iter().map(|b| format!("{b:02x}")).collect()
    }

    #[test]
    fn matches_feast_046_entity_key_and_mmh3_and_protos() {
        let mut key = Vec::new();
        feast_redis_key(42, &mut key);
        assert_eq!(
            to_hex(&key),
            "010000000200000007000000757365725f696404000000080000002a00000000000000647261676f6e785f6665617374"
        );
        assert_eq!(to_hex(&feast_mmh3("user_features:f0")), "53025380");
        assert_eq!(to_hex(&feast_mmh3("user_features:f1")), "0b482483");
        assert_eq!(to_hex(&feast_mmh3("user_features:f2")), "4e37e6d9");
        assert_eq!(to_hex(&feast_mmh3("user_features:f3")), "a2501cfd");

        let mut buf = Vec::new();
        FeastValue {
            string_val: None,
            int64_val: None,
            double_val: Some(21.0),
        }
        .encode(&mut buf)
        .unwrap();
        assert_eq!(to_hex(&buf), "290000000000003540");
        assert_eq!(
            FeastValue::decode(buf.as_slice()).unwrap().double_val,
            Some(21.0)
        );

        buf.clear();
        FeastValue {
            string_val: None,
            int64_val: Some(43),
            double_val: None,
        }
        .encode(&mut buf)
        .unwrap();
        assert_eq!(to_hex(&buf), "202b");
        assert_eq!(
            FeastValue::decode(buf.as_slice()).unwrap().int64_val,
            Some(43)
        );

        buf.clear();
        FeastValue {
            string_val: Some("vvvvvvvv".to_string()),
            int64_val: None,
            double_val: None,
        }
        .encode(&mut buf)
        .unwrap();
        assert_eq!(to_hex(&buf), "12087676767676767676");
        assert_eq!(
            FeastValue::decode(buf.as_slice())
                .unwrap()
                .string_val
                .as_deref(),
            Some("vvvvvvvv")
        );

        buf.clear();
        ProtoTimestamp {
            seconds: 1700000000,
            nanos: 0,
        }
        .encode(&mut buf)
        .unwrap();
        assert_eq!(to_hex(&buf), "0880e2cfaa06");
        assert_eq!(
            ProtoTimestamp::decode(buf.as_slice()).unwrap().seconds,
            1700000000
        );
    }
}

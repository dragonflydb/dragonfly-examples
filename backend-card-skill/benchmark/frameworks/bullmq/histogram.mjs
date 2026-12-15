// Log-linear latency histogram (1% bucket precision, mergeable across worker_threads).
// Bucket layout matches txn_bench.go: 0..999 linear, then powers of 10 with 900 sub-bins/decade.

const LINEAR_LIMIT = 1000;
const SUB_BINS = 900;
const MAX_DECADES = 7; // up to 1e10 us (~2.7 hours)
const TOTAL_BUCKETS = LINEAR_LIMIT + MAX_DECADES * SUB_BINS + 1;

function valueToBucket(us) {
  if (us <= 0) return 0;
  if (us < LINEAR_LIMIT) return Math.floor(us);
  let scaled = us;
  let decade = 0;
  while (scaled >= 1000 && decade < MAX_DECADES) {
    scaled /= 10;
    decade++;
  }
  if (decade > MAX_DECADES || (decade === MAX_DECADES && scaled >= 1000)) {
    return TOTAL_BUCKETS - 1;
  }
  const idx = Math.floor(scaled) - 100;
  return LINEAR_LIMIT + (decade - 1) * SUB_BINS + Math.max(0, Math.min(SUB_BINS - 1, idx));
}

function bucketUpperUs(bucket) {
  if (bucket < LINEAR_LIMIT) return bucket + 1;
  if (bucket >= TOTAL_BUCKETS - 1) return 10 ** (MAX_DECADES + 3);
  const offset = bucket - LINEAR_LIMIT;
  const decade = Math.floor(offset / SUB_BINS) + 1;
  const sub = (offset % SUB_BINS) + 100;
  return (sub + 1) * (10 ** decade);
}

export class LatencyHistogram {
  constructor() {
    this.buckets = new Float64Array(TOTAL_BUCKETS);
    this.count = 0;
    this.sumMs = 0;
    this.maxMs = 0;
  }

  recordMs(ms) {
    const clamped = ms > 0 ? ms : 0;
    this.buckets[valueToBucket(clamped * 1000)] += 1;
    this.count += 1;
    this.sumMs += clamped;
    if (clamped > this.maxMs) this.maxMs = clamped;
  }

  merge(other) {
    for (let i = 0; i < TOTAL_BUCKETS; i++) {
      this.buckets[i] += other.buckets[i];
    }
    this.count += other.count;
    this.sumMs += other.sumMs;
    if (other.maxMs > this.maxMs) this.maxMs = other.maxMs;
  }

  percentileMs(q) {
    if (this.count === 0) return 0;
    const target = Math.ceil(this.count * q);
    let seen = 0;
    for (let i = 0; i < TOTAL_BUCKETS; i++) {
      seen += this.buckets[i];
      if (seen >= target) {
        return Math.min(this.maxMs, bucketUpperUs(i) / 1000);
      }
    }
    return this.maxMs;
  }

  summary() {
    return {
      count: this.count,
      avg: this.count ? this.sumMs / this.count : 0,
      p50: this.percentileMs(0.5),
      p99: this.percentileMs(0.99),
      p999: this.percentileMs(0.999),
      max: this.maxMs,
    };
  }

  serialize() {
    return {
      buckets: this.buckets,
      count: this.count,
      sumMs: this.sumMs,
      maxMs: this.maxMs,
    };
  }

  static fromSerialized(obj) {
    const h = new LatencyHistogram();
    h.buckets = obj.buckets instanceof Float64Array
      ? obj.buckets
      : Float64Array.from(obj.buckets);
    h.count = obj.count;
    h.sumMs = obj.sumMs;
    h.maxMs = obj.maxMs;
    return h;
  }
}

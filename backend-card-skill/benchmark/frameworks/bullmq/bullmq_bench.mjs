#!/usr/bin/env node
// Multi-threaded BullMQ v5 benchmark driver (node:worker_threads).
// Writes a memtier-compatible JSON report (plus framework_stats) to --json-out-file.

import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { Worker as WorkerThread, isMainThread, parentPort, workerData } from 'node:worker_threads';
import { LatencyHistogram } from './histogram.mjs';

const __filename = fileURLToPath(import.meta.url);
const require = createRequire(import.meta.url);

// Control indices inside SharedArrayBuffer (Int32Array).
const PHASE_INIT = 0;
const PHASE_WARMUP = 1;
const PHASE_MEASURE = 2;
const PHASE_STOP = 3;
const CTRL_PHASE = 0;
const CTRL_COMPLETED = 1;

function nowMs(originNs) {
  return Number(process.hrtime.bigint() - originNs) / 1e6;
}

function sleepMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function parseRemoveOnComplete(raw) {
  if (raw === 'true') return true;
  if (raw === 'false') return false;
  const n = Number(raw);
  if (Number.isInteger(n) && n >= 0) return { count: n };
  throw new Error(`Invalid --remove-on-complete value: ${raw}`);
}

function parseConfig(argv) {
  const { values } = parseArgs({
    args: argv,
    options: {
      host: { type: 'string', default: '127.0.0.1' },
      port: { type: 'string', default: '6379' },
      mode: { type: 'string', default: 'steady' },
      queues: { type: 'string', default: '1' },
      threads: { type: 'string', short: 't', default: '4' },
      producers: { type: 'string', default: '' },
      consumers: { type: 'string', default: '' },
      concurrency: { type: 'string', short: 'c', default: '16' },
      pipeline: { type: 'string', default: '1' },
      duration: { type: 'string', default: '30' },
      warmup: { type: 'string', default: '3' },
      jobs: { type: 'string', default: '200000' },
      'bulk-size': { type: 'string', default: '100' },
      'payload-bytes': { type: 'string', default: '256' },
      'delay-min-ms': { type: 'string', default: '50' },
      'delay-max-ms': { type: 'string', default: '500' },
      'max-in-flight': { type: 'string', default: '0' },
      'remove-on-complete': { type: 'string', default: 'true' },
      prefix: { type: 'string', default: 'bmq' },
      'prefill-only': { type: 'boolean', default: false },
      'no-prefill': { type: 'boolean', default: false },
      'json-out-file': { type: 'string', default: '' },
    },
  });

  const cfg = {
    host: values.host,
    port: Number(values.port),
    mode: values.mode,
    queues: Number(values.queues),
    threads: Number(values.threads),
    producers: values.producers ? Number(values.producers) : 0,
    consumers: values.consumers ? Number(values.consumers) : 0,
    concurrency: Number(values.concurrency),
    pipeline: Number(values.pipeline),
    duration: Number(values.duration),
    warmup: Number(values.warmup),
    jobs: Number(values.jobs),
    bulkSize: Number(values['bulk-size']),
    payloadBytes: Number(values['payload-bytes']),
    delayMinMs: Number(values['delay-min-ms']),
    delayMaxMs: Number(values['delay-max-ms']),
    maxInFlight: Number(values['max-in-flight']),
    removeOnComplete: parseRemoveOnComplete(values['remove-on-complete']),
    prefix: values.prefix,
    prefillOnly: values['prefill-only'],
    noPrefill: values['no-prefill'],
    jsonOutFile: values['json-out-file'],
  };

  if (!['steady', 'drain', 'delayed'].includes(cfg.mode)) {
    throw new Error(`Invalid --mode ${cfg.mode}; expected steady, drain, or delayed`);
  }
  if (cfg.pipeline !== 1) {
    throw new Error('--pipeline must be 1 for BullMQ');
  }
  if (cfg.queues < 1 || cfg.threads < 1 || cfg.concurrency < 1 || cfg.duration <= 0) {
    throw new Error('--queues, -t, -c, and --duration must be positive');
  }
  if (cfg.prefillOnly && cfg.noPrefill) {
    throw new Error('Cannot set both --prefill-only and --no-prefill');
  }
  if (cfg.mode === 'drain') {
    cfg.producers = cfg.producers || Math.max(1, Math.min(cfg.queues, cfg.threads));
    cfg.consumers = cfg.consumers || cfg.threads;
  } else if (!cfg.producers && !cfg.consumers) {
    cfg.producers = Math.max(1, Math.floor(cfg.threads / 2));
    cfg.consumers = Math.max(1, cfg.threads - cfg.producers);
  } else {
    cfg.producers = Math.max(1, cfg.producers);
    cfg.consumers = Math.max(1, cfg.consumers);
  }
  return cfg;
}

function makePad(payloadBytes) {
  const overhead = 40;
  return 'x'.repeat(Math.max(0, payloadBytes - overhead));
}

function ownedQueues(workerIdx, workerCount, totalQueues) {
  const qs = [];
  if (workerCount >= totalQueues) {
    qs.push(workerIdx % totalQueues);
  } else {
    for (let q = workerIdx; q < totalQueues; q += workerCount) qs.push(q);
  }
  return qs;
}

function makeRng(seed) {
  let state = (seed >>> 0) || 1;
  return () => {
    state = (Math.imul(1664525, state) + 1013904223) >>> 0;
    return state / 0x100000000;
  };
}

function redisOptions(cfg) {
  return {
    host: cfg.host,
    port: cfg.port,
    maxRetriesPerRequest: null,
    connectTimeout: 5000,
    retryStrategy(times) {
      if (times > 3) return null;
      return Math.min(times * 200, 1000);
    },
  };
}

async function runPrefillWorker(data) {
  const { Queue } = await import('bullmq');
  const IORedis = (await import('ioredis')).default;
  const { cfg, workerIdx, jobStart, jobCount } = data;
  const conn = new IORedis(redisOptions(cfg));
  const queues = [];
  for (let q = 0; q < cfg.queues; q++) {
    queues.push(new Queue(`{q${q}}`, { connection: conn, prefix: cfg.prefix }));
  }

  const pad = makePad(cfg.payloadBytes);
  const jobOpts = { removeOnComplete: cfg.removeOnComplete, removeOnFail: true };
  let added = 0;
  let errors = 0;
  const perQueueBatch = Math.max(1, cfg.bulkSize);

  try {
    let cursor = jobStart;
    const jobEnd = jobStart + jobCount;
    let qIdx = workerIdx % cfg.queues;
    while (cursor < jobEnd) {
      const batchLen = Math.min(perQueueBatch, jobEnd - cursor);
      const batch = new Array(batchLen);
      for (let i = 0; i < batchLen; i++) {
        batch[i] = { name: 'job', data: { id: cursor + i, t: 0, p: pad }, opts: jobOpts };
      }
      await queues[qIdx].addBulk(batch);
      added += batchLen;
      cursor += batchLen;
      qIdx = (qIdx + 1) % cfg.queues;
    }
  } catch (err) {
    errors += 1;
    console.error(`prefill worker ${workerIdx} error:`, err?.message || err);
  } finally {
    await Promise.allSettled(queues.map((q) => q.close()));
    conn.disconnect();
  }
  parentPort.postMessage({ added, errors });
  parentPort.close();
}

async function runProducerWorker(data) {
  const { Queue } = await import('bullmq');
  const IORedis = (await import('ioredis')).default;
  const { cfg, workerIdx, originNs, ctrlBuf, inFlightBuf, maxInFlightPerQueue } = data;
  const ctrl = new Int32Array(ctrlBuf);
  const inFlight = new Int32Array(inFlightBuf);
  const conn = new IORedis(redisOptions(cfg));

  const qIndices = ownedQueues(workerIdx, cfg.producers, cfg.queues);
  const queues = qIndices.map(
    (q) => ({ q, inst: new Queue(`{q${q}}`, { connection: conn, prefix: cfg.prefix }) }),
  );
  await Promise.all(queues.map((entry) => entry.inst.waitUntilReady()));

  const pad = makePad(cfg.payloadBytes);
  const rng = makeRng(10007 + workerIdx * 7919);
  const enqueueHist = new LatencyHistogram();
  let enqueued = 0;
  let errors = 0;

  let startResolve;
  const startPromise = new Promise((r) => { startResolve = r; });
  parentPort.once('message', () => startResolve());
  parentPort.postMessage({ type: 'ready' });
  await startPromise;

  const delaySpan = Math.max(0, cfg.delayMaxMs - cfg.delayMinMs);
  const laneCount = Math.max(1, cfg.concurrency);
  let rr = 0;

  async function lane() {
    while (Atomics.load(ctrl, CTRL_PHASE) !== PHASE_STOP) {
      const entry = queues[rr++ % queues.length];
      const cur = Atomics.load(inFlight, entry.q);
      if (cur >= maxInFlightPerQueue) {
        await sleepMs(1);
        continue;
      }
      Atomics.add(inFlight, entry.q, 1);
      const t0 = nowMs(originNs);
      const opts = {
        removeOnComplete: cfg.removeOnComplete,
        removeOnFail: true,
      };
      if (cfg.mode === 'delayed') {
        opts.delay = cfg.delayMinMs + Math.floor(rng() * (delaySpan + 1));
      }
      try {
        await entry.inst.add('job', { t: t0, p: pad }, opts);
        const dt = nowMs(originNs) - t0;
        if (Atomics.load(ctrl, CTRL_PHASE) === PHASE_MEASURE) {
          enqueueHist.recordMs(dt);
          enqueued += 1;
        }
      } catch (err) {
        Atomics.sub(inFlight, entry.q, 1);
        if (Atomics.load(ctrl, CTRL_PHASE) !== PHASE_STOP) {
          errors += 1;
          console.error(`producer ${workerIdx} error:`, err?.message || err);
        }
      }
    }
  }

  await Promise.all(Array.from({ length: laneCount }, () => lane()));
  await Promise.allSettled(queues.map((e) => e.inst.close()));
  conn.disconnect();

  parentPort.postMessage({
    type: 'done',
    enqueued,
    errors,
    enqueueHist: enqueueHist.serialize(),
  });
  parentPort.close();
}

async function runConsumerWorker(data) {
  const { Worker } = await import('bullmq');
  const { cfg, workerIdx, originNs, ctrlBuf, inFlightBuf, targetJobs } = data;
  const ctrl = new Int32Array(ctrlBuf);
  const inFlight = new Int32Array(inFlightBuf);

  const qIndices = ownedQueues(workerIdx, cfg.consumers, cfg.queues);
  const waitHist = new LatencyHistogram();
  const e2eHist = new LatencyHistogram();
  const procHist = new LatencyHistogram();
  const perSecond = new Map();
  let measureStartMs = 0;
  let completed = 0;
  let errors = 0;

  const workers = [];
  for (const q of qIndices) {
    const timestamps = new Map();
    const w = new Worker(
      `{q${q}}`,
      async (job) => {
        const pickupMs = nowMs(originNs);
        const enqMs = typeof job.data?.t === 'number' ? job.data.t : 0;
        timestamps.set(job.id, { enqMs, pickupMs });
      },
      {
        connection: redisOptions(cfg),
        prefix: cfg.prefix,
        concurrency: cfg.concurrency,
        autorun: false,
      },
    );

    w.on('completed', (job) => {
      const doneMs = nowMs(originNs);
      const ts = timestamps.get(job.id);
      timestamps.delete(job.id);
      if (cfg.mode !== 'drain') {
        Atomics.sub(inFlight, q, 1);
      }
      if (Atomics.load(ctrl, CTRL_PHASE) !== PHASE_MEASURE) return;
      const procMs = ts ? Math.max(0, doneMs - ts.pickupMs) : 0;
      procHist.recordMs(procMs);
      let primaryMs = procMs;
      if (ts && ts.enqMs > 0 && cfg.mode !== 'drain') {
        const waitMs = Math.max(0, ts.pickupMs - ts.enqMs);
        const e2eMs = Math.max(0, doneMs - ts.enqMs);
        waitHist.recordMs(waitMs);
        e2eHist.recordMs(e2eMs);
        primaryMs = e2eMs;
      }
      completed += 1;
      const sec = Math.max(0, Math.floor((doneMs - measureStartMs) / 1000));
      let bucket = perSecond.get(sec);
      if (!bucket) {
        bucket = { Count: 0, 'Max Latency': 0 };
        perSecond.set(sec, bucket);
      }
      bucket.Count += 1;
      if (primaryMs > bucket['Max Latency']) bucket['Max Latency'] = primaryMs;

      if (cfg.mode === 'drain' && targetJobs > 0) {
        const total = Atomics.add(ctrl, CTRL_COMPLETED, 1) + 1;
        if (total >= targetJobs) {
          Atomics.store(ctrl, CTRL_PHASE, PHASE_STOP);
        }
      }
    });

    w.on('failed', (_job, err) => {
      if (cfg.mode !== 'drain') Atomics.sub(inFlight, q, 1);
      errors += 1;
      console.error(`consumer ${workerIdx} job failed:`, err?.message || err);
    });

    w.on('error', (err) => {
      if (Atomics.load(ctrl, CTRL_PHASE) !== PHASE_STOP) {
        errors += 1;
        console.error(`consumer ${workerIdx} worker error:`, err?.message || err);
      }
    });

    await w.waitUntilReady();
    workers.push(w);
  }

  let stopResolve;
  const stopPromise = new Promise((r) => { stopResolve = r; });
  parentPort.on('message', (msg) => {
    if (msg.type === 'start') {
      for (const w of workers) w.run().catch(() => {});
    } else if (msg.type === 'measure') {
      measureStartMs = msg.measureStartMs;
    } else if (msg.type === 'stop') {
      stopResolve();
    }
  });
  parentPort.postMessage({ type: 'ready' });
  await stopPromise;

  await Promise.allSettled(workers.map((w) => w.close()));

  parentPort.postMessage({
    type: 'done',
    completed,
    errors,
    waitHist: waitHist.serialize(),
    e2eHist: e2eHist.serialize(),
    procHist: procHist.serialize(),
    perSecond: Object.fromEntries(perSecond),
  });
  parentPort.close();
}

function spawnThread(role, data) {
  return new WorkerThread(__filename, { workerData: { role, ...data } });
}

export function waitForWorkerMessage(worker, type) {
  const result = new Promise((resolve, reject) => {
    const cleanup = () => {
      worker.off('message', onMessage);
      worker.off('error', onError);
      worker.off('exit', onExit);
    };
    const onMessage = (message) => {
      if (type && message.type !== type) return;
      cleanup();
      resolve(message);
    };
    const onError = (error) => {
      cleanup();
      reject(error);
    };
    const onExit = (code) => {
      cleanup();
      reject(new Error(`Worker exited with code ${code} before ${type || 'result'}`));
    };
    worker.on('message', onMessage);
    worker.once('error', onError);
    worker.once('exit', onExit);
  });
  // Done messages may arrive while the supervisor is still waiting for the measurement window.
  result.catch(() => {});
  return result;
}

async function runPrefill(cfg) {
  const t0 = process.hrtime.bigint();
  const base = Math.floor(cfg.jobs / cfg.producers);
  const rem = cfg.jobs % cfg.producers;
  let start = 0;
  const threads = [];
  const workers = [];
  for (let i = 0; i < cfg.producers; i++) {
    const count = base + (i < rem ? 1 : 0);
    if (count === 0) continue;
    const w = spawnThread('prefill', { cfg, workerIdx: i, jobStart: start, jobCount: count });
    workers.push(w);
    threads.push(waitForWorkerMessage(w));
    start += count;
  }
  const results = await Promise.all(threads);
  await Promise.allSettled(workers.map((w) => w.terminate()));
  const added = results.reduce((acc, r) => acc + r.added, 0);
  const errors = results.reduce((acc, r) => acc + r.errors, 0);
  const sec = Number(process.hrtime.bigint() - t0) / 1e9;
  const summary = {
    status: errors === 0 && added === cfg.jobs ? 'PREFILL_COMPLETE' : 'FAILED',
    prefilled_jobs: added,
    target_jobs: cfg.jobs,
    elapsed_seconds: Number(sec.toFixed(3)),
    enqueue_ops_per_sec: sec > 0 ? Math.round(added / sec) : 0,
    errors,
  };
  console.log(JSON.stringify(summary));
  if (errors > 0 || added !== cfg.jobs) process.exit(1);
}

function packageVersion(name) {
  try {
    return require(`${name}/package.json`).version;
  } catch {
    return 'unknown';
  }
}

async function main() {
  const cfg = parseConfig(process.argv.slice(2));
  if (cfg.prefillOnly) {
    await runPrefill(cfg);
    return;
  }
  if (cfg.mode === 'drain' && !cfg.noPrefill) {
    await runPrefill(cfg);
  }

  const originNs = process.hrtime.bigint();
  const ctrlBuf = new SharedArrayBuffer(16);
  const ctrl = new Int32Array(ctrlBuf);
  const inFlightBuf = new SharedArrayBuffer(Math.max(4, cfg.queues * 4));
  const consumersPerQueue = Math.max(1, Math.ceil(cfg.consumers / cfg.queues));
  const defaultCap = cfg.mode === 'delayed'
    ? Math.max(cfg.concurrency * 8 * consumersPerQueue, 512)
    : Math.max(cfg.concurrency * 2 * consumersPerQueue, 64);
  const maxInFlightPerQueue = cfg.maxInFlight > 0 ? cfg.maxInFlight : defaultCap;

  const consumers = [];
  const consumerReady = [];
  const consumerDone = [];
  for (let i = 0; i < cfg.consumers; i++) {
    const w = spawnThread('consumer', {
      cfg,
      workerIdx: i,
      originNs,
      ctrlBuf,
      inFlightBuf,
      targetJobs: cfg.mode === 'drain' ? cfg.jobs : 0,
    });
    consumers.push(w);
    consumerReady.push(waitForWorkerMessage(w, 'ready'));
    consumerDone.push(waitForWorkerMessage(w, 'done'));
  }

  const producers = [];
  const producerReady = [];
  const producerDone = [];
  if (cfg.mode !== 'drain') {
    for (let i = 0; i < cfg.producers; i++) {
      const w = spawnThread('producer', {
        cfg,
        workerIdx: i,
        originNs,
        ctrlBuf,
        inFlightBuf,
        maxInFlightPerQueue,
      });
      producers.push(w);
      producerReady.push(waitForWorkerMessage(w, 'ready'));
      producerDone.push(waitForWorkerMessage(w, 'done'));
    }
  }

  await Promise.all([...consumerReady, ...producerReady]);

  if (cfg.mode === 'drain') {
    const measureStartMs = nowMs(originNs);
    Atomics.store(ctrl, CTRL_PHASE, PHASE_MEASURE);
    for (const w of consumers) {
      w.postMessage({ type: 'measure', measureStartMs });
      w.postMessage({ type: 'start' });
    }
    const deadlineMs = measureStartMs + cfg.duration * 1000;
    while (Atomics.load(ctrl, CTRL_PHASE) === PHASE_MEASURE && nowMs(originNs) < deadlineMs) {
      await sleepMs(25);
    }
    Atomics.store(ctrl, CTRL_PHASE, PHASE_STOP);
    const elapsedSec = Math.max(0.001, (nowMs(originNs) - measureStartMs) / 1000);
    for (const w of consumers) w.postMessage({ type: 'stop' });
    const cResults = await Promise.all(consumerDone);
    await Promise.allSettled(consumers.map((w) => w.terminate()));
    emitReport(cfg, [], cResults, elapsedSec);
    return;
  }

  Atomics.store(ctrl, CTRL_PHASE, PHASE_WARMUP);
  for (const w of consumers) w.postMessage({ type: 'start' });
  for (const w of producers) w.postMessage({ type: 'start' });
  if (cfg.warmup > 0) {
    await sleepMs(cfg.warmup * 1000);
  }

  const measureStartMs = nowMs(originNs);
  for (const w of consumers) w.postMessage({ type: 'measure', measureStartMs });
  Atomics.store(ctrl, CTRL_PHASE, PHASE_MEASURE);
  await sleepMs(cfg.duration * 1000);
  Atomics.store(ctrl, CTRL_PHASE, PHASE_STOP);
  const elapsedSec = Math.max(0.001, (nowMs(originNs) - measureStartMs) / 1000);

  for (const w of consumers) w.postMessage({ type: 'stop' });
  const [pResults, cResults] = await Promise.all([
    Promise.all(producerDone),
    Promise.all(consumerDone),
  ]);
  await Promise.allSettled([...producers, ...consumers].map((w) => w.terminate()));
  emitReport(cfg, pResults, cResults, elapsedSec);
}

function emitReport(cfg, pResults, cResults, elapsedSec) {
  const enqueueHist = new LatencyHistogram();
  const waitHist = new LatencyHistogram();
  const e2eHist = new LatencyHistogram();
  const procHist = new LatencyHistogram();
  const timeSeries = {};
  let enqueued = 0;
  let completed = 0;
  let errors = 0;

  for (const r of pResults) {
    enqueued += r.enqueued;
    errors += r.errors;
    enqueueHist.merge(LatencyHistogram.fromSerialized(r.enqueueHist));
  }
  for (const r of cResults) {
    completed += r.completed;
    errors += r.errors;
    waitHist.merge(LatencyHistogram.fromSerialized(r.waitHist));
    e2eHist.merge(LatencyHistogram.fromSerialized(r.e2eHist));
    procHist.merge(LatencyHistogram.fromSerialized(r.procHist));
    for (const [sec, vals] of Object.entries(r.perSecond)) {
      if (!timeSeries[sec]) {
        timeSeries[sec] = { Count: 0, 'Max Latency': 0 };
      }
      timeSeries[sec].Count += vals.Count;
      if (vals['Max Latency'] > timeSeries[sec]['Max Latency']) {
        timeSeries[sec]['Max Latency'] = vals['Max Latency'];
      }
    }
  }

  const primary = cfg.mode === 'drain' ? procHist.summary() : e2eHist.summary();
  const effectiveTime = cfg.mode === 'drain' ? elapsedSec : cfg.duration;
  const totalThreads = cfg.mode === 'drain' ? cfg.consumers : cfg.producers + cfg.consumers;

  const report = {
    configuration: {
      threads: totalThreads,
      clients: cfg.concurrency,
      pipeline: 1,
      test_time: Number(effectiveTime.toFixed(3)),
      key_maximum: cfg.queues - 1,
      mode: cfg.mode,
      queues: cfg.queues,
      payload_bytes: cfg.payloadBytes,
    },
    'ALL STATS': {
      Totals: {
        Count: completed,
        'Ops/sec': completed / effectiveTime,
        'Average Latency': primary.avg,
        'Percentile Latencies': {
          'p50.00': primary.p50,
          'p99.00': primary.p99,
          'p99.90': primary.p999,
        },
        'Max Latency': primary.max,
        'Time-Serie': timeSeries,
      },
    },
    framework_stats: {
      framework: 'bullmq',
      bullmq_version: packageVersion('bullmq'),
      ioredis_version: packageVersion('ioredis'),
      node_version: process.version,
      mode: cfg.mode,
      queues: cfg.queues,
      producers: cfg.mode === 'drain' ? 0 : cfg.producers,
      consumers: cfg.consumers,
      concurrency: cfg.concurrency,
      payload_bytes: cfg.payloadBytes,
      elapsed_seconds: Number(elapsedSec.toFixed(3)),
      enqueued_count: enqueued,
      enqueue_ops_per_sec: enqueued / effectiveTime,
      completed_count: completed,
      completed_ops_per_sec: completed / effectiveTime,
      drain_complete: cfg.mode === 'drain' ? completed >= cfg.jobs : null,
      errors,
      enqueue_latency_ms: enqueueHist.summary(),
      datastore_latency_ms: cfg.mode === 'drain' ? null : enqueueHist.summary(),
      queue_wait_latency_ms: waitHist.summary(),
      e2e_latency_ms: e2eHist.summary(),
      process_latency_ms: procHist.summary(),
    },
  };

  if (cfg.jsonOutFile) {
    fs.mkdirSync(path.dirname(path.resolve(cfg.jsonOutFile)), { recursive: true });
    fs.writeFileSync(cfg.jsonOutFile, JSON.stringify(report, null, 2) + '\n');
  }

  const ok = errors === 0 && completed > 0;
  console.log(JSON.stringify({
    status: ok ? 'COMPLETE' : 'FAILED',
    mode: cfg.mode,
    queues: cfg.queues,
    completed,
    ops_per_sec: Math.round(completed / effectiveTime),
    p50_ms: Number(primary.p50.toFixed(3)),
    p99_ms: Number(primary.p99.toFixed(3)),
    p999_ms: Number(primary.p999.toFixed(3)),
    max_ms: Number(primary.max.toFixed(3)),
    errors,
  }));
  if (!ok) process.exit(1);
}

if (isMainThread && process.argv[1] && fs.existsSync(process.argv[1]) &&
    fs.realpathSync(process.argv[1]) === __filename) {
  main().catch((err) => {
    console.error(err);
    process.exit(1);
  });
} else if (!isMainThread) {
  const { role } = workerData;
  const run = role === 'prefill'
    ? runPrefillWorker
    : role === 'producer'
      ? runProducerWorker
      : runConsumerWorker;
  run(workerData).catch((err) => {
    console.error(`worker ${role} fatal:`, err);
    process.exit(1);
  });
}

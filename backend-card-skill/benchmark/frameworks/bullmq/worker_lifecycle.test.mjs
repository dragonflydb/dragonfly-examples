import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { Worker } from 'node:worker_threads';
import { waitForWorkerMessage } from './bullmq_bench.mjs';

test('collects ready and done messages', async () => {
  const worker = new Worker(`
    const { parentPort } = require('node:worker_threads');
    parentPort.postMessage({ type: 'ready' });
    parentPort.postMessage({ type: 'done', completed: 3 });
  `, { eval: true });
  const ready = waitForWorkerMessage(worker, 'ready');
  const done = waitForWorkerMessage(worker, 'done');
  assert.equal((await ready).type, 'ready');
  assert.equal((await done).completed, 3);
});

for (const code of [0, 1]) {
  test(`rejects pending messages when a worker exits with code ${code}`, async () => {
    const worker = new Worker(`process.exit(${code});`, { eval: true });
    const ready = waitForWorkerMessage(worker, 'ready');
    const done = waitForWorkerMessage(worker, 'done');
    await assert.rejects(ready, new RegExp(`exited with code ${code} before ready`));
    await assert.rejects(done, new RegExp(`exited with code ${code} before done`));
  });
}

test('rejects a missing done message after readiness', async () => {
  const worker = new Worker(`
    const { parentPort } = require('node:worker_threads');
    parentPort.postMessage({ type: 'ready' });
    process.exit(1);
  `, { eval: true });
  const ready = waitForWorkerMessage(worker, 'ready');
  const done = waitForWorkerMessage(worker, 'done');
  await ready;
  await assert.rejects(done, /exited with code 1 before done/);
});

test('propagates worker errors', async () => {
  const worker = new Worker(`throw new Error('fatal worker error');`, { eval: true });
  await assert.rejects(waitForWorkerMessage(worker, 'ready'), /fatal worker error/);
});

test('supervisor exits on worker initialization failures', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'bullmq-worker-test-'));
  try {
    const source = path.dirname(fileURLToPath(import.meta.url));
    for (const file of ['bullmq_bench.mjs', 'histogram.mjs']) {
      fs.copyFileSync(path.join(source, file), path.join(tmp, file));
    }
    const pkg = path.join(tmp, 'node_modules', 'bullmq');
    fs.mkdirSync(pkg, { recursive: true });
    fs.writeFileSync(path.join(pkg, 'package.json'),
      JSON.stringify({ name: 'bullmq', main: 'index.js' }));
    fs.writeFileSync(path.join(pkg, 'index.js'), "throw new Error('injected initialization failure');");
    const link = path.join(tmp, 'bench-link.mjs');
    fs.symlinkSync('bullmq_bench.mjs', link);
    for (const [script, args] of [
      [path.join(tmp, 'bullmq_bench.mjs'), ['--mode', 'drain', '--prefill-only', '--jobs', '1']],
      [path.join(tmp, 'bullmq_bench.mjs'), ['--mode', 'steady', '--warmup', '0', '--duration', '1']],
      [link, ['--mode', 'drain', '--prefill-only', '--jobs', '1']],
    ]) {
      const result = spawnSync(process.execPath, [script, ...args], {
        encoding: 'utf8', timeout: 5000,
      });
      assert.equal(result.error, undefined);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /Worker exited with code 1 before (ready|result)/);
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

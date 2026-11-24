import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { admit, next, enqueue, tryAdmit, release, reap, status, CAPS, MEMORY_MAX } from '../lib/heavy/queue.mjs';

const run = (kind, n) => Array.from({ length: n }, () => ({ kind }));

test('admit false when memory below 16 GB', () => {
  assert.equal(admit({ kind: 'install', memAvailableGb: 19.9, load5: 1, running: [] }), false);
  assert.equal(admit({ kind: 'install', memAvailableGb: 20, load5: 1, running: [] }), true);
});
test('admit false when load5 above 12', () => {
  assert.equal(admit({ kind: 'install', memAvailableGb: 32, load5: 12.1, running: [] }), false);
  assert.equal(admit({ kind: 'install', memAvailableGb: 32, load5: 12, running: [] }), true);
});
test('admit false at the per-kind cap', () => {
  assert.equal(admit({ kind: 'build', memAvailableGb: 32, load5: 1, running: run('build', 2) }), false);
  assert.equal(admit({ kind: 'snapshot', memAvailableGb: 32, load5: 1, running: run('snapshot', 1) }), false);
});
test('admit true for install with 1 running, 20 GB, load 10', () => {
  assert.equal(admit({ kind: 'install', memAvailableGb: 20, load5: 10, running: run('install', 1) }), true);
});
test('caps and memory scopes match the plan', () => {
  assert.deepEqual(CAPS, { snapshot: 1, build: 2, verify: 2, install: 2, 'e2e-demo': 2, stress: 1 });
  assert.deepEqual(MEMORY_MAX, { install: '8G', build: '6G', verify: '14G', snapshot: '8G', 'e2e-demo': '8G', stress: '12G' });
});
test('a second verify is admitted, a third is not', () => {
  assert.equal(admit({ kind: 'verify', memAvailableGb: 32, load5: 1, running: run('verify', 1) }), true);
  assert.equal(admit({ kind: 'verify', memAvailableGb: 32, load5: 1, running: run('verify', 2) }), false);
});
test('a second verify still waits for memory and load', () => {
  assert.equal(admit({ kind: 'verify', memAvailableGb: 19, load5: 1, running: run('verify', 1) }), false);
  assert.equal(admit({ kind: 'verify', memAvailableGb: 32, load5: 13, running: run('verify', 1) }), false);
});
test('a second e2e-demo is admitted, a third is not, and it still waits for memory and load', () => {
  assert.equal(admit({ kind: 'e2e-demo', memAvailableGb: 32, load5: 1, running: run('e2e-demo', 1) }), true);
  assert.equal(admit({ kind: 'e2e-demo', memAvailableGb: 32, load5: 1, running: run('e2e-demo', 2) }), false);
  assert.equal(admit({ kind: 'e2e-demo', memAvailableGb: 19, load5: 1, running: run('e2e-demo', 1) }), false);
  assert.equal(admit({ kind: 'e2e-demo', memAvailableGb: 32, load5: 13, running: run('e2e-demo', 1) }), false);
});
test('admit rejects unknown kind', () => {
  assert.equal(admit({ kind: 'bogus', memAvailableGb: 32, load5: 1, running: [] }), false);
});
test('next is FIFO and priority jumps the line', () => {
  const q = [{ id: 'a', ts: 1 }, { id: 'b', ts: 2 }, { id: 'c', ts: 3, priority: true }, { id: 'd', ts: 4, priority: true }];
  assert.equal(next(q).id, 'c');
  assert.equal(next(q.slice(0, 2)).id, 'a');
  assert.equal(next([]), undefined);
});

function tmp() {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), 'heavy-'));
  return { state: path.join(d, 'queue.json'), plog: path.join(d, 'priority.log') };
}
const ok = { memAvailableGb: 32, load5: 1 };

test('enqueue logs priority jobs to priority.log', () => {
  const t = tmp();
  enqueue(t.state, { id: 'x', kind: 'build', pid: process.pid, priority: false, plog: t.plog });
  assert.equal(fs.existsSync(t.plog), false);
  enqueue(t.state, { id: 'y', kind: 'build', pid: process.pid, priority: true, plog: t.plog });
  assert.match(fs.readFileSync(t.plog, 'utf8'), /y build/);
});
test('tryAdmit runs FIFO within caps and release frees a slot', () => {
  const t = tmp();
  for (const id of ['a', 'b', 'c']) enqueue(t.state, { id, kind: 'build', pid: process.pid, plog: t.plog });
  assert.equal(tryAdmit(t.state, 'a', ok), true);
  assert.equal(tryAdmit(t.state, 'c', ok), false); // b is ahead
  assert.equal(tryAdmit(t.state, 'b', ok), true);
  assert.equal(tryAdmit(t.state, 'c', ok), false); // cap 2
  assert.match(status(t.state), /^heavy: running=2 waiting=1 oldest=/);
  release(t.state, 'a');
  assert.equal(tryAdmit(t.state, 'c', ok), true);
});
test('a capped head does not block another kind', () => {
  const t = tmp();
  enqueue(t.state, { id: 's1', kind: 'snapshot', pid: process.pid, plog: t.plog });
  enqueue(t.state, { id: 's2', kind: 'snapshot', pid: process.pid, plog: t.plog });
  enqueue(t.state, { id: 'i1', kind: 'install', pid: process.pid, plog: t.plog });
  assert.equal(tryAdmit(t.state, 's1', ok), true);
  assert.equal(tryAdmit(t.state, 'i1', ok), true);
});
test('reap drops entries whose pid is dead', () => {
  const t = tmp();
  enqueue(t.state, { id: 'dead', kind: 'build', pid: 2 ** 22 + 12345, plog: t.plog });
  enqueue(t.state, { id: 'live', kind: 'build', pid: process.pid, plog: t.plog });
  reap(t.state);
  assert.match(status(t.state), /running=0 waiting=1/);
});
test('a poll that changes nothing does not rewrite the queue file', () => {
  const t = tmp();
  enqueue(t.state, { id: 'a', kind: 'build', pid: process.pid, plog: t.plog });
  enqueue(t.state, { id: 'b', kind: 'build', pid: process.pid, plog: t.plog });
  enqueue(t.state, { id: 'c', kind: 'build', pid: process.pid, plog: t.plog });
  tryAdmit(t.state, 'a', ok);
  tryAdmit(t.state, 'b', ok);
  const before = fs.statSync(t.state).mtimeMs;
  const ino = fs.statSync(t.state).ino;
  assert.equal(tryAdmit(t.state, 'c', ok), false); // cap 2, nothing to write
  assert.equal(fs.statSync(t.state).ino, ino);
  assert.equal(fs.statSync(t.state).mtimeMs, before);
});

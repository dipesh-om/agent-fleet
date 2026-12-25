import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { admit, next, enqueue, tryAdmit, release, reap, status, MEMORY_MAX } from '../lib/heavy/queue.mjs';

const run = (kind, n) => Array.from({ length: n }, () => ({ kind }));

test('admit false when memory below 9 GB', () => {
  assert.equal(admit({ kind: 'install', memAvailableGb: 8.9, load5: 1, running: [] }), false);
  assert.equal(admit({ kind: 'install', memAvailableGb: 9, load5: 1, running: [] }), true);
});
test('admit false when load5 above 12', () => {
  assert.equal(admit({ kind: 'install', memAvailableGb: 32, load5: 12.1, running: [] }), false);
  assert.equal(admit({ kind: 'install', memAvailableGb: 32, load5: 12, running: [] }), true);
});
test('one heavy job at a time, whatever its kind', () => {
  for (const kind of ['install', 'build', 'verify', 'snapshot', 'e2e-demo', 'stress']) {
    assert.equal(admit({ kind, memAvailableGb: 12, load5: 1, running: [] }), true, kind);
    assert.equal(admit({ kind, memAvailableGb: 32, load5: 1, running: run('install', 1) }), false, kind);
  }
});
test('no job may use more than 10 GB of the 16 GB box', () => {
  for (const [kind, max] of Object.entries(MEMORY_MAX)) assert.ok(parseInt(max, 10) <= 10, `${kind} ${max}`);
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
test('tryAdmit runs FIFO, one at a time across kinds, and release frees the slot', () => {
  const t = tmp();
  for (const [id, kind] of [['a', 'build'], ['b', 'install'], ['c', 'build']]) enqueue(t.state, { id, kind, pid: process.pid, plog: t.plog });
  assert.equal(tryAdmit(t.state, 'a', ok), true);
  assert.equal(tryAdmit(t.state, 'b', ok), false); // another kind waits too
  assert.match(status(t.state), /^heavy: running=1 waiting=2 oldest=/);
  release(t.state, 'a');
  assert.equal(tryAdmit(t.state, 'c', ok), false); // b is ahead
  assert.equal(tryAdmit(t.state, 'b', ok), true);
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
  tryAdmit(t.state, 'a', ok);
  const before = fs.statSync(t.state).mtimeMs;
  const ino = fs.statSync(t.state).ino;
  assert.equal(tryAdmit(t.state, 'b', ok), false); // the slot is taken, nothing to write
  assert.equal(fs.statSync(t.state).ino, ino);
  assert.equal(fs.statSync(t.state).mtimeMs, before);
});

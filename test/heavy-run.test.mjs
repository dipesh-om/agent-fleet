// bin/heavy-run end to end, with HEAVY_NO_SCOPE=1 (no systemd-run) and a private HEAVY_DIR. Skipped when the box itself is
// below the admission gate (MIN_MEM_GB, MAX_LOAD5), since the real gate is not bypassed.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { readHost, MIN_MEM_GB, MAX_LOAD5 } from '../lib/heavy/queue.mjs';

const bin = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'heavy-run');
const host = readHost();
const skip = host.memAvailableGb < MIN_MEM_GB + 2 || host.load5 > MAX_LOAD5 - 2 ? 'the box is below the admission gate' : false;

function lane() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'heavy-run-'));
  const env = { ...process.env, HEAVY_DIR: dir, HEAVY_NO_SCOPE: '1', HEAVY_POLL_MS: '50' };
  return { dir, env, run: (args) => spawnSync(process.execPath, [bin, ...args], { env, encoding: 'utf8' }) };
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(fn, ms = 8000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (fn()) return true; await sleep(30); }
  return fn();
}
function start(l, args) {
  const p = spawn(process.execPath, [bin, ...args], { env: l.env, stdio: ['ignore', 'pipe', 'pipe'] });
  p.out = ''; p.err = ''; p.done = null;
  p.stdout.on('data', (d) => { p.out += d; });
  p.stderr.on('data', (d) => { p.err += d; });
  p.on('exit', (code, sig) => { p.done = { code, sig }; });
  return p;
}
const status = (l) => l.run(['--status']).stdout.trim();

test('the exit code of the command passes through', { skip }, () => {
  const l = lane();
  assert.equal(l.run(['build', '--', 'sh', '-c', 'exit 7']).status, 7);
  assert.equal(l.run(['build', '--', 'sh', '-c', 'exit 0']).status, 0);
});

test('a command killed by a signal exits 128 plus the signal number', { skip }, () => {
  const l = lane();
  assert.equal(l.run(['build', '--', 'sh', '-c', 'kill -KILL $$']).status, 137);
  assert.equal(l.run(['build', '--', 'sh', '-c', 'kill -HUP $$']).status, 129);
});

test('the command output reaches the caller and the slot is free afterwards', { skip }, () => {
  const l = lane();
  const r = l.run(['verify', '--', 'sh', '-c', 'echo hello']);
  assert.equal(r.status, 0);
  assert.equal(r.stdout, 'hello\n');
  assert.match(status(l), /^heavy: running=0 waiting=0 oldest=0s$/);
});

test('the queue files are private to the user', { skip }, () => {
  const l = lane();
  assert.equal(l.run(['build', '--', 'true']).status, 0);
  for (const f of ['queue.json', 'queue.lock']) assert.equal(fs.statSync(path.join(l.dir, f)).mode & 0o777, 0o600, f);
});

test('the command keeps the umask it was started with', { skip }, () => {
  const l = lane();
  const old = process.umask(0o022);
  try {
    const r = l.run(['build', '--', 'sh', '-c', 'umask']);
    assert.equal(r.stdout.trim(), '0022');
  } finally { process.umask(old); }
});

test('SIGTERM to the wrapper stops the command, exits 143 and frees the slot', { skip }, async () => {
  const l = lane();
  const p = start(l, ['build', '--', 'sleep', '30']);
  assert.ok(await until(() => /running=1/.test(status(l))), status(l));
  p.kill('SIGTERM');
  assert.ok(await until(() => p.done), 'the wrapper exits');
  assert.equal(p.done.code, 143);
  assert.match(status(l), /running=0 waiting=0/);
});

test('HEAVY_NO_SCOPE=1 says on stderr that the memory cap is not applied', { skip }, () => {
  const l = lane();
  assert.match(l.run(['verify', '--', 'true']).stderr, /HEAVY_NO_SCOPE=1: running without the 10G MemoryMax scope/);
});

test('a second job of another kind waits until the running one ends', { skip }, async () => {
  const l = lane();
  const go = path.join(l.dir, 'GO');
  const a = start(l, ['build', '--', 'sh', '-c', `while [ ! -f ${go} ]; do sleep 0.05; done`]);
  assert.ok(await until(() => /running=1/.test(status(l))), status(l));
  const b = start(l, ['install', '--', 'sh', '-c', 'echo second']);
  assert.ok(await until(() => /waiting for a install slot/.test(b.err)), b.err);
  assert.match(status(l), /running=1 waiting=1/);
  assert.equal(b.done, null);
  fs.writeFileSync(go, '');
  assert.ok(await until(() => a.done && b.done), 'both finish');
  assert.deepEqual([a.done.code, b.done.code], [0, 0]);
  assert.equal(b.out, 'second\n');
});

test('a heavy job inside a heavy job is refused at once instead of waiting for itself', { skip }, () => {
  const l = lane();
  const r = l.run(['verify', '--', process.execPath, bin, 'install', '--', 'true']);
  assert.equal(r.status, 2);
  assert.match(r.stderr, /already inside a heavy job/);
  assert.match(status(l), /running=0 waiting=0/);
});

test('a bad HEAVY_POLL_MS is refused', () => {
  const l = lane();
  for (const v of ['abc', '0', '-5']) {
    l.env.HEAVY_POLL_MS = v;
    const r = l.run(['build', '--', 'true']);
    assert.equal(r.status, 2, v);
    assert.match(r.stderr, /HEAVY_POLL_MS must be a number of at least 10/);
  }
});

test('usage errors exit 2', () => {
  const l = lane();
  assert.equal(l.run(['bogus', '--', 'true']).status, 2);
  assert.equal(l.run(['build']).status, 2);
});

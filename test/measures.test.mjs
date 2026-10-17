import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { eventRecord, formatReport, parseJsonl, parseLoadavg, parseMemAvailGb, parsePressure, queueLength, sampleRecord, weeklyReport } from '../lib/measures/measures.mjs';

const bin = (n) => path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'bin', n);

test('parsers: loadavg, pressure, MemAvailable, queue shapes', () => {
  assert.deepEqual(parseLoadavg('1.50 2.25 3.00 1/200 999\n'), { load1: 1.5, load5: 2.25, load15: 3 });
  assert.equal(parsePressure('some avg10=0.52 avg60=0.10 avg300=0.00 total=1\nfull avg10=0.00 avg60=0 avg300=0 total=0\n'), 0.52);
  assert.equal(parsePressure(null), null);
  assert.equal(parseMemAvailGb('MemTotal: 1 kB\nMemAvailable:   33554432 kB\n'), 32);
  assert.equal(queueLength([1, 2]), 2);
  assert.equal(queueLength({ queue: [1] }), 1);
  assert.equal(queueLength({ waiting: [] }), 0);
  assert.equal(queueLength({ seq: 1200, jobs: [1, 2, 3] }), 3); // the real heavy-queue shape
  assert.equal(queueLength({}), null);
  assert.throws(() => eventRecord({ now: 0, kind: 'nope' }));
  assert.throws(() => eventRecord({ now: 0, kind: 'ready', sec: 'abc' }));
  // an unreadable loadavg is not a good sample, and a sample at `to` is outside the range
  const r0 = weeklyReport({ samples: [{ t: '2026-10-12T00:00:00Z', kind: 'sample', load5: null, memAvailGb: 40 }, { t: '2026-10-19T00:00:00Z', kind: 'sample', load5: 1, memAvailGb: 40 }], from: '2026-10-12', to: '2026-10-19' });
  assert.deepEqual([r0.samples, r0.pctSamplesWithinBudget], [1, 0]);
});

const S = (t, load5, memAvailGb) => ({ t, kind: 'sample', load5, memAvailGb });
const E = (t, kind, sec) => ({ t, kind, sec });

test('weeklyReport: budget %, ready p95, T2 build, npm ci per day, seed minutes, range filter', () => {
  const samples = [
    S('2026-10-12T00:00:00Z', 10, 40), S('2026-10-12T00:05:00Z', 25, 40), S('2026-10-12T00:10:00Z', 5, 8), S('2026-10-12T00:15:00Z', 24, 16),
    S('2026-10-01T00:00:00Z', 99, 1), // outside the week
    ...[10, 20, 30, 40, 50, 60, 70, 80, 90, 100].map((s, i) => E(`2026-10-13T00:0${i % 10}:00Z`, 'ready', s)),
    E('2026-10-13T01:00:00Z', 't2-build', 600), E('2026-10-14T01:00:00Z', 't2-build', 900),
    E('2026-10-13T02:00:00Z', 'npm-ci'), E('2026-10-13T03:00:00Z', 'npm-ci'), E('2026-10-14T03:00:00Z', 'npm-ci'),
  ];
  const checks = [{ pr: 1, name: 'verify / seed demo', started_at: '2026-10-13T00:00:00Z', completed_at: '2026-10-13T00:03:30Z' }, { pr: 1, name: 'lint', started_at: '2026-10-13T00:00:00Z', completed_at: '2026-10-13T00:09:00Z' }];
  const r = weeklyReport({ samples, checks, from: '2026-10-12T00:00:00Z', to: '2026-10-19T00:00:00Z' });
  assert.equal(r.samples, 4);
  assert.equal(r.pctSamplesWithinBudget, 50);
  assert.equal(r.stackReadyP95Sec, 100);
  assert.equal(r.stackReadyCount, 10);
  assert.deepEqual(r.t2BuildSec, { count: 2, median: 600, max: 900 });
  assert.equal(r.npmCiRunsPerDay, 0.4);
  assert.equal(r.prVerifySeedMinutes, 3.5);
  assert.match(formatReport(r), /seed minutes: 3.5 \(expect 0\)/);
  const empty = weeklyReport({ samples: [], from: '2026-10-12', to: '2026-10-19' });
  assert.equal(empty.pctSamplesWithinBudget, null);
  assert.match(formatReport(empty), /n\/a/);
});

test('parseJsonl skips a torn line', () => {
  assert.equal(parseJsonl('{"a":1}\n{"b":\n').length, 1);
});

test('bins: sampler appends a sample and events from fake /proc and queue; report reads them', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'meas-'));
  const proc = path.join(dir, 'proc');
  fs.mkdirSync(path.join(proc, 'pressure'), { recursive: true });
  fs.writeFileSync(path.join(proc, 'loadavg'), '1 2 3 1/1 1\n');
  fs.writeFileSync(path.join(proc, 'pressure', 'memory'), 'some avg10=0.10 avg60=0 avg300=0 total=0\n');
  fs.writeFileSync(path.join(proc, 'meminfo'), 'MemAvailable: 33554432 kB\n');
  fs.writeFileSync(path.join(dir, 'queue.json'), '{"queue":[1,2,3]}');
  const env = { ...process.env, PROC_DIR: proc, HEAVY_QUEUE_FILE: path.join(dir, 'queue.json'), SWEEP_STATE_DIR: path.join(dir, 'state') };
  execFileSync(process.execPath, [bin('measures-sample')], { env });
  execFileSync(process.execPath, [bin('measures-sample'), '--event', 'ready', '--sec', '42'], { env });
  const lines = parseJsonl(fs.readFileSync(path.join(dir, 'state', 'samples.jsonl'), 'utf8'));
  assert.deepEqual([lines[0].kind, lines[0].load5, lines[0].memAvailGb, lines[0].queue], ['sample', 2, 32, 3]);
  assert.deepEqual([lines[1].kind, lines[1].sec], ['ready', 42]);
  assert.throws(() => execFileSync(process.execPath, [bin('measures-sample'), '--event', 'bogus'], { env, stdio: 'pipe' }));
  const to = new Date(Date.now() + 86400000).toISOString();
  const out = execFileSync(process.execPath, [bin('measures-report'), '--from', '2020-01-01', '--to', to], { env, encoding: 'utf8' });
  assert.match(out, /Stack ready p95: 42 s/);
  assert.match(out, /of 1$/m);
  fs.rmSync(dir, { recursive: true, force: true });
});

import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { installsPerDay, liveReseedMinutes, t2BuildMinutes, weeklyLines } from '../lib/measures/seed.mjs';

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'measures-seed-'));
const put = (file, text) => { fs.mkdirSync(path.dirname(file), { recursive: true }); fs.writeFileSync(file, text); };

test('reads restore.json minutes per release', () => {
  const root = tmp();
  put(path.join(root, 'aaa', 'restore.json'), JSON.stringify({ sha: 'aaa', seconds: 600, startSeconds: 60, finishedAt: '2026-10-20T00:00:00Z' }));
  put(path.join(root, 'bbb', 'restore.json'), JSON.stringify({ sha: 'bbb', seconds: 300, finishedAt: '2026-10-21T00:00:00Z' }));
  put(path.join(root, 'ccc', 'restore.json'), 'not json');
  put(path.join(root, 'ddd', 'other.txt'), 'x');
  assert.deepEqual(liveReseedMinutes(root), [{ sha: 'aaa', minutes: 11 }, { sha: 'bbb', minutes: 5 }]);
});

test('reads t2 buildSeconds as minutes', () => {
  const root = tmp();
  put(path.join(root, 'k1', 'manifest.json'), JSON.stringify({ world: 'demo', buildSeconds: 420 }));
  put(path.join(root, 'k2', 'manifest.json'), JSON.stringify({ buildSeconds: 90 }));
  put(path.join(root, 'k3', 'db.dump'), 'unfinished build: no manifest');
  const got = t2BuildMinutes(root);
  assert.deepEqual(got.map((x) => [x.key, x.world, x.minutes]).sort(), [['k1', 'demo', 7], ['k2', 'unknown', 1.5]]);
});

test('counts installs per day over 7 days', () => {
  const log = path.join(tmp(), 'installs.log');
  put(log, ['2026-10-21T01:00:00Z h1 120', '2026-10-21T09:00:00Z h2 100', '2026-10-19T09:00:00Z h3 90', '2026-10-01T09:00:00Z old 80', 'garbage', ''].join('\n'));
  const d = installsPerDay(log, 7, Date.parse('2026-10-21T12:00:00Z'));
  assert.equal(d.length, 7);
  assert.deepEqual(d[0], { day: '2026-10-15', installs: 0 });
  assert.deepEqual(d.slice(-3), [{ day: '2026-10-19', installs: 1 }, { day: '2026-10-20', installs: 0 }, { day: '2026-10-21', installs: 2 }]);
});

test('flags OVER when live reseed is above 15 or T2 above 10', () => {
  const over = weeklyLines({ liveReseed: [{ sha: 'a', minutes: 15.5 }], t2Build: [{ key: 'k', world: 'demo', minutes: 10.5 }], installs: [{ day: 'd', installs: 0 }] });
  assert.equal(over[0], 'live reseed: 15.5 min (target ≤ 15) OVER');
  assert.equal(over[1], 'T2 build: 10.5 min (target ≤ 10) OVER');
  assert.equal(over[2], 'installs/day: 0 (target ~0 for unchanged lockfiles)');
  const ok = weeklyLines({ liveReseed: [{ sha: 'a', minutes: 15 }], t2Build: [{ key: 'k', world: 'demo', minutes: 10 }], installs: [{ day: 'a', installs: 1 }, { day: 'b', installs: 2 }] });
  assert.equal(ok[0], 'live reseed: 15 min (target ≤ 15)');
  assert.equal(ok[1], 'T2 build: 10 min (target ≤ 10)');
  assert.equal(ok[2], 'installs/day: 1.5 (target ~0 for unchanged lockfiles)');
  assert.ok(!ok.join('\n').includes('OVER'));
});

test('missing sources print n/a, not 0', () => {
  const nowhere = path.join(tmp(), 'absent');
  assert.deepEqual(liveReseedMinutes(nowhere), []);
  assert.deepEqual(t2BuildMinutes(nowhere), []);
  assert.deepEqual(installsPerDay(path.join(nowhere, 'installs.log')), []);
  const lines = weeklyLines({ liveReseed: liveReseedMinutes(nowhere), t2Build: t2BuildMinutes(nowhere), installs: installsPerDay(path.join(nowhere, 'installs.log')) });
  assert.deepEqual(lines, ['live reseed: n/a (target ≤ 15)', 'T2 build: n/a (target ≤ 10)', 'installs/day: n/a (target ~0 for unchanged lockfiles)']);
});

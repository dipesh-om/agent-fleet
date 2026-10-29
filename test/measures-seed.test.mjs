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
  assert.deepEqual(liveReseedMinutes(root).map(({ sha, minutes }) => ({ sha, minutes })), [{ sha: 'aaa', minutes: 11 }, { sha: 'bbb', minutes: 5 }]);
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
  const d = installsPerDay(log, Date.parse('2026-10-15T00:00:00Z'), Date.parse('2026-10-22T00:00:00Z'));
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

test('the window drops releases and builds outside from/to, so an empty week is n/a', () => {
  const rel = tmp();
  put(path.join(rel, 'old', 'restore.json'), JSON.stringify({ seconds: 1800, finishedAt: '2026-10-01T00:00:00Z' }));
  put(path.join(rel, 'new', 'restore.json'), JSON.stringify({ seconds: 300, finishedAt: '2026-10-20T00:00:00Z' }));
  const win = { from: Date.parse('2026-10-14T00:00:00Z'), to: Date.parse('2026-10-21T00:00:00Z') };
  assert.deepEqual(liveReseedMinutes(rel, win).map((x) => x.sha), ['new']);
  assert.deepEqual(liveReseedMinutes(rel, { from: win.to, to: win.to + 86400000 }), []);
  const t2 = tmp();
  put(path.join(t2, 'k', 'manifest.json'), JSON.stringify({ buildSeconds: 1500, finishedAt: '2026-10-01T00:00:00Z' }));
  assert.deepEqual(t2BuildMinutes(t2, win), []);
  assert.equal(t2BuildMinutes(t2)[0].at, Date.parse('2026-10-01T00:00:00Z'));
});

test('installs: exclusive to, only lines inside the span, garbage tokens ignored, an empty log is 0 not n/a', () => {
  const log = path.join(tmp(), 'installs.log');
  put(log, ['2026-10-14T00:00:00Z a 1', '2026-10-20T23:59:59Z b 1', '2026-10-21T00:00:00Z c 1', '2026 d 1', '5 e 1'].join('\n'));
  const d = installsPerDay(log, Date.parse('2026-10-14T00:00:00Z'), Date.parse('2026-10-21T00:00:00Z'));
  assert.deepEqual([d[0].day, d.at(-1).day, d.length], ['2026-10-14', '2026-10-20', 7]);
  assert.equal(d.reduce((n, x) => n + x.installs, 0), 2);
  const empty = path.join(tmp(), 'installs.log');
  put(empty, '');
  assert.equal(weeklyLines({ installs: installsPerDay(empty, Date.parse('2026-10-14T00:00:00Z'), Date.parse('2026-10-21T00:00:00Z')) })[2], 'installs/day: 0 (target ~0 for unchanged lockfiles)');
});

test('the worst value in the window decides OVER; installs/day is never flagged', () => {
  const l = weeklyLines({ liveReseed: [{ minutes: 20 }, { minutes: 5 }], t2Build: [{ minutes: 12 }, { minutes: 3 }], installs: [{ day: 'a', installs: 9 }] });
  assert.equal(l[0], 'live reseed: 20 min (target ≤ 15) OVER');
  assert.equal(l[1], 'T2 build: 12 min (target ≤ 10) OVER');
  assert.ok(!l[2].includes('OVER'));
});

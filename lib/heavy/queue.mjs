// Box heavy-job queue: pure admission rules plus small state helpers.
// State helpers are NOT locked themselves; bin/heavy-run runs every mutation
// under flock (see lib/heavy/op.mjs).
import fs from 'node:fs';
import path from 'node:path';

// Sized for a 16-core, 62 GB box (resize 3 Nov 2026): at most 2 builds, 2 verifies, load5 <= 12, 20 GB free to start.
// verify went from 1 to 2 on 24 Nov 2026: nearly every reviewer run is a verify, and with one slot reviews waited 1 to 5 h
// while the box sat idle (load5 3 to 8, 42 GB free). Worst case 2 x 14G verify + 8G e2e-demo = 36 GB of 62; the load and
// memory gates below still decide every admission. Go back to 1 if load5 sits above MAX_LOAD5 with two verifies running.
// e2e-demo went from 1 to 2 the same day for the same reason: every UX review brings up a real stack through e2e-demo, and
// four of them ran one at a time (load5 7.7, 38 GB free). Worst case 2 x 8G e2e-demo + 2 x 14G verify = 44 GB of 62.
export const CAPS = { snapshot: 1, build: 2, verify: 2, install: 2, 'e2e-demo': 2, stress: 1 };
export const MEMORY_MAX = { install: '8G', build: '6G', verify: '14G', snapshot: '8G', 'e2e-demo': '8G', stress: '12G' };
export const MIN_MEM_GB = 20;
export const MAX_LOAD5 = 12;

const kindOf = (j) => (typeof j === 'string' ? j : j.kind);

export function admit({ kind, memAvailableGb, load5, running = [] }) {
  if (!(kind in CAPS)) return false;
  if (!(memAvailableGb >= MIN_MEM_GB)) return false;
  if (!(load5 <= MAX_LOAD5)) return false;
  return running.filter((j) => kindOf(j) === kind).length < CAPS[kind];
}

// Priority jobs first, then oldest first (ts, then seq as tie-break).
export function next(queue) {
  return [...queue].sort(
    (a, b) => (b.priority ? 1 : 0) - (a.priority ? 1 : 0) || a.ts - b.ts || (a.seq ?? 0) - (b.seq ?? 0),
  )[0];
}

export function readState(file) {
  try {
    const s = JSON.parse(fs.readFileSync(file, 'utf8'));
    return { seq: s.seq || 0, jobs: Array.isArray(s.jobs) ? s.jobs : [] };
  } catch {
    return { seq: 0, jobs: [] };
  }
}
function writeState(file, s) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(s, null, 2));
  fs.renameSync(tmp, file);
}

function alive(pid) {
  try { process.kill(pid, 0); return true; } catch (e) { return e.code === 'EPERM'; }
}

export function reap(file) {
  const s = readState(file);
  const jobs = s.jobs.filter((j) => alive(j.pid));
  if (jobs.length !== s.jobs.length) writeState(file, { ...s, jobs });
  return s.jobs.length - jobs.length;
}

export function enqueue(file, { id, kind, pid, priority = false, plog, now = Date.now() }) {
  if (!(kind in CAPS)) throw new Error(`unknown kind: ${kind}`);
  const s = readState(file);
  s.jobs = s.jobs.filter((j) => alive(j.pid));
  s.seq += 1;
  s.jobs.push({ id, kind, pid, priority: !!priority, state: 'waiting', ts: now, seq: s.seq });
  writeState(file, s);
  if (priority && plog) {
    fs.mkdirSync(path.dirname(plog), { recursive: true });
    fs.appendFileSync(plog, `${new Date(now).toISOString()} ${id} ${kind} pid=${pid} priority\n`);
  }
}

// Moves job `id` from waiting to running if it is next in line among waiters
// whose kind still has room, and the box has headroom. Returns true if admitted.
export function tryAdmit(file, id, { memAvailableGb, load5 }) {
  const s = readState(file);
  const before = s.jobs.length;
  s.jobs = s.jobs.filter((j) => alive(j.pid));
  const pruned = s.jobs.length !== before;
  const me = s.jobs.find((j) => j.id === id);
  if (!me) { if (pruned) writeState(file, s); return false; }
  if (me.state === 'running') return true;
  const running = s.jobs.filter((j) => j.state === 'running');
  const eligible = s.jobs.filter((j) => j.state === 'waiting' && admit({ kind: j.kind, memAvailableGb, load5, running }));
  const head = next(eligible);
  let ok = false;
  if (head && head.id === id) { me.state = 'running'; me.startedAt = Date.now(); ok = true; }
  if (ok || pruned) writeState(file, s); // a poll that changes nothing leaves the file alone
  return ok;
}

export function release(file, id) {
  const s = readState(file);
  const jobs = s.jobs.filter((j) => j.id !== id);
  if (jobs.length !== s.jobs.length) writeState(file, { ...s, jobs });
}

export function status(file, now = Date.now()) {
  const jobs = readState(file).jobs.filter((j) => alive(j.pid));
  const running = jobs.filter((j) => j.state === 'running').length;
  const waiting = jobs.length - running;
  const oldest = jobs.length ? Math.max(...jobs.map((j) => now - j.ts)) : 0;
  const sec = Math.round(oldest / 1000);
  const age = jobs.length === 0 ? '0s' : sec >= 3600 ? `${Math.floor(sec / 3600)}h${Math.floor((sec % 3600) / 60)}m` : sec >= 60 ? `${Math.floor(sec / 60)}m${sec % 60}s` : `${sec}s`;
  return `heavy: running=${running} waiting=${waiting} oldest=${age}`;
}

export function readHost() {
  const mem = fs.readFileSync('/proc/meminfo', 'utf8').match(/^MemAvailable:\s+(\d+) kB/m);
  const load = fs.readFileSync('/proc/loadavg', 'utf8').split(/\s+/);
  return { memAvailableGb: mem ? Number(mem[1]) / 1048576 : 0, load5: Number(load[1]) };
}

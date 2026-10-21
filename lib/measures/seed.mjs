// Seed measures for the weekly report (cleanup-2 Task 27): live reseed minutes, T2 build minutes, installs per day.
// Pure reads of files the other tools leave behind; nothing here calls gh, a database or the network, and a missing source is n/a, never 0.
//
//   releaseRoot/<sha>/restore.json   { sha, world, startedAt, finishedAt, seconds, steps, startSeconds? }   written by live-restore, copied back by record-restore
//   cacheRoot/<key>/manifest.json    { world?, buildSeconds, ... }                                           the T2 snapshot store
//   installs.log                     "<iso> <hash> <seconds>" per store build (deps-link)
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const LIVE_RESEED_TARGET_MIN = 15;
export const T2_BUILD_TARGET_MIN = 10;

const round = (x) => Math.round(x * 100) / 100;
const readJson = (file) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch { return null; } };
const dirs = (root) => { try { return fs.readdirSync(root, { withFileTypes: true }).filter((d) => d.isDirectory()).map((d) => d.name); } catch { return []; } };
const mtime = (file) => { try { return fs.statSync(file).mtimeMs; } catch { return 0; } };

/** One entry per release with a readable restore.json: the downtime is the restore plus the server start (`startSeconds`, when recorded). Oldest first. */
export function liveReseedMinutes(releaseRoot = path.join(os.homedir(), 'seed-cache', 'release')) {
  return dirs(releaseRoot).flatMap((sha) => {
    const file = path.join(releaseRoot, sha, 'restore.json');
    const r = readJson(file);
    if (!r || !Number.isFinite(r.seconds)) return [];
    const finished = Date.parse(r.finishedAt);
    return [{ sha, minutes: round((r.seconds + (Number.isFinite(r.startSeconds) ? r.startSeconds : 0)) / 60), at: Number.isFinite(finished) ? finished : mtime(file) }];
  }).sort((a, b) => a.at - b.at).map(({ sha, minutes }) => ({ sha, minutes }));
}

/** One entry per finished T2 build (a manifest with `buildSeconds`), oldest first. */
export function t2BuildMinutes(cacheRoot = path.join(os.homedir(), 'seed-cache', 't2')) {
  return dirs(cacheRoot).flatMap((key) => {
    const file = path.join(cacheRoot, key, 'manifest.json');
    const m = readJson(file);
    if (!m || !Number.isFinite(m.buildSeconds)) return [];
    return [{ key, world: typeof m.world === 'string' ? m.world : 'unknown', minutes: round(m.buildSeconds / 60), at: mtime(file) }];
  }).sort((a, b) => a.at - b.at).map(({ key, world, minutes }) => ({ key, world, minutes }));
}

/** Installs (lines of installs.log) per UTC day for the `days` days up to and including `now`; empty when there is no log (unknown, not 0). */
export function installsPerDay(log = path.join(os.homedir(), '.cache', 'wb-node-modules', 'installs.log'), days = 7, now = Date.now()) {
  let text;
  try { text = fs.readFileSync(log, 'utf8'); } catch { return []; }
  const counts = new Map();
  for (const line of text.split('\n')) {
    const t = Date.parse(line.split(' ')[0] ?? '');
    if (Number.isFinite(t)) counts.set(new Date(t).toISOString().slice(0, 10), (counts.get(new Date(t).toISOString().slice(0, 10)) ?? 0) + 1);
  }
  return Array.from({ length: days }, (_, i) => new Date(now - (days - 1 - i) * 86400000).toISOString().slice(0, 10)).map((day) => ({ day, installs: counts.get(day) ?? 0 }));
}

/**
 * The three report lines. `o` = { liveReseed, t2Build, installs } (the outputs above). The live and T2 lines show the latest value; installs/day is the mean over the window.
 * A line is flagged OVER when it misses its target (installs have no hard target, so that line is never flagged).
 */
export function weeklyLines(o = {}) {
  const last = (xs) => (xs && xs.length ? xs[xs.length - 1].minutes : null);
  const line = (label, v, target) => (v == null ? `${label}: n/a (target ≤ ${target})` : `${label}: ${v} min (target ≤ ${target})${v > target ? ' OVER' : ''}`);
  const days = o.installs ?? [];
  const mean = days.length ? round(days.reduce((n, d) => n + d.installs, 0) / days.length) : null;
  return [
    line('live reseed', last(o.liveReseed), LIVE_RESEED_TARGET_MIN),
    line('T2 build', last(o.t2Build), T2_BUILD_TARGET_MIN),
    `installs/day: ${mean == null ? 'n/a' : mean} (target ~0 for unchanged lockfiles)`,
  ];
}

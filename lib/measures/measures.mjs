// Weekly measures for the seed-tiers plan (Task 16): a sampler's line format and the report over them.
// Nothing here reads ~/coord or calls gh: the sampler bin passes in what it read, the report takes gh output as a file.
//
//   samples.jsonl lines (appended by bin/measures-sample):
//     {t, kind:'sample', load1, load5, load15, memPsiSome10, memAvailGb, queue}       every 5 min (timer)
//     {t, kind:'ready'|'t2-build'|'npm-ci', sec?}                                         events, given by the caller
//   checks (from gh, handed to the report): [{pr, name, started_at, completed_at}]   verify check runs; names matching /seed/i are seed time

export const LOAD_MAX = 24;
export const MEM_MIN_GB = 16;

/** Parses /proc/loadavg text. */
export function parseLoadavg(text) {
  const [a, b, c] = String(text).trim().split(/\s+/).map(Number);
  return { load1: a, load5: b, load15: c };
}

/** /proc/pressure/memory: the `some avg10=` value, or null. */
export function parsePressure(text) {
  const m = /^some .*?avg10=([\d.]+)/m.exec(String(text ?? ''));
  return m ? Number(m[1]) : null;
}

/** /proc/meminfo MemAvailable in GB, or null. */
export function parseMemAvailGb(text) {
  const m = /^MemAvailable:\s+(\d+)\s*kB/m.exec(String(text ?? ''));
  return m ? Math.round((Number(m[1]) / 1048576) * 100) / 100 : null;
}

/** Heavy queue length from queue.json: an array, or an object with a `queue`/`waiting` array; null when unknown. */
export function queueLength(json) {
  if (Array.isArray(json)) return json.length;
  for (const k of ['jobs', 'queue', 'waiting', 'pending']) if (Array.isArray(json?.[k])) return json[k].length;
  return null;
}

export function sampleRecord({ now, loadavg, pressure, meminfo, queue }) {
  return { t: new Date(now).toISOString(), kind: 'sample', ...parseLoadavg(loadavg), memPsiSome10: parsePressure(pressure), memAvailGb: parseMemAvailGb(meminfo), queue: queueLength(queue) };
}

export function eventRecord({ now, kind, sec }) {
  if (!['ready', 't2-build', 'npm-ci'].includes(kind)) throw new Error(`unknown event kind: ${kind}`);
  if (sec != null && !Number.isFinite(Number(sec))) throw new Error(`--sec must be a number: ${sec}`);
  return { t: new Date(now).toISOString(), kind, ...(sec == null ? {} : { sec: Number(sec) }) };
}

export function parseJsonl(text) {
  const out = [];
  for (const l of String(text ?? '').split('\n')) { if (!l.trim()) continue; try { out.push(JSON.parse(l)); } catch {} } // a torn last line is skipped
  return out;
}

const pct = (xs, p) => {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.min(s.length - 1, Math.ceil((p / 100) * s.length) - 1)];
};
const round = (x, d = 1) => (x == null ? null : Math.round(x * 10 ** d) / 10 ** d);

/** @param {{samples: object[], checks?: object[], from: string|number, to: string|number}} o */
export function weeklyReport({ samples, checks = [], from, to }) {
  const lo = new Date(from).getTime();
  const hi = new Date(to).getTime();
  const inRange = (t) => { const x = new Date(t).getTime(); return x >= lo && x < hi; };
  const rows = samples.filter((s) => inRange(s.t));
  const plain = rows.filter((s) => s.kind === 'sample');
  const secs = (kind) => rows.filter((s) => s.kind === kind && Number.isFinite(s.sec)).map((s) => s.sec);
  const good = plain.filter((s) => Number.isFinite(s.load5) && s.load5 <= LOAD_MAX && s.memAvailGb != null && s.memAvailGb >= MEM_MIN_GB).length;
  const days = Math.max(1, (hi - lo) / 86400000);
  const seedMin = checks.filter((c) => /seed/i.test(c.name ?? '') && c.started_at && c.completed_at && inRange(c.started_at))
    .reduce((n, c) => n + Math.max(0, (new Date(c.completed_at) - new Date(c.started_at)) / 60000), 0);
  const ready = secs('ready');
  const t2 = secs('t2-build');
  return {
    from: new Date(lo).toISOString(), to: new Date(hi).toISOString(),
    prVerifySeedMinutes: round(seedMin),
    stackReadyP95Sec: pct(ready, 95), stackReadyCount: ready.length,
    t2BuildSec: { count: t2.length, median: pct(t2, 50), max: t2.length ? Math.max(...t2) : null },
    samples: plain.length, pctSamplesWithinBudget: plain.length ? round((good / plain.length) * 100) : null,
    npmCiRunsPerDay: round(rows.filter((s) => s.kind === 'npm-ci').length / days),
  };
}

export function formatReport(r) {
  const n = (x, u = '') => (x == null ? 'n/a' : `${x}${u}`);
  return [
    `Measures ${r.from.slice(0, 10)} .. ${r.to.slice(0, 10)}`,
    `- PR verify seed minutes: ${n(r.prVerifySeedMinutes)} (expect 0)`,
    `- Stack ready p95: ${n(r.stackReadyP95Sec, ' s')} over ${r.stackReadyCount} starts`,
    `- T2 snapshot build: ${r.t2BuildSec.count} builds, median ${n(r.t2BuildSec.median, ' s')}, max ${n(r.t2BuildSec.max, ' s')}`,
    `- 5-minute samples with load5 <= ${LOAD_MAX} and >= ${MEM_MIN_GB} GB available: ${n(r.pctSamplesWithinBudget, ' %')} of ${r.samples}`,
    `- npm ci runs per day: ${n(r.npmCiRunsPerDay)}`,
  ].join('\n');
}

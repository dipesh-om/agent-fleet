// One read-only node_modules per lockfile hash (CLEAN2 Task 5). A worktree gets a "link farm": a real node_modules directory whose entries are
// hardlinks into the store (default; Turbopack refuses symlinks that leave the project root) or symlinks (DEPS_LINK_MODE=symlink), so a new worktree
// on a known lockfile needs no download and no install. Nothing here ever deletes a populated node_modules that deps-link did not create.
import crypto from 'node:crypto';
import fsp from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { execFile, spawn } from 'node:child_process';
import { promisify } from 'node:util';

const execFileP = promisify(execFile);

export const STORE_ROOT = path.join(os.homedir(), '.cache', 'wb-node-modules');
const MARKER = '.deps-link.json';
const LOCAL = new Set(['@wb', '.cache', MARKER]); // never linked into the store

const rootOf = (root) => root ?? path.join(os.homedir(), '.cache', 'wb-node-modules'); // HOME is read at call time so tests can point it elsewhere

/** sha256 over the lockfile text plus the node major the store was installed with. */
export function lockHash(lockText, nodeMajor) {
  return crypto.createHash('sha256').update(String(lockText)).update(`\nnode:${nodeMajor}`).digest('hex');
}

export const storeDir = (hash, root) => path.join(rootOf(root), hash);

/** What a caller should do for a lockfile: link at once, wait for another builder, or build. */
export function planLink({ hash, storeHas, buildLocked }) {
  void hash;
  if (storeHas) return { action: 'link' };
  return { action: buildLocked ? 'wait' : 'build' };
}

const writeAtomic = async (f, text) => { const t = `${f}.tmp-${process.pid}`; await fsp.writeFile(t, text); await fsp.rename(t, f); };
const exists = (p) => fsp.access(p).then(() => true, () => false);
const pidAlive = (pid) => { try { process.kill(pid, 0); return true; } catch (e) { return e.code === 'EPERM'; } };

/** Workspace directories (`apps/ops`, `packages/types`, ...) from the root package.json `workspaces` globs of the form `dir/*`. */
export async function workspacesOf(repo) {
  const pkg = JSON.parse(await fsp.readFile(path.join(repo, 'package.json'), 'utf8'));
  const out = [];
  for (const g of Array.isArray(pkg.workspaces) ? pkg.workspaces : pkg.workspaces?.packages ?? []) {
    if (g.endsWith('/*')) {
      const base = g.slice(0, -2);
      for (const e of await fsp.readdir(path.join(repo, base), { withFileTypes: true }).catch(() => [])) {
        if (e.isDirectory() && (await exists(path.join(repo, base, e.name, 'package.json')))) out.push(`${base}/${e.name}`);
      }
    } else if (await exists(path.join(repo, g, 'package.json'))) out.push(g);
  }
  for (const w of out) if (path.relative(repo, path.resolve(repo, w)).startsWith('..')) throw new Error(`workspace ${w} resolves outside the repository`);
  return out.sort();
}

async function chmodTree(dir, mode, fn) { // fn(stat) -> new mode; does not follow links
  for (const e of await fsp.readdir(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isSymbolicLink()) continue;
    if (e.isDirectory()) { await fsp.chmod(p, fn(await fsp.stat(p))); await chmodTree(p, mode, fn); } else await fsp.chmod(p, fn(await fsp.stat(p)));
  }
}
const readOnly = async (dir) => { await chmodTree(dir, 0, (s) => s.mode & ~0o222); await fsp.chmod(dir, (await fsp.stat(dir)).mode & ~0o222); };
// Only directories: removing a file needs write on its directory, not on the file, and in a hardlink farm the file's mode is the shared inode's.
const writableDirs = async (dir) => { await fsp.chmod(dir, (await fsp.stat(dir)).mode | 0o200); await execFileP('find', [dir, '-type', 'd', '-exec', 'chmod', 'u+w', '{}', '+']); };

/**
 * Builds the store of `hash` from the manifests of `repo`: copies package.json, package-lock.json and the workspaces' package.json into
 * `<hash>.tmp-<pid>`, runs `run({ cwd })` there (heavy-run install -- npm ci), makes it read-only, renames it into place and logs one line.
 */
export async function buildStore({ repo, hash, run, root }) {
  const base = rootOf(root);
  const tmp = path.join(base, `${hash}.tmp-${process.pid}`);
  const t0 = Date.now();
  await fsp.rm(tmp, { recursive: true, force: true });
  await fsp.mkdir(tmp, { recursive: true });
  try {
    for (const f of ['package.json', 'package-lock.json']) await fsp.copyFile(path.join(repo, f), path.join(tmp, f));
    for (const ws of await workspacesOf(repo)) {
      await fsp.mkdir(path.join(tmp, ws), { recursive: true });
      await fsp.copyFile(path.join(repo, ws, 'package.json'), path.join(tmp, ws, 'package.json'));
    }
    await run({ cwd: tmp });
    if (!(await exists(path.join(tmp, 'node_modules')))) throw new Error('the install produced no node_modules');
    await readOnly(tmp);
    await fsp.rename(tmp, storeDir(hash, root));
  } catch (e) {
    await writableDirs(tmp).catch(() => {});
    await fsp.rm(tmp, { recursive: true, force: true });
    throw e;
  }
  const seconds = Math.round((Date.now() - t0) / 100) / 10;
  await fsp.appendFile(path.join(base, 'installs.log'), `${new Date().toISOString()} ${hash} ${seconds}\n`);
  return { seconds };
}

// Locks are O_EXCL files: `<pid>\n<start ticks of pid, /proc/<pid>/stat field 22, when readable>\n<nonce>\n`. The start ticks tell a reused pid from the owner.
const startTicks = async (pid) => {
  try { const t = await fsp.readFile(`/proc/${pid}/stat`, 'utf8'); return t.slice(t.lastIndexOf(')') + 2).split(' ')[19] || null; } catch { return null; }
};
const heldLocks = new Map(); // lock path -> the exact content we wrote

/** Is the lock content `seen` (a file of age `ageMs`) dead? Returns the live owner's pid ('?' for a young file whose owner has not written yet) or null when stale. */
async function liveOwner(seen, ageMs) {
  const [pidS, ticks] = seen.split('\n');
  const pid = Number(pidS) || 0;
  if (!pid) return ageMs > 60000 ? null : '?'; // never take a pid-less file younger than 60 s: its owner may be between open and write
  if (!pidAlive(pid)) return null;
  const now = ticks ? await startTicks(pid) : null;
  return now && now !== ticks ? null : String(pid);
}

/**
 * One try at a lock file. 'held' = we own it; 'busy' = a live owner has it; 'retry' = a stale lock was judged and removed (or changed under us), try again.
 * A takeover removes the file only if it is still byte-identical to what was judged stale, then the next try is a plain O_EXCL create.
 */
export async function tryLock(lock) {
  const ticks = await startTicks(process.pid);
  const content = `${process.pid}\n${ticks ?? ''}\n${crypto.randomBytes(8).toString('hex')}\n`;
  try {
    const fh = await fsp.open(lock, 'wx', 0o600);
    try { await fh.writeFile(content); } finally { await fh.close(); }
    heldLocks.set(lock, content);
    return 'held';
  } catch (e) { if (e.code !== 'EEXIST') throw e; }
  const seen = await fsp.readFile(lock, 'utf8').catch((e) => (e.code === 'ENOENT' ? null : '')); // '' also for a legacy directory lock
  if (seen === null) return 'retry';
  const age = Date.now() - ((await fsp.stat(lock).catch(() => null))?.mtimeMs ?? Date.now());
  if (await liveOwner(seen, age)) return 'busy';
  if ((await fsp.readFile(lock, 'utf8').catch(() => null)) === seen) await fsp.rm(lock, { recursive: true, force: true });
  return 'retry';
}
/** Releases a lock taken with tryLock, unless someone else holds it now. */
export async function unlock(lock) {
  const mine = heldLocks.get(lock);
  heldLocks.delete(lock);
  if (mine && (await fsp.readFile(lock, 'utf8').catch(() => null)) === mine) await fsp.rm(lock, { force: true });
}
/** The pid of a live process holding `lock` (without taking or changing anything), else null. */
export async function lockHolder(lock) {
  const seen = await fsp.readFile(lock, 'utf8').catch(() => null);
  if (seen === null) return null;
  return liveOwner(seen, Date.now() - ((await fsp.stat(lock).catch(() => null))?.mtimeMs ?? Date.now()));
}

/** The store of `hash`, built when missing. One process builds; others wait on `<hash>.lock` (a stale lock of a dead pid is taken over). */
export async function ensureStore({ repo, hash, run, root, pollMs = 100, timeoutMs = 3 * 3600 * 1000 }) {
  const base = rootOf(root);
  await fsp.mkdir(base, { recursive: true });
  const dir = storeDir(hash, root);
  const lock = path.join(base, `${hash}.lock`);
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const storeHas = await exists(dir);
    let held = false;
    if (!storeHas) {
      const got = await tryLock(lock);
      if (got === 'retry') continue;
      held = got === 'held';
    }
    const { action } = planLink({ hash, storeHas, buildLocked: !storeHas && !held });
    if (action === 'link') return { dir, built: false };
    if (action === 'build') {
      try {
        if (await exists(dir)) return { dir, built: false }; // someone finished between our check and our lock
        const { seconds } = await buildStore({ repo, hash, run, root });
        return { dir, built: true, seconds };
      } finally {
        if (held) await unlock(lock); // never removes a lock someone else took over
      }
    }
    if (Date.now() > deadline) throw new Error(`timed out waiting for the store build of ${hash.slice(0, 12)}`);
    await new Promise((r) => setTimeout(r, pollMs));
  }
}

const WT_LOCK = '.deps-link.lock';
/**
 * Where the lock of a worktree lives: in its own git dir (`deps-link.lock`), so it never shows in the working tree. Only when git cannot say (not a repo, or
 * the directory is not the top level of the repo that contains it) it is `<worktree>/.deps-link.lock`, and then `.deps-link.lock*` is added to info/exclude.
 */
export async function worktreeLockPath(worktree, { exclude = true } = {}) {
  const git = async (...args) => (await execFileP('git', args, { cwd: worktree })).stdout.trim();
  try {
    const top = await git('rev-parse', '--show-toplevel');
    const gitDir = await git('rev-parse', '--absolute-git-dir');
    if ((await fsp.realpath(top)) === (await fsp.realpath(worktree))) return path.join(gitDir, 'deps-link.lock');
  } catch { /* fall through */ }
  if (exclude) {
    try {
      const ex = await git('rev-parse', '--path-format=absolute', '--git-path', 'info/exclude');
      const have = await fsp.readFile(ex, 'utf8').catch(() => '');
      if (!have.split('\n').includes(`${WT_LOCK}*`)) {
        await fsp.mkdir(path.dirname(ex), { recursive: true });
        await fsp.appendFile(ex, `${have && !have.endsWith('\n') ? '\n' : ''}${WT_LOCK}*\n`);
      }
    } catch { /* no git: nothing to exclude from */ }
  }
  return path.join(worktree, WT_LOCK);
}

/** Runs fn while holding the worktree's lock. A stale lock is taken over; a live holder is waited for up to timeoutMs, then this throws. */
export async function withWorktreeLock(worktree, fn, { pollMs = 100, timeoutMs = Number(process.env.DEPS_LINK_WT_LOCK_TIMEOUT_MS) || 600000 } = {}) {
  const lock = await worktreeLockPath(worktree);
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const got = await tryLock(lock);
    if (got === 'held') break;
    if (got === 'busy') {
      if (Date.now() > deadline) {
        const pid = (await fsp.readFile(lock, 'utf8').catch(() => '?')).split('\n')[0];
        throw new Error(`another deps-link (pid ${pid}) is working on ${worktree}; gave up after ${Math.round(timeoutMs / 1000)} s (remove ${lock} if that process is gone)`);
      }
      await new Promise((r) => setTimeout(r, pollMs));
    }
  }
  try { return await fn(); } finally { await unlock(lock); }
}

export const MODES = ['symlink', 'hardlink'];

// symlink: one link per top-level entry (instant). hardlink: the entry's directories are recreated in the worktree and every file is a hard link to the
// store's file (`cp -al`, a couple of seconds, no extra disk); files share the store's read-only inode, so a write to a package file still fails with EACCES.
// Hardlink mode exists because Turbopack refuses symlinks that point outside the project root.
async function farm(storeNm, nm, wbLinks, mode) {
  await fsp.mkdir(nm, { recursive: true });
  if (!wbLinks) await fsp.writeFile(path.join(nm, MARKER), '{"nested":true}\n'); // a nested node_modules is only ever removed again if it carries this
  let links = 0;
  for (const e of await fsp.readdir(storeNm)) {
    if (LOCAL.has(e)) continue;
    if (mode === 'hardlink') {
      await execFileP('cp', ['-al', '--no-dereference', path.join(storeNm, e), path.join(nm, e)]);
      // the copied directories are the worktree's own (only files are shared): make them writable so the worktree can remove or replace a package
      await execFileP('find', [path.join(nm, e), '-type', 'd', '-exec', 'chmod', 'u+w', '{}', '+']);
    }
    else await fsp.symlink(path.join(storeNm, e), path.join(nm, e));
    links++;
  }
  await fsp.mkdir(path.join(nm, '.cache'), { recursive: true });
  if (wbLinks) {
    await fsp.mkdir(path.join(nm, '@wb'), { recursive: true });
    for (const [name, target] of wbLinks) { await fsp.symlink(target, path.join(nm, '@wb', name)); links++; }
  }
  return links;
}

/** The farm of `worktree` over `store` (a store directory): top-level and per-workspace node_modules; `@wb/*` point at the worktree's own packages. */
export async function linkFarm({ store, worktree, workspaces, hash, mode = 'symlink' }) {
  if (!MODES.includes(mode)) throw new Error(`unknown mode ${mode} (${MODES.join(', ')})`);
  const nm = path.join(worktree, 'node_modules');
  await fsp.utimes(store, new Date(), new Date()).catch(() => {}); // tells --gc this store was just used
  const existing = await fsp.readdir(nm).catch(() => null);
  const ours = !!existing && existing.includes(MARKER);
  if (existing && existing.length && !ours) {
    throw new Error(`${nm} is a populated node_modules that deps-link did not create; remove it yourself first (deps-link never deletes it)`);
  }
  for (const ws of workspaces) { // nested node_modules follow the same rule: only a farm of ours may be replaced
    const nested = path.join(worktree, ws, 'node_modules');
    const have = await fsp.readdir(nested).catch(() => []);
    if (have.length && (!ours || !have.includes(MARKER))) throw new Error(`${nested} is populated and was not created by deps-link; remove it yourself first`);
    // an interrupted `cp -al` leaves the store's read-only directory modes behind; rm needs them writable (dirs only: file inodes stay shared)
    if (have.length) { await writableDirs(nested); await fsp.rm(nested, { recursive: true, force: true }); }
  }
  if (existing) { await writableDirs(nm); await fsp.rm(nm, { recursive: true, force: true }); }
  // the marker goes in first, so a farm that fails half-way is still recognised as ours and replaced by the next run
  await fsp.mkdir(nm, { recursive: true });
  await writeAtomic(path.join(nm, MARKER), `${JSON.stringify({ hash, mode, partial: true })}\n`);
  const wb = [];
  for (const ws of workspaces) {
    const name = JSON.parse(await fsp.readFile(path.join(worktree, ws, 'package.json'), 'utf8')).name ?? '';
    if (name.startsWith('@wb/')) wb.push([name.slice(4), path.join(worktree, ws)]);
  }
  let links = await farm(path.join(store, 'node_modules'), nm, wb, mode);
  for (const ws of workspaces) {
    const sub = path.join(store, ws, 'node_modules');
    if (await exists(sub)) links += await farm(sub, path.join(worktree, ws, 'node_modules'), null, mode);
  }
  await writeAtomic(path.join(nm, MARKER), `${JSON.stringify({ hash, mode, workspaces, linkedAt: new Date().toISOString() })}\n`);
  return { links };
}

export const readMarker = async (worktree) => JSON.parse(await fsp.readFile(path.join(worktree, 'node_modules', MARKER), 'utf8').catch(() => 'null'));

const sameInode = ({ ino: i1, dev: d1 }, { ino: i2, dev: d2 }) => i1 === i2 && d1 === d2;
const CAP = 20; // problems listed per kind; the rest are counted
const capped = (list, what) => (list.length > CAP ? [...list.slice(0, CAP), `... and ${list.length - CAP} more ${what}`] : list);
// at most 64 readdir/lstat calls in flight; a slot is never held while waiting for children, so recursion cannot deadlock
const LIMIT = 64;
let active = 0;
const waiting = [];
const slot = async (fn) => {
  if (active >= LIMIT) await new Promise((r) => waiting.push(r));
  active++;
  try { return await fn(); } finally { active--; waiting.shift()?.(); }
};

/**
 * Walks the store tree `sdir` against the farm `fdir` (readdir + lstat only, no file contents; lstat only for files and links, directories come from the
 * dirents). Hardlink farms: every store entry must exist in the farm with the same dev+ino (directories are the worktree's own, so they only have to exist).
 * Always: a store file with a write bit is reported. Extra entries are reported at the top level only (not dot-prefixed ones); deeper, the worktree's own
 * files are legitimate. With `sample`, files below the top level are visited only up to a per-entry budget.
 */
async function compareTree(sdir, fdir, rel, { hard, top, out, budget, sample }) {
  const sents = await slot(() => fsp.readdir(sdir, { withFileTypes: true }));
  let fmap = null;
  if (hard) {
    const fents = await slot(() => fsp.readdir(fdir, { withFileTypes: true })).catch(() => null);
    if (!fents) { out.missing.push(rel); return; }
    fmap = new Map(fents.map((e) => [e.name, e]));
    if (top) {
      const names = new Set(sents.map((e) => e.name));
      for (const n of fmap.keys()) if (!n.startsWith('.') && !LOCAL.has(n) && !names.has(n)) out.extra.push(`${rel}/${n}`);
    }
  }
  const perEntry = sample ? Math.max(3, Math.floor(sample / (sents.length || 1))) : 0;
  await Promise.all(sents.map(async (e) => {
    if (top && LOCAL.has(e.name)) return;
    const r = `${rel}/${e.name}`;
    const sp = path.join(sdir, e.name);
    const fp = path.join(fdir, e.name);
    const bud = top && sample ? { left: perEntry } : budget;
    if (e.isDirectory()) {
      if (hard) {
        const fe = fmap.get(e.name);
        if (!fe) { out.missing.push(r); return; }
        if (!fe.isDirectory()) { out.different.push(r); return; }
      }
      if (bud && bud.left <= 0) return;
      await compareTree(sp, fp, r, { hard, top: false, out, budget: bud, sample });
      return;
    }
    if (bud && !top) { if (bud.left <= 0) return; bud.left--; }
    const st = await slot(() => fsp.lstat(sp));
    if (!st.isSymbolicLink() && st.mode & 0o222) out.writable.push(r);
    if (!hard) return;
    if (!fmap.has(e.name)) { out.missing.push(r); return; }
    const ft = await slot(() => fsp.lstat(fp)).catch(() => null);
    if (!ft) out.missing.push(r);
    else if (!sameInode(ft, st)) out.different.push(r);
  }));
}

/** What to tell the user for these problems: relink when the lockfile or store moved on, detach when the farm itself no longer matches its store. */
export function hintFor(problems, worktree) {
  if (!problems.length || problems.some((p) => p.startsWith('no .deps-link.json'))) return null;
  if (problems.every((p) => /^(lockfile changed|the farm is half-built|the store \S+ no longer exists)/.test(p))) return `run \`deps-link ${worktree}\` to relink`;
  return `never run npm install in a linked worktree; run \`deps-link --detach ${worktree}\` for a private install`;
}

/**
 * Problems of an existing farm (empty = fine): a changed lockfile, a farm that differs from its store (missing / different / extra), a writable store file.
 * `sample` (a number of files) bounds the walk for the fast path: all top-level entries, but only a per-entry share of the files below them.
 */
export async function check(worktree, { root, nodeMajor = process.versions.node.split('.')[0], sample = 0 } = {}) {
  const problems = [];
  const marker = await readMarker(worktree);
  if (!marker) return ['no .deps-link.json: node_modules is not a deps-link farm'];
  if (marker.partial) return ['the farm is half-built (a previous deps-link run failed); run deps-link again'];
  const now = lockHash(await fsp.readFile(path.join(worktree, 'package-lock.json'), 'utf8'), nodeMajor);
  if (now !== marker.hash) return [`lockfile changed: linked ${marker.hash.slice(0, 12)}, now ${now.slice(0, 12)}`];
  const store = storeDir(marker.hash, root);
  if (!(await exists(store))) return [`the store ${marker.hash.slice(0, 12)} no longer exists`];
  const hard = marker.mode === 'hardlink';
  const out = { missing: [], different: [], extra: [], writable: [] };
  const workspaces = marker.workspaces ?? (await workspacesOf(worktree).catch(() => [])); // a marker from before the list was recorded
  for (const rel of ['node_modules', ...workspaces.map((w) => `${w}/node_modules`)]) {
    if (!(await exists(path.join(store, rel)))) continue; // a workspace without its own node_modules in the store
    if (!hard && rel === 'node_modules') { // symlink farm: each top-level entry must be a link into the store
      const nm = path.join(worktree, rel);
      for (const e of (await fsp.readdir(nm)).filter((x) => !LOCAL.has(x))) {
        const real = await fsp.realpath(path.join(nm, e)).catch(() => null);
        if (!(await fsp.lstat(path.join(nm, e))).isSymbolicLink() || !real || !real.startsWith(`${store}${path.sep}`)) problems.push(`${e} is not a link into the store`);
      }
    }
    await compareTree(path.join(store, rel), path.join(worktree, rel), rel, { hard, top: true, out, sample });
  }
  out.missing.sort(); out.different.sort(); out.extra.sort(); out.writable.sort();
  problems.push(...capped(out.missing.map((x) => `${x} is missing from the farm (not hard-linked from the store)`), 'missing'));
  problems.push(...capped(out.different.map((x) => `${x} is different: not a hard link to the store file`), 'different'));
  problems.push(...capped(out.extra.map((x) => `${x} is extra: not in the store`), 'extra'));
  // npm (bin-links) and `chmod -R u+w` act on the shared inodes of a hardlink farm, so the full walk looks at every store file
  if (out.writable.length) problems.push(`the store has ${out.writable.length} writable file(s) (${out.writable.slice(0, 3).join(', ')}): something ran chmod or npm inside a linked worktree; remove and rebuild the store, and run \`deps-link --detach <worktree>\` before any npm install`);
  return problems;
}

const defaultRun = ({ cwd }) => new Promise((resolve, reject) => {
  const bin = process.env.DEPS_LINK_HEAVY_RUN || 'heavy-run';
  const p = spawn(bin, ['install', '--', 'npm', 'ci'], { cwd, stdio: 'inherit' });
  p.on('error', reject);
  p.on('exit', (c) => (c === 0 ? resolve() : reject(new Error(`${bin} install -- npm ci exited ${c}`))));
});
export { defaultRun };

/** Replaces the farm with a private install (`heavy-run install -- npm ci`), so the worktree may `npm install` and write freely. */
export async function detach(worktree, { run = defaultRun } = {}) {
  const marker = await readMarker(worktree);
  if (!marker) throw new Error('node_modules is not a deps-link farm; nothing to detach');
  await writableDirs(path.join(worktree, 'node_modules')); // a farm left by an interrupted `cp -al` may keep read-only directories
  await fsp.rm(path.join(worktree, 'node_modules'), { recursive: true, force: true });
  for (const ws of await workspacesOf(worktree)) {
    const nested = path.join(worktree, ws, 'node_modules');
    if (await exists(path.join(nested, MARKER))) { await writableDirs(nested); await fsp.rm(nested, { recursive: true, force: true }); } // only a nested farm of ours
  }
  await run({ cwd: worktree });
}

/** Hashes to remove: not in use by a worktree, and not among the `newest` stores (by modification time). */
export async function retainStores({ inUse, newest = 5, root }) {
  const base = rootOf(root);
  const stores = [];
  for (const e of await fsp.readdir(base, { withFileTypes: true }).catch(() => [])) {
    if (e.isDirectory() && /^[0-9a-f]{64}$/.test(e.name)) stores.push({ hash: e.name, t: (await fsp.stat(path.join(base, e.name))).mtimeMs });
  }
  const keep = new Set(stores.sort((a, b) => b.t - a.t).slice(0, newest).map((s) => s.hash));
  const recent = Date.now() - 24 * 3600 * 1000; // a store linked in the last day may belong to a worktree whose marker --gc has not seen yet
  return stores.filter((s) => !keep.has(s.hash) && !inUse.has(s.hash) && s.t < recent).map((s) => s.hash);
}

/** Hashes that worktrees under `dirs` (each a worktree, or a directory of worktrees) link to; reads only their .deps-link.json. */
export async function scanInUse(dirs) {
  const used = new Set();
  const visit = async (d) => { const m = await readMarker(d); if (m?.hash) used.add(m.hash); };
  for (const d of dirs) {
    await visit(d);
    for (const e of await fsp.readdir(d, { withFileTypes: true }).catch(() => [])) if (e.isDirectory()) await visit(path.join(d, e.name));
  }
  return used;
}

export async function removeStore(hash, root) {
  if (!/^[0-9a-f]{64}$/.test(hash)) throw new Error(`not a store hash: ${hash}`);
  const dir = storeDir(hash, root);
  const trash = `${dir}.trash-${process.pid}`; // rename first: a half-deleted store must never keep the name of a complete one
  await fsp.rename(dir, trash);
  await writableDirs(trash);
  await fsp.rm(trash, { recursive: true, force: true });
}

/**
 * removeStore under the store's own lock (the one ensureStore holds while building). Under the lock the decision is re-made: a store modified within 24 h,
 * or one `recheck()` (a fresh scanInUse) says is in use, is kept. Returns false, removing nothing, when it is kept or a live process holds the lock.
 */
export async function removeStoreLocked(hash, root, { recheck } = {}) {
  const lock = path.join(rootOf(root), `${hash}.lock`);
  let got = await tryLock(lock);
  if (got === 'retry') got = await tryLock(lock);
  if (got !== 'held') return false;
  try {
    const st = await fsp.stat(storeDir(hash, root)).catch(() => null);
    if (!st || st.mtimeMs > Date.now() - 24 * 3600 * 1000) return false;
    if (recheck && (await recheck()).has(hash)) return false;
    await removeStore(hash, root);
    return true;
  } finally { await unlock(lock); }
}

/** Leftovers of killed builds and removals (`<hash>.tmp-<pid>`, `<hash>.trash-<pid>`) whose pid is dead. */
export async function sweepLeftovers(root) {
  const base = rootOf(root);
  let n = 0;
  for (const e of await fsp.readdir(base, { withFileTypes: true }).catch(() => [])) {
    const st = /^[0-9a-f]{64}\.lock\.stale-(\d+)$/.exec(e.name); // leftovers of the older rename-based takeover
    if (st && !pidAlive(Number(st[1]))) { await fsp.rm(path.join(base, e.name), { recursive: true, force: true }); n++; continue; }
    const m = /^[0-9a-f]{64}\.(?:tmp|trash)-(\d+)$/.exec(e.name);
    if (!m || !e.isDirectory() || pidAlive(Number(m[1]))) continue;
    await writableDirs(path.join(base, e.name)).catch(() => {});
    await fsp.rm(path.join(base, e.name), { recursive: true, force: true });
    n++;
  }
  return n;
}

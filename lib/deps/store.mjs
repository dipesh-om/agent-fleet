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

/**
 * One try at a directory lock (`mkdir` + `pid` file). 'held' = we own it; 'busy' = a live owner has it; 'retry' = a stale lock (dead owner, or an owner
 * that died before writing its pid) was just removed, try again. rename is atomic: of several processes that find the same stale lock exactly one takes it.
 */
export async function tryLock(lock) {
  try { await fsp.mkdir(lock); await fsp.writeFile(path.join(lock, 'pid'), String(process.pid)); return 'held'; } catch (e) {
    if (e.code !== 'EEXIST') throw e;
  }
  const pid = Number(await fsp.readFile(path.join(lock, 'pid'), 'utf8').catch(() => 0));
  const age = Date.now() - ((await fsp.stat(lock).catch(() => null))?.mtimeMs ?? Date.now());
  if ((pid && !pidAlive(pid)) || (!pid && age > 60000)) {
    await fsp.rename(lock, `${lock}.stale-${process.pid}`).then(() => fsp.rm(`${lock}.stale-${process.pid}`, { recursive: true, force: true }), () => {});
    return 'retry';
  }
  return 'busy';
}
/** Releases a lock taken with tryLock, unless someone else took it over meanwhile. */
export async function unlock(lock) {
  if ((await fsp.readFile(path.join(lock, 'pid'), 'utf8').catch(() => '')) === String(process.pid)) await fsp.rm(lock, { recursive: true, force: true });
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
 * Runs fn while holding the worktree's lock (`<worktree>/.deps-link.lock`, outside node_modules because linking replaces node_modules). A stale lock is
 * taken over like the store lock; a live holder is waited for up to timeoutMs, then this throws.
 */
export async function withWorktreeLock(worktree, fn, { pollMs = 100, timeoutMs = Number(process.env.DEPS_LINK_WT_LOCK_TIMEOUT_MS) || 600000 } = {}) {
  const lock = path.join(worktree, WT_LOCK);
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const got = await tryLock(lock);
    if (got === 'held') break;
    if (got === 'busy') {
      if (Date.now() > deadline) {
        const pid = await fsp.readFile(path.join(lock, 'pid'), 'utf8').catch(() => '?');
        throw new Error(`another deps-link (pid ${pid.trim()}) is working on ${worktree}; gave up after ${Math.round(timeoutMs / 1000)} s (remove ${lock} if that process is gone)`);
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
    if (have.length) await fsp.rm(nested, { recursive: true, force: true });
  }
  if (existing) await fsp.rm(nm, { recursive: true, force: true });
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

/**
 * Walks the store tree `sdir` (readdir + lstat only, no file contents) against the farm `fdir`. Hardlink farms: every store entry must exist in the farm
 * with the same dev+ino (directories are the worktree's own, so they only have to exist). Always: a store file with a write bit is reported.
 * Extra entries are reported at the top level only; deeper, the worktree's own files are legitimate.
 */
async function compareTree(sdir, fdir, rel, { hard, top, out }) {
  for (const e of await fsp.readdir(sdir, { withFileTypes: true })) {
    if (top && LOCAL.has(e.name)) continue;
    const r = `${rel}/${e.name}`;
    const sp = path.join(sdir, e.name);
    const st = await fsp.lstat(sp);
    if (!st.isSymbolicLink() && !st.isDirectory() && st.mode & 0o222) out.writable.push(r);
    const fp = path.join(fdir, e.name);
    let ft = null;
    if (hard) {
      ft = await fsp.lstat(fp).catch(() => null);
      if (!ft) { out.missing.push(r); continue; }
    }
    if (st.isDirectory()) { if (!hard || ft.isDirectory()) await compareTree(sp, fp, r, { hard, top: false, out }); else out.different.push(r); }
    else if (hard && !sameInode(ft, st)) out.different.push(r);
  }
  if (hard && top) for (const n of await fsp.readdir(fdir)) if (!LOCAL.has(n) && !(await exists(path.join(sdir, n)))) out.extra.push(`${rel}/${n}`);
}

/** Problems of an existing farm (empty = fine): a changed lockfile, a farm that differs from its store (missing / different / extra), a writable store file. */
export async function check(worktree, { root, nodeMajor = process.versions.node.split('.')[0] } = {}) {
  const problems = [];
  const marker = await readMarker(worktree);
  if (!marker) return ['no .deps-link.json: node_modules is not a deps-link farm'];
  if (marker.partial) return ['the farm is half-built (a previous deps-link run failed); run deps-link again'];
  const now = lockHash(await fsp.readFile(path.join(worktree, 'package-lock.json'), 'utf8'), nodeMajor);
  if (now !== marker.hash) problems.push(`lockfile changed: linked ${marker.hash.slice(0, 12)}, now ${now.slice(0, 12)}`);
  const store = storeDir(marker.hash, root);
  if (!(await exists(store))) { problems.push(`the store ${marker.hash.slice(0, 12)} no longer exists`); return problems; }
  const hard = marker.mode === 'hardlink';
  const out = { missing: [], different: [], extra: [], writable: [] };
  const farms = ['node_modules', ...(marker.workspaces ?? []).map((w) => `${w}/node_modules`)];
  for (const rel of farms) {
    if (!(await exists(path.join(store, rel)))) continue; // a workspace without its own node_modules in the store
    if (hard && !(await exists(path.join(worktree, rel)))) { out.missing.push(rel); continue; }
    if (!hard && rel === 'node_modules') { // symlink farm: each top-level entry must be a link into the store
      const nm = path.join(worktree, rel);
      for (const e of (await fsp.readdir(nm)).filter((x) => !LOCAL.has(x))) {
        const real = await fsp.realpath(path.join(nm, e)).catch(() => null);
        if (!(await fsp.lstat(path.join(nm, e))).isSymbolicLink() || !real || !real.startsWith(`${store}${path.sep}`)) problems.push(`${e} is not a link into the store`);
      }
    }
    await compareTree(path.join(store, rel), path.join(worktree, rel), rel, { hard, top: true, out });
  }
  problems.push(...capped(out.missing.map((x) => `${x} is missing from the farm (not hard-linked from the store)`), 'missing'));
  problems.push(...capped(out.different.map((x) => `${x} is different: not a hard link to the store file`), 'different'));
  problems.push(...capped(out.extra.map((x) => `${x} is extra: not in the store`), 'extra'));
  // npm (bin-links) and `chmod -R u+w` act on the shared inodes of a hardlink farm, so look at every store file, not a sample
  if (out.writable.length) problems.push(`the store has ${out.writable.length} writable file(s) (${capped(out.writable, 'writable').slice(0, 3).join(', ')}): something ran chmod or npm inside a linked worktree; remove and rebuild the store, and run \`deps-link --detach <worktree>\` before any npm install`);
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
  await fsp.rm(path.join(worktree, 'node_modules'), { recursive: true, force: true });
  for (const ws of await workspacesOf(worktree)) {
    const nested = path.join(worktree, ws, 'node_modules');
    if (await exists(path.join(nested, MARKER))) await fsp.rm(nested, { recursive: true, force: true }); // only a nested farm of ours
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

/** removeStore under the store's own lock (the one ensureStore holds while building). Returns false, removing nothing, when a live process holds it. */
export async function removeStoreLocked(hash, root) {
  const lock = path.join(rootOf(root), `${hash}.lock`);
  let got = await tryLock(lock);
  if (got === 'retry') got = await tryLock(lock);
  if (got !== 'held') return false;
  try { await removeStore(hash, root); return true; } finally { await unlock(lock); }
}

/** Leftovers of killed builds and removals (`<hash>.tmp-<pid>`, `<hash>.trash-<pid>`) whose pid is dead. */
export async function sweepLeftovers(root) {
  const base = rootOf(root);
  let n = 0;
  for (const e of await fsp.readdir(base, { withFileTypes: true }).catch(() => [])) {
    const m = /^[0-9a-f]{64}\.(?:tmp|trash)-(\d+)$/.exec(e.name);
    if (!m || !e.isDirectory() || pidAlive(Number(m[1]))) continue;
    await writableDirs(path.join(base, e.name)).catch(() => {});
    await fsp.rm(path.join(base, e.name), { recursive: true, force: true });
    n++;
  }
  return n;
}

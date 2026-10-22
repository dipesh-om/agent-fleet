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
      try { await fsp.mkdir(lock); await fsp.writeFile(path.join(lock, 'pid'), String(process.pid)); held = true; } catch (e) {
        if (e.code !== 'EEXIST') throw e;
        const pid = Number(await fsp.readFile(path.join(lock, 'pid'), 'utf8').catch(() => 0));
        const age = Date.now() - ((await fsp.stat(lock).catch(() => null))?.mtimeMs ?? Date.now());
        if ((pid && !pidAlive(pid)) || (!pid && age > 60000)) { // dead owner, or a lock whose owner died before writing its pid
          // rename is atomic: of several processes that find the same stale lock exactly one takes it over, the rest just retry
          await fsp.rename(lock, `${lock}.stale-${process.pid}`).then(() => fsp.rm(`${lock}.stale-${process.pid}`, { recursive: true, force: true }), () => {});
          continue;
        }
      }
    }
    const { action } = planLink({ hash, storeHas, buildLocked: !storeHas && !held });
    if (action === 'link') return { dir, built: false };
    if (action === 'build') {
      try {
        if (await exists(dir)) return { dir, built: false }; // someone finished between our check and our lock
        const { seconds } = await buildStore({ repo, hash, run, root });
        return { dir, built: true, seconds };
      } finally {
        if (held && (await fsp.readFile(path.join(lock, 'pid'), 'utf8').catch(() => '')) === String(process.pid)) await fsp.rm(lock, { recursive: true, force: true }); // never remove a lock someone else took over
      }
    }
    if (Date.now() > deadline) throw new Error(`timed out waiting for the store build of ${hash.slice(0, 12)}`);
    await new Promise((r) => setTimeout(r, pollMs));
  }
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
  await writeAtomic(path.join(nm, MARKER), `${JSON.stringify({ hash, mode, linkedAt: new Date().toISOString() })}\n`);
  return { links };
}

export const readMarker = async (worktree) => JSON.parse(await fsp.readFile(path.join(worktree, 'node_modules', MARKER), 'utf8').catch(() => 'null'));

async function firstFile(p) {
  const st = await fsp.lstat(p).catch(() => null);
  if (!st) return null;
  if (!st.isDirectory()) return p;
  for (const e of await fsp.readdir(p)) { const f = await firstFile(path.join(p, e)); if (f) return f; }
  return null;
}
async function sameFile(a, b) {
  const [x, y] = await Promise.all([fsp.lstat(a).catch(() => null), fsp.lstat(b).catch(() => null)]);
  if (!x || !y) return false;
  const { ino: i1, dev: d1 } = x;
  const { ino: i2, dev: d2 } = y;
  return i1 === i2 && d1 === d2;
}

/** Problems of an existing farm (empty = fine): a changed lockfile, an entry that does not link into its store, a writable store file (sampled). */
export async function check(worktree, { root, nodeMajor = process.versions.node.split('.')[0] } = {}) {
  const problems = [];
  const marker = await readMarker(worktree);
  if (!marker) return ['no .deps-link.json: node_modules is not a deps-link farm'];
  if (marker.partial) return ['the farm is half-built (a previous deps-link run failed); run deps-link again'];
  const now = lockHash(await fsp.readFile(path.join(worktree, 'package-lock.json'), 'utf8'), nodeMajor);
  if (now !== marker.hash) problems.push(`lockfile changed: linked ${marker.hash.slice(0, 12)}, now ${now.slice(0, 12)}`);
  const store = storeDir(marker.hash, root);
  if (!(await exists(store))) { problems.push(`the store ${marker.hash.slice(0, 12)} no longer exists`); return problems; }
  const nm = path.join(worktree, 'node_modules');
  const entries = (await fsp.readdir(nm)).filter((e) => !LOCAL.has(e));
  const hard = marker.mode === 'hardlink';
  for (const e of entries) {
    const p = path.join(nm, e);
    if (hard) {
      // the store's first file of this entry must be the same inode as the worktree's copy of it
      const g = await firstFile(path.join(store, 'node_modules', e));
      if (g && !(await sameFile(path.join(nm, path.relative(path.join(store, 'node_modules'), g)), g))) problems.push(`${e} is not a hard link into the store`);
      continue;
    }
    const real = await fsp.realpath(p).catch(() => null);
    if (!(await fsp.lstat(p)).isSymbolicLink() || !real || !real.startsWith(`${store}${path.sep}`)) problems.push(`${e} is not a link into the store`);
  }
  // npm (bin-links) and `chmod -R u+w` act on the shared inodes of a hardlink farm, so look at every store file, not a sample
  const { stdout } = await execFileP('find', [store, '-type', 'f', '-perm', '/222', '-print', '-quit']);
  if (stdout.trim()) problems.push(`the store has a writable file (${path.relative(store, stdout.trim())}): something ran chmod or npm inside a linked worktree; remove and rebuild the store`);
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

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as store from '../lib/deps/store.mjs';
import { buildStore, check, detach, ensureStore, linkFarm, lockHash, planLink, removeStore, retainStores, scanInUse, sweepLeftovers, storeDir, workspacesOf } from '../lib/deps/store.mjs';

const BIN = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'deps-link');

async function fixture(lock = 'lock v1') {
  const dir = await fsp.mkdtemp(path.join(os.tmpdir(), 'deps-'));
  const repo = path.join(dir, 'repo');
  for (const [ws, name] of [['apps/ops', '@wb/ops'], ['packages/types', '@wb/types']]) {
    await fsp.mkdir(path.join(repo, ws), { recursive: true });
    await fsp.writeFile(path.join(repo, ws, 'package.json'), JSON.stringify({ name }));
  }
  await fsp.writeFile(path.join(repo, 'package.json'), JSON.stringify({ name: 'root', workspaces: ['apps/*', 'packages/*'] }));
  await fsp.writeFile(path.join(repo, 'package-lock.json'), lock);
  return { dir, repo, root: path.join(dir, 'store') };
}

/** A fake `npm ci`: writes what npm would, including the @wb workspace links, a .bin link and a nested node_modules. */
const calls = [];
const fakeRun = async ({ cwd }) => {
  calls.push(cwd);
  const nm = path.join(cwd, 'node_modules');
  await fsp.mkdir(path.join(nm, 'pkg-a'), { recursive: true });
  await fsp.writeFile(path.join(nm, 'pkg-a', 'index.js'), 'module.exports = 1;\n');
  await fsp.mkdir(path.join(nm, '@scope', 'b'), { recursive: true });
  await fsp.writeFile(path.join(nm, '@scope', 'b', 'index.js'), '2\n');
  await fsp.mkdir(path.join(nm, '@wb'), { recursive: true });
  await fsp.symlink('../../packages/types', path.join(nm, '@wb', 'types'));
  await fsp.mkdir(path.join(nm, '.bin'));
  await fsp.symlink('../pkg-a/index.js', path.join(nm, '.bin', 'a'));
  await fsp.mkdir(path.join(nm, '.cache'));
  await fsp.writeFile(path.join(nm, '.cache', 'junk'), 'x');
  await fsp.mkdir(path.join(cwd, 'apps/ops/node_modules/nested'), { recursive: true });
  await fsp.writeFile(path.join(cwd, 'apps/ops/node_modules/nested/index.js'), '3\n');
};
const lockOf = async (repo) => lockHash(await fsp.readFile(path.join(repo, 'package-lock.json'), 'utf8'), '24');
async function link(f, run = fakeRun, mode = 'symlink') {
  const hash = await lockOf(f.repo);
  const { dir } = await ensureStore({ repo: f.repo, hash, run, root: f.root, pollMs: 5 });
  const worktree = path.join(f.dir, `wt-${Math.random().toString(36).slice(2, 7)}`);
  await fsp.cp(f.repo, worktree, { recursive: true });
  const r = await linkFarm({ store: dir, worktree, workspaces: await workspacesOf(worktree), hash, mode });
  return { hash, worktree, store: dir, ...r };
}
const clean = async (f) => { execFileSync('chmod', ['-R', 'u+w', f.dir]); await fsp.rm(f.dir, { recursive: true, force: true }); };

test('planLink: link when the store has it, wait when another process builds, else build', () => {
  assert.equal(planLink({ hash: 'h', storeHas: true, buildLocked: true }).action, 'link');
  assert.equal(planLink({ hash: 'h', storeHas: false, buildLocked: true }).action, 'wait');
  assert.equal(planLink({ hash: 'h', storeHas: false, buildLocked: false }).action, 'build');
  assert.notEqual(lockHash('a', '24'), lockHash('a', '22'));
  assert.notEqual(lockHash('a', '24'), lockHash('b', '24'));
});

test('same lockfile links without an install', async () => {
  const f = await fixture();
  try {
    calls.length = 0;
    await link(f);
    assert.equal(calls.length, 1);
    const t0 = Date.now();
    const second = await link(f);
    assert.equal(calls.length, 1, 'no second npm ci');
    assert.ok(Date.now() - t0 < 1000, 'farm in under 1 s');
    assert.ok(second.links > 3);
    assert.equal(await fsp.readFile(path.join(second.worktree, 'node_modules/@scope/b/index.js'), 'utf8'), '2\n');
    assert.equal(await fsp.readFile(path.join(second.worktree, 'apps/ops/node_modules/nested/index.js'), 'utf8'), '3\n', 'nested workspace node_modules are linked too');
  } finally { await clean(f); }
});

test('a different lockfile builds exactly one store: two concurrent calls make one build, the other waits on the lock', async () => {
  const f = await fixture('lock v2');
  try {
    calls.length = 0;
    const slow = async (o) => { await new Promise((r) => setTimeout(r, 150)); return fakeRun(o); };
    const hash = await lockOf(f.repo);
    const [a, b] = await Promise.all([1, 2].map(() => ensureStore({ repo: f.repo, hash, run: slow, root: f.root, pollMs: 5 })));
    assert.equal(calls.length, 1);
    assert.deepEqual([a.built, b.built].sort(), [false, true]);
    assert.equal((await fsp.readFile(path.join(f.root, 'installs.log'), 'utf8')).trim().split('\n').length, 1, 'installs.log gets one line per build');
    assert.match(await fsp.readFile(path.join(f.root, 'installs.log'), 'utf8'), new RegExp(`^\\S+ ${hash} \\d`));
    assert.deepEqual((await fsp.readdir(f.root)).filter((e) => e.includes('.tmp-') || e.endsWith('.lock')), [], 'no temp dir or lock left');
  } finally { await clean(f); }
});

test('a stale lock of a dead process is taken over; a failed install leaves no store', async () => {
  const f = await fixture('lock v3');
  try {
    const hash = await lockOf(f.repo);
    await fsp.mkdir(f.root, { recursive: true });
    await fsp.writeFile(path.join(f.root, `${hash}.lock`), '2147483646\n');
    await assert.rejects(ensureStore({ repo: f.repo, hash, run: async () => { throw new Error('npm failed'); }, root: f.root, pollMs: 5 }), /npm failed/);
    assert.deepEqual((await fsp.readdir(f.root)).filter((e) => e.startsWith(hash)), [], 'neither store, temp dir nor lock remains');
    await ensureStore({ repo: f.repo, hash, run: fakeRun, root: f.root, pollMs: 5 });
    assert.ok(fs.existsSync(storeDir(hash, f.root)));
  } finally { await clean(f); }
});

test('a write into a linked package fails with EACCES and leaves the store unchanged', async () => {
  const f = await fixture('lock v4');
  try {
    const { worktree, store } = await link(f);
    const target = path.join(store, 'node_modules/pkg-a/index.js');
    const before = await fsp.readFile(target, 'utf8');
    await assert.rejects(fsp.writeFile(path.join(worktree, 'node_modules/pkg-a/index.js'), 'evil'), { code: 'EACCES' });
    await assert.rejects(fsp.writeFile(path.join(worktree, 'node_modules/pkg-a/new.js'), 'evil'), { code: 'EACCES' });
    assert.equal(await fsp.readFile(target, 'utf8'), before);
    assert.deepEqual(await check(worktree, { root: f.root, nodeMajor: '24' }), []);
  } finally { await clean(f); }
});

test('hardlink mode: files share the store inode, writes fail with EACCES, directories are the worktree\'s own and writable, check passes', async () => {
  const f = await fixture('lock hl');
  try {
    const { worktree, store } = await link(f, fakeRun, 'hardlink');
    const mine = path.join(worktree, 'node_modules/pkg-a/index.js');
    assert.equal((await fsp.stat(mine)).ino, (await fsp.stat(path.join(store, 'node_modules/pkg-a/index.js'))).ino);
    assert.ok((await fsp.lstat(path.join(worktree, 'node_modules/pkg-a'))).isDirectory(), 'a real directory, not a link');
    await assert.rejects(fsp.writeFile(mine, 'evil'), { code: 'EACCES' });
    await fsp.writeFile(path.join(worktree, 'node_modules/pkg-a/extra.js'), 'ok'); // new file in the worktree's own dir
    assert.ok(!fs.existsSync(path.join(store, 'node_modules/pkg-a/extra.js')));
    assert.equal(await fsp.readFile(path.join(worktree, 'apps/ops/node_modules/nested/index.js'), 'utf8'), '3\n');
    assert.equal(await fsp.realpath(path.join(worktree, 'node_modules/@wb/types')), await fsp.realpath(path.join(worktree, 'packages/types')));
    assert.deepEqual(await check(worktree, { root: f.root, nodeMajor: '24' }), []);
    await fsp.rm(path.join(worktree, 'node_modules/pkg-a'), { recursive: true }); // removing a package from the worktree leaves the store alone
    assert.ok(fs.existsSync(path.join(store, 'node_modules/pkg-a/index.js')));
  } finally { await clean(f); }
});

test('node_modules/.cache is a local directory', async () => {
  const f = await fixture('lock v5');
  try {
    const { worktree, store } = await link(f);
    const cache = path.join(worktree, 'node_modules/.cache');
    assert.ok((await fsp.lstat(cache)).isDirectory());
    assert.deepEqual(await fsp.readdir(cache), [], 'the store .cache is not carried over');
    await fsp.writeFile(path.join(cache, 'turbo'), 'ok'); // writable
    assert.ok(!fs.existsSync(path.join(store, 'node_modules/.cache/turbo')));
  } finally { await clean(f); }
});

test('@wb links point at the worktree packages', async () => {
  const f = await fixture('lock v6');
  try {
    const { worktree } = await link(f);
    assert.equal(await fsp.realpath(path.join(worktree, 'node_modules/@wb/types')), await fsp.realpath(path.join(worktree, 'packages/types')));
    assert.equal(await fsp.realpath(path.join(worktree, 'node_modules/@wb/ops')), await fsp.realpath(path.join(worktree, 'apps/ops')));
  } finally { await clean(f); }
});

test('check reports a changed lockfile and a broken entry', async () => {
  const f = await fixture('lock v7');
  try {
    const { worktree } = await link(f);
    await fsp.appendFile(path.join(worktree, 'package-lock.json'), '\nchanged');
    assert.match((await check(worktree, { root: f.root, nodeMajor: '24' })).join('\n'), /lockfile changed/);
    await fsp.writeFile(path.join(worktree, 'package-lock.json'), 'lock v7'); // check returns at once on a changed lockfile, so restore it to see the entry
    await fsp.rm(path.join(worktree, 'node_modules/pkg-a'));
    await fsp.mkdir(path.join(worktree, 'node_modules/pkg-a'));
    assert.match((await check(worktree, { root: f.root, nodeMajor: '24' })).join('\n'), /pkg-a is not a link into the store/);
    assert.match((await check(f.repo, { root: f.root }))[0], /not a deps-link farm/);
  } finally { await clean(f); }
});

test('a populated node_modules that deps-link did not create is never deleted', async () => {
  const f = await fixture('lock v8');
  try {
    const hash = await lockOf(f.repo);
    const { dir } = await ensureStore({ repo: f.repo, hash, run: fakeRun, root: f.root });
    await fsp.mkdir(path.join(f.repo, 'node_modules/mine'), { recursive: true });
    await assert.rejects(linkFarm({ store: dir, worktree: f.repo, workspaces: await workspacesOf(f.repo), hash }), /did not create/);
    assert.ok(fs.existsSync(path.join(f.repo, 'node_modules/mine')));
  } finally { await clean(f); }
});

test('relinking in another mode replaces the old farm, nested node_modules included; a half-built farm is replaced by the next run', async () => {
  const f = await fixture('lock relink');
  try {
    const first = await link(f, fakeRun, 'symlink');
    const ws = await workspacesOf(first.worktree);
    const again = await linkFarm({ store: first.store, worktree: first.worktree, workspaces: ws, hash: first.hash, mode: 'hardlink' });
    assert.ok(again.links > 3);
    assert.equal((await fsp.lstat(path.join(first.worktree, 'node_modules/pkg-a'))).isDirectory(), true);
    assert.equal(await fsp.readFile(path.join(first.worktree, 'apps/ops/node_modules/nested/index.js'), 'utf8'), '3\n');
    await fsp.rm(path.join(first.worktree, 'node_modules/@scope'), { recursive: true }); // simulate a failure half-way: marker present, entries missing
    await linkFarm({ store: first.store, worktree: first.worktree, workspaces: ws, hash: first.hash, mode: 'hardlink' });
    assert.deepEqual(await check(first.worktree, { root: f.root, nodeMajor: '24' }), []);
    assert.ok(fs.existsSync(path.join(first.worktree, 'node_modules/@scope/b/index.js')));
  } finally { await clean(f); }
});

test('a hardlink farm left with read-only directories (interrupted cp -al) is replaced by relink and removed by detach', async () => {
  const f = await fixture('lock ro-dirs');
  try {
    const l = await link(f, fakeRun, 'hardlink');
    const ws = await workspacesOf(l.worktree);
    const lockDirs = () => {
      for (const d of ['node_modules/pkg-a', 'node_modules/@scope', 'apps/ops/node_modules/nested']) execFileSync('chmod', ['a-w', path.join(l.worktree, d)]);
    };
    lockDirs();
    await linkFarm({ store: l.store, worktree: l.worktree, workspaces: ws, hash: l.hash, mode: 'hardlink' });
    assert.deepEqual(await check(l.worktree, { root: f.root, nodeMajor: '24' }), []);
    lockDirs();
    const ran = [];
    await detach(l.worktree, { run: async ({ cwd }) => { ran.push(cwd); } });
    assert.deepEqual(ran, [l.worktree]);
    assert.ok(!fs.existsSync(path.join(l.worktree, 'node_modules')));
    assert.ok(!fs.existsSync(path.join(l.worktree, 'apps/ops/node_modules')));
    assert.ok(fs.existsSync(path.join(l.store, 'node_modules/pkg-a/index.js')), 'the store is untouched');
    assert.equal((await fsp.stat(path.join(l.store, 'node_modules/pkg-a/index.js'))).mode & 0o222, 0, 'store files stay read-only');
  } finally { await clean(f); }
});

test('detach replaces the farm with a private install', async () => {
  const f = await fixture('lock v9');
  try {
    const { worktree, store } = await link(f);
    const ran = [];
    await detach(worktree, { run: async ({ cwd }) => { ran.push(cwd); assert.ok(!fs.existsSync(path.join(cwd, 'node_modules'))); await fsp.mkdir(path.join(cwd, 'node_modules/own'), { recursive: true }); } });
    assert.deepEqual(ran, [worktree]);
    assert.ok(fs.existsSync(path.join(worktree, 'node_modules/own')));
    assert.ok(fs.existsSync(path.join(store, 'node_modules/pkg-a')), 'the store is untouched');
    assert.ok(!fs.existsSync(path.join(worktree, 'apps/ops/node_modules')));
    await assert.rejects(detach(worktree, { run: fakeRun }), /not a deps-link farm/);
  } finally { await clean(f); }
});

test('gc keeps stores in use and the newest 5', async () => {
  const f = await fixture();
  try {
    await fsp.mkdir(f.root, { recursive: true });
    const hashes = Array.from({ length: 8 }, (_, i) => `${i}`.repeat(64));
    for (const [i, h] of hashes.entries()) {
      await fsp.mkdir(path.join(f.root, h));
      const t = new Date(Date.now() - (8 - i) * 2 * 86400000); // 0 oldest ... 7 newest
      await fsp.utimes(path.join(f.root, h), t, t);
    }
    assert.deepEqual((await retainStores({ inUse: new Set(), root: f.root })).sort(), hashes.slice(0, 3));
    assert.deepEqual((await retainStores({ inUse: new Set([hashes[0]]), root: f.root })).sort(), hashes.slice(1, 3));
    const wt = path.join(f.dir, 'wt');
    await fsp.mkdir(path.join(wt, 'node_modules'), { recursive: true });
    await fsp.writeFile(path.join(wt, 'node_modules/.deps-link.json'), JSON.stringify({ hash: hashes[1] }));
    assert.deepEqual([...(await scanInUse([f.dir]))], [hashes[1]], 'a directory of worktrees is scanned one level down');
  } finally { await clean(f); }
});

test('buildStore refuses an install that produced nothing', async () => {
  const f = await fixture();
  try {
    await fsp.mkdir(f.root, { recursive: true });
    await assert.rejects(buildStore({ repo: f.repo, hash: 'abc', run: async () => {}, root: f.root }), /no node_modules/);
    assert.deepEqual(await fsp.readdir(f.root), []);
  } finally { await clean(f); }
});

test('bin/deps-link: links with a fake heavy-run, second call is a no-op, --check and --detach, --gc', async () => {
  const f = await fixture('lock bin');
  try {
    const fake = path.join(f.dir, 'heavy-run');
    // heavy-run install -- npm ci  ->  the same tree the fake npm writes
    await fsp.writeFile(fake, `#!/bin/sh\nmkdir -p node_modules/pkg-a node_modules/@wb apps/ops/node_modules/nested\necho 1 > node_modules/pkg-a/index.js\necho "$@" >> "${f.dir}/heavy.log"\n`, { mode: 0o755 });
    const env = { ...process.env, DEPS_LINK_ROOT: f.root, DEPS_LINK_HEAVY_RUN: fake };
    const run = (...args) => execFileSync(process.execPath, [BIN, ...args], { env, encoding: 'utf8' });
    const wt = path.join(f.dir, 'wt');
    await fsp.cp(f.repo, wt, { recursive: true });
    assert.match(run(wt), /built store in .*linked \d+ entries/);
    assert.equal(fs.readFileSync(path.join(f.dir, 'heavy.log'), 'utf8').trim(), 'install -- npm ci');
    assert.match(run(wt), /already linked/);
    assert.equal(run('--check', wt), '');
    assert.equal(run('--gc', f.dir).trim(), '0 leftover dir(s) swept, 0 store(s) removed, 1 in use');
    run('--detach', wt);
    assert.equal(fs.readFileSync(path.join(f.dir, 'heavy.log'), 'utf8').trim().split('\n').length, 2, 'detach ran a private install');
    assert.throws(() => run(path.join(f.dir, 'nowhere')));
  } finally { await clean(f); }
});

test('removeStore leaves linked worktree files read-only, removes a store whole, and a store used today is not gc candidate', async () => {
  const f = await fixture();
  try {
    const l = await link(f, fakeRun, 'hardlink');
    const file = path.join(l.worktree, 'node_modules/pkg-a/index.js');
    const before = fs.statSync(file).mode & 0o777;
    await removeStore(l.hash, f.root);
    assert.equal(fs.existsSync(l.store), false);
    assert.deepEqual(fs.readdirSync(f.root).filter((e) => e.includes(l.hash)), [], 'no trash left behind');
    assert.equal(fs.statSync(file).mode & 0o777, before, 'the worktree file keeps its read-only mode');
    assert.match((await check(l.worktree, { root: f.root, nodeMajor: '24' })).join('\n'), /no longer exists/);
    await assert.rejects(removeStore('../x', f.root), /not a store hash/);
    const g = await link(f);
    assert.deepEqual(await retainStores({ inUse: new Set(), newest: 0, root: f.root }), [], 'linked just now: gc keeps it');
    void g;
  } finally { await clean(f); }
});

test('check finds a writable store file left by npm or chmod in a hardlink farm', async () => {
  const f = await fixture();
  try {
    const l = await link(f, fakeRun, 'hardlink');
    assert.deepEqual(await check(l.worktree, { root: f.root, nodeMajor: '24' }), []);
    fs.chmodSync(path.join(l.worktree, 'node_modules/@scope/b/index.js'), 0o755); // the shared inode
    assert.match((await check(l.worktree, { root: f.root, nodeMajor: '24' })).join('\n'), /writable file/);
  } finally { await clean(f); }
});

test('a workspace glob that leaves the repository is refused; a foreign nested node_modules is never deleted', async () => {
  const f = await fixture();
  try {
    await fsp.writeFile(path.join(f.repo, 'package.json'), JSON.stringify({ name: 'root', workspaces: ['../victim'] }));
    await fsp.mkdir(path.join(f.dir, 'victim'), { recursive: true });
    await fsp.writeFile(path.join(f.dir, 'victim/package.json'), '{}');
    await assert.rejects(workspacesOf(f.repo), /outside the repository/);
    await fsp.writeFile(path.join(f.repo, 'package.json'), JSON.stringify({ name: 'root', workspaces: ['apps/*', 'packages/*'] }));
    const l = await link(f);
    await fsp.rm(path.join(l.worktree, 'apps/ops/node_modules'), { recursive: true });
    await fsp.mkdir(path.join(l.worktree, 'apps/ops/node_modules/mine'), { recursive: true }); // a real install, no marker
    await fsp.writeFile(path.join(l.worktree, 'apps/ops/node_modules/mine/x.js'), 'precious');
    await assert.rejects(linkFarm({ store: l.store, worktree: l.worktree, workspaces: await workspacesOf(l.worktree), hash: l.hash }), /not created by deps-link/);
    assert.equal(fs.readFileSync(path.join(l.worktree, 'apps/ops/node_modules/mine/x.js'), 'utf8'), 'precious');
  } finally { await clean(f); }
});

test('a lock whose owner died before writing its pid is taken over; sweepLeftovers removes dead tmp dirs only', async () => {
  const f = await fixture();
  try {
    const hash = await lockOf(f.repo);
    await fsp.mkdir(f.root, { recursive: true });
    await fsp.writeFile(path.join(f.root, `${hash}.lock`), '');
    const old = new Date(Date.now() - 120000);
    await fsp.utimes(path.join(f.root, `${hash}.lock`), old, old);
    const r = await ensureStore({ repo: f.repo, hash, run: fakeRun, root: f.root, pollMs: 5 });
    assert.equal(r.built, true);
    const dead = path.join(f.root, `${'a'.repeat(64)}.tmp-99999999`);
    const live = path.join(f.root, `${'b'.repeat(64)}.tmp-${process.pid}`);
    await fsp.mkdir(path.join(dead, 'd'), { recursive: true }); fs.chmodSync(path.join(dead, 'd'), 0o555); fs.chmodSync(dead, 0o555);
    await fsp.mkdir(live);
    assert.equal(await sweepLeftovers(f.root), 1);
    assert.equal(fs.existsSync(dead), false);
    assert.equal(fs.existsSync(live), true);
  } finally { await clean(f); }
});

test('bin/deps-link: a linked worktree whose store has a writable file is reported and exits non-zero, never "linked" with exit 0', async () => {
  const f = await fixture('lock corrupt');
  try {
    const fake = path.join(f.dir, 'heavy-run');
    await fsp.writeFile(fake, '#!/bin/sh\nmkdir -p node_modules/pkg-a node_modules/@wb\necho 1 > node_modules/pkg-a/index.js\n', { mode: 0o755 });
    const env = { ...process.env, DEPS_LINK_ROOT: f.root, DEPS_LINK_HEAVY_RUN: fake };
    const bin = (...args) => spawnSync(process.execPath, [BIN, ...args], { env, encoding: 'utf8' });
    const wt = path.join(f.dir, 'wt');
    await fsp.cp(f.repo, wt, { recursive: true });
    assert.equal(bin(wt).status, 0);
    fs.chmodSync(path.join(wt, 'node_modules/pkg-a/index.js'), 0o755); // the shared inode
    const r = bin(wt);
    assert.notEqual(r.status, 0, 'corruption must not exit 0');
    assert.match(r.stderr, /writable file/);
    assert.match(r.stderr, /--detach/);
  } finally { await clean(f); }
});

// ---- review findings 4-7, 9 ----
const deadPid = () => String(spawnSync(process.execPath, ['-e', '0']).pid); // the child has exited, so its pid is dead
async function binFixture(lock) {
  const f = await fixture(lock);
  const fake = path.join(f.dir, 'heavy-run');
  await fsp.writeFile(fake, '#!/bin/sh\nmkdir -p node_modules/pkg-a node_modules/@wb apps/ops/node_modules/nested\necho 1 > node_modules/pkg-a/index.js\necho 3 > apps/ops/node_modules/nested/index.js\n', { mode: 0o755 });
  const env = { ...process.env, DEPS_LINK_ROOT: f.root, DEPS_LINK_HEAVY_RUN: fake, DEPS_LINK_WT_LOCK_TIMEOUT_MS: '400' };
  const bin = (...args) => spawnSync(process.execPath, [BIN, ...args], { env, encoding: 'utf8' });
  const wt = path.join(f.dir, 'wt');
  await fsp.cp(f.repo, wt, { recursive: true });
  return { f, bin, wt };
}

test('check (hardlink) compares the whole farm with the store: deep different, missing, extra top-level, nested workspace farm', async () => {
  const f = await fixture('lock deep');
  try {
    const l = await link(f, fakeRun, 'hardlink');
    const nm = path.join(l.worktree, 'node_modules');
    const ok = () => check(l.worktree, { root: f.root, nodeMajor: '24' });
    assert.deepEqual(await ok(), []);
    // a deep file that is not the first of its entry: replaced by a private copy
    await fsp.rm(path.join(nm, '@scope/b/index.js'));
    await fsp.writeFile(path.join(nm, '@scope/b/index.js'), '2\n');
    assert.match((await ok()).join('\n'), /@scope\/b\/index\.js.*(different|not a hard link)/);
    await fsp.rm(path.join(nm, '@scope/b/index.js'));
    assert.match((await ok()).join('\n'), /@scope\/b\/index\.js.*missing/);
    await fsp.link(path.join(l.store, 'node_modules/@scope/b/index.js'), path.join(nm, '@scope/b/index.js'));
    assert.deepEqual(await ok(), []);
    // nested workspace farm
    const nested = path.join(l.worktree, 'apps/ops/node_modules/nested/index.js');
    await fsp.rm(nested);
    await fsp.writeFile(nested, '3\n');
    assert.match((await ok()).join('\n'), /apps\/ops\/node_modules\/nested\/index\.js/);
    await fsp.rm(nested);
    await fsp.link(path.join(l.store, 'apps/ops/node_modules/nested/index.js'), nested);
    // extra top-level entry
    await fsp.mkdir(path.join(nm, 'stray'));
    assert.match((await ok()).join('\n'), /stray.*extra/);
  } finally { await clean(f); }
});

test('--gc skips a store whose lock is held by a live process and takes over a stale lock', async () => {
  const { f, bin } = await binFixture('lock gc');
  try {
    await fsp.mkdir(f.root, { recursive: true });
    const hashes = Array.from({ length: 8 }, (_, i) => `${i}`.repeat(64));
    for (const [i, h] of hashes.entries()) {
      await fsp.mkdir(path.join(f.root, h));
      const t = new Date(Date.now() - (8 - i) * 2 * 86400000);
      await fsp.utimes(path.join(f.root, h), t, t);
    }
    await fsp.writeFile(path.join(f.root, `${hashes[0]}.lock`), `${process.pid}\n`); // alive
    await fsp.writeFile(path.join(f.root, `${hashes[1]}.lock`), `${deadPid()}\n`); // stale
    const empty = path.join(f.dir, 'nowt');
    await fsp.mkdir(empty);
    const r = bin('--gc', empty);
    assert.equal(r.status, 0, r.stderr);
    assert.ok(fs.existsSync(path.join(f.root, hashes[0])), 'locked store kept');
    assert.ok(!fs.existsSync(path.join(f.root, hashes[1])), 'stale lock taken over, store removed');
    assert.ok(!fs.existsSync(path.join(f.root, hashes[2])));
    assert.ok(!fs.existsSync(path.join(f.root, `${hashes[1]}.lock`)), 'gc releases its lock');
  } finally { await clean(f); }
});

test('the "already linked" fast path refreshes the store mtime; failure to touch does not fail', async () => {
  const { f, bin, wt } = await binFixture('lock touch');
  try {
    assert.equal(bin(wt).status, 0);
    const store = path.join(f.root, (await readdirHash(f.root)));
    const old = new Date(Date.now() - 10 * 86400000);
    fs.utimesSync(store, old, old);
    const r = bin(wt);
    assert.match(r.stdout, /already linked/);
    assert.ok(Date.now() - fs.statSync(store).mtimeMs < 60000, 'mtime refreshed');
  } finally { await clean(f); }
});
const readdirHash = async (root) => (await fsp.readdir(root)).find((e) => /^[0-9a-f]{64}$/.test(e));

test('two runs on one worktree: the second waits a bounded time and exits non-zero; a stale lock is taken over; the lock is released', async () => {
  const { f, bin, wt } = await binFixture('lock wt');
  try {
    const lock = path.join(wt, '.deps-link.lock');
    await fsp.writeFile(lock, `${process.pid}\n`);
    const t0 = Date.now();
    const r = bin(wt);
    assert.notEqual(r.status, 0);
    assert.match(r.stderr, /another deps-link/);
    assert.ok(Date.now() - t0 < 10000);
    await fsp.writeFile(lock, `${deadPid()}\n`);
    assert.equal(bin(wt).status, 0, 'stale lock taken over');
    assert.ok(!fs.existsSync(lock), 'lock released');
  } finally { await clean(f); }
});

test('--check exits non-zero for a writable shared file and prints the detach hint', async () => {
  const { f, bin, wt } = await binFixture('lock hint');
  try {
    assert.equal(bin(wt).status, 0);
    assert.equal(bin('--check', wt).status, 0);
    fs.chmodSync(path.join(wt, 'node_modules/pkg-a/index.js'), 0o755);
    const r = bin('--check', wt);
    assert.equal(r.status, 1);
    assert.match(r.stdout, /writable file/);
    assert.match(r.stderr, /deps-link --detach/);
  } finally { await clean(f); }
});

// ---- review round 2 ----
test('lock file: exactly one of many concurrent takers of a stale lock wins; a young pid-less file is never taken; a reused pid is stale', async () => {
  const f = await fixture();
  try {
    const lock = path.join(f.dir, 'x.lock');
    await fsp.writeFile(lock, `${deadPid()}\n`);
    const results = await Promise.all(Array.from({ length: 12 }, async () => {
      for (;;) { const r = await store.tryLock(lock); if (r !== 'retry') return r; }
    }));
    assert.equal(results.filter((r) => r === 'held').length, 1);
    assert.equal(results.filter((r) => r === 'busy').length, 11);
    await store.unlock(lock);
    assert.ok(!fs.existsSync(lock), 'released');
    await fsp.writeFile(lock, ''); // the owner is between open and write: young, no pid
    assert.equal(await store.tryLock(lock), 'busy');
    const old = new Date(Date.now() - 120000);
    await fsp.utimes(lock, old, old);
    assert.equal(await store.tryLock(lock), 'retry');
    assert.equal(await store.tryLock(lock), 'held');
    await store.unlock(lock);
    if (fs.existsSync('/proc/self/stat')) { // our pid, but a start time that is not ours: the pid was reused
      await fsp.writeFile(lock, `${process.pid}\n1\nabc\n`);
      assert.equal(await store.tryLock(lock), 'retry');
    }
    // unlock never removes a lock somebody else holds now
    await fsp.rm(lock, { force: true });
    assert.equal(await store.tryLock(lock), 'held');
    await fsp.writeFile(lock, '999999999\n');
    await store.unlock(lock);
    assert.ok(fs.existsSync(lock));
  } finally { await clean(f); }
});

test('the worktree lock lives in the git dir, not in the working tree; outside a repo it falls back and is excluded', async () => {
  const f = await fixture();
  try {
    const wt = path.join(f.dir, 'gwt');
    await fsp.mkdir(wt);
    execFileSync('git', ['init', '-q'], { cwd: wt });
    const p = await store.worktreeLockPath(wt);
    assert.equal(p, path.join(await fsp.realpath(wt), '.git', 'deps-link.lock'));
    await store.withWorktreeLock(wt, async () => { assert.ok(fs.existsSync(p)); assert.ok(!fs.existsSync(path.join(wt, '.deps-link.lock'))); });
    assert.ok(!fs.existsSync(p));
    // a worktree that is a subdirectory of another repo (git does not name it as its top level): fallback + info/exclude
    const sub = path.join(wt, 'sub');
    await fsp.mkdir(sub);
    assert.equal(await store.worktreeLockPath(sub), path.join(sub, '.deps-link.lock'));
    await store.withWorktreeLock(sub, async () => {});
    await store.withWorktreeLock(sub, async () => {});
    const ex = fs.readFileSync(path.join(wt, '.git', 'info', 'exclude'), 'utf8');
    assert.equal(ex.split('\n').filter((l) => l === '.deps-link.lock*').length, 1, 'appended once');
    // not a repo at all
    const plain = path.join(f.dir, 'plain');
    await fsp.mkdir(plain);
    assert.equal(await store.worktreeLockPath(plain), path.join(plain, '.deps-link.lock'));
    await store.withWorktreeLock(plain, async () => {});
  } finally { await clean(f); }
});

test('sweepLeftovers removes dead .stale-<pid> lock leftovers', async () => {
  const f = await fixture();
  try {
    await fsp.mkdir(f.root, { recursive: true });
    const a = path.join(f.root, `${'a'.repeat(64)}.lock.stale-99999999`);
    const b = path.join(f.root, `${'b'.repeat(64)}.lock.stale-${process.pid}`);
    await fsp.mkdir(a); await fsp.writeFile(b, 'x');
    await store.sweepLeftovers(f.root);
    assert.ok(!fs.existsSync(a));
    assert.ok(fs.existsSync(b), 'a live pid is left alone');
  } finally { await clean(f); }
});

test('removeStoreLocked re-checks under the lock: a store used within 24 h, or in use after a rescan, is kept', async () => {
  const f = await fixture();
  try {
    await fsp.mkdir(f.root, { recursive: true });
    const [h1, h2, h3] = ['1', '2', '3'].map((c) => c.repeat(64));
    const old = new Date(Date.now() - 3 * 86400000);
    for (const h of [h1, h2, h3]) await fsp.mkdir(path.join(f.root, h));
    for (const h of [h1, h2]) await fsp.utimes(path.join(f.root, h), old, old);
    assert.equal(await store.removeStoreLocked(h3, f.root, { recheck: async () => new Set() }), false, 'touched just now');
    assert.equal(await store.removeStoreLocked(h2, f.root, { recheck: async () => new Set([h2]) }), false, 'a worktree links it now');
    assert.equal(await store.removeStoreLocked(h1, f.root, { recheck: async () => new Set() }), true);
    assert.ok(fs.existsSync(path.join(f.root, h3)) && fs.existsSync(path.join(f.root, h2)) && !fs.existsSync(path.join(f.root, h1)));
  } finally { await clean(f); }
});

test('check: a changed lockfile returns at once; dot-prefixed extras are fine; an old marker without workspaces still checks nested farms; sampling still sees top-level damage', async () => {
  const f = await fixture('lock c2');
  try {
    const l = await link(f, fakeRun, 'hardlink');
    const nm = path.join(l.worktree, 'node_modules');
    const ok = (o = {}) => check(l.worktree, { root: f.root, nodeMajor: '24', ...o });
    await fsp.mkdir(path.join(nm, '.vite'));
    assert.deepEqual(await ok(), [], 'a dot-prefixed top-level extra is not reported');
    assert.deepEqual(await ok({ sample: 10 }), []);
    const mk = path.join(nm, '.deps-link.json');
    const m = JSON.parse(await fsp.readFile(mk, 'utf8'));
    delete m.workspaces;
    await fsp.writeFile(mk, JSON.stringify(m));
    const nested = path.join(l.worktree, 'apps/ops/node_modules/nested/index.js');
    await fsp.rm(nested); await fsp.writeFile(nested, '3\n');
    assert.match((await ok()).join('\n'), /apps\/ops\/node_modules\/nested\/index\.js/, 'workspaces derived from the worktree');
    await fsp.rm(path.join(nm, 'pkg-a'), { recursive: true });
    assert.match((await ok({ sample: 10 })).join('\n'), /pkg-a/);
    await fsp.writeFile(path.join(l.worktree, 'package-lock.json'), 'lock changed');
    const p = await ok();
    assert.equal(p.length, 1, 'only the lockfile problem, no walk');
    assert.match(p[0], /lockfile changed/);
  } finally { await clean(f); }
});

test('hintFor: relink for a changed lockfile, detach for a farm mismatch', () => {
  assert.match(store.hintFor(['lockfile changed: linked a, now b'], '/w'), /deps-link \/w\b(?! --)/);
  assert.doesNotMatch(store.hintFor(['lockfile changed: linked a, now b'], '/w'), /--detach/);
  assert.match(store.hintFor(['x/y is different: not a hard link to the store file'], '/w'), /deps-link --detach \/w/);
  assert.equal(store.hintFor(['no .deps-link.json: node_modules is not a deps-link farm'], '/w'), null);
});

test('bin --check: lockfile hint is "relink"; a link in progress (live lock) exits 2 and reports nothing else', async () => {
  const { f, bin, wt } = await binFixture('lock hint2');
  try {
    assert.equal(bin(wt).status, 0);
    await fsp.writeFile(path.join(wt, 'package-lock.json'), 'changed lock');
    const r = bin('--check', wt);
    assert.equal(r.status, 1);
    assert.doesNotMatch(r.stderr, /--detach/);
    assert.match(r.stderr, /deps-link /);
    await fsp.writeFile(path.join(wt, '.deps-link.lock'), `${process.pid}\n`);
    const r2 = bin('--check', wt);
    assert.equal(r2.status, 2);
    assert.match(r2.stderr, /a link is in progress/);
    assert.equal(r2.stdout, '');
    assert.ok(fs.existsSync(path.join(wt, '.deps-link.lock')), '--check never touches the lock');
  } finally { await clean(f); }
});

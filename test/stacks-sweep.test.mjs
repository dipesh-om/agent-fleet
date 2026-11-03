import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { executeSweep, parseActive, parseProtected, planSweep } from '../lib/stacks/sweep.mjs';

const H = 3600 * 1000;
const NOW = 1_000_000_000_000;
const stack = (name, o = {}) => ({ name, project: `wbs-${name}`, running: true, clients: 0, worktree: `/w/${name}`, branch: `br-${name}`, dirty: false, ...o });
const none = () => ({ merged: false, open: false });
const plan = (stacks, o = {}) => planSweep({ stacks, now: NOW, lastActive: {}, active: new Set(), protectedNames: new Set(), prState: none, ...o });
const by = (r) => Object.fromEntries(r.actions.map((a) => [a.stack.name, a.action]));

test('idle: no client for 2 h is stopped, an idle stack not yet 2 h or one in use is kept', () => {
  const last = { 'wbs-old': NOW - 2 * H, 'wbs-young': NOW - 119 * 60000, 'wbs-busy': NOW - 9 * H };
  const r = plan([stack('old'), stack('young'), stack('busy', { clients: 2 }), stack('down', { running: false })], { lastActive: last });
  assert.deepEqual(by(r), { old: 'stop', young: 'keep', busy: 'keep', down: 'keep' });
  assert.equal(r.lastActive['wbs-busy'], NOW, 'a client connection refreshes the clock');
});

test('a stack seen for the first time starts its idle clock now', () => {
  const r = plan([stack('new')]);
  assert.equal(by(r).new, 'keep');
  assert.equal(r.lastActive['wbs-new'], NOW);
});

test('protected: snapshot-builder, protected.txt names and paths, wb-live are skipped even when idle or merged', () => {
  const last = { 'wbs-snapshot-builder': 0, 'wbs-keep': 0, 'wbs-live': 0 };
  const r = plan([stack('snapshot-builder'), stack('keep'), stack('live', { worktree: '/home/u/work/wb-live' }), stack('named-path', { worktree: '/p/x' })], {
    lastActive: last, protectedNames: new Set(['keep', '/p/x']), protectedPaths: ['/home/u/work/wb-live'], prState: () => ({ merged: true, open: false }),
  });
  assert.deepEqual(by(r), { 'snapshot-builder': 'skip', keep: 'skip', live: 'skip', 'named-path': 'skip' });
});

test('no protected.txt: only a stack on the explicit allow pattern is eligible', () => {
  const last = { 'wbs-tmp-a': 0, 'wbs-lane': 0 };
  const r = plan([stack('tmp-a'), stack('lane')], { lastActive: last, protectedNames: null, allow: /^tmp-/ });
  assert.deepEqual(by(r), { 'tmp-a': 'stop', lane: 'skip' });
  assert.deepEqual(by(plan([stack('lane')], { lastActive: last, protectedNames: null })), { lane: 'skip' });
});

test('merged lane is removed; open PR, unmerged, listed active, dirty worktree or a missing active-lanes file are not', () => {
  const merged = () => ({ merged: true, open: false });
  assert.deepEqual(by(plan([stack('a')], { prState: merged })), { a: 'remove' });
  assert.deepEqual(by(plan([stack('a')], { prState: () => ({ merged: true, open: true }) })), { a: 'keep' });
  assert.deepEqual(by(plan([stack('a')], { prState: merged, active: new Set(['a']) })), { a: 'keep' });
  assert.deepEqual(by(plan([stack('a')], { prState: merged, active: new Set(['br-a']) })), { a: 'keep' });
  assert.deepEqual(by(plan([stack('a', { dirty: true })], { prState: merged })), { a: 'keep' });
  assert.deepEqual(by(plan([stack('a')], { prState: merged, active: null })), { a: 'keep' });
  assert.deepEqual(by(plan([stack('nobranch', { branch: undefined, worktree: undefined })], { prState: merged })), { nobranch: 'keep' });
});

test('executeSweep: dry-run calls nothing; a real run stops/removes and reports', async () => {
  const calls = [];
  const deps = { stop: async (p) => calls.push(['stop', p]), removeStack: async (p) => calls.push(['rm', p]), removeWorktree: async (w) => calls.push(['wt', w]) };
  const r = plan([stack('old'), stack('gone'), stack('ok')], { lastActive: { 'wbs-old': 0, 'wbs-gone': NOW, 'wbs-ok': NOW }, prState: (b) => ({ merged: b === 'br-gone', open: false }) });
  assert.deepEqual((await executeSweep(r.actions, deps, { dryRun: true })).map((d) => [d.project, d.action, d.dryRun]), [['wbs-old', 'stop', true], ['wbs-gone', 'remove', true]]);
  assert.deepEqual(calls, []);
  await executeSweep(r.actions, deps);
  assert.deepEqual(calls, [['stop', 'wbs-old'], ['wt', '/w/gone'], ['rm', 'wbs-gone']]);
});

test('parsers: protected.txt keeps names and paths and drops comments; a missing active-lanes file is null', () => {
  assert.deepEqual([...parseProtected('# x\nfoo\n  /a/b  # note\n\n')], ['foo', '/a/b']);
  assert.equal(parseActive(null), null);
  assert.deepEqual([...parseActive('one\ntwo\n')], ['one', 'two']);
});

test('bin/stacks-sweep --dry-run over a fake docker/gh/git changes nothing and reports the plan', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sweep-'));
  const log = path.join(dir, 'calls.log');
  fs.writeFileSync(path.join(dir, 'docker'), `#!/bin/sh
echo "$@" >> ${log}
case "$1" in
  ps) printf 'wbs-idle-db-1\\trunning\\twbs-idle\\nwbs-gone-db-1\\texited\\twbs-gone\\nwbs-reused-db-1\\texited\\twbs-reused\\nwbs-example-app-db-1\\trunning\\twbs-example-app\\nwbs-snapshot-builder-db-1\\trunning\\twbs-snapshot-builder\\n';;
  exec) echo 0;;
esac
`, { mode: 0o755 });
  fs.writeFileSync(path.join(dir, 'gh'), `#!/bin/sh
case "$*" in *"--head br-gone"*"--state merged"*) echo '[{"number":1,"headRefOid":"tipgone","headRepositoryOwner":{"login":"example-org"},"baseRefName":"main"}]';; *"--head br-reused"*"--state merged"*) echo '[{"number":2,"headRefOid":"oldtip","headRepositoryOwner":{"login":"example-org"},"baseRefName":"main"}]';; *) echo '[]';; esac
`, { mode: 0o755 });
  fs.writeFileSync(path.join(dir, 'git'), `#!/bin/sh
case "$*" in
  *"worktree list"*) printf 'worktree ${dir}/main\\nbranch refs/heads/main\\n\\nworktree ${dir}/wt/idle\\nbranch refs/heads/br-idle\\n\\nworktree ${dir}/wt/wb-gone\\nbranch refs/heads/br-gone\\n\\nworktree ${dir}/wt/reused\\nbranch refs/heads/br-reused\\n\\n';;
  *rev-parse*br-gone*) echo tipgone;;
  *rev-parse*) echo newtip;;
  *status*) ;;
esac
`, { mode: 0o755 });
  fs.mkdirSync(path.join(dir, 'coord'));
  fs.writeFileSync(path.join(dir, 'coord', 'protected.txt'), '# none\nsomething-else\n');
  fs.writeFileSync(path.join(dir, 'coord', 'active-lanes.txt'), 'someone-else\n');
  fs.mkdirSync(path.join(dir, 'state'));
  fs.writeFileSync(path.join(dir, 'state', 'last-active.json'), JSON.stringify({ 'wbs-idle': 0 }));
  const bin = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'stacks-sweep');
  const out = execFileSync(process.execPath, [bin, '--dry-run'], {
    encoding: 'utf8', env: { ...process.env, PATH: `${dir}:${process.env.PATH}`, COORD_DIR: path.join(dir, 'coord'), SWEEP_STATE_DIR: path.join(dir, 'state'), SWEEP_REPO: dir, SWEEP_GH_REPO: 'example-org/example-app', SWEEP_PROTECT_PATHS: '' },
  });
  assert.match(out, /\[dry-run\] stop\s+wbs-idle/);
  assert.match(out, /\[dry-run\] remove\s+wbs-gone/);
  assert.match(out, /skip\s+wbs-snapshot-builder\s+protected/);
  assert.doesNotMatch(out, /(remove|stop)\s+wbs-reused/, 'a reused branch whose tip is not the merged head is kept');
  const calls = fs.readFileSync(log, 'utf8');
  assert.doesNotMatch(calls, /^(stop|rm|volume rm)\b/m);
  assert.equal(fs.readFileSync(path.join(dir, 'state', 'last-active.json'), 'utf8'), JSON.stringify({ 'wbs-idle': 0 }), 'dry-run leaves the state file alone');
  fs.rmSync(dir, { recursive: true, force: true });
});

test('review hardening: restart resets the clock, ambiguous worktree skipped, empty files fail safe, a failing step does not stop the rest, worktree goes first', async () => {
  // a stopped stack refreshes its clock, so one brought back up is not stopped at the next tick
  assert.equal(plan([stack('d', { running: false })], { lastActive: { 'wbs-d': 0 } }).lastActive['wbs-d'], NOW);
  assert.deepEqual(by(plan([stack('m', { ambiguous: true })], { lastActive: { 'wbs-m': 0 }, prState: () => ({ merged: true, open: false }) })), { m: 'skip' });
  assert.equal(parseProtected('# only comments\n'), null);
  assert.equal(parseActive(''), null);
  // path entries of protected.txt protect everything under them
  assert.deepEqual(by(plan([stack('p', { worktree: '/x/y/z' })], { lastActive: { 'wbs-p': 0 }, protectedNames: new Set(['/x/y']) })), { p: 'skip' });
  // merged lane listed active by worktree basename
  assert.deepEqual(by(plan([stack('a', { worktree: '/w/wb-a' })], { active: new Set(['wb-a']), prState: () => ({ merged: true, open: false }) })), { a: 'keep' });
  const calls = [];
  const deps = { stop: async () => { throw new Error('boom\nmore'); }, removeStack: async (p) => calls.push(['rm', p]), removeWorktree: async (w) => { calls.push(['wt', w]); if (w === '/w/bad') throw new Error('dirty'); } };
  const r = plan([stack('old'), stack('bad'), stack('gone')], { lastActive: { 'wbs-old': 0, 'wbs-bad': NOW, 'wbs-gone': NOW }, prState: (b) => ({ merged: b !== 'br-old', open: false }) });
  const done = await executeSweep(r.actions, deps);
  assert.deepEqual(calls, [['wt', '/w/bad'], ['wt', '/w/gone'], ['rm', 'wbs-gone']]);
  assert.deepEqual(done.map((d) => d.error), ['boom', 'dirty', undefined]);
});

test('a merged lane that may not be removed is still stopped when idle 2 h', () => {
  const merged = () => ({ merged: true, open: false });
  const last = { 'wbs-a': NOW - 3 * H };
  assert.deepEqual(by(plan([stack('a')], { prState: merged, active: null, lastActive: last })), { a: 'stop' });
  assert.deepEqual(by(plan([stack('a')], { prState: merged, active: new Set(['a']), lastActive: last })), { a: 'stop' });
});

test('stop-only: a removable merged lane is never removed, only stopped when idle; executeSweep refuses remove', async () => {
  const merged = () => ({ merged: true, open: false });
  assert.deepEqual(by(plan([stack('a')], { prState: merged, stopOnly: true })), { a: 'keep' });
  assert.deepEqual(by(plan([stack('a')], { prState: merged, stopOnly: true, lastActive: { 'wbs-a': NOW - 3 * H } })), { a: 'stop' });
  const calls = [];
  const deps = { stop: async (p) => calls.push(['stop', p]), removeStack: async (p) => calls.push(['rm', p]), removeWorktree: async (w) => calls.push(['wt', w]) };
  const done = await executeSweep([{ stack: stack('x'), action: 'remove', reason: 'forced' }], deps, { stopOnly: true });
  assert.deepEqual([done, calls], [[], []]);
});

test('bin/stacks-sweep refuses to run without SWEEP_REPO and SWEEP_GH_REPO (no built-in defaults)', () => {
  const bin = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'stacks-sweep');
  const env = { ...process.env }; delete env.SWEEP_REPO; delete env.SWEEP_GH_REPO;
  assert.throws(() => execFileSync(process.execPath, [bin, '--dry-run'], { encoding: 'utf8', env, stdio: 'pipe' }), /SWEEP_REPO/);
});

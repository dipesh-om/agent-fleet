# deps-link: one node_modules per lockfile

`deps-link <worktree>` gives a worktree a `node_modules` that shares files with a read-only store keyed by
`sha256(package-lock.json + "\nnode:<major>")`. A worktree on a known lockfile needs no download and no install.

Two modes (`DEPS_LINK_MODE`, default `hardlink`):
- `hardlink` (`cp -al`): files share the store's inodes, so a write fails with EACCES; directories are the worktree's own. Measured on the box (76k files): about 15 s cold, 0.06 s when already linked. **Default**, because Turbopack (`next build`) refuses symlinks that leave the project root ("Could not find the Next.js package").
- `symlink`: one symlink per top-level entry, about 0.15 s. Fine for tests and servers, but `next build` fails.

Store build measured: `heavy-run install -- npm ci` 220 s, 4.0G. The first worktree on a new lockfile builds the store once through `heavy-run install -- npm ci`
(install scope); concurrent callers wait on `<hash>.lock`.

- Store: `~/.cache/wb-node-modules/<hash>/` (`DEPS_LINK_ROOT` overrides), made `a-w`; `installs.log` gets `<iso> <hash> <seconds>` per build.
- Farm: real `node_modules` dir, top-level entries linked per the mode above; `@wb/*` point at the worktree's own `apps/*` / `packages/*`; `.cache` is a local dir; each workspace's nested `node_modules` is linked the same way; `node_modules/.deps-link.json` = `{hash, mode, linkedAt}` (`partial:true` while building; a partial or other-mode farm is relinked).
- Limit of hardlink mode (same user): the worktree's files are the store's inodes, so a `chmod` or an `npm install`/`rebuild` run inside a linked worktree (npm chmods `.bin` targets 0755) makes shared files writable. `deps-link --check` (and every "already linked" run) walks the whole store tree and reports a writable store file; it only detects, it does not repair. When it finds one the command exits 1 and prints the hint to run `deps-link --detach <wt>`; the damaged store must be removed and rebuilt (the writable bit is on the shared inode). **Never `npm install` in a linked worktree: run `deps-link --detach <wt>` first.**
- `--gc` only sees worktrees under its dirs, and skips stores linked in the last 24 h; a worktree elsewhere should keep its store by being passed as a dir. Stores are renamed to `<hash>.trash-<pid>` before deletion; dead `.tmp-`/`.trash-` leftovers are swept.
- A populated `node_modules` that deps-link did not create is never touched: remove it yourself first.
- `deps-link --check <wt>` (exit 1 on any problem): changed lockfile; in hardlink mode every file of the store tree (root and each workspace farm in the marker) must exist in the farm with the same dev+ino, and it reports missing / different / extra top-level entries (20 per kind) and writable store files. It only uses readdir and lstat, no file contents (about a second or two for 76k files). The fast path also touches the store directory's mtime so `--gc` sees it in use; a failure to touch is ignored.
- Locks: `--gc` takes the store's `<hash>.lock` (the one the builder holds) and skips a locked store; a lock of a dead pid is taken over. Each link or detach run holds `<wt>/.deps-link.lock` (removed at the end); a second run on the same worktree waits up to 10 min (`DEPS_LINK_WT_LOCK_TIMEOUT_MS`), then exits 1 with "another deps-link ... is working on <wt>".
- `deps-link --detach <wt>`: replace the farm with a private `heavy-run install -- npm ci` (**do this before any `npm install` in a linked worktree**; a write into a linked package fails with EACCES by design). The farm is removed before `npm ci` starts and there is no rollback: if the install fails the worktree has no `node_modules`; re-run `deps-link <wt>` to relink.
- `deps-link --gc [dir ...]`: remove stores no worktree under the dirs links to, keeping the newest 5. Nightly via `systemd/deps-link-gc.timer` (not installed by this change).

## Not wired by this change (the files are outside this repo)
- Worktree creation (`launch-parts`) is not in this repo; replace its `npm ci` with `deps-link "$worktree"`.
- `~/briefs/how-to-work.md` (outside this repo, not edited here): add "never `npm install` in a linked worktree; run `deps-link --detach <wt>` first".

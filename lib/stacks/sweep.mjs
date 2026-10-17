// Idle-stack stop and merged-lane cleanup (seed-tiers Task 15). Pure planning plus an executor over injected deps, so the tests run on a fake
// docker / gh / git fixture and nothing here touches a real stack.
//
//   stack = { name, project, running, clients, worktree?, branch?, dirty? }   name = project without the `wbs-` prefix (the lane)
//   rules, in order:
//     - never: `snapshot-builder`, anything under a protected path (`~/work/wb-live`), anything named in protected.txt; with no protected.txt
//       (protectedNames null) only a stack matching the explicit allow pattern is eligible at all;
//     - a stack whose worktree is the main checkout or matches several worktrees is skipped;
//     - a lane whose PR is merged (and has no open PR) is removed (containers, volumes, worktree), unless active-lanes.txt lists it active
//       (file missing: every lane counts active, nothing is removed) or its worktree has uncommitted changes (then skipped, reported);
//     - a running stack with no Postgres client connection for `idleMs` (2 h) is stopped; its data stays.

export const IDLE_MS = 2 * 3600 * 1000;
export const ALWAYS_PROTECTED = Object.freeze(['snapshot-builder']);

/** Names (one per line, `#` comments) of protected.txt: a stack/lane name or a path. */
export function parseProtected(text) {
  const set = new Set(String(text ?? '').split('\n').map((l) => l.replace(/#.*/, '').trim()).filter(Boolean));
  return set.size ? set : null; // an empty (truncated) file counts as missing: fail safe
}

/** Lanes of active-lanes.txt (one per line, `#` comments); null when the file is missing, which means every lane is active. */
export function parseActive(text) {
  return text == null ? null : parseProtected(text);
}

/** protected.txt: null when missing or empty (then only the allow pattern is eligible). */
export const parseProtectedFile = (text) => (text == null ? null : parseProtected(text));

const under = (p, root) => !!p && !!root && (p === root || p.startsWith(root.endsWith('/') ? root : `${root}/`));

/**
 * @param {{stacks: object[], now: number, lastActive: Record<string, number>, active: Set<string>|null, protectedNames: Set<string>|null, allow?: RegExp|null, protectedPaths?: string[],
 *   prState: (branch: string) => {merged: boolean, open: boolean}, idleMs?: number}} o
 * @returns {{actions: {stack: object, action: 'stop'|'remove'|'skip'|'keep', reason: string}[], lastActive: Record<string, number>}}
 */
export function planSweep({ stacks, now, lastActive, active, protectedNames, protectedPaths = [], allow = null, prState, idleMs = IDLE_MS, stopOnly = false }) {
  const seen = { ...lastActive };
  const actions = [];
  for (const s of stacks) {
    const act = (action, reason) => actions.push({ stack: s, action, reason });
    // a stack that is not running restarts its idle clock, so a stack brought back up gets a full idle window
    if (s.clients > 0 || !s.running || seen[s.project] == null) seen[s.project] = now;
    const named = [s.name, s.project, s.worktree].filter(Boolean);
    if (!protectedNames && !(allow && allow.test(s.name))) {
      act('skip', 'no protected.txt and not on the allow pattern');
      continue;
    }
    if (s.ambiguous) {
      act('skip', 'worktree not uniquely identified (main checkout or several matches)');
      continue;
    }
    const pathEntries = protectedNames ? [...protectedNames].filter((n) => n.startsWith('/')) : [];
    if (ALWAYS_PROTECTED.includes(s.name) || pathEntries.some((p) => under(s.worktree, p)) || named.some((n) => protectedNames?.has(n)) || protectedPaths.some((p) => under(s.worktree, p))) {
      act('skip', 'protected');
      continue;
    }
    // a merged lane that may not be removed still gets the idle check below (stopping keeps its data)
    let note = '';
    if (s.branch) {
      const pr = prState(s.branch);
      if (pr.merged && !pr.open) {
        if (stopOnly) note = 'merged, stop-only mode (never removed)';
        else if (!active || [s.name, s.project, s.branch, s.worktree && s.worktree.split('/').pop()].some((n) => n && active.has(n))) note = active ? 'merged but listed active' : 'merged, active-lanes.txt missing (all lanes count active)';
        else if (s.dirty) note = 'merged but the worktree has uncommitted changes';
        else {
          act('remove', 'PR merged');
          continue;
        }
      }
    }
    const why = (r) => (note ? `${r}; ${note}` : r);
    if (s.running && s.clients === 0 && now - seen[s.project] >= idleMs) act('stop', why(`no client connection for ${Math.round((now - seen[s.project]) / 60000)} min`));
    else act('keep', why(s.running ? (s.clients > 0 ? 'in use' : 'idle, not yet 2 h') : 'already stopped'));
  }
  return { actions, lastActive: seen };
}

/**
 * Carries the plan out. `deps`: stop(project), removeWorktree(path) then removeStack(project) (containers and volumes). A failing action is recorded as `error` and the rest go on. Returns what was done;
 * with dryRun nothing is called.
 */
export async function executeSweep(actions, deps, { dryRun = false, stopOnly = false } = {}) {
  const done = [];
  for (const { stack, action, reason } of actions) {
    if (action !== 'stop' && action !== 'remove') continue;
    if (stopOnly && action === 'remove') continue; // second guard: stop-only never deletes, whatever the plan says
    let error;
    if (!dryRun) {
      try {
        if (action === 'stop') await deps.stop(stack.project);
        else {
          // worktree first: git refuses a dirty, locked or main tree, and then the stack's data is still there
          if (stack.worktree) await deps.removeWorktree(stack.worktree);
          await deps.removeStack(stack.project);
        }
      } catch (e) {
        error = String(e?.message ?? e).split('\n')[0];
      }
    }
    done.push({ project: stack.project, action, reason, dryRun, ...(error ? { error } : {}) });
  }
  return done;
}

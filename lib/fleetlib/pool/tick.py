"""fleet-pool tick: the non-LLM dispatcher. One pass every 60 s, eight steps, each in its own try/except.

Modes: live (acts); shadow (runs every step against an in-memory SNAPSHOT of queue.db, so ghsync, renewals,
expiry and the like are simulated and logged; claims, sends, `gh pr comment` and reviewer starts are `would ...`
lines; queue.db, reviews.json, tick-state.json, lanes.json and hooks.json are never written, only tick.log;
pool.yaml `mode: shadow` also turns plain `tick` into a shadow run and makes the hooks do nothing); dry (prints
the plan, opens the queue read-only, writes nothing, takes no lock).

Leases: a claimed task expires only when its owner lane is positively down (or missing), or idle with no
transcript growth. A busy lane (at a prompt, in a long build) and a lane whose state is unknown because
`claude agents` failed are never expired, and their leases are not renewed that tick.

Pause (marker pool_dir()/paused, written by `fleet-pool pause`): only ghsync, lane states and lease renewal run.
No expiry (a paused fleet must not requeue claims), no pushes, no reviewers, no events, no deliveries.

Task 7, 8, 10 and 13 modules (deliver, review, metrics, reasons) are loaded lazily; a missing one logs
`skipped: <module> not installed` for the step that needs it and the rest of the tick carries on.
The dispatcher never merges and never approves: `ready to merge` is only an event to the coordinator.
"""
import fcntl
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import traceback

from datetime import datetime

from .. import clock, github, paths
from . import board, config, ghsync, hooks, lanes, queue

LOG_MAX = 1_000_000
LOG_KEEP = 500_000
CAP_FRESH_S = 600
IDLE_PUSH_S = 300
QUIET_MIN = 20
REVIEW_DEADLINE_S = 40  # one tick must not spend longer than this on gh calls for reviews
EVENT_MAX = 200
SENS_TTL_S = 7 * 86400
FILES_CAP = 100  # `gh pr view --json files` truncates here
SEEN_TTL_S = 6 * 3600  # a condition that stays true is announced again after this long
GREEN = ("SUCCESS", "SKIPPED")
MODES = ("live", "shadow", "dry")


# -- optional modules (built by another lane)

def _mod(name):
    """The module `deliver`/`review`/`metrics` (fleetlib.pool.*) or `reasons` (fleetlib.reasons); None when absent."""
    full = "fleetlib.reasons" if name == "reasons" else "fleetlib.pool." + name
    try:
        return importlib.import_module(full)
    except ImportError as e:
        if getattr(e, "name", None) in (full, full.rsplit(".", 1)[0]) or sys.modules.get(full, 0) is None:
            return None
        raise  # the module exists but is broken: that is a bug the step's try/except should log


# -- cap

def read_cap(cfg, now) -> int:
    try:
        with open(cfg["cap_file"]) as f:
            d = json.load(f)
        since = d.get("since")
        if not isinstance(since, (int, float)):
            since = os.path.getmtime(cfg["cap_file"])
        if now - since <= CAP_FRESH_S and isinstance(d.get("cap"), (int, float)):
            return int(d["cap"])
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    load = os.getloadavg()[0]
    return 16 if load < 16 else 8 if load < 28 else 3 if load <= 40 else 1


# -- gh helpers (read-only except comment)

def _home():
    return os.path.expanduser("~")


def _gh_full(cfg, repo):
    r = (cfg.get("repos") or {}).get(repo)
    return r.get("gh") if isinstance(r, dict) else None


def pr_target(cfg, t):
    """(repo key, owner/name) of the repo that holds the task's PR: its stored pr_repo, else the task's own.
    None when no configured repo matches: the caller skips the review rather than guess another repo."""
    full = t["pr_repo"] or _gh_full(cfg, t["repo"])
    for name, r in (cfg.get("repos") or {}).items():
        if isinstance(r, dict) and r.get("gh") == full:
            return name, full
    return None


def checks_green(full, n) -> bool:
    data = github.gh_json(_home(), "pr", "checks", str(n), "-R", full, "--json", "state")
    return (isinstance(data, list) and bool(data) and all(isinstance(c, dict) and c.get("state") in GREEN
                                                           for c in data))


def pr_info(full, n):
    """(files, labels) of a PR, or None when gh failed."""
    d = github.gh_json(_home(), "pr", "view", str(n), "-R", full, "--json", "files,labels")
    if not isinstance(d, dict):
        return None
    files = [f.get("path") for f in d.get("files") or [] if isinstance(f, dict) and f.get("path")]
    labels = [x.get("name") for x in d.get("labels") or [] if isinstance(x, dict) and x.get("name")]
    return files, labels


def base_ref(full, n):
    """The PR's base branch name, or None when gh failed (a stacked PR's base is not main)."""
    d = github.gh_json(_home(), "pr", "view", str(n), "-R", full, "--json", "baseRefName")
    if not isinstance(d, dict):
        return None
    b = d.get("baseRefName")
    return b if isinstance(b, str) and b else "main"


def live_head(full, n):
    d = github.gh_json(_home(), "pr", "view", str(n), "-R", full, "--json", "headRefOid")
    return d.get("headRefOid") if isinstance(d, dict) else None


def api_files(full, n):
    """Every file of a PR from `gh pr diff --name-only` (not capped at 100), or None when unavailable (a PR always has >= 1 file)."""
    try:
        r = subprocess.run(["gh", "pr", "diff", str(n), "-R", full, "--name-only"],
                           cwd=_home(), capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [x for x in r.stdout.splitlines() if x.strip()]
    return lines if r.returncode == 0 and lines else None


def post_comment(full, n, body) -> bool:
    try:
        r = subprocess.run(["gh", "pr", "comment", str(n), "-R", full, "--body", body], cwd=_home(),
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# -- the tick

class Tick:
    def __init__(self, now, mode):
        self.cfg = config.load()
        if mode == "live" and not config.is_live(self.cfg):
            mode = "shadow"  # only an explicit `mode: live` in a readable pool.yaml acts
        self.now, self.mode = now, mode
        self.live, self.dry = mode == "live", mode == "dry"
        self.pdir = os.path.join(paths.home(), "fleet", "pool")  # not pool_dir(): a dry run creates nothing
        self.db = None
        self.states = {}
        self.events = []
        self.cap = 16
        self.paused = False
        self.state = {}
        self.reviews = {"running": {}, "done": {}}
        self.planned = set()  # task ids "claimed" in shadow/dry this tick
        self.keys = []  # `once` keys recorded this tick (forgotten again if no event route worked)

    # log: file for live/shadow, stdout for dry
    def log(self, msg):
        line = str(msg).rstrip()
        if self.dry:
            print(line)
            return
        try:
            p = os.path.join(queue.pool_dir(), "tick.log")
            self._trim(p)
            with paths.open_private(p, "a") as f:
                f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S%z"), line))
        except OSError:
            pass

    @staticmethod
    def _trim(p):
        try:
            if os.path.getsize(p) <= LOG_MAX:
                return
            with open(p, "rb") as f:
                f.seek(-LOG_KEEP, os.SEEK_END)
                data = f.read()
            data = data[data.find(b"\n") + 1:]
            tmp = "%s.%d.tmp" % (p, os.getpid())
            with paths.open_private(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, p)
        except OSError:
            pass

    def step(self, label, fn, needs=()):
        mods = []
        for name in needs:
            m = _mod(name)
            if m is None:
                self.log("%s: skipped: %s not installed" % (label, name))
                return None
            mods.append(m)
        try:
            return fn(*mods)
        except Exception:
            self.log("%s failed:\n%s" % (label, traceback.format_exc()))
            return None

    # persistent state (live only)
    def _file(self, name):
        return os.path.join(self.pdir, name)

    def _load(self, name, default):
        try:
            with open(self._file(name)) as f:
                d = json.load(f)
            return d if isinstance(d, type(default)) else default
        except (OSError, ValueError):
            return default

    def _save(self, name, data):
        if not self.live:
            return
        queue.pool_dir()
        tmp = self._file(name) + ".%d.tmp" % os.getpid()
        with paths.open_private(tmp) as f:
            json.dump(data, f)
        os.replace(tmp, self._file(name))

    def once(self, key) -> bool:
        """True the first time `key` is seen (and again after SEEN_TTL_S). Shadow and dry never remember."""
        seen = self.state.setdefault("seen", {})
        if key in seen and self.now - seen[key] < SEEN_TTL_S:
            return False
        if self.live:
            seen[key] = self.now
            self.keys.append(key)
        for k in [k for k, t in seen.items() if self.now - t >= SEEN_TTL_S]:
            del seen[k]
        return True

    def event(self, text, task=None, lane=None):
        text = text if len(text) <= EVENT_MAX else text[:EVENT_MAX - 3] + "..."
        self.events.append(text)
        if self.live:
            queue.log_event(self.db, self.now, task, lane, "event", text)

    # -- steps
    def open(self):
        if self.live:
            self.db = queue.open_db()
            return
        if self.mode == "shadow":
            self.db = queue.snapshot(self._file("queue.db"))  # the real file is only read
            return
        p = self._file("queue.db")
        if os.path.exists(p):
            self.db = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
            self.db.row_factory = sqlite3.Row

    def s1_ghsync(self):
        repos = {n: _gh_full(self.cfg, n) for n in self.cfg["repos"] if _gh_full(self.cfg, n)}
        if self.dry or self.db is None:
            self.log("dry: would run ghsync for %s" % ", ".join(sorted(repos)))
            return
        for e in ghsync.sync(self.db, repos, self.now):
            self.log("ghsync: " + e)

    def s2_lanes(self):
        self.states = lanes.states(self.cfg, self.now, **({} if self.live else {"save": False}))
        if self.states and all(s.status == "unknown" for s in self.states.values()):
            self.log("lane state unknown (`claude agents` failed): no lease renewal or expiry this tick")
        self.log("lanes: " + ", ".join("%s=%s" % (n, s.status) for n, s in sorted(self.states.items())))

    def s3_leases(self):
        if self.db is None:
            return
        unknown = {n for n, st in self.states.items() if st.status == "unknown"}
        for t in self.db.execute("SELECT id, owner FROM tasks WHERE state='claimed'").fetchall():
            st = self.states.get(t["owner"])
            if st is not None and st.status not in ("down", "unknown") and st.transcript_grew_10m:
                if not self.dry:
                    queue.renew(self.db, t["id"], self.now)
                else:
                    self.log("dry: would renew lease of %s" % t["id"])
        if self.paused:
            return  # a paused fleet must not requeue claims
        # only a lane that is down (or gone), or idle without transcript growth, can lose its claim
        protect = {n for n, st in self.states.items()
                   if st.status in ("busy", "unknown") or (st.status == "idle" and st.transcript_grew_10m)}
        if unknown:
            self.log("lease expiry skipped for lanes with unknown state: %s" % ", ".join(sorted(unknown)))
        if self.dry:
            for t in self.db.execute("SELECT id, owner FROM tasks WHERE state='claimed' AND lease_until < ?",
                                     (self.now,)):
                if t["owner"] not in protect:
                    self.log("dry: would expire lease of %s" % t["id"])
            return
        for tid in queue.expire(self.db, self.now, protect=protect):
            row = queue.get(self.db, tid)
            self.log("lease expired: %s -> %s" % (tid, row["state"]))
            queue.log_event(self.db, self.now, tid, None, "expire", row["state"])
            if row["state"] == "blocked":
                self.event("blocked: %s after 2 expired leases" % tid, tid)

    def s4_cap(self):
        self.cap = read_cap(self.cfg, self.now)
        active = sum(1 for s in self.states.values() if s.status == "busy")
        self.log("cap: %d, active lanes: %d" % (self.cap, active))
        if any(s.status == "unknown" for s in self.states.values()):
            self.log("lane state unknown: treating the cap as reached (no pushes, no reviewers)")
            active = max(active, self.cap)
        return active

    def _next_ready(self, repos):
        for r in queue.ready(self.db, repos):
            if r["id"] not in self.planned:
                return r
        return None

    def s4b_samples(self, metrics):
        """Pilot metric samples (live only; a shadow snapshot is discarded): one `lane_idle` per idle lane per tick,
        `ready` when work for that lane was ready, so `metrics.daily` can count idle-with-ready minutes."""
        if not self.live or self.db is None:
            return
        for name in self.cfg["lanes"]:
            st = self.states.get(name)
            if st is None or st.status != "idle":
                continue
            if any(r["state"] in ("claimed", "changes") for r in queue.held_by(self.db, name)):
                continue  # it has its work; the lane is just between prompts
            repos = (self.cfg["lanes"][name] or {}).get("repos") or []
            metrics.record_idle(self.db, self.now, name, bool(queue.ready(self.db, repos)))

    def s5_push(self, deliver, active):
        if self.db is None:
            return
        for name in self.cfg["lanes"]:
            st = self.states.get(name)
            if active >= self.cap:
                self.log("cap reached (%d): no more pushes this tick" % self.cap)
                return
            if st is None or st.status != "idle" or st.idle_s < IDLE_PUSH_S:
                continue  # a down lane is never pushed
            if any(r["state"] in ("claimed", "changes") for r in queue.held_by(self.db, name)):
                continue
            repos = (self.cfg["lanes"][name] or {}).get("repos") or []
            if not self.live:
                row = self._next_ready(repos)
                if row is None:
                    continue
                self.planned.add(row["id"])
                self.log("%swould claim %s for %s and send card" % ("dry: " if self.dry else "", row["id"], name))
                active += 1
                continue
            row, newly = queue.claim_ex(self.db, name, repos, self.now)
            if row is None:
                continue
            active += 1
            if not newly:  # the Stop hook claimed it a moment ago and already handed the lane its card
                self.log("%s already holds %s (hook claim); no card sent" % (name, row["id"]))
                continue
            text = hooks.card(row, self.cfg)
            queue.log_event(self.db, self.now, row["id"], name, "claim", "push fallback")
            self.log("claimed %s for %s (push fallback)" % (row["id"], name))
            root = hooks.lane_root(self.cfg, st.cwd)[1] or (self.cfg["lanes"][name] or {}).get("worktree")
            try:
                if not root:
                    raise OSError("no worktree known for lane")
                hooks.write_card(os.path.expanduser(root), text)
            except OSError as e:
                self.log("write_card %s failed: %s" % (name, e))
            try:
                ok, code = deliver.send(self.db, name, text, self.now, "card")
            except Exception as e:
                ok, code = False, "error " + type(e).__name__
            self.log("card to %s: %s %s" % (name, ok, code))
            if not ok and code == "undelivered":
                # typed and Enter pressed, but the window did not show it: the lane may be working on it. Keep the
                # claim (its lease expires on its own) so no second lane takes the task, and tell the coordinator.
                if self.once("undelivered:%s:%s" % (row["id"], name)):
                    self.event("card for %s to %s may or may not have arrived (undelivered); claim kept"
                               % (row["id"], name), row["id"], name)
            elif not ok:  # the lane never saw the card: give back OUR claim without burning an attempt
                cur = self.db.execute("UPDATE tasks SET state='todo', owner=NULL, lease_until=NULL, updated=?"
                                      " WHERE id=? AND state='claimed' AND owner=?", (self.now, row["id"], name))
                if cur.rowcount:
                    queue.log_event(self.db, self.now, row["id"], name, "release", "card not delivered: %s" % code)
                    self.log("released claim of %s: card to %s not delivered (%s)" % (row["id"], name, code))

    def s5b_retry_fixes(self, deliver):
        """A fixes message that failed is retried while the owner is idle and quiet."""
        pending = self.state.setdefault("fixes_pending", {})
        if not self.live or self.db is None:
            return
        for tid, lane in list(pending.items()):
            row = queue.get(self.db, tid)
            if row is None or row["state"] != "changes" or row["owner"] != lane:
                del pending[tid]
                continue
            st = self.states.get(lane)
            if st is None or st.status != "idle" or st.transcript_grew_10m:
                continue
            text = self._fixes_text(row)
            try:
                ok, code = deliver.send(self.db, lane, text, self.now, "fixes")
            except Exception as e:
                ok, code = False, "error " + type(e).__name__
            self.log("fixes retry to %s: %s %s" % (lane, ok, code))
            if ok:
                del pending[tid]

    @staticmethod
    def _fixes_text(row):
        try:
            findings = [str(x) for x in json.loads(row["note"] or "[]")]
        except (ValueError, TypeError):
            findings = [str(row["note"])]
        return ("review of #%s (%s) asks for changes: %s" % (row["pr"], row["id"], "; ".join(findings)))[:1200]

    # reviews
    def _running_limit(self):
        return max(0, min(int(self.cfg.get("max_reviewers") or 3), self.cap))

    def s6_collect(self, review):
        if self.db is None:
            return
        running = self.reviews["running"]
        if not self.live:
            if running:
                self.log("%swould collect %d running review(s)" % ("dry: " if self.dry else "", len(running)))
            return
        # forget verdicts of tasks that are merged, dropped or gone
        gone = []
        for key in self.reviews["done"]:
            row = queue.get(self.db, key.rsplit("@", 1)[0])
            if row is None or row["state"] in ("merged", "dropped"):
                gone.append(key)
        for key in gone:
            del self.reviews["done"][key]
        if gone:
            self._save("reviews.json", self.reviews)
        for run_id, info in list(running.items()):
            res = review.collect(self.cfg, run_id, self.now)
            if res is None:
                continue
            try:
                self._finish(run_id, info, res)
            except Exception:
                self.log("review %s handling failed:\n%s" % (run_id, traceback.format_exc()))
                self.event("review handling failed: #%s %s" % (info.get("pr"), info.get("task")), info.get("task"))
            finally:
                running.pop(run_id, None)
                self._save("reviews.json", self.reviews)

    def _finish(self, run_id, info, res):
        t = queue.get(self.db, info["task"])
        full = info.get("full") or _gh_full(self.cfg, info["repo"])
        n, tid, sha = info["pr"], info["task"], info["head_sha"]
        if not isinstance(res, dict):
            res = {"verdict": "ESCALATE", "findings": ["reviewer result was not an object"], "head_sha": sha}
        if t is None or t["state"] != "pr_open" or t["head_sha"] != sha:
            self.log("review %s discarded: task changed or head moved" % run_id)
            return
        if not full or live_head(full, n) != sha:  # the head on GitHub right now must be the reviewed one
            self.log("review %s discarded: head on GitHub is not %s" % (run_id, sha[:8]))
            return
        verdict, findings = res.get("verdict"), [str(x) for x in res.get("findings") or []]
        if res.get("head_sha") != sha or verdict not in ("MERGE-OK", "CHANGES", "ESCALATE"):
            verdict, findings = "ESCALATE", ["review result is for another head, has none, or has no valid verdict"] + findings
        self.reviews["done"]["%s@%s" % (tid, sha)] = verdict
        self._save("reviews.json", self.reviews)
        body = "[pool review @%s] %s\n%s" % (sha[:8], verdict, "\n".join("- " + f for f in findings))[:6000]
        if not post_comment(full, n, body):
            self.log("gh pr comment #%s failed" % n)
        queue.log_event(self.db, self.now, tid, t["owner"], "review", verdict)
        if verdict == "CHANGES":
            queue.set_state(self.db, tid, "changes", note=json.dumps(findings), updated=self.now)
            if not t["owner"]:
                self.event("review asked for changes on #%s %s but it has no owner to send them to" % (n, tid), tid)
                return
            deliver = _mod("deliver")
            ok, code = False, "deliver not installed"
            if deliver is not None:
                try:
                    ok, code = deliver.send(self.db, t["owner"], self._fixes_text(queue.get(self.db, tid)),
                                            self.now, "fixes")
                except Exception as e:
                    ok, code = False, "error " + type(e).__name__
            self.log("fixes to %s: %s %s" % (t["owner"], ok, code))
            if not ok:
                self.state.setdefault("fixes_pending", {})[tid] = t["owner"]
                self.event("could not deliver fixes to %s for #%s %s" % (t["owner"], n, tid), tid, t["owner"])
        elif verdict == "MERGE-OK":
            if checks_green(full, n):
                self.event("ready to merge: #%s %s" % (n, tid), tid, t["owner"])
            else:
                self.log("MERGE-OK for #%s but checks are not green; no event" % n)
        else:
            self.event("review escalated: #%s %s: %s" % (n, tid, findings[0] if findings else verdict), tid, t["owner"])

    def _is_sensitive(self, review, full, n) -> bool:
        """Unknown counts as sensitive: a truncated or failed file list must not let a migration through."""
        info = pr_info(full, n)
        if info is None:
            return True
        files, labels = api_files(full, n), info[1]
        if files is None:
            files = info[0]
            if len(files) >= FILES_CAP:
                return True
        return bool(review.is_sensitive(files, labels, self.cfg))

    def s6_start(self, review, active):
        if self.db is None:
            return
        if active >= self.cap:
            return
        running = self.reviews["running"]
        busy_runs = {(i["task"], i["head_sha"]) for i in running.values()}
        slots = self._running_limit() - len(running)
        started = time.monotonic()
        sens = self.state.setdefault("sens", {})
        for k in [k for k, ts in sens.items() if self.now - ts > SENS_TTL_S]:
            del sens[k]
        for t in self.db.execute("SELECT * FROM tasks WHERE state='pr_open' AND pr IS NOT NULL AND head_sha IS NOT NULL"
                                 " ORDER BY id").fetchall():
            tid, n, sha = t["id"], t["pr"], t["head_sha"]
            if (tid, sha) in busy_runs or "%s@%s" % (tid, sha) in self.reviews["done"] or tid in self.planned:
                continue
            if time.monotonic() - started > REVIEW_DEADLINE_S:
                self.log("review loop deadline reached; the rest waits for the next tick")
                break
            key = "%s@%s" % (tid, sha)
            target = pr_target(self.cfg, t)
            if target is None:
                self.log("review skipped: #%s %s is in %s, which matches no configured repo"
                         % (n, tid, t["pr_repo"] or t["repo"]))
                continue
            repo_key, full = target
            if key not in sens:
                if not full or not checks_green(full, n):
                    continue
                if self._is_sensitive(review, full, n):
                    if self.live:
                        sens[key] = self.now
                    sens_now = True
                else:
                    sens_now = False
            else:
                sens_now = True
            if sens_now:
                if self.once("sens:%s:%s" % (tid, sha)):
                    self.event("review needed (sensitive): #%s %s" % (n, tid), tid, t["owner"])
                continue
            if slots <= 0:
                continue
            slots -= 1
            if not self.live:
                self.planned.add(tid)
                self.log("%swould start review #%s %s at %s" % ("dry: " if self.dry else "", n, tid, sha[:8]))
                continue
            base = base_ref(full, n)
            if base is None:
                self.log("review waits: base branch of #%s unknown" % n)
                continue
            try:
                run_id = review.start(self.cfg, repo_key, n, sha, base)
            except getattr(review, "ReviewError", ()) as e:
                self.log("review start failed for #%s %s: %s" % (n, tid, e))
                if self.once("review-start:%s:%s" % (tid, sha)):
                    self.event("review could not start: #%s %s: %s" % (n, tid, e), tid, t["owner"])
                continue
            running[run_id] = {"task": tid, "pr": n, "repo": repo_key, "full": full, "head_sha": sha,
                               "started": self.now}
            self._save("reviews.json", self.reviews)
            queue.log_event(self.db, self.now, tid, t["owner"], "review_start", run_id)
            self.log("started review %s" % run_id)

    # watchdog events
    def s7_watchdog(self):
        try:
            self._s7()
        finally:
            self._save("tick-state.json", self.state)

    def _s7(self):
        quiet = self.state.setdefault("quiet", {})
        for name, st in sorted(self.states.items()):
            if st.status == "down" and self.db is not None:
                for r in queue.held_by(self.db, name):
                    if r["state"] == "changes" and self.once("down-changes:%s:%s" % (name, r["id"])):
                        # expiry covers only `claimed`; a changes task keeps its owner (the review findings are
                        # in its note) so the event tells the coordinator to decide
                        self.event("lane %s down holding changes task %s" % (name, r["id"]), r["id"], name)
        reasons = _mod("reasons")
        if reasons is not None:
            self._reasons(reasons)
        else:
            for name, st in sorted(self.states.items()):
                if st.status == "busy" and not st.transcript_grew_10m:
                    # quiet counts from the first tick that saw no growth in the 10-min window
                    last = quiet.setdefault(name, self.now)
                    mins = (self.now - last) // 60
                    if mins >= QUIET_MIN and self.once("quiet:%s:%s" % (name, last)):
                        self.event("lane %s: busy but quiet %d min" % (name, mins), None, name)
                        self._stall(name, mins)
                elif st.status == "busy":
                    quiet[name] = self.now
                else:
                    quiet.pop(name, None)
        alert = os.path.join(self.cfg["alerts_dir"], "ALERT-delivery.md")
        try:
            m = os.path.getmtime(alert)
            if m != self.state.get("alert_mtime"):
                if self.live:
                    self.state["alert_mtime"] = m
                self.event("delivery alert: see ALERT-delivery.md")
        except OSError:
            pass
        metrics = _mod("metrics")
        if metrics is not None and self.live and self.db is not None:
            tz = clock.zone(self.cfg.get("timezone") or "UTC")  # the metrics' own days, not the box's local time
            day = datetime.fromtimestamp(self.now - 86400, tz).strftime("%Y-%m-%d")
            p = os.path.join(queue.pool_dir(), "metrics", day + ".json")
            if not os.path.exists(p):
                paths.private_dir(os.path.dirname(p))
                if hasattr(metrics, "prune"):  # once a day, with the daily file
                    try:
                        metrics.prune(self.db, self.now)
                    except Exception as e:
                        self.log("sample prune failed: %s" % type(e).__name__)
                data = metrics.daily(self.db, day, self.cfg)
                tmp = "%s.%d.tmp" % (p, os.getpid())
                with paths.open_private(tmp) as f:
                    json.dump(data, f)
                os.replace(tmp, p)

    def _stall(self, lane, minutes):
        """Log a `stall_detected` sample (minutes from the stall's start to this event) when metrics is installed."""
        metrics = _mod("metrics")
        if metrics is not None and self.live and self.db is not None:
            try:
                metrics.record_stall(self.db, self.now, lane, minutes)
            except Exception as e:  # a sample is never worth the rest of the watchdog
                self.log("stall sample failed: %s" % type(e).__name__)

    def _reasons(self, reasons):
        """Task 13: one reason per lane. Facts are what the pool knows without reading panes (never stored)."""
        store = self._load("lane-reasons.json", {})
        out = []
        for name, st in sorted(self.states.items()):
            task = pr = None
            if self.db is not None:
                held = queue.held_by(self.db, name)
                if held:
                    r = held[0]
                    merged = {x["id"] for x in self.db.execute("SELECT id FROM tasks WHERE state='merged'")}
                    deps = json.loads(r["deps"] or "[]")
                    task = {"id": r["id"], "deps_open": any(d not in merged for d in deps)}
                    if r["pr"]:
                        done = self.reviews["done"]
                        pr = {"number": r["pr"], "head_sha": r["head_sha"], "checks": "none",
                              "reviewed_at_head": "%s@%s" % (r["id"], r["head_sha"]) in done}
            facts = reasons.Facts(lane=name, status=st.status, idle_s=st.idle_s, pane_tail_raw="",
                                  transcript_recent=[], pr=pr, task=task, needs_human=False,
                                  cap_reached=sum(1 for s in self.states.values() if s.status == "busy") >= self.cap,
                                  usage_paused=False, subagent_quiet_min=None)
            reason = reasons.classify(facts)
            ent = reasons.track(store, name, reason, self.now)
            since = (ent or {}).get("since", self.now) if isinstance(ent, dict) else self.now
            lim = getattr(reason, "escalate_after_min", None)
            out.append({"lane": name, "status": st.status, "code": reason.code, "detail": reason.detail,
                        "since": since, "action": reason.action, "owner": reason.owner})
            if lim is not None and self.now >= since + lim * 60 and self.once("reason:%s:%s:%s" % (name, reason.code, since)):
                self.event("lane %s: %s %s" % (name, reason.code, reason.detail), None, name)
                if reason.code == "hung_subagent":
                    self._stall(name, (self.now - since) // 60)
        self._save("lane-reasons.json", store if isinstance(store, dict) else {})
        self._save("lane-reasons-view.json", out)

    def s9_board(self):
        """Task 12: sample the ready/claimed series and publish the agent-fleet board on every 5th tick."""
        if self.dry or self.db is None:
            return
        res = board.tick_step(self.db, self.cfg, self.now, shadow=not self.live, states=self.states)
        if res is not None:
            self.log("board: " + res)

    # one batched message
    def s8_events(self):
        if not self.events:
            return
        text = " / ".join(self.events)
        if not self.live:
            self.log("%swould send coordinator: %s" % ("dry: " if self.dry else "", text))
            return
        ok, code = False, "deliver not installed"
        try:
            deliver = _mod("deliver")
            if deliver is None:
                self.log("8 events: skipped: deliver not installed")
            else:
                ok, code = deliver.send(self.db, "coordinator", text, self.now, "coordinator")
        except Exception as e:
            ok, code = False, "error " + type(e).__name__
            self.log("coordinator send failed:\n%s" % traceback.format_exc())
        self.log("coordinator message: %s %s" % (ok, code))
        wrote = False
        if not ok:
            try:
                d = self.cfg["alerts_dir"]
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, time.strftime("%H%M", time.localtime(self.now)) + "-pool.md")
                with paths.open_private(p, "a") as f:
                    f.write("# pool events (coordinator delivery failed: %s)\n%s\n"
                            % (code, "\n".join("- " + e for e in self.events)))
                wrote = True
                self.log("wrote " + p)
            except Exception as e:
                self.log("could not write the alert file: %s" % e)
        if not (ok or wrote):  # nobody heard: announce the same conditions again next tick
            seen = self.state.setdefault("seen", {})
            for k in self.keys:
                seen.pop(k, None)
            self._save("tick-state.json", self.state)

    def go(self):
        self.paused = os.path.exists(self._file("paused"))
        self.log("tick start mode=%s%s" % (self.mode, " paused" if self.paused else ""))
        self.step("open", self.open)
        if self.live or self.mode == "shadow":
            self.state = self._load("tick-state.json", {})
            self.reviews = self._load("reviews.json", {"running": {}, "done": {}})
            for k in ("running", "done"):
                if not isinstance(self.reviews.get(k), dict):
                    self.reviews[k] = {}
            for k in ("seen", "sens", "fixes_pending", "quiet"):
                if not isinstance(self.state.get(k), dict):
                    self.state[k] = {}
        self.step("1 ghsync", self.s1_ghsync)
        self.step("2 lanes", self.s2_lanes)
        self.step("3 leases", self.s3_leases)
        if self.paused:
            self.log("paused: no claims, pushes, reviews, events or deliveries")
            self.step("9 board", self.s9_board)
            return []
        active = self.step("4 cap", self.s4_cap)
        if active is None:
            active = 0
        self.step("4b samples", self.s4b_samples, needs=("metrics",))
        self.step("5 push", lambda d: self.s5_push(d, active), needs=("deliver",))
        self.step("5b fixes retry", self.s5b_retry_fixes, needs=("deliver",))
        self.step("6a collect", self.s6_collect, needs=("review",))
        self.step("6b reviews", lambda r: self.s6_start(r, active), needs=("review",))
        self.step("7 watchdog", self.s7_watchdog)
        self.step("8 events", self.s8_events)
        self.step("9 board", self.s9_board)
        return list(self.events)


def run(now, mode="live") -> list:
    """One dispatcher pass; returns the events (the coordinator message lines) of this tick."""
    if mode not in MODES:
        raise ValueError("mode must be one of %s" % (MODES,))
    t = Tick(now, mode)
    try:
        return t.go()
    finally:
        if t.db is not None:
            t.db.close()


def main(mode="live") -> int:
    if mode == "dry":
        run(int(time.time()), "dry")
        return 0
    if mode == "live" and not config.is_live(config.load()):
        mode = "shadow"  # anything but an explicit `mode: live` (also a missing or broken pool.yaml) is shadow
    fd = os.open(os.path.join(queue.pool_dir(), "tick.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            Tick(int(time.time()), mode).log("previous tick still running; skipping this one")
            return 0
        run(int(time.time()), mode)
        return 0
    finally:
        os.close(fd)

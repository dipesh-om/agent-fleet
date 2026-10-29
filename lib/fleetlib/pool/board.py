"""The agent-fleet board: a read-only README of the pool, published to its own repo (dipesh-om/agent-fleet-board).

It never touches dipesh-om/fleet-board; any board_repo whose repository name is not exactly `agent-fleet-board` is
refused, and so is a clone whose origin is not such a repo.

Contract with the tick (tick.py calls `tick_step(db, cfg, now, shadow, states)` once per tick, after step 8):
  board.append_series(db, now, cfg=None)        live only: appends a ready/claimed sample to pool_dir()/series.csv
  board.maybe_publish(cfg, tick_no, now, shadow=False, db=None, states=None)
                                                publishes on every 5th tick and returns None otherwise
`db` is the tick's own connection (the in-memory snapshot in shadow mode) and `states` the tick's lane states; the
board never opens the real queue in shadow mode and never calls `claude agents` when states are given.
Shadow mode (fail closed): the board renders from the snapshot with a SHADOW header and publishes only to the
board repo (it commits and pushes there, as in
plan Task 12 step 3; paused and shadow ticks publish too), but writes no local state (no series.csv, board-tick.json or board-backoff.json); the every-5th-tick
decision is stateless, int(now // 60) % 5 == 0. Publishing is bounded (GIT_TIMEOUT_S per git call, BUDGET_S in
all, ssh in batch mode) and a failed publish is not retried for 5 minutes (live). publish itself never raises.

What it reads from the tick (all written by tick.py): events `review` (task, detail = verdict) for results,
reviews.json "running" for running reviewers, lane-reasons-view.json for each lane's reason (never lanes.json,
which is lanes.py's transcript-size file), and tick.log: its mtime is the last tick time and its "... failed"
lines from the last hour are the dispatcher errors.

The board repo MUST be private: published files hold counts, ids, lane names, ISO times and titles cut to 60 characters. No pane text, no event
detail beyond a delivery result code, no message text.
"""
import csv
import io
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone

from .. import clock, paths
from . import config, lanes, metrics, queue, review

OWNER_REPO = "dipesh-om/agent-fleet-board"
REPO_NAME = "agent-fleet-board"
TITLE_MAX = 60
SERIES_KEEP_S = 72 * 3600
CHART_HOURS = 48
GIT_TIMEOUT_S = 25
BUDGET_S = 60
BACKOFF_S = 300
HEARTBEAT_S = 15 * 60  # republish at least this often so the README "Updated" time stays fresh
CAP_FRESH_S = 600
UPDATED_RE = re.compile(r"^Updated: .*$", re.M)
CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


class BoardError(Exception):
    pass


# ---------- helpers ----------

def _iso(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hm(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%m-%d %H:%M")


def _cell(v, limit=None):
    """Plain text safe inside a markdown table cell."""
    s = "" if v is None else re.sub(r"[\x00-\x1f\x7f]+", " ", str(v))
    s = s.replace("|", "/").replace("`", "'").replace("<", "&lt;").replace(">", "&gt;").strip()
    if limit and len(s) > limit:
        s = s[:limit - 3] + "..."
    s = re.sub(r"([\[\]!()\\])", r"\\\1", s)  # no links, images or escapes from plan text
    return s or "-"


def _table(head, rows):
    if not rows:
        return "_none_\n"
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def _pr(v):
    return _cell("#%s" % v) if v else "-"


FORMULA_START = ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20")


def csv_safe(v):
    """A CSV cell that a spreadsheet will not evaluate as a formula."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, int):
        return str(v)
    s = str(v)
    t = s.lstrip(" \t\r\n\u00a0\u3000\ufeff")
    return "'" + s if t[:1] in FORMULA_START or s[:1] in "\t\r\n" else s


def _csv(header, rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for r in rows:
        w.writerow([csv_safe(c) for c in r])
    return buf.getvalue()


# ---------- series (chart data) ----------

def _pdir():
    """The pool dir for READING; unlike queue.pool_dir() it creates nothing (shadow mode writes no state)."""
    return os.path.join(paths.home(), "fleet", "pool")


def _series_path():
    return os.path.join(_pdir(), "series.csv")


def read_series():
    rows = []
    try:
        with open(_series_path(), newline="") as f:
            for r in csv.reader(f):
                try:
                    rows.append((int(r[0]), int(r[1]), int(r[2])))
                except (ValueError, IndexError):
                    continue
    except OSError:
        pass
    return rows


def _counts(db, cfg=None):
    repos = None
    if cfg and isinstance(cfg.get("lanes"), dict):
        repos = {r for l in cfg["lanes"].values() if isinstance(l, dict) for r in l.get("repos") or []}
    if not repos:
        repos = {r["repo"] for r in db.execute("SELECT DISTINCT repo FROM tasks")}
    ready = len(queue.ready(db, repos))
    claimed = db.execute("SELECT COUNT(*) FROM tasks WHERE state='claimed'").fetchone()[0]
    return ready, claimed


def append_series(db, now, cfg=None):
    """Tick step: record (ts, ready, claimed). Rows older than 72 h are dropped. Returns the row."""
    ready, claimed = _counts(db, cfg)
    row = (int(now), ready, claimed)
    rows = [r for r in read_series() if r[0] >= now - SERIES_KEEP_S and r[0] < now] + [row]
    queue.pool_dir()  # live only: creates the private dir
    tmp = _series_path() + ".tmp"
    with paths.open_private(tmp) as f:
        f.write(_csv(("ts", "ready", "claimed"), rows))
    os.replace(tmp, _series_path())
    return row


def _chart(now):
    hour = int(now) // 3600
    buckets = {}
    for ts, ready, claimed in read_series():  # later rows win inside an hour
        buckets[ts // 3600] = (ready, claimed)
    hours = range(hour - CHART_HOURS + 1, hour + 1)
    last, ready_l, claimed_l = (0, 0), [], []
    for h in hours:
        last = buckets.get(h, last)
        ready_l.append(last[0])
        claimed_l.append(last[1])
    top = max(ready_l + claimed_l + [1])
    labels = ", ".join('"%02d"' % (h % 24) for h in hours)
    return "\n".join([
        "```mermaid", "xychart-beta", '    title "Ready vs claimed, hourly, last 48 h (UTC hour)"',
        "    x-axis [%s]" % labels, '    y-axis "tasks" 0 --> %d' % (top + 1),
        "    line [%s]" % ", ".join(map(str, ready_l)),
        "    line [%s]" % ", ".join(map(str, claimed_l)),
        "```", "", "First line: ready. Second line: claimed.", ""])


# ---------- sections ----------

def _cap(cfg, now):
    try:
        with open(config._expand(cfg.get("cap_file") or config.DEFAULTS["cap_file"])) as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("cap"), int) and not isinstance(d["cap"], bool):
            fresh = os.stat(config._expand(cfg["cap_file"])).st_mtime
            if now - fresh <= CAP_FRESH_S:
                return d["cap"], "cap.json"
    except (OSError, ValueError, TypeError, KeyError):
        pass
    try:
        load = os.getloadavg()[0]
    except OSError:
        return "n/a", "computed"
    return (16 if load < 16 else 8 if load < 28 else 3 if load < 40 else 1), "computed"


def _recent_errors(now):
    """Count tick.log lines from the last hour that report a failed step or send (text itself is never published)."""
    n = 0
    try:
        with open(os.path.join(_pdir(), "tick.log"), errors="replace") as f:
            for line in f.readlines()[-5000:]:
                ts, _, msg = line.partition(" ")
                try:
                    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z").timestamp()
                except ValueError:
                    continue
                if t >= now - 3600 and re.search(r"\bfailed\b", msg):
                    n += 1
    except OSError:
        pass
    return n


def _json(name, default):
    try:
        with open(os.path.join(_pdir(), name)) as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _dispatcher(db, cfg, now, shadow):
    try:
        last = _hm(os.stat(os.path.join(_pdir(), "tick.log")).st_mtime) + " UTC"
    except OSError:
        last = "never"
    errs = _recent_errors(now)
    paused = os.path.exists(os.path.join(_pdir(), "paused"))
    cap, src = _cap(cfg, now)
    return ("## Dispatcher\n\n- Last tick: %s\n- Errors in the last hour: %d\n- State: %s\n- Load cap: %s (%s)\n- Mode: %s\n"
            % (last, errs, "PAUSED" if paused else "running", cap, src, "SHADOW" if shadow else "live"))


def _lanes(db, cfg, now, states):
    if states is None:
        try:
            states = lanes.states(cfg, now, save=False)
        except Exception:
            states = {}
    rows = []
    reasons = {r.get("lane"): r.get("code") for r in _json("lane-reasons-view.json", []) if isinstance(r, dict)}
    for name in sorted(cfg.get("lanes") or {}):
        st = states.get(name)
        held = queue.held_by(db, name)
        task = next((t for t in held if t["state"] in ("claimed", "changes")), held[0] if held else None)
        lease = "-"
        if task is not None and task["state"] == "claimed" and task["lease_until"]:
            lease = "%d" % max(0, (task["lease_until"] - now) // 60)
        d = db.execute("SELECT ts, detail FROM events WHERE kind='deliver' AND lane=? ORDER BY rowid DESC LIMIT 1",
                       (name,)).fetchone()
        code = "-"
        if d:
            w = (d["detail"] or "").rsplit(" ", 1)[-1]
            code = "%s %s" % (w if CODE_RE.match(w) else "?", _hm(d["ts"]))
        rows.append([_cell(name), st.status if st else "unknown", _cell(task["id"] if task else None),
                     _cell(task["state"] if task else None), lease,
                     str(st.idle_s // 60) if st and st.status != "down" else "-",
                     _cell(reasons.get(name)) if CODE_RE.match(str(reasons.get(name) or "")) else "-", code])
    return "## Lanes\n\n" + _table(["lane", "status", "task", "task state", "lease min left", "idle min", "reason", "last delivery"], rows)


def _qrows(rows):
    return [[_cell(t["id"]), _cell(t["title"], TITLE_MAX), _cell(t["owner"]), _pr(t["pr"])] for t in rows]


def _queue(db, cfg):
    repos = {r for l in (cfg.get("lanes") or {}).values() if isinstance(l, dict) for r in l.get("repos") or []}
    ready = queue.ready(db, repos)
    n = {r["state"]: r["c"] for r in db.execute("SELECT state, COUNT(*) c FROM tasks GROUP BY state")}
    head = ["id", "title", "owner", "PR"]
    out = ["## Queue\n", "Counts: ready %d, claimed %d, PR open %d, changes %d, blocked %d, dropped %d, merged %d.\n"
           % (len(ready), n.get("claimed", 0), n.get("pr_open", 0), n.get("changes", 0), n.get("blocked", 0),
              n.get("dropped", 0), n.get("merged", 0))]
    out.append("### Ready (top 10 by priority)\n\n" + _table(head, _qrows(ready[:10])))
    for title, state in (("Claimed", "claimed"), ("Changes", "changes"), ("Blocked", "blocked")):
        rows = db.execute("SELECT * FROM tasks WHERE state=? ORDER BY priority, id", (state,)).fetchall()
        out.append("### %s\n\n%s" % (title, _table(head, _qrows(rows))))
    return "\n".join(out)


def _running_reviews(now):
    rows = []
    for info in _json("reviews.json", {}).get("running", {}).values() if isinstance(_json("reviews.json", {}), dict) else []:
        if not isinstance(info, dict):
            continue
        started = info.get("started") if isinstance(info.get("started"), (int, float)) else now
        rows.append([_pr(info.get("pr")), _cell(info.get("task")), _hm(started), "%d" % max(0, (now - started) // 60)])
    return rows


def _reviews(db, now):
    res = []
    for e in db.execute("SELECT e.ts, e.task, e.detail, t.pr, t.head_sha FROM events e LEFT JOIN tasks t ON t.id=e.task"
                        " WHERE e.kind='review' ORDER BY e.rowid DESC LIMIT 10"):
        verdict = (e["detail"] or "").strip()
        verdict = verdict if verdict in review.VERDICTS else "?"
        sha = e["head_sha"] if e["head_sha"] and re.fullmatch(r"[0-9a-fA-F]{8,64}", e["head_sha"]) else ""
        res.append([_pr(e["pr"]), _cell(e["task"]), verdict, sha[:8] or "-", _hm(e["ts"])])
    return ("## Reviews\n\n### Running\n\n" + _table(["PR", "task", "started", "minutes"], _running_reviews(now))
            + "\n### Last 10 results\n\n" + _table(["PR", "task", "verdict", "head", "time (UTC)"], res))


def _events(db):
    rows = []
    for e in db.execute("SELECT e.ts, e.kind, e.task, e.lane, t.pr FROM events e LEFT JOIN tasks t ON t.id=e.task"
                        " WHERE e.kind NOT IN (?,?) ORDER BY e.rowid DESC LIMIT 20", metrics.SAMPLED_KINDS):
        rows.append([_hm(e["ts"]), _cell(e["kind"]), _cell(e["task"]), _cell(e["lane"]), _pr(e["pr"])])
    return "## Events (last 20)\n\n" + _table(["time (UTC)", "kind", "task", "lane", "PR"], rows)


def pilot_measures(db, cfg, now, days=7):
    """[(measure, pilot, baseline, target, mark)], mark PASS | MISS | n/a. Spec section 2.
    Days are cfg["timezone"] days, as in metrics. A measure with no samples is n/a, never PASS."""
    tz = clock.zone((cfg or {}).get("timezone") or "UTC")
    end = datetime.strptime(metrics.today(cfg, datetime.fromtimestamp(now, tz)), "%Y-%m-%d").date()
    window = [(end - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    pilot = sorted(cfg.get("lanes") or {})
    per = [metrics.daily(db, d, cfg) for d in window]
    mean = metrics.pilot_means(per, pilot)  # the same definition as `fleet-pool metrics`
    idle, merged, sampled = mean["idle"], mean["merged"], mean["pairs"] > 0
    base = metrics.baseline(cfg, window, set(pilot))
    deliveries = sum(p["deliveries"] for p in per)
    undelivered = sum(p["deliveries_without_result"] for p in per)
    detect = [p["detect_minutes"] for p in per if p["detect_minutes"] is not None]
    interventions = sum(p["dispatch_interventions"] for p in per)

    def f(v):
        return "n/a" if v is None else "%.1f" % v
    idle_mark = "n/a" if not sampled or base["idle"] is None else ("PASS" if idle <= 0.2 * base["idle"] else "MISS")
    merged_mark = "n/a" if base["merged"] is None else ("PASS" if merged >= base["merged"] else "MISS")
    return [
        ("idle-with-ready minutes per lane-day", f(idle) if sampled else "n/a", f(base["idle"]), "down 80% or more", idle_mark),
        ("deliveries without a result", str(undelivered) if deliveries else "n/a", "-", "0",
         "n/a" if not deliveries else ("PASS" if undelivered == 0 else "MISS")),
        ("minutes to detect a hung lane", str(max(detect)) if detect else "n/a", "-", "10 or less",
         "n/a" if not detect else ("PASS" if max(detect) <= 10 else "MISS")),
        ("tasks merged per lane-day", f(merged), f(base["merged"]), "not below baseline", merged_mark),
        ("dispatch interventions (7 days)", str(interventions), "-", "0 per day", "PASS" if interventions == 0 else "MISS"),
    ]


def _pilot(db, cfg, now):
    rows = [[_cell(a), b, c, d, e] for a, b, c, d, e in pilot_measures(db, cfg, now)]
    return "## Pilot (last 7 days)\n\n" + _table(["measure", "pilot", "baseline", "target", "result"], rows)


# ---------- render ----------

def render(db, cfg, now, shadow=False, states=None) -> str:
    shadow = bool(shadow)
    head = ["# agent-fleet board: the pool", "",
            "Updated: %s" % _iso(now), "",
            "**%s**" % ("SHADOW: the dispatcher is logging what it would do, not acting" if shadow else "LIVE"),
            "", "Pool lanes only. The whole fleet is on fleet-board. Counts and ids only; no pane or message text.", "",
            "This README lists task titles (60 characters) and lane names: the board repo must be private.", ""]
    return "\n".join(head + [_dispatcher(db, cfg, now, shadow), _lanes(db, cfg, now, states), _queue(db, cfg),
                             _reviews(db, now), _events(db), _pilot(db, cfg, now), "## Chart\n\n" + _chart(now)])


def queue_csv(db) -> str:
    rows = [(t["id"], os.path.basename(str(t["plan"] or "")), t["repo"], t["state"], t["owner"], t["pr"], t["attempts"],
             _iso(t["updated"]) if t["updated"] else "")
            for t in db.execute("SELECT * FROM tasks ORDER BY id")]
    return _csv(("id", "plan", "repo", "state", "owner", "pr", "attempts", "updated"), rows)


# ---------- publish ----------

def _name(spec):
    s = spec.strip().rstrip("/")
    if s.endswith(".git"):
        s = s[:-4]
    return re.split(r"[/:]", s)[-1]


def _canon(spec):
    """A local path is resolved through symlinks (a link named agent-fleet-board may point at fleet-board)."""
    spec = spec.strip()
    if "://" not in spec and not re.match(r"^[\w.-]+@[\w.-]+:", spec) and os.path.exists(spec):
        return os.path.realpath(spec)
    return spec


def check_repo(spec) -> str:
    """Return the remote to use for `spec`, or raise BoardError. Only a repository named agent-fleet-board passes."""
    if not isinstance(spec, str) or not spec.strip():
        raise BoardError("board_repo is not set")
    spec = spec.strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", spec) and not os.path.isabs(spec) and not spec.startswith("."):
        if spec != OWNER_REPO:
            raise BoardError("board_repo %s is not %s" % (spec, OWNER_REPO))
        return "https://github.com/%s.git" % OWNER_REPO
    spec = _canon(spec)
    if _name(spec) != REPO_NAME:
        raise BoardError("board_repo %s is not named %s" % (spec, REPO_NAME))
    return spec


class _Git:
    """git with a scrubbed environment and a shared time budget; every call is bounded."""

    def __init__(self, budget=None):
        self.deadline = time.monotonic() + (BUDGET_S if budget is None else budget)

    @staticmethod
    def env():
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true", GIT_CONFIG_NOSYSTEM="1",
                   GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10")
        return env

    def __call__(self, clone, *args, check=True):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise BoardError("publish time budget used up")
        argv = ["git", "-c", "user.name=fleet-pool", "-c", "user.email=fleet-pool@localhost",
                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never",
                *(["-C", clone] if clone else []), *args]
        try:
            r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               timeout=min(GIT_TIMEOUT_S, left), env=self.env())
        except subprocess.TimeoutExpired:
            raise BoardError("git %s timed out" % args[0])
        if check and r.returncode != 0:
            text = (r.stderr or r.stdout).strip()
            raise BoardError("git %s: %s" % (args[0], text.splitlines()[-1][:200] if text else "exit %d" % r.returncode))
        return r


def _read(path):
    """File text, or None when missing or a symlink (never followed)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd) as f:
        return f.read()


def _write(path, text):
    try:
        if os.path.islink(path):
            os.unlink(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    except OSError as e:
        raise BoardError("cannot write %s: %s" % (os.path.basename(path), e.__class__.__name__))
    with os.fdopen(fd, "w") as f:
        f.write(text)


def _same(a, b):
    return _canon(a) == _canon(b)


def _verify_origin(git, clone, remote):
    """The clone may only ever talk to `remote`: one fetch url, one push url, no rewriting, nothing else."""
    if not os.path.isdir(os.path.join(clone, ".git")) or os.path.islink(os.path.join(clone, ".git")):
        raise BoardError("board_clone has no real .git directory")
    fetch = _git_lines(git(clone, "remote", "get-url", "--all", "origin"))
    push = _git_lines(git(clone, "remote", "get-url", "--push", "--all", "origin"))
    eff = git(clone, "ls-remote", "--get-url", "origin").stdout.strip()
    if len(fetch) != 1 or len(push) != 1:
        raise BoardError("board_clone origin must have exactly one url and no pushurl")
    for u in (fetch[0], push[0], eff):
        if not _same(u, remote):
            raise BoardError("board_clone origin %s is not board_repo" % u)
    if _name(_canon(fetch[0])) != REPO_NAME:
        raise BoardError("board_clone origin is not named %s" % REPO_NAME)
    if git(clone, "config", "--get-regexp", r"^url\..*insteadof$", check=False).stdout.strip():
        raise BoardError("board_clone has a url rewrite rule (insteadOf)")
    if git(clone, "ls-remote", "--get-url", remote).stdout.strip() != remote:
        raise BoardError("a url rewrite rule applies to board_repo")


def _git_lines(r):
    return [l for l in r.stdout.splitlines() if l.strip()]


def _sync(git, remote, clone):
    """Clone or fetch, verify, fast-forward. Returns (branch, unpushed commits count)."""
    if not os.path.lexists(os.path.join(clone, ".git")):
        if os.path.exists(clone) and os.listdir(clone):
            raise BoardError("board_clone %s exists and is not a git clone" % clone)
        os.makedirs(os.path.dirname(clone) or ".", exist_ok=True)
        git(None, "clone", "-q", remote, clone)
    _verify_origin(git, clone, remote)
    git(clone, "fetch", "-q", remote, "+refs/heads/*:refs/remotes/origin/*")
    has_head = git(clone, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0
    cur = git(clone, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip() or "main"
    tracked = git(clone, "rev-parse", "-q", "--verify", "refs/remotes/origin/" + cur, check=False).returncode == 0
    if tracked and not has_head:
        git(clone, "checkout", "-q", "-B", cur, "origin/" + cur)
    elif tracked:
        git(clone, "merge", "-q", "--ff-only", "origin/" + cur)
    elif not has_head:
        git(clone, "symbolic-ref", "HEAD", "refs/heads/" + cur)
    ahead = 0
    if git(clone, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0:
        rng = "origin/%s..HEAD" % cur if tracked else "HEAD"
        ahead = int(git(clone, "rev-list", "--count", rng).stdout.strip() or 0)
    return cur, ahead


_VOLATILE = re.compile(r"^(Updated: |- Last tick: ).*$", re.M)
_NUMCELL = re.compile(r"(?<=\| )\d+(?= \|)")


def _stable(text):
    """README text without the lines and table numbers that move every minute, for the 'did it change' test."""
    return "\n".join(_NUMCELL.sub("#", l) if l.startswith("|") else l for l in _VOLATILE.sub("", text).splitlines())


def _age(readme, now):
    m = re.search(r"^Updated: (\S+)$", readme or "", re.M)
    try:
        return now - datetime.strptime(m.group(1).rstrip("Z"), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except (AttributeError, ValueError):
        return HEARTBEAT_S + 1


def publish(cfg, now, shadow=False, db=None, states=None) -> str:
    """Write README.md, queue.csv and series.csv into board_clone and push one new commit (plain push, no force)
    to board_repo. Returns 'pushed', 'unchanged' or 'push failed: <why>'. Never raises.

    `db` is the tick's connection. Shadow mode requires it (the snapshot) and never opens the real queue; live
    without it opens and closes the queue. A new commit is made only when README/queue.csv content changed
    (ignoring the Updated line and per-minute numbers) or the README is 15 minutes old; series.csv rides along."""
    opened = None
    try:
        remote = check_repo(cfg.get("board_repo"))
        clone = config._expand(cfg.get("board_clone") or "")
        if not clone:
            raise BoardError("board_clone is not set")
        clone = os.path.abspath(clone)
        if db is None:
            if shadow:
                raise BoardError("shadow mode needs the tick's snapshot db")
            db = opened = queue.open_db()
        git = _Git()
        readme, qcsv = render(db, cfg, now, shadow, states), queue_csv(db)
        series = _read(_series_path()) or _csv(("ts", "ready", "claimed"), [])
        branch, ahead = _sync(git, remote, clone)
        old_readme, old_q = _read(os.path.join(clone, "README.md")), _read(os.path.join(clone, "queue.csv"))
        changed = (old_readme is None or old_q is None or _stable(old_readme) != _stable(readme) or old_q != qcsv
                   or _age(old_readme, now) >= HEARTBEAT_S
                   or _read(os.path.join(clone, "series.csv")) is None)
        if changed:
            for name, text in (("README.md", readme), ("queue.csv", qcsv), ("series.csv", series)):
                _write(os.path.join(clone, name), text)
            git(clone, "add", "--", "README.md", "queue.csv", "series.csv")
            if git(clone, "diff", "--cached", "--quiet", check=False).returncode != 0:
                git(clone, "commit", "-q", "-m", "board: %s%s" % (_iso(now), " (shadow)" if shadow else ""))
                ahead += 1
        if not ahead:
            return "unchanged"
        git(clone, "push", "-q", remote, "HEAD:refs/heads/" + branch)
        return "pushed"
    except BoardError as e:
        return "push failed: %s" % e
    except Exception as e:  # never break the tick
        return "push failed: %s" % e.__class__.__name__
    finally:
        if opened is not None:
            opened.close()


def _state_write(name, data):
    p = os.path.join(queue.pool_dir(), name)
    tmp = p + ".tmp"
    with paths.open_private(tmp) as f:
        json.dump(data, f)
    os.replace(tmp, p)


def next_tick_no() -> int:
    """Count board steps in pool_dir()/board-tick.json (live only)."""
    n = _json("board-tick.json", {}).get("n")
    n = (n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0) + 1
    _state_write("board-tick.json", {"n": n})
    return n


def maybe_publish(cfg, tick_no, now, shadow=False, db=None, states=None):
    """Tick step: publish on every 5th tick; None on the others, and None inside a 5-minute back-off after a
    failed publish. Shadow mode decides from the clock (no counter, no back-off file)."""
    due = (int(now // 60) % 5 == 0) if shadow else (int(tick_no) % 5 == 0)
    if not due:
        return None
    if not shadow:
        until = _json("board-backoff.json", {}).get("until")
        if isinstance(until, (int, float)) and not isinstance(until, bool) and now < until:
            return None
    res = publish(cfg, now, shadow=shadow, db=db, states=states)
    if not shadow:
        try:
            if res.startswith("push failed"):
                _state_write("board-backoff.json", {"until": int(now) + BACKOFF_S})
            else:
                os.unlink(os.path.join(_pdir(), "board-backoff.json"))
        except OSError:
            pass
    return res


def tick_step(db, cfg, now, shadow=False, states=None):
    """What tick.py calls once per tick: live samples the series and counts ticks; shadow writes nothing local."""
    if not shadow:
        append_series(db, now, cfg)
        return maybe_publish(cfg, next_tick_no(), now, False, db=db, states=states)
    return maybe_publish(cfg, None, now, True, db=db, states=states)

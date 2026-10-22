"""The agent-fleet board: a read-only README of the pool, published to its own repo (dipesh-om/agent-fleet-board).

It never touches dipesh-om/fleet-board; any board_repo whose repository name is not exactly `agent-fleet-board` is
refused, and so is a clone whose origin is not such a repo.

Contract with the tick (tick.py calls `tick_step(db, cfg, now, shadow)`, which is the two functions below plus a
persistent tick counter):
  board.append_series(db, now, cfg=None)        once per tick: appends a ready/claimed sample to pool_dir()/series.csv
  board.maybe_publish(cfg, tick_no, now, shadow=False)
                                                once per tick, after the other steps: publishes on every 5th tick
                                                (tick_no % 5 == 0) and returns None otherwise. The tick passes
                                                shadow=True in shadow mode, so the README header says SHADOW.
Both are safe to call from the tick's per-step try/except; publish itself never raises.

What it reads from the tick (all written by tick.py): events `review` (task, detail = verdict) for results,
reviews.json "running" for running reviewers, lane-reasons-view.json for each lane's reason (never lanes.json,
which is lanes.py's transcript-size file), and tick.log: its mtime is the last tick time and its "... failed"
lines from the last hour are the dispatcher errors.

Published files hold counts, ids, lane names, ISO times and titles cut to 60 characters. No pane text, no event
detail beyond a delivery result code, no message text.
"""
import csv
import io
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone

from .. import paths
from . import config, lanes, metrics, queue, review

OWNER_REPO = "dipesh-om/agent-fleet-board"
REPO_NAME = "agent-fleet-board"
TITLE_MAX = 60
SERIES_KEEP_S = 72 * 3600
CHART_HOURS = 48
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
    s = s.replace("|", "/").replace("`", "'").replace("<", "(").replace(">", ")").strip()
    if limit and len(s) > limit:
        s = s[:limit - 3] + "..."
    return s or "-"


def _table(head, rows):
    if not rows:
        return "_none_\n"
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def _pr(v):
    return "#%s" % v if v else "-"


def csv_safe(v):
    """A CSV cell that a spreadsheet will not evaluate as a formula."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, int):
        return str(v)
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r", "\n") else s


def _csv(header, rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for r in rows:
        w.writerow([csv_safe(c) for c in r])
    return buf.getvalue()


# ---------- series (chart data) ----------

def _series_path():
    return os.path.join(queue.pool_dir(), "series.csv")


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
        since = d.get("since")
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
        with open(os.path.join(queue.pool_dir(), "tick.log"), errors="replace") as f:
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
        with open(os.path.join(queue.pool_dir(), name)) as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _dispatcher(db, cfg, now, shadow):
    try:
        last = _hm(os.stat(os.path.join(queue.pool_dir(), "tick.log")).st_mtime) + " UTC"
    except OSError:
        last = "never"
    errs = _recent_errors(now)
    paused = os.path.exists(os.path.join(queue.pool_dir(), "paused"))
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
                        " ORDER BY e.rowid DESC LIMIT 20"):
        rows.append([_hm(e["ts"]), _cell(e["kind"]), _cell(e["task"]), _cell(e["lane"]), _pr(e["pr"])])
    return "## Events (last 20)\n\n" + _table(["time (UTC)", "kind", "task", "lane", "PR"], rows)


def pilot_measures(db, cfg, now, days=7):
    """[(measure, pilot, baseline, target, mark)], mark PASS | MISS | n/a. Spec section 2."""
    end = datetime.fromtimestamp(now, timezone.utc).date()
    from datetime import timedelta
    window = [(end - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    pilot = sorted(cfg.get("lanes") or {})
    per = [metrics.daily(db, d, dict(cfg, timezone="UTC")) for d in window]
    lane_days = max(1, len(pilot) * len(window))
    idle = sum(sum(p["idle_with_ready_min"].values()) for p in per) / lane_days
    merged = sum(sum(p["tasks_merged"].values()) for p in per) / lane_days
    base = metrics.baseline(cfg, window, set(pilot))
    undelivered = sum(p["deliveries_without_result"] for p in per)
    detect = [p["detect_minutes"] for p in per if p["detect_minutes"] is not None]
    interventions = sum(p["dispatch_interventions"] for p in per)

    def f(v):
        return "n/a" if v is None else "%.1f" % v
    idle_mark = "n/a" if base["idle"] is None else ("PASS" if idle <= 0.2 * base["idle"] else "MISS")
    merged_mark = "n/a" if base["merged"] is None else ("PASS" if merged >= base["merged"] else "MISS")
    return [
        ("idle-with-ready minutes per lane-day", f(idle), f(base["idle"]), "down 80% or more", idle_mark),
        ("deliveries without a result", str(undelivered), "-", "0", "PASS" if undelivered == 0 else "MISS"),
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
            "", "Pool lanes only. The whole fleet is on fleet-board. Counts and ids only; no pane or message text.", ""]
    return "\n".join(head + [_dispatcher(db, cfg, now, shadow), _lanes(db, cfg, now, states), _queue(db, cfg),
                             _reviews(db, now), _events(db), _pilot(db, cfg, now), "## Chart\n\n" + _chart(now)])


def queue_csv(db) -> str:
    rows = [(t["id"], t["plan"], t["repo"], t["state"], t["owner"], t["pr"], t["attempts"], _iso(t["updated"]) if t["updated"] else "")
            for t in db.execute("SELECT * FROM tasks ORDER BY id")]
    return _csv(("id", "plan", "repo", "state", "owner", "pr", "attempts", "updated"), rows)


# ---------- publish ----------

def _name(spec):
    s = spec.strip().rstrip("/")
    if s.endswith(".git"):
        s = s[:-4]
    return re.split(r"[/:]", s)[-1]


def check_repo(spec) -> str:
    """Return the remote to use for `spec`, or raise BoardError. Only a repository named agent-fleet-board passes."""
    if not isinstance(spec, str) or not spec.strip():
        raise BoardError("board_repo is not set")
    spec = spec.strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", spec) and not os.path.isabs(spec) and not spec.startswith("."):
        if spec != OWNER_REPO:
            raise BoardError("board_repo %s is not %s" % (spec, OWNER_REPO))
        return "https://github.com/%s.git" % OWNER_REPO
    if _name(spec) != REPO_NAME:
        raise BoardError("board_repo %s is not named %s" % (spec, REPO_NAME))
    return spec


def _git(clone, *args, check=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    argv = ["git", "-c", "user.name=fleet-pool", "-c", "user.email=fleet-pool@localhost",
            "-c", "commit.gpgsign=false", *(["-C", clone] if clone else []), *args]
    r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120, env=env)
    if check and r.returncode != 0:
        raise BoardError("git %s: %s" % (args[0], (r.stderr or r.stdout).strip().splitlines()[-1:][0][:200]
                                         if (r.stderr or r.stdout).strip() else "exit %d" % r.returncode))
    return r


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def _sync(remote, clone):
    if not os.path.isdir(os.path.join(clone, ".git")):
        if os.path.exists(clone) and os.listdir(clone):
            raise BoardError("board_clone %s exists and is not a git clone" % clone)
        os.makedirs(os.path.dirname(clone) or ".", exist_ok=True)
        _git(None, "clone", "-q", remote, clone)
    else:
        url = _git(clone, "config", "--get", "remote.origin.url").stdout.strip()
        if _name(url) != REPO_NAME:
            raise BoardError("board_clone origin %s is not named %s" % (url, REPO_NAME))
        _git(clone, "fetch", "-q", "origin")
    cur = _git(clone, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip() or "main"
    if _git(clone, "rev-parse", "-q", "--verify", "refs/remotes/origin/" + cur, check=False).returncode == 0:
        if _git(clone, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode != 0:
            _git(clone, "checkout", "-q", "-B", cur, "origin/" + cur)
        else:
            _git(clone, "merge", "-q", "--ff-only", "origin/" + cur)
    elif _git(clone, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode != 0:
        _git(clone, "symbolic-ref", "HEAD", "refs/heads/" + cur)
    return cur


def publish(cfg, now, shadow=False, db=None) -> str:
    """Write README.md, queue.csv and series.csv into board_clone and push one new commit (plain push, no force)
    to board_repo. Returns 'pushed', 'unchanged' or 'push failed: <why>'. Never raises."""
    try:
        remote = check_repo(cfg.get("board_repo"))
        clone = config._expand(cfg.get("board_clone") or "")
        if not clone:
            raise BoardError("board_clone is not set")
        db = db or queue.open_db()
        files = {"README.md": render(db, cfg, now, shadow), "queue.csv": queue_csv(db),
                 "series.csv": _read(_series_path()) or _csv(("ts", "ready", "claimed"), [])}
        branch = _sync(remote, clone)
        fresh = False
        for name, text in files.items():
            old = _read(os.path.join(clone, name))
            if old is None:
                fresh = True
            elif name == "README.md":
                if UPDATED_RE.sub("", old) != UPDATED_RE.sub("", text):
                    fresh = True
                else:
                    m = re.search(r"^Updated: (\S+)Z?$", old, re.M)
                    try:
                        age = now - datetime.strptime(m.group(1).rstrip("Z"), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                    except (AttributeError, ValueError):
                        age = HEARTBEAT_S + 1
                    fresh = fresh or age >= HEARTBEAT_S
            elif old != text:
                fresh = True
        if not fresh:
            return "unchanged"
        for name, text in files.items():
            with open(os.path.join(clone, name), "w") as f:
                f.write(text)
        _git(clone, "add", "--", *files)
        if not _git(clone, "status", "--porcelain").stdout.strip():
            return "unchanged"
        _git(clone, "commit", "-q", "-m", "board: %s%s" % (_iso(now), " (shadow)" if shadow else ""))
        _git(clone, "push", "-q", "origin", "HEAD:refs/heads/" + branch)
        return "pushed"
    except BoardError as e:
        return "push failed: %s" % e
    except Exception as e:  # never break the tick
        return "push failed: %s" % e.__class__.__name__


def next_tick_no() -> int:
    """Count board steps in pool_dir()/board-tick.json (kept in shadow mode too, unlike tick-state.json)."""
    p = os.path.join(queue.pool_dir(), "board-tick.json")
    n = _json("board-tick.json", {}).get("n")
    n = (n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0) + 1
    tmp = p + ".tmp"
    with paths.open_private(tmp) as f:
        json.dump({"n": n}, f)
    os.replace(tmp, p)
    return n


def tick_step(db, cfg, now, shadow=False):
    """What tick.py calls once per tick (live and shadow): sample the series, count the tick, publish every 5th."""
    append_series(db, now, cfg)
    return maybe_publish(cfg, next_tick_no(), now, shadow)


def maybe_publish(cfg, tick_no, now, shadow=False):
    """Tick step: publish on every 5th tick; None on the others."""
    if int(tick_no) % 5 != 0:
        return None
    return publish(cfg, now, shadow)

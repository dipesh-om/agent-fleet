"""fleet-pool command line."""
import argparse
import json
import os
import sys
import time

from .. import paths
from . import board, config, hooks, importer, lanes, metrics, queue, tick


def _hook(kind):
    """Run a hook: print only the JSON dict; on any error log to hooks.log and print nothing. Always 0."""
    import signal

    def _late(*_):
        raise TimeoutError("hook deadline")
    try:
        signal.signal(signal.SIGALRM, _late)
        signal.alarm(hooks.HOOK_DEADLINE_S)  # backstop: a hook that cannot finish in time exits 0, silent
    except (ValueError, OSError):
        pass
    try:  # the alarm can land anywhere up to the final alarm(0): nothing it raises may leave this function
        try:
            payload = json.loads(sys.stdin.read())
            if not isinstance(payload, dict):
                raise ValueError("hook payload is not an object")
            out = hooks.stop_hook(payload, int(time.time())) if kind == "stop" else hooks.session_start_hook(payload)
            if out is not None:
                sys.stdout.write(json.dumps(out) + "\n")
        except BaseException as e:  # a hook bug must never trap a lane
            signal.alarm(0)  # first: logging must not be interrupted, and the alarm must not fire again
            hooks.log_error("hook " + str(kind), e)
        finally:
            signal.alarm(0)
    except BaseException:  # the deadline fired inside the handler above
        signal.alarm(0)
    return 0


STATES = ("todo", "claimed", "pr_open", "changes", "merged", "blocked", "dropped")


def _paused_path():
    return os.path.join(queue.pool_dir(), "paused")


def status_text(now) -> str:
    """Lanes, held tasks, ready count, running reviews, last 10 events. No pane text."""
    cfg = config.load()
    db = queue.open_db()
    out = ["# fleet-pool status", "", "paused: " + ("yes" if os.path.exists(_paused_path()) else "no"), "",
           "## Lanes"]
    try:
        states = lanes.states(cfg, now, save=False)
    except Exception as e:  # status must work when tmux or claude are unavailable
        states, _ = {}, out.append("(lane states unavailable: %s)" % type(e).__name__)
    for name in cfg["lanes"]:
        st = states.get(name)
        held = ", ".join("%s %s%s" % (r["id"], r["state"], " #%s" % r["pr"] if r["pr"] else "")
                         for r in queue.held_by(db, name)) or "-"
        out.append("- %s: %s (idle %ss); holds %s" % (name, st.status if st else "unknown",
                                                      st.idle_s if st else "?", held))
    counts = {r[0]: r[1] for r in db.execute("SELECT state, COUNT(*) FROM tasks GROUP BY state")}
    repos = {r for spec in cfg["lanes"].values() for r in (spec or {}).get("repos") or []}
    out += ["", "## Queue", "Ready: %d" % len(queue.ready(db, repos)),
            "States: " + (", ".join("%s %d" % kv for kv in sorted(counts.items())) or "empty")]
    try:
        with open(os.path.join(queue.pool_dir(), "reviews.json")) as f:
            running = (json.load(f) or {}).get("running")
    except (OSError, ValueError, AttributeError):
        running = None
    running = {k: v for k, v in (running if isinstance(running, dict) else {}).items() if isinstance(v, dict)}
    out += ["", "## Running reviews"] + (["- %s (#%s %s)" % (k, v.get("pr"), v.get("task")) for k, v in running.items()]
                                          or ["none"])
    out += ["", "## Last events"]
    rows = db.execute("SELECT ts, task, lane, kind, detail FROM events WHERE kind NOT IN (?,?) ORDER BY rowid DESC LIMIT 10",
                      metrics.SAMPLED_KINDS).fetchall()
    out += ["- %s %s %s%s" % (time.strftime("%m-%d %H:%M", time.localtime(r["ts"])), r["kind"], r["detail"],
                              " (%s)" % r["task"] if r["task"] else "") for r in rows] or ["none"]
    return "\n".join(out) + "\n"


def _queue_cmd(args):
    db = queue.open_db()
    now = int(time.time())
    if args.qcmd == "list":
        for r in db.execute("SELECT * FROM tasks ORDER BY priority, id"):
            print("%-14s %-8s %-10s %-6s %s" % (r["id"], r["state"], r["owner"] or "-", r["pr"] or "-", r["title"]))
        return 0
    if args.qcmd == "dep":
        for tid in (args.id, args.dep):
            if queue.get(db, tid) is None:
                print("fleet-pool queue dep: no task %s" % tid, file=sys.stderr)
                return 1
        graph = {r["id"]: json.loads(r["deps"] or "[]") for r in db.execute("SELECT id, deps FROM tasks")}
        stack, seen = [args.dep], set()
        while stack:  # a cycle exists if `id` is reachable from `dep`
            cur = stack.pop()
            if cur == args.id:
                print("fleet-pool queue dep: %s -> %s would make a dependency cycle" % (args.id, args.dep),
                      file=sys.stderr)
                return 1
            if cur not in seen:
                seen.add(cur)
                stack.extend(graph.get(cur, []))
        deps = graph[args.id]
        if args.dep not in deps:
            deps.append(args.dep)
        db.execute("UPDATE tasks SET deps=?, updated=? WHERE id=?", (json.dumps(deps), now, args.id))
        queue.log_event(db, now, args.id, "human", "queue_dep", args.dep)
        print("%s depends on %s" % (args.id, " ".join(deps)))
        return 0
    if args.qcmd == "set":
        if args.state not in STATES:
            print("fleet-pool queue set: state must be one of %s" % ", ".join(STATES), file=sys.stderr)
            return 2
        if queue.get(db, args.id) is None:
            print("fleet-pool queue set: no task %s" % args.id, file=sys.stderr)
            return 1
        extra = {"owner": None, "lease_until": None} if args.state in ("todo", "dropped", "blocked") else {}
        if args.state in ("claimed", "pr_open", "changes"):
            if not args.owner:
                print("fleet-pool queue set: %s needs --owner <lane>" % args.state, file=sys.stderr)
                return 2
            extra = {"owner": args.owner}
            if args.state == "claimed":
                extra["lease_until"] = now + queue.LEASE_S
        queue.set_state(db, args.id, args.state, updated=now, **extra)
        queue.log_event(db, now, args.id, "human", "queue_set", args.state)
        print("%s -> %s" % (args.id, args.state))
        return 0
    return 2


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet-pool")
    sub = ap.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("queue").add_subparsers(dest="qcmd", required=True)
    q.add_parser("list")
    dp = q.add_parser("dep").add_subparsers(dest="dcmd", required=True).add_parser("add")
    dp.add_argument("id")
    dp.add_argument("dep")
    st = q.add_parser("set")
    st.add_argument("id")
    st.add_argument("state")
    st.add_argument("--owner")
    imp = q.add_parser("import")
    imp.add_argument("plan")
    imp.add_argument("--prefix", required=True)
    imp.add_argument("--repo", required=True)
    lane = sub.add_parser("lane").add_subparsers(dest="lcmd", required=True).add_parser("add")
    lane.add_argument("lane", nargs="?")
    lane.add_argument("--coordinator", action="store_true")
    tk = sub.add_parser("tick")
    mode = tk.add_mutually_exclusive_group()
    mode.add_argument("--shadow", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    sub.add_parser("pause")
    sub.add_parser("resume")
    sp = sub.add_parser("status")
    sp.add_argument("--md")
    met = sub.add_parser("metrics")
    met.add_argument("--days", type=int, default=7)
    bd = sub.add_parser("board")
    bd.add_argument("--dry-run", action="store_true")
    hk = sub.add_parser("hook").add_subparsers(dest="hcmd", required=True)
    hk.add_parser("stop")
    hk.add_parser("session-start")
    args = ap.parse_args(argv)
    if args.cmd == "metrics":
        if args.days < 1:
            ap.error("--days must be at least 1")
        cfg = config.load()
        print(metrics.table(queue.open_db(), cfg, args.days, metrics.today(cfg)))
        return 0
    if args.cmd == "board":
        cfg = config.load()
        if args.dry_run:
            print(board.render(queue.open_db(), cfg, int(time.time())))
            return 0
        res = board.publish(cfg, int(time.time()))
        print(res)
        return 1 if res.startswith("push failed") else 0
    if args.cmd == "hook":
        return _hook(args.hcmd)
    if args.cmd == "tick":
        return tick.main("dry" if args.dry_run else "shadow" if args.shadow else "live")
    if args.cmd == "pause":
        paths.open_private(_paused_path()).close()
        print("paused: the dispatcher makes no claims, pushes or reviews; hooks hand out nothing")
        return 0
    if args.cmd == "resume":
        try:
            os.unlink(_paused_path())
        except OSError:
            pass
        print("resumed")
        return 0
    if args.cmd == "status":
        text = status_text(int(time.time()))
        if args.md:
            with paths.open_private(args.md) as f:
                f.write(text)
        else:
            sys.stdout.write(text)
        return 0
    if args.cmd == "queue" and args.qcmd != "import":
        return _queue_cmd(args)
    if args.cmd == "queue" and args.qcmd == "import":
        res = importer.import_plan(queue.open_db(), args.plan, args.prefix, args.repo)
        print(res)
        print("no explicit deps: " + " ".join(res["no_deps"]))
        return 0
    if args.cmd == "lane" and args.lcmd == "add":
        if bool(args.lane) == args.coordinator:
            print("fleet-pool lane add: give a lane name or --coordinator, not both", file=sys.stderr)
            return 2
        try:
            rec = lanes.register(config.load(), "coordinator" if args.coordinator else args.lane)
        except lanes.LaneError as e:
            print(f"fleet-pool lane add: {e}", file=sys.stderr)
            return 1
        db = queue.open_db()
        queue.log_event(db, int(time.time()), None, args.lane or "coordinator", "lane_add", "human")
        print(f"registered {rec['name']}: session {rec['session_id']} in {rec['tmux_target']} (live, never restarted)")
        return 0
    return 2

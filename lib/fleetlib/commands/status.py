"""fleet status [--project P] [track]"""
import sys
import time

from .. import config, events, investigator, paths, project, status, supervisor, tracksel, transcript

USAGE = "usage: fleet status [--project <project>] [track]"


def _adopted_match(arg, proj):
    """The adopted track record named `project/track` or a unique plain track name, else None."""
    recs = [r for r in supervisor.all_sessions()
            if r.get("adopted") and r.get("kind", "track") == "track" and r.get("project") and r.get("track")
            and (r["name"] == arg or (r["track"] == arg and (not proj or r["project"] == proj)))]
    return recs[0] if len(recs) == 1 else None


def _detail(p, pname, track, prs):
    lines = []
    rec = supervisor.get(f"{pname}/{track}")
    msg = None
    if rec and rec.get("cwd") and rec.get("session_id"):
        msg = transcript.read(rec["cwd"], rec["session_id"]).last_text
    lines.append("last message: " + (status.trim(msg) if msg else "-"))
    if rec and rec.get("adopted"):
        lines.append(f"tmux target: {status.target_text(rec)}")
        lines.append(f"mode: {status.adopted_mode(rec)}, relaunch {'on' if rec.get('restart') else 'off'}")
    if p is None:
        return lines
    t = p.tracks.get(track)
    if t is None:
        return lines
    if prs is None:
        lines.append("PR: ?")
    else:
        pr = status.pr_for(prs, t.branch)
        if pr is None:
            lines.append("PR: -")
        else:
            state = str(pr.get("state", "")).lower()
            lines.append(f"PR: #{pr['number']} {state}" + (" (draft)" if pr.get("isDraft") else ""))
    return lines


def run(args) -> int:
    if any(a in ("-h", "--help") for a in args):
        print(USAGE)
        return 0
    try:
        proj, pos = tracksel.parse_project_flag(args, USAGE)
        if len(pos) > 1:
            raise ValueError("at most one track")
    except ValueError as e:
        print(f"fleet status: {e}\n{USAGE}", file=sys.stderr)
        return 1
    try:
        cfg = config.load_config()
        only, extra = None, []
        if pos:
            try:
                p, t = tracksel.resolve(pos[0], cfg, proj)
                projects, only = [p], t.name
            except tracksel.SelectError:
                rec = _adopted_match(pos[0], proj)
                if rec is None:
                    raise
                projects, extra, only = [], [rec["project"]], rec["track"]
        elif proj:
            try:
                projects = [project.load_project(proj, cfg)]
            except project.ProjectError:
                if proj not in status.adopted_projects(()):
                    raise
                projects, extra = [], [proj]
        else:
            projects = project.list_projects(cfg)
            extra = status.adopted_projects({p.name for p in projects})
    except (config.ConfigError, project.ProjectError, tracksel.SelectError) as e:
        print(f"fleet status: {e}", file=sys.stderr)
        return 1
    if not projects and not extra:
        print(f"fleet status: no projects found in {paths.projects_dir(cfg)}", file=sys.stderr)
        return 1
    now = time.time()
    status.STATE_HOOK = status.detect_state
    sections = []
    for p in projects:
        prs = status.fetch_prs(p)
        rows = status.build_rows(p, prs, now) + status.adopted_only_rows(p.name, set(p.tracks), now)
        sections.append((p.name, rows, p, prs))
    for name in extra:
        sections.append((name, status.adopted_only_rows(name, (), now), None, None))
    for n, (name, rows, p, prs) in enumerate(sections):
        if only:
            rows = [r for r in rows if r["track"] == only]
        if len(sections) > 1:
            print(("\n" if n else "") + name)
        print(status.format_table(rows))
        if only:
            for line in _detail(p, name, only, prs):
                print(line)
    inv = investigator.status_lines()
    if inv:
        print("investigator: " + inv[0].split(": ", 1)[1] + f" ({inv[0].split(': ', 1)[0]})")
    if events.is_paused():
        print("events: paused")
    return 0

"""fleet status [--project P] [track]"""
import sys
import time

from .. import config, events, investigator, paths, project, status, supervisor, tracksel, transcript

USAGE = "usage: fleet status [--project <project>] [track]"


def _detail(p, t, prs):
    lines = []
    rec = supervisor.get(f"{p.name}/{t.name}")
    msg = None
    if rec and rec.get("cwd") and rec.get("session_id"):
        msg = transcript.read(rec["cwd"], rec["session_id"]).last_text
    lines.append("last message: " + (status.trim(msg) if msg else "-"))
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
        if pos:
            p, t = tracksel.resolve(pos[0], cfg, proj)
            projects, only = [p], t.name
        else:
            projects = [project.load_project(proj, cfg)] if proj else project.list_projects(cfg)
            only = None
    except (config.ConfigError, project.ProjectError, tracksel.SelectError) as e:
        print(f"fleet status: {e}", file=sys.stderr)
        return 1
    if not projects:
        print(f"fleet status: no projects found in {paths.projects_dir(cfg)}", file=sys.stderr)
        return 1
    now = time.time()
    status.STATE_HOOK = status.detect_state
    for n, p in enumerate(projects):
        prs = status.fetch_prs(p)
        rows = status.build_rows(p, prs, now)
        if only:
            rows = [r for r in rows if r["track"] == only]
        if len(projects) > 1:
            print(("\n" if n else "") + p.name)
        print(status.format_table(rows))
        if only:
            for line in _detail(p, p.tracks[only], prs):
                print(line)
    inv = investigator.status_lines()
    if inv:
        print("investigator: " + inv[0].split(": ", 1)[1] + f" ({inv[0].split(': ', 1)[0]})")
    if events.is_paused():
        print("events: paused")
    return 0

"""fleet plan <spec.md> [--project P] [--force]: open the interactive planning session."""
import os
import re
import subprocess
import sys

from .. import config, paths, project

USAGE = "usage: fleet plan <spec.md> [--project <name>] [--force]"


def _parse(args):
    spec, proj, force, i = None, None, False, 0
    while i < len(args):
        a = args[i]
        if a in ("-h", "--help"):
            print(USAGE)
            raise SystemExit(0)
        if a == "--force":
            force, i = True, i + 1
        elif a == "--project":
            if i + 1 >= len(args):
                raise ValueError("--project needs a name")
            proj, i = args[i + 1], i + 2
        elif a.startswith("--project="):
            proj, i = a.split("=", 1)[1], i + 1
        elif a.startswith("-"):
            raise ValueError(f"unknown option {a}")
        elif spec is None:
            spec, i = a, i + 1
        else:
            raise ValueError("only one spec file")
    if spec is None:
        raise ValueError("missing spec file")
    return spec, proj, force


def _repo_of(spec_dir):
    r = subprocess.run(["git", "-C", spec_dir, "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def run(args) -> int:
    try:
        spec, proj, force = _parse(args)
    except ValueError as e:
        print(f"fleet plan: {e}\n{USAGE}", file=sys.stderr)
        return 1
    spec = os.path.realpath(spec)
    if not os.path.isfile(spec):
        print(f"fleet plan: spec not found: {spec}", file=sys.stderr)
        return 1
    repo = _repo_of(os.path.dirname(spec))
    if repo is None:
        print(f"fleet plan: {spec} is not in a git repository", file=sys.stderr)
        return 1
    try:
        cfg = config.load_config()
        model = config.model_for(cfg, "planner")
        effort = config.effort_for(cfg, "planner")
    except config.ConfigError as e:
        print(f"fleet plan: {e}", file=sys.stderr)
        return 1
    if proj is not None:
        if proj.startswith("-"):
            print(f"fleet plan: project name '{proj}' must not start with '-'\n{USAGE}", file=sys.stderr)
            return 1
        name = proj
    else:
        name = re.sub(r"[^a-z0-9_-]", "-", os.path.basename(repo).lower()).strip("-")[:40].strip("-")
    try:
        proj = project.check_project_name(name)
    except project.ProjectError as e:
        hint = "" if proj is not None else f" (from repo folder '{os.path.basename(repo)}'); pass --project <name>"
        print(f"fleet plan: {e}{hint}", file=sys.stderr)
        return 1
    claude = paths.find_claude()
    if claude is None:
        print("fleet plan: claude not found on PATH", file=sys.stderr)
        return 1
    pdir = os.path.join(paths.projects_dir(cfg), proj)
    if os.path.exists(os.path.join(pdir, "fleet.yaml")) and not force:
        print(f"fleet plan: {proj} is already planned — edit it or pass --force", file=sys.stderr)
        return 1
    paths.private_dir(pdir)
    os.makedirs(os.path.join(pdir, "briefs"), exist_ok=True)
    prompt = (f"Use the fleet-planner skill. Spec: {spec}. Repo: {repo}. Write {pdir}/fleet.yaml and "
              f"{pdir}/briefs/ (the project folder, not the repo) from {os.path.join(paths.share_dir(), 'templates')}. Ask me before writing.")
    os.chdir(repo)
    argv = [claude, "--model", model, *(["--effort", effort] if effort else []), prompt]
    sys.stdout.flush()
    os.execv(claude, argv)

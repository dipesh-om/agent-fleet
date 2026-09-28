"""Resolve the track argument of stop, start and set-model."""
from . import project


class SelectError(Exception):
    pass


def resolve(arg, cfg, project_name=None, allow_governor=False):
    """(Project, Track) for `project/track`, a plain track name or `--project P` + name.

    Returns None for `governor` when allowed. Raises SelectError with the choices when ambiguous.
    """
    if allow_governor and arg == "governor":
        return None
    try:
        if "/" in arg:
            pname, tname = arg.split("/", 1)
            if project_name and project_name != pname:
                raise SelectError(f"'{arg}' is not in project {project_name}")
            p = project.load_project(pname, cfg)
            if tname not in p.tracks:
                raise SelectError(f"no track named '{tname}' in {pname}")
            return p, p.tracks[tname]
        projects = [project.load_project(project_name, cfg)] if project_name else project.list_projects(cfg)
    except project.ProjectError as e:
        raise SelectError(str(e))
    hits = [(p, p.tracks[arg]) for p in projects if arg in p.tracks]
    if not hits:
        where = ", ".join(p.name for p in projects) or "no projects"
        raise SelectError(f"no track named '{arg}' in {where}")
    if len(hits) > 1:
        raise SelectError(f"'{arg}' is in several projects; use one of: "
                          + ", ".join(f"{p.name}/{arg}" for p, _ in hits))
    return hits[0]


def parse_project_flag(args, usage):
    """Split `--project P` from args; returns (project or None, positionals). ValueError on bad flags."""
    proj, pos, i = None, [], 0
    while i < len(args):
        a = args[i]
        if a == "--project":
            if i + 1 >= len(args):
                raise ValueError("--project needs a name")
            proj, i = args[i + 1], i + 2
        elif a.startswith("--project="):
            proj, i = a.split("=", 1)[1], i + 1
        elif a.startswith("-") and a != "-":
            raise ValueError(f"unknown option {a}")
        else:
            pos.append(a)
            i += 1
    return proj, pos

"""gh helpers. gh runs inside the repo; any failure gives None, never an exception."""
import json
import subprocess


def gh_json(repo, *args):
    try:
        r = subprocess.run(["gh", *args], cwd=repo, capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def is_merged(p, track):
    """True/False when a merged PR exists with the track's branch as head; None when gh failed."""
    name = track if isinstance(track, str) else track.name
    branch = p.tracks[name].branch
    prs = gh_json(p.repo, "pr", "list", "--state", "merged", "--head", branch, "--json", "number,isCrossRepository")
    if not isinstance(prs, list):
        return None
    return any(isinstance(x, dict) and not x.get("isCrossRepository") for x in prs)

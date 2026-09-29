"""Tick state (tick.json): once-per-condition memory, the pending queue and the hourly cap."""
import copy
import json
import os
import time
from datetime import datetime, timezone

from . import clock, paths

CAP_PER_HOUR = 30
HOUR = 3600

DEFAULT_STATE = {
    "active": {}, "pending": [], "sent": [], "last_usage_check": 0,
    "digest_fired": [], "quality_sent": {}, "observed": {},
}


def paused_path() -> str:
    return os.path.join(paths.state_dir(), "events.paused")


def is_paused() -> bool:
    """`fleet govern --pause` leaves this marker; it lives outside tick.json so no tick can overwrite it."""
    return os.path.exists(paused_path())


def set_paused(on: bool) -> None:
    """Idempotent, lock-free: create the marker atomically (tmp + rename) or remove it."""
    p = paused_path()
    if on:
        tmp = f"{p}.{os.getpid()}.tmp"
        with paths.open_private(tmp) as f:
            f.write("paused\n")
        os.replace(tmp, p)
    else:
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass


def load_state() -> dict:
    st = copy.deepcopy(DEFAULT_STATE)
    try:
        with open(paths.tick_path()) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return st
    if isinstance(data, dict):
        for k, v in data.items():
            st[k] = v
        for k, default in DEFAULT_STATE.items():  # a wrongly typed value is as good as missing
            if isinstance(default, (dict, list)) and not isinstance(st[k], type(default)):
                st[k] = copy.deepcopy(default)
    return st


def save_state(st) -> None:
    p = paths.tick_path()
    tmp = f"{p}.{os.getpid()}.tmp"
    with paths.open_private(tmp) as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, p)


def _name(key):
    return key.rsplit(":", 1)[0]


def fresh(st, conditions, scope) -> list:
    """Lines for conditions not yet active; forgets active keys of checked names that cleared."""
    present = {c.key for c in conditions}
    active = st["active"]
    for key in [k for k in active if _name(k) in scope and k not in present]:
        del active[key]
    lines = []
    for c in conditions:
        if c.key not in active:
            active[c.key] = time.time()
            lines.append(f"{_name(c.key)}: {c.text}")
    return lines


def enqueue(st, lines) -> None:
    st["pending"].extend(lines)


def take_batch(st, now) -> list:
    """Pop pending lines, at most 30 per rolling hour; the rest stay pending."""
    st["sent"] = [t for t in st["sent"] if t > now - HOUR]
    room = max(0, CAP_PER_HOUR - len(st["sent"]))
    batch, st["pending"] = st["pending"][:room], st["pending"][room:]
    st["sent"].extend([now] * len(batch))
    return batch


def format_batch(lines, now, tz) -> str:
    if not isinstance(now, datetime):
        now = datetime.fromtimestamp(now, timezone.utc)
    zone = tz if hasattr(tz, "utcoffset") else clock.zone(tz)
    n = len(lines)
    head = f"[event {now.astimezone(zone):%H:%M}] {n} change{'' if n == 1 else 's'}"
    return "\n".join([head] + [f"- {x}" for x in lines])

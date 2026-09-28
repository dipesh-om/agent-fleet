"""Digest times in the configured timezone; a bad timezone falls back to UTC."""
import re
from datetime import timezone as _utc
from zoneinfo import ZoneInfo

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
WINDOW_MIN = 60
KEEP_FIRED = 10


def zone(name):
    try:
        return ZoneInfo(str(name))
    except Exception:  # unknown key, empty string, missing tz database
        return _utc.utc


def _local(cfg, now):
    return now.astimezone(zone((cfg or {}).get("timezone") or "UTC"))


def due_digests(cfg, now, fired) -> list:
    """Configured HH:MM times that passed today (local) less than 60 min ago and are not in `fired`."""
    local = _local(cfg, now)
    out = []
    for t in (cfg or {}).get("digest") or []:
        m = _HHMM.match(t) if isinstance(t, str) else None
        if not m:
            continue
        at = local.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        age_min = (local - at).total_seconds() / 60
        hhmm = "%02d:%s" % (int(m.group(1)), m.group(2))
        if 0 <= age_min < WINDOW_MIN and f"{local:%Y-%m-%d} {hhmm}" not in fired:
            out.append(hhmm)
    return out


def mark_fired(fired, cfg, now, times) -> None:
    """Record `times` (as returned by due_digests) in `fired` as 'YYYY-MM-DD HH:MM'; keeps the list short."""
    day = f"{_local(cfg, now):%Y-%m-%d}"
    for t in times:
        key = f"{day} {t}"
        if key not in fired:
            fired.append(key)
    del fired[:-KEEP_FIRED]

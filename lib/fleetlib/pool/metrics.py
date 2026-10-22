"""Pilot metrics (spec section 2): daily numbers from the events table, and the table against the baseline.

Plain functions for the tick: record_idle / record_stall log the samples `daily` counts, write_daily writes
pool_dir()/metrics/<day>.json. Only counts, lane names and task ids are stored; never message or pane text.
Event kinds read here:
  lane_idle        detail "ready" | "none", one per idle lane per tick (one tick is one minute)
  stall_detected   detail "<minutes>" from the stall start to the event
  deliver          detail "<kind> <code>" (deliver.py)
  gh_sync          detail "<old> -> <new> (#n)" (ghsync.py); "-> merged" is a merged task
  queue_set, queue_dep, lane_add   a person ran `queue set`, `queue dep` or `lane add` (logged by cli.py)
"""
import json
import math
import os
import re
from datetime import date, datetime, timedelta

from .. import clock, paths
from . import config, queue

TICK_MIN = 1
MERGED_RE = re.compile(r"-> merged \(#")


def today(cfg=None, now=None) -> str:
    tz = clock.zone((cfg or {}).get("timezone") or "UTC")
    return (now or datetime.now(tz)).astimezone(tz).strftime("%Y-%m-%d")


def record_idle(db, now, lane, ready: bool) -> None:
    queue.log_event(db, now, "", lane, "lane_idle", "ready" if ready else "none")


def record_stall(db, now, lane, minutes) -> None:
    queue.log_event(db, now, "", lane, "stall_detected", str(int(minutes)))


INTERVENTIONS = ("queue_set", "queue_dep", "lane_add")
SAMPLED_KINDS = ("lane_idle", "stall_detected")  # one row per idle lane per tick: never shown as news
KEEP_SAMPLES_S = 14 * 86400


def prune(db, now) -> int:
    """Delete samples older than 14 days (about 1,440 lane_idle rows per idle lane per day)."""
    cur = db.execute("DELETE FROM events WHERE kind IN (%s) AND ts<?" % ",".join("?" * len(SAMPLED_KINDS)),
                     SAMPLED_KINDS + (int(now) - KEEP_SAMPLES_S,))
    db.commit()
    return cur.rowcount


def _bounds(day, cfg):
    d = datetime.strptime(day, "%Y-%m-%d").date()  # ValueError on a bad day
    tz = clock.zone((cfg or {}).get("timezone") or "UTC")
    start = datetime(d.year, d.month, d.day, tzinfo=tz)
    nxt = d + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return int(start.timestamp()), int(end.timestamp())


def daily(db, day: str, cfg=None) -> dict:
    """Numbers for one day in cfg["timezone"]. `deliveries_without_result`: deliveries that never got a final
    result, i.e. a `pending` reservation or a failure (failed, undelivered, error ...) with no later `sent` for the
    same lane and kind that day. `busy`/`down` are receipts (the lane or its window answered) and are counted
    apart as `refused`; `rate_limited` is neither. Lanes with no owner are bucketed as "unowned"."""
    cfg = cfg if cfg is not None else config.load()
    lo, hi = _bounds(day, cfg)
    rows = db.execute("SELECT lane, kind, detail FROM events WHERE ts>=? AND ts<? AND kind IN"
                      " ('lane_idle','stall_detected','deliver','gh_sync','queue_set','queue_dep','lane_add')"
                      " ORDER BY rowid", (lo, hi)).fetchall()
    out = {"day": day, "idle_with_ready_min": {}, "deliveries_without_result": 0, "refused": 0, "deliveries": 0,
           "idle_samples": 0, "idle_lanes": [], "detect_minutes": None, "tasks_merged": {}, "dispatch_interventions": 0}
    unresolved = {}
    for r in rows:
        kind, detail, lane = r["kind"], r["detail"] or "", r["lane"] or "unowned"
        if kind == "lane_idle":
            out["idle_samples"] += 1
            if lane not in out["idle_lanes"]:
                out["idle_lanes"].append(lane)
            if detail == "ready":
                out["idle_with_ready_min"][lane] = out["idle_with_ready_min"].get(lane, 0) + TICK_MIN
        elif kind == "deliver":
            out["deliveries"] += 1
            dk, _, code = detail.rpartition(" ")
            key = (lane, dk)
            if code == "sent":
                unresolved.pop(key, None)
            elif code in ("busy", "down"):
                out["refused"] += 1
            elif code != "rate_limited":
                unresolved[key] = unresolved.get(key, 0) + 1
        elif kind == "stall_detected":
            try:
                m = int(detail)
            except ValueError:
                continue
            out["detect_minutes"] = m if out["detect_minutes"] is None else max(out["detect_minutes"], m)
        elif kind == "gh_sync" and MERGED_RE.search(detail):
            out["tasks_merged"][lane] = out["tasks_merged"].get(lane, 0) + 1
        elif kind in INTERVENTIONS:
            out["dispatch_interventions"] += 1
    out["deliveries_without_result"] = sum(unresolved.values())
    return out


def write_daily(db, day: str, now: int, cfg=None) -> str:
    """Write pool_dir()/metrics/<day>.json (0600); returns the path."""
    data = daily(db, day, cfg)
    data["written"] = int(now)
    d = paths.private_dir(os.path.join(queue.pool_dir(), "metrics"))
    path = os.path.join(d, day + ".json")
    with paths.open_private(path) as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    return path


def _num(v):
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0
    return v if ok else None


def pilot_means(per, pilot) -> dict:
    """Pilot-lane means over the `per` daily dicts, the one definition the table and the board share:
    idle = idle-with-ready minutes per (lane, day) pair that has samples (0.0 and pairs=0 when none);
    merged = tasks merged by pilot lanes per lane-day (days x lanes)."""
    pilot = set(pilot)
    pairs = sum(1 for p in per for l in pilot if l in p["idle_lanes"])
    idle = sum(v for p in per for l, v in p["idle_with_ready_min"].items() if l in pilot)
    merged = sum(v for p in per for l, v in p["tasks_merged"].items() if l in pilot)
    return {"pairs": pairs, "idle": idle / pairs if pairs else 0.0, "merged": merged / max(1, len(pilot) * len(per))}


def baseline(cfg, days, pilot) -> dict:
    """Mean per lane-day of the lanes outside the pilot over `days`, from the watchdog's health.json
    ({day: {lane: {"idle_with_work": min, "tasks_merged": n}}}). None where there is no data or no file."""
    out = {"idle": None, "merged": None}
    try:
        with open(config._expand(cfg.get("baseline_file") or config.DEFAULTS["baseline_file"])) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return out
    if not isinstance(data, dict):
        return out
    vals = {"idle": [], "merged": []}
    for day in days:
        lanes_ = data.get(day)
        if not isinstance(lanes_, dict):
            continue
        for lane, row in lanes_.items():
            if lane in pilot or not isinstance(row, dict):
                continue
            for key, src in (("idle", "idle_with_work"), ("merged", "tasks_merged")):
                v = _num(row.get(src))
                if v is not None:
                    vals[key].append(v)
    for k, v in vals.items():
        out[k] = sum(v) / len(v) if v else None
    return out


def _fmt(v):
    return "n/a" if v is None else "%.1f" % v


def _change(pilot, base):
    if base is None or base == 0:
        return "n/a"
    return "%+.1f%%" % ((pilot - base) * 100.0 / base)


def table(db, cfg, days: int, end_day: str) -> str:
    """Pilot lanes against the baseline average of the other lanes, for the `days` days ending `end_day`."""
    end = datetime.strptime(end_day, "%Y-%m-%d").date()
    window = [(end - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    pilot = sorted((cfg.get("lanes") or {}))
    per = [daily(db, d, cfg) for d in window]
    mean = pilot_means(per, pilot)
    idle_mean, merged_mean, sampled = mean["idle"], mean["merged"], mean["pairs"] > 0  # no samples: unknown, not 0
    idle = {l: sum(p["idle_with_ready_min"].get(l, 0) for p in per) for l in pilot}
    merged = {l: sum(p["tasks_merged"].get(l, 0) for p in per) for l in pilot}
    base = baseline(cfg, window, set(pilot))
    detect = [p["detect_minutes"] for p in per if p["detect_minutes"] is not None]
    rows = [
        ("measure", "pilot", "baseline", "change"),
        ("idle_with_ready_min", _fmt(idle_mean) if sampled else "n/a", _fmt(base["idle"]),
         _change(idle_mean, base["idle"]) if sampled else "n/a"),
        ("tasks_merged", _fmt(merged_mean), _fmt(base["merged"]), _change(merged_mean, base["merged"])),
        ("deliveries_without_result", str(sum(p["deliveries_without_result"] for p in per)), "-", "target 0"),
        ("refused_deliveries", str(sum(p["refused"] for p in per)), "-", "busy/down: info only"),
        ("detect_minutes", str(max(detect)) if detect else "n/a", "-", "target <=10"),
        ("dispatch_interventions", str(sum(p["dispatch_interventions"] for p in per)), "-", "target 0/day"),
    ]
    w = [max(len(r[i]) for r in rows) for i in range(4)]
    lines = ["pool pilot %s..%s (idle and merged: mean per lane-day)" % (window[0], window[-1])]
    lines += ["  ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip() for r in rows]
    lines += ["%s  idle_with_ready_min=%d tasks_merged=%d" % (l, idle[l], merged[l]) for l in pilot]
    return "\n".join(lines)

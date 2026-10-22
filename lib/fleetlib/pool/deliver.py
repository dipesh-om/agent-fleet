"""Pool delivery: every message goes through fleet-say (Task 1 verdict: say-only) and every send is logged.

Events hold only `<kind> <code>` per lane, never message text. Two non-sent results for one lane
within 10 minutes write ALERT-delivery.md (one line per lane, rewritten each time).
"""
import os

from .. import paths, say
from . import config

PREFIX = "[from pool] "
CARD_GAP_S = 300
ALERT_WINDOW_S = 600
ALERT_FILE = "ALERT-delivery.md"
NOT_FAILURES = ("sent", "rate_limited")


def _log(db, now, lane, kind, code):
    db.execute("INSERT INTO events(ts, task, lane, kind, detail) VALUES(?,?,?,?,?)",
               (now, "", lane, "deliver", f"{kind} {code}"))


def _flat(text):
    # say types one line into the box; a multi-line message would stop at "draft"
    return " ".join(x.strip() for x in str(text).splitlines() if x.strip())


def _write_alerts(db, cfg, now):
    rows = db.execute("SELECT lane, detail FROM events WHERE kind='deliver' AND ts>? AND ts<=? ORDER BY rowid",
                      (now - ALERT_WINDOW_S, now)).fetchall()
    fails = {}
    for r in rows:
        code = (r["detail"] or "").rsplit(" ", 1)[-1]
        if code not in NOT_FAILURES:
            fails.setdefault(r["lane"], []).append(code)
    lines = [f"- {lane}: {len(codes)} undelivered pool messages in 10 min (last: {codes[-1]})"
             for lane, codes in sorted(fails.items()) if len(codes) >= 2]
    if not lines:
        return
    d = paths.private_dir(cfg["alerts_dir"])
    with paths.open_private(os.path.join(d, ALERT_FILE)) as f:
        f.write("# ALERT delivery\n\n" + "\n".join(lines) + "\n")


def send(db, lane: str, text: str, now: int, kind: str) -> tuple:
    """Send `[from pool] <text>` to pool/<lane>. Returns (ok, code); the code is also logged."""
    cfg = config.load()
    if kind == "card":
        recent = db.execute("SELECT 1 FROM events WHERE kind='deliver' AND lane=? AND detail='card sent' AND ts>?",
                            (lane, now - CARD_GAP_S)).fetchone()
        if recent:
            _log(db, now, lane, kind, "rate_limited")
            return False, "rate_limited"
    try:
        ok, code, _note = say.say_ex(f"pool/{lane}", PREFIX + _flat(text), now, cap=False)
    except Exception:
        ok, code = False, "failed"
    code = code or ("sent" if ok else "failed")
    _log(db, now, lane, kind, code)
    if code not in NOT_FAILURES:
        _write_alerts(db, cfg, now)
    return bool(ok), code

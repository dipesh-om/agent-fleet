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
    """Rewrite ALERT-delivery.md from the last 10 minutes: a lane's failures count from its last `sent`;
    a lane with two or more failures gets a line; no lines means no file."""
    rows = db.execute("SELECT lane, detail FROM events WHERE kind='deliver' AND ts>? AND ts<=? ORDER BY rowid",
                      (now - ALERT_WINDOW_S, now)).fetchall()
    fails = {}
    for r in rows:
        code = (r["detail"] or "").rsplit(" ", 1)[-1]
        if code == "sent":
            fails.pop(r["lane"], None)
        elif code != "rate_limited" and code != "pending":
            fails.setdefault(r["lane"], []).append(code)
    lines = [f"- {lane}: {len(codes)} undelivered pool messages in 10 min (last: {codes[-1]})"
             for lane, codes in sorted(fails.items()) if len(codes) >= 2]
    d = paths.private_dir(cfg["alerts_dir"])
    path = os.path.join(d, ALERT_FILE)
    if not lines:
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    with paths.open_private(path, "w") as f:
        f.write("# ALERT delivery\n\n" + "\n".join(lines) + "\n")


def _reserve_card(db, lane, now):
    """Claim the card slot in one write transaction (a card in flight counts, and so does an undelivered one: it was typed, the lane may have it), so two senders can't both pass."""
    own = not getattr(db, "in_transaction")
    if own:
        db.execute("BEGIN IMMEDIATE")
    try:
        recent = db.execute("SELECT 1 FROM events WHERE kind='deliver' AND lane=? AND ts>? "
                            "AND detail IN ('card sent','card pending','card undelivered')", (lane, now - CARD_GAP_S)).fetchone()
        rowid = None
        if not recent:
            rowid = db.execute("INSERT INTO events(ts, task, lane, kind, detail) VALUES(?,?,?,?,?)",
                               (now, "", lane, "deliver", "card pending")).lastrowid
        if own:
            db.execute("COMMIT")
        return rowid
    except Exception:
        if own and getattr(db, "in_transaction"):
            db.execute("ROLLBACK")
        raise


def send(db, lane: str, text: str, now: int, kind: str) -> tuple:
    """Send `[from pool] <text>` to pool/<lane>. Returns (ok, code); the code is also logged.

    The card slot is reserved in a BEGIN IMMEDIATE transaction before sending, so concurrent cards for one
    lane are limited too (a crash leaves a `pending` mark that expires with the 5 minutes).
    """
    cfg = config.load()
    rowid = None
    if kind == "card":
        rowid = _reserve_card(db, lane, now)
        if rowid is None:
            _log(db, now, lane, kind, "rate_limited")
            return False, "rate_limited"
    try:
        ok, code, _note = say.say_ex(f"pool/{lane}", PREFIX + _flat(text), now, cap=False)
    except Exception:
        ok, code = False, "failed"
    code = code or ("sent" if ok else "failed")
    if rowid is not None:
        db.execute("UPDATE events SET detail=? WHERE rowid=?", (f"{kind} {code}", rowid))
    else:
        _log(db, now, lane, kind, code)
    _write_alerts(db, cfg, now)
    return bool(ok), code

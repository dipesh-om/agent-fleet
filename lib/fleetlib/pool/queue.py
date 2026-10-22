"""Pool task queue (queue.db): SQLite in WAL mode; claims run in BEGIN IMMEDIATE so no two lanes get one task."""
import json
import os
import sqlite3

from .. import paths

LEASE_S = 2700
MAX_ATTEMPTS = 2  # a task whose lease expired this many times is blocked, not requeued

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
    id TEXT PRIMARY KEY, plan TEXT, repo TEXT, title TEXT, plan_path TEXT, heading TEXT,
    deps TEXT, priority INT DEFAULT 100, state TEXT, owner TEXT, lease_until INT, pr INT,
    attempts INT DEFAULT 0, note TEXT, updated INT);
CREATE TABLE IF NOT EXISTS events(ts INT, task TEXT, lane TEXT, kind TEXT, detail TEXT);
"""


def pool_dir() -> str:
    return paths.private_dir(os.path.join(paths.home(), "fleet", "pool"))


def open_db(path=None, timeout=30) -> sqlite3.Connection:
    path = path or os.path.join(pool_dir(), "queue.db")
    # autocommit mode: claim() issues its own BEGIN IMMEDIATE; a busy timeout makes writers queue up
    db = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    if "head_sha" not in {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}:
        try:
            db.execute("ALTER TABLE tasks ADD COLUMN head_sha TEXT")
        except sqlite3.OperationalError:
            pass  # another process added it first
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(path + suffix, 0o600)
        except OSError:
            pass
    return db


def upsert_task(db, id, plan, repo, title, plan_path, heading, deps, priority=100) -> bool:
    """Add a task, or refresh its plan fields; state, owner and pr of an existing row are never touched."""
    cur = db.execute("SELECT 1 FROM tasks WHERE id=?", (id,)).fetchone()
    if cur:
        db.execute("UPDATE tasks SET plan=?, repo=?, title=?, plan_path=?, heading=?, deps=?, priority=? WHERE id=?",
                   (plan, repo, title, plan_path, heading, json.dumps(deps), priority, id))
        return False
    db.execute("INSERT INTO tasks(id, plan, repo, title, plan_path, heading, deps, priority, state, attempts)"
               " VALUES(?,?,?,?,?,?,?,?, 'todo', 0)",
               (id, plan, repo, title, plan_path, heading, json.dumps(deps), priority))
    return True


def get(db, task_id):
    return db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()


def held_by(db, lane):
    return db.execute("SELECT * FROM tasks WHERE owner=? AND state IN ('claimed','changes','pr_open') ORDER BY id",
                      (lane,)).fetchall()


def ready(db, repos):
    merged = {r["id"] for r in db.execute("SELECT id FROM tasks WHERE state='merged'")}
    rows = db.execute("SELECT * FROM tasks WHERE state='todo' ORDER BY priority, id").fetchall()
    return [r for r in rows if r["repo"] in repos and all(d in merged for d in json.loads(r["deps"] or "[]"))]


def claim(db, lane, repos, now, lease_s=LEASE_S):
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT * FROM tasks WHERE owner=? AND state IN ('claimed','changes') ORDER BY id",
                         (lane,)).fetchone()
        if row is None:
            offered = ready(db, repos)
            if offered:
                tid = offered[0]["id"]
                db.execute("UPDATE tasks SET state='claimed', owner=?, lease_until=?, updated=? WHERE id=?",
                           (lane, now + lease_s, now, tid))
                row = get(db, tid)
        db.execute("COMMIT")
        return row
    except BaseException:
        db.execute("ROLLBACK")
        raise


def renew(db, task_id, now, lease_s=LEASE_S) -> None:
    db.execute("UPDATE tasks SET lease_until=?, updated=? WHERE id=?", (now + lease_s, now, task_id))


def expire(db, now):
    """Return claimed tasks past their lease to todo (attempts+1); at MAX_ATTEMPTS they become blocked."""
    changed = []
    db.execute("BEGIN IMMEDIATE")
    try:
        for r in db.execute("SELECT id, attempts FROM tasks WHERE state='claimed' AND lease_until < ?",
                            (now,)).fetchall():
            attempts = (r["attempts"] or 0) + 1
            state = "blocked" if attempts >= MAX_ATTEMPTS else "todo"
            db.execute("UPDATE tasks SET state=?, owner=NULL, lease_until=NULL, attempts=?, updated=? WHERE id=?",
                       (state, attempts, now, r["id"]))
            changed.append(r["id"])
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return changed


def set_state(db, task_id, state, **fields) -> None:
    cols = {"state": state, **fields}
    db.execute("UPDATE tasks SET %s WHERE id=?" % ", ".join(k + "=?" for k in cols), (*cols.values(), task_id))


def log_event(db, ts, task, lane, kind, detail) -> None:
    db.execute("INSERT INTO events(ts, task, lane, kind, detail) VALUES(?,?,?,?,?)", (ts, task, lane, kind, detail))

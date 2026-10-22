"""Pool task queue (queue.db): SQLite in WAL mode; claims run in BEGIN IMMEDIATE so no two lanes get one task."""
import json
import os
import pathlib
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


EXTRA_COLUMNS = ("head_sha", "pr_repo")  # added after the first release; ensure_schema adds them idempotently


def ensure_schema(db) -> None:
    db.executescript(SCHEMA)
    have = {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}
    for col in EXTRA_COLUMNS:
        if col not in have:
            try:
                db.execute("ALTER TABLE tasks ADD COLUMN %s TEXT" % col)
            except sqlite3.OperationalError:
                pass  # another process added it first


def schema_current(db) -> bool:
    """Read-only check: both tables exist and every extra column is there."""
    have = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
    return bool(have) and all(c in have for c in EXTRA_COLUMNS) and \
        bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone())


def _chmod(path):
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(path + suffix, 0o600)
        except OSError:
            pass


def open_db(path=None, timeout=30) -> sqlite3.Connection:
    path = path or os.path.join(pool_dir(), "queue.db")
    # autocommit mode: claim() issues its own BEGIN IMMEDIATE; a busy timeout makes writers queue up
    db = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))  # first: every later statement is bounded
    db.execute("PRAGMA journal_mode=WAL")
    ensure_schema(db)
    _chmod(path)
    return db


def _uri(path, mode):
    """sqlite URI for a file path: percent-encoded, so a '?', '#' or '%' in the path stays part of the path."""
    return "%s?mode=%s" % (pathlib.Path(os.path.abspath(path)).as_uri(), mode)


def open_current(path=None, timeout=2):
    """For hooks: open an EXISTING queue without creating or migrating anything; None when it is missing or its
    schema is not current (the tick migrates). Only the claim itself can wait on a lock."""
    path = path or os.path.join(paths.home(), "fleet", "pool", "queue.db")
    if not os.path.exists(path):
        return None
    db = sqlite3.connect(_uri(path, "rw"), uri=True, timeout=timeout, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
    if not schema_current(db):
        db.close()
        return None
    return db


def snapshot(path=None) -> sqlite3.Connection:
    """An in-memory copy of the queue (sqlite backup API) for shadow runs; the file is only ever read.
    A missing or unreadable queue gives an empty copy."""
    path = path or os.path.join(paths.home(), "fleet", "pool", "queue.db")
    mem = sqlite3.connect(":memory:", isolation_level=None)
    mem.row_factory = sqlite3.Row
    if os.path.exists(path):
        src = sqlite3.connect(_uri(path, "ro"), uri=True, timeout=5)
        try:
            src.backup(mem)
        finally:
            src.close()
    ensure_schema(mem)
    return mem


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


def claim_ex(db, lane, repos, now, lease_s=LEASE_S):
    """(row, newly): the lane's held claimed/changes task (newly False), else the next ready one (newly True)."""
    db.execute("BEGIN IMMEDIATE")
    try:
        newly = False
        row = db.execute("SELECT * FROM tasks WHERE owner=? AND state IN ('claimed','changes') ORDER BY id",
                         (lane,)).fetchone()
        if row is None:
            offered = ready(db, repos)
            if offered:
                tid = offered[0]["id"]
                db.execute("UPDATE tasks SET state='claimed', owner=?, lease_until=?, updated=? WHERE id=?",
                           (lane, now + lease_s, now, tid))
                row, newly = get(db, tid), True
        db.execute("COMMIT")
        return row, newly
    except BaseException:
        db.execute("ROLLBACK")
        raise


def claim(db, lane, repos, now, lease_s=LEASE_S):
    return claim_ex(db, lane, repos, now, lease_s)[0]


def renew(db, task_id, now, lease_s=LEASE_S) -> None:
    db.execute("UPDATE tasks SET lease_until=?, updated=? WHERE id=?", (now + lease_s, now, task_id))


def expire(db, now, protect=()):
    """Return claimed tasks past their lease to todo (attempts+1); at MAX_ATTEMPTS they become blocked.
    Tasks owned by a lane in `protect` (busy, or state unknown) are left alone."""
    changed = []
    db.execute("BEGIN IMMEDIATE")
    try:
        for r in db.execute("SELECT id, attempts, owner FROM tasks WHERE state='claimed' AND lease_until < ?",
                            (now,)).fetchall():
            if r["owner"] in protect:
                continue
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

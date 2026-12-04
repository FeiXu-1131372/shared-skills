"""The mailbox and the registry: one SQLite file in WAL mode (relay.db), plus two kinds of tiny marker files that a
hook can check with a single stat() instead of opening the database:
  flags/<kind>-<session>      exists while that session has mail waiting
  presence/<kind>-<session>   {"state": "busy"|"idle", "at": time} as last reported by the session's own hooks
Message states: queued (waiting) -> delivered (handed to the agent: by its own pipe, its server, a hook, or inbox)
or failed. A delivered message records how (`via`) and when. Unread mail imported from relay 1.x is `old`: only an
explicit `inbox` shows it, so stale mail is never pushed into a running session.
Several names may point at one session; the mailbox, the flag file and the window/pipe fields belong to the session,
so every name of it sees the same mail and the same way in."""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .util import HOME, RelayError, now, read_json, safe, write_atomic

DB = HOME / "relay.db"
FLAGS, PRESENCE = HOME / "flags", HOME / "presence"
SESSION_FIELDS = ("cwd", "window_pid", "socket", "token", "tmux_pane", "hooks")  # shared by every name of a session
AGENT_FIELDS = ("kind", "session", "cwd", "access", "model", "effort", "window_pid", "socket", "token", "tmux_pane",
                "hooks", "added", "note")

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
  name TEXT PRIMARY KEY, kind TEXT NOT NULL, session TEXT, cwd TEXT, access TEXT, model TEXT, effort TEXT,
  window_pid INTEGER, socket TEXT, token TEXT, tmux_pane TEXT, hooks INTEGER DEFAULT 0, added TEXT, note TEXT,
  updated REAL);
CREATE INDEX IF NOT EXISTS agents_session ON agents(kind, session);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT NOT NULL, recipient TEXT NOT NULL, body TEXT NOT NULL,
  reply_to INTEGER, created REAL NOT NULL, state TEXT NOT NULL DEFAULT 'queued', via TEXT, delivered_at REAL,
  note TEXT);
CREATE INDEX IF NOT EXISTS messages_box ON messages(recipient, state);
CREATE INDEX IF NOT EXISTS messages_reply ON messages(reply_to);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

_conn = None


def _mailbox_error(exc, *, inspect=False):
    detail = (exc.strerror or str(exc)) if isinstance(exc, OSError) else str(exc)
    code = getattr(exc, "sqlite_errorname", "")  # Python 3.9 and 3.10 only expose the message.
    if code.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) or " is locked" in detail:
        return RelayError(f"mailbox at {DB} is busy ({detail}). Retry after the other relay operation finishes.")
    operation = "inspect" if inspect else "open for writing"
    message = f"cannot {operation} the Agent Relay mailbox at {DB} ({detail})."
    if isinstance(exc, sqlite3.Error) and not (
        code.startswith(("SQLITE_CANTOPEN", "SQLITE_READONLY"))
        or detail in ("unable to open database file", "attempt to write a readonly database")
    ):
        return RelayError(message)
    if inspect:
        return RelayError(message + " SQLite may need its WAL and shared-memory files. Try from a session with "
                                    f'write access to the shared mailbox directory "{HOME}".')
    return RelayError(message + f' Check access to the shared mailbox directory "{HOME}". '
                                f'For a local Codex CLI session, start it with --add-dir "{HOME}". '
                                "For managed sessions, the permission profile must allow that directory.")


def db():
    global _conn
    if _conn is None:
        c = None
        try:
            HOME.mkdir(parents=True, exist_ok=True)
            c = sqlite3.connect(str(DB), timeout=15, isolation_level=None)  # autocommit; explicit BEGIN where needed
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout=15000")
            c.executescript(SCHEMA)
            _conn = c
            _migrate(c)
        except (OSError, sqlite3.Error) as exc:
            _conn = None
            if c is not None:
                c.close()
            raise _mailbox_error(exc) from exc
    return _conn


@contextmanager
def inspection(*, migrate_legacy=True):
    """Use a read-only connection for inspection. Import a legacy mailbox on first use as before."""
    global _conn
    if _conn is not None:
        yield
        return
    c = None
    try:
        if HOME.exists() and not HOME.is_dir():
            raise NotADirectoryError(f"{HOME} is not a directory")
        if exists():
            c = sqlite3.connect(f"{DB.absolute().as_uri()}?mode=ro", uri=True, timeout=15)
        elif migrate_legacy and ((HOME / "sessions.json").exists() or (HOME / "inbox").is_dir()):
            c = db()
        else:
            c = sqlite3.connect(":memory:")
            c.executescript(SCHEMA)
        c.row_factory = sqlite3.Row
        _conn = c
        yield
    except (OSError, sqlite3.Error) as exc:
        raise _mailbox_error(exc, inspect=True) from exc
    finally:
        _conn = None
        if c is not None:
            c.close()


def check_mailbox_writable():
    """Probe directory and database access without creating or migrating a mailbox."""
    try:
        directory = next(p for p in (HOME, *HOME.parents) if p.exists())
        # Windows tempfile retries PermissionError when access() reports a directory writable.
        # A managed sandbox can still deny creation there, so make just one exclusive open.
        probe = directory / f".agent-relay-probe-{uuid4().hex}"
        with probe.open("xb"):
            pass
        probe.unlink()
        if exists():
            with DB.open("r+b"):
                pass
    except OSError as exc:
        raise _mailbox_error(exc) from exc


V1_NOTE = "from relay 1.x inbox"


def _migrate(c):
    """Bring in the registry (sessions.json) and unread mail (inbox/<name>/*.md) of relay 1.x, once."""
    if not c.execute("SELECT value FROM meta WHERE key='v1_mail_old'").fetchone():  # 2.0.0 imported it as queued
        c.execute("UPDATE messages SET state='old' WHERE state='queued' AND note=?", (V1_NOTE,))
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('v1_mail_old', ?)", (now(),))
        for row in c.execute("SELECT DISTINCT recipient FROM messages WHERE state='old'").fetchall():
            refresh_flag(row["recipient"])
    if not c.execute("SELECT value FROM meta WHERE key='sessions_synced'").fetchone():
        _sync_sessions(c)
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('sessions_synced', ?)", (now(),))
    if c.execute("SELECT value FROM meta WHERE key='migrated_v1'").fetchone():
        return
    reg = read_json(HOME / "sessions.json", {}) or {}
    for name, e in reg.items():
        if isinstance(e, dict) and e.get("kind") and e.get("session"):
            c.execute("INSERT OR IGNORE INTO agents(name, kind, session, cwd, access, model, effort, window_pid, added,"
                      " updated) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (name, e["kind"], e["session"], e.get("cwd"), e.get("access"), e.get("model"), e.get("effort"),
                       e.get("window_pid"), e.get("added") or now(), time.time()))
    box_root = HOME / "inbox"
    for box in sorted(box_root.iterdir()) if box_root.exists() else []:
        for f in sorted(box.glob("*.md")) if box.is_dir() else []:
            text = f.read_text(encoding="utf-8", errors="replace")
            head, _, body = text.partition("\n\n")
            sender = next((l[6:].strip() for l in head.splitlines() if l.startswith("From: ")), "unknown")
            c.execute("INSERT INTO messages(sender, recipient, body, created, state, note) VALUES (?,?,?,?,?,?)",
                      (sender, box.name, body.strip() or text, f.stat().st_mtime, "old", V1_NOTE))
            (box / "read").mkdir(exist_ok=True)
            os.replace(f, box / "read" / f.name)
    c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('migrated_v1', ?)", (now(),))
    _sync_sessions(c)


def _sync_sessions(c):
    """Give every name of a session the same session fields: per field, the value of the latest-updated name that has
    one (relay 1.x kept a window pid on one alias only)."""
    groups = c.execute("SELECT kind, session FROM agents WHERE session IS NOT NULL GROUP BY kind, session "
                       "HAVING COUNT(*) > 1").fetchall()
    for g in groups:
        rows = c.execute("SELECT * FROM agents WHERE kind=? AND session=? ORDER BY updated DESC",
                         (g["kind"], g["session"])).fetchall()
        best = {f: next((r[f] for r in rows if r[f] not in (None, "", 0)), None) for f in SESSION_FIELDS}
        best = {f: v for f, v in best.items() if v is not None}
        if best:
            c.execute(f"UPDATE agents SET {', '.join(f'{f}=?' for f in best)} WHERE kind=? AND session=?",
                      (*best.values(), g["kind"], g["session"]))
    # sessions.json stays where it is, so relay 1.x keeps working beside 2.x until every harness has the new skill.


# ---------- agents

def agent(name):
    r = db().execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
    return dict(r) if r else None


def agent_by_session(kind, session):
    r = db().execute("SELECT * FROM agents WHERE kind=? AND session=? ORDER BY updated DESC", (kind, session)).fetchone()
    return dict(r) if r else None


def agents():
    return [dict(r) for r in db().execute("SELECT * FROM agents ORDER BY name")]


def save_agent(name, **fields):
    """Insert or update an agent; only the fields given change (None clears a field)."""
    bad = set(fields) - set(AGENT_FIELDS)
    if bad:
        raise ValueError(f"unknown agent fields {bad}")
    c = db()
    c.execute("BEGIN IMMEDIATE")
    try:
        if c.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone():
            if fields:
                sets = ", ".join(f"{k}=?" for k in fields)
                c.execute(f"UPDATE agents SET {sets}, updated=? WHERE name=?", (*fields.values(), time.time(), name))
        else:
            fields.setdefault("added", now())
            cols = ["name", *fields, "updated"]
            c.execute(f"INSERT INTO agents({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                      (name, *fields.values(), time.time()))
        shared = {k: v for k, v in fields.items() if k in SESSION_FIELDS}
        row = c.execute("SELECT kind, session FROM agents WHERE name=?", (name,)).fetchone()
        if shared and row and row["session"]:
            sets = ", ".join(f"{k}=?" for k in shared)
            c.execute(f"UPDATE agents SET {sets} WHERE kind=? AND session=? AND name<>?",
                      (*shared.values(), row["kind"], row["session"], name))
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    return agent(name)


def names_of(recipient):
    """Every name that reaches the same session as `recipient` (itself first); just [recipient] if unregistered."""
    a = agent(recipient)
    if not a or not a.get("session"):
        return [recipient]
    rows = db().execute("SELECT name FROM agents WHERE kind=? AND session=? AND name<>? ORDER BY name",
                        (a["kind"], a["session"], recipient)).fetchall()
    return [recipient, *[r["name"] for r in rows]]


def _box(recipient, old):
    names = names_of(recipient)
    states = ("queued", "old") if old else ("queued",)
    where = (f"recipient IN ({', '.join('?' * len(names))}) AND state IN ({', '.join('?' * len(states))})")
    return names, where, (*names, *states)


def exists():
    """Whether the mailbox has been created. Hooks check this first: they must never create it (or migrate)."""
    return DB.exists()


def forget(name):
    return db().execute("DELETE FROM agents WHERE name=?", (name,)).rowcount


# ---------- messages

def queue(sender, recipient, body, reply_to=None):
    cur = db().execute("INSERT INTO messages(sender, recipient, body, reply_to, created) VALUES (?,?,?,?,?)",
                       (sender, recipient, body, reply_to, time.time()))
    refresh_flag(recipient)
    return cur.lastrowid


def message(mid):
    r = db().execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
    return dict(r) if r else None


def pending(recipient, old=False):
    """Waiting mail for the session `recipient` names; old=True adds mail imported from relay 1.x."""
    _, where, args = _box(recipient, old)
    return [dict(r) for r in db().execute(f"SELECT * FROM messages WHERE {where} ORDER BY id", args)]


def count_old(recipient=None):
    if recipient is None:
        return db().execute("SELECT COUNT(*) FROM messages WHERE state='old'").fetchone()[0]
    _, where, args = _box(recipient, True)
    return db().execute(f"SELECT COUNT(*) FROM messages WHERE {where} AND state='old'", args).fetchone()[0]


def claim(recipient, via, old=False):
    """Take every waiting message for the session `recipient` names, in one transaction, so two hooks never hand out
    the same mail. Relay 1.x mail only with old=True (an explicit inbox)."""
    _, where, args = _box(recipient, old)
    c = db()
    c.execute("BEGIN IMMEDIATE")
    try:
        rows = [dict(r) for r in c.execute(f"SELECT * FROM messages WHERE {where} ORDER BY id", args)]
        if rows:
            c.execute(f"UPDATE messages SET state='delivered', via=?, delivered_at=? WHERE id IN "
                      f"({', '.join('?' * len(rows))})", (via, time.time(), *[r["id"] for r in rows]))
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    refresh_flag(recipient)
    return rows


def mark(mid, state, via=None, note=None):
    db().execute("UPDATE messages SET state=?, via=COALESCE(?, via), note=COALESCE(?, note), "
                 "delivered_at=CASE WHEN ?='delivered' THEN ? ELSE delivered_at END WHERE id=?",
                 (state, via, note, state, time.time(), mid))
    m = message(mid)
    if m:
        refresh_flag(m["recipient"])


def replies_to(mid):
    return [dict(r) for r in db().execute("SELECT * FROM messages WHERE reply_to=? ORDER BY id", (mid,))]


def recent(name=None, limit=20):
    if name:
        q = "SELECT * FROM messages WHERE recipient=? OR sender=? ORDER BY id DESC LIMIT ?"
        return [dict(r) for r in db().execute(q, (name, name, limit))]
    return [dict(r) for r in db().execute("SELECT * FROM messages ORDER BY id DESC LIMIT ?", (limit,))]


# ---------- marker files (read by hooks with one stat)

def flag_path(kind, session):
    return FLAGS / f"{kind}-{safe(session)}"


def refresh_flag(recipient):
    """Make the recipient's flag file match whether it has mail waiting."""
    a = agent(recipient)
    if not a or not a.get("session"):
        return
    _, where, args = _box(recipient, False)
    has = db().execute(f"SELECT 1 FROM messages WHERE {where} LIMIT 1", args).fetchone()
    f = flag_path(a["kind"], a["session"])
    if has:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()
    else:
        try:
            f.unlink()
        except OSError:
            pass


def set_presence(kind, session, state, **extra):
    write_atomic(PRESENCE / f"{kind}-{safe(session)}", json.dumps({"state": state, "at": time.time(), **extra}))


def presence(kind, session):
    """{"state", "at", ...} or None when the session's hooks have never reported."""
    return read_json(PRESENCE / f"{kind}-{safe(session)}")

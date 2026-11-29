"""The mailbox and the registry: one SQLite file in WAL mode (relay.db), plus two kinds of tiny marker files that a
hook can check with a single stat() instead of opening the database:
  flags/<kind>-<session>      exists while that session has mail waiting
  presence/<kind>-<session>   {"state": "busy"|"idle", "at": time} as last reported by the session's own hooks
Message states: queued (waiting) -> delivered (handed to the agent: by its own pipe, its server, a hook, or inbox)
or failed. A delivered message records how (`via`) and when."""
import json
import os
import sqlite3
import time
from pathlib import Path

from .util import HOME, now, read_json, safe, write_atomic

DB = HOME / "relay.db"
FLAGS, PRESENCE = HOME / "flags", HOME / "presence"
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


def db():
    global _conn
    if _conn is None:
        HOME.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(DB), timeout=15, isolation_level=None)  # autocommit; explicit BEGIN where needed
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA busy_timeout=15000")
        c.executescript(SCHEMA)
        _conn = c
        _migrate(c)
    return _conn


def _migrate(c):
    """Bring in the registry (sessions.json) and unread mail (inbox/<name>/*.md) of relay 1.x, once."""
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
            c.execute("INSERT INTO messages(sender, recipient, body, created, note) VALUES (?,?,?,?,?)",
                      (sender, box.name, body.strip() or text, f.stat().st_mtime, "from relay 1.x inbox"))
            (box / "read").mkdir(exist_ok=True)
            os.replace(f, box / "read" / f.name)
    c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('migrated_v1', ?)", (now(),))
    # sessions.json stays where it is, so relay 1.x keeps working beside 2.x until every harness has the new skill.
    for row in c.execute("SELECT DISTINCT recipient FROM messages WHERE state='queued'").fetchall():
        refresh_flag(row["recipient"])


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
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise
    return agent(name)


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


def pending(recipient):
    return [dict(r) for r in db().execute(
        "SELECT * FROM messages WHERE recipient=? AND state='queued' ORDER BY id", (recipient,))]


def claim(recipient, via):
    """Take every waiting message for `recipient` in one transaction, so two hooks never hand out the same mail."""
    c = db()
    c.execute("BEGIN IMMEDIATE")
    try:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM messages WHERE recipient=? AND state='queued' ORDER BY id", (recipient,))]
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
    has = db().execute("SELECT 1 FROM messages WHERE recipient=? AND state='queued' LIMIT 1", (recipient,)).fetchone()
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

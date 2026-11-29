"""Warm workers: one resident process per relay-run session (Claude, agy, Droid) that keeps the harness's stdin mode
open, so a follow-up `send` is one more line on a pipe instead of a new process that reloads the whole history.

A worker listens on a local pipe (Windows named pipe, Unix socket elsewhere) through multiprocessing.connection,
which authenticates every connection with a key only this user can read. It runs one turn at a time. While idle it
also reads the session's mailbox: mail left by `tell` becomes a turn, and the reply goes back to each sender as mail,
so a headless session is as reachable as one in a window. It exits after AGENT_RELAY_WORKER_IDLE_MIN minutes
(default 20) without work, or on `workers stop`."""
import hashlib
import json
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from multiprocessing.connection import Client, Listener
from pathlib import Path

from . import store
from .proc import pid_alive
from .runners import stream_argv, stream_event, stream_line, stream_session
from .util import HOME, NO_WINDOW, PY, RELAY, WIN, child_env, die, json_lines, log, now, read_json, safe, short, write_atomic

RUN = HOME / "run"
WARM_KINDS = ("claude", "agy", "droid")
IDLE_MIN = float(os.environ.get("AGENT_RELAY_WORKER_IDLE_MIN") or 20)


def _key():
    f = RUN / "key"
    try:
        return f.read_bytes()
    except OSError:
        RUN.mkdir(parents=True, exist_ok=True)
        k = secrets.token_bytes(32)
        fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(k)
        return k


def _address(alias):
    tag = hashlib.sha1(f"{HOME}|{alias}".encode()).hexdigest()[:16]
    if WIN:
        return rf"\\.\pipe\agent-relay-{tag}"
    return str(RUN / f"{tag}.sock")  # short on purpose: macOS caps a Unix socket path at 104 bytes


def state_file(alias):
    return RUN / f"{safe(alias)}.json"


def worker_state(alias):
    """The live worker's state for `alias`, or None (a stale file is removed)."""
    st = read_json(state_file(alias))
    if not st:
        return None
    if not pid_alive(st.get("pid")):
        try:
            state_file(alias).unlink()
        except OSError:
            pass
        return None
    return st


def all_workers():
    out = []
    for f in sorted(RUN.glob("*.json")) if RUN.exists() else []:
        st = read_json(f)
        if st and pid_alive(st.get("pid")):
            out.append(st)
    return out


# ---------- client side

def _call(st, req, timeout_s=None):
    conn = Client(st["address"], authkey=_key())
    try:
        conn.send(req)
        if timeout_s and not conn.poll(timeout_s):
            return {"ok": False, "err": f"no answer from the worker within {timeout_s / 60:.0f} min; the turn may "
                                         "still be running", "code": 124}
        return conn.recv()
    finally:
        conn.close()


def stop(alias):
    st = worker_state(alias)
    if not st:
        return False
    try:
        _call(st, {"op": "stop"}, 15)
    except (OSError, EOFError):
        pass
    for _ in range(50):
        if not pid_alive(st["pid"]):
            break
        time.sleep(0.1)
    return True


def _spawn(alias, access, model, effort):
    cmd = [PY, "-I", str(RELAY), "_worker", alias]
    for flag, value in (("--access", access), ("--model", model), ("--effort", effort)):
        if value:
            cmd += [flag, value]
    RUN.mkdir(parents=True, exist_ok=True)
    errlog = open(RUN / f"{safe(alias)}.log", "a", encoding="utf-8")
    kw = dict(stdin=subprocess.DEVNULL, stdout=errlog, stderr=errlog, cwd=str(HOME), env=child_env())
    if WIN:
        kw["creationflags"] = 0x00000008 | 0x00000200 | NO_WINDOW  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    p = subprocess.Popen(cmd, **kw)
    errlog.close()
    for _ in range(300):  # up to 30 s for the worker to listen
        st = worker_state(alias)
        if st and st.get("address"):
            return st
        if p.poll() is not None:
            tail = (RUN / f"{safe(alias)}.log").read_text(encoding="utf-8", errors="replace")[-800:]
            die(f"the worker for {alias} exited at start (code {p.returncode}): {tail}", 5)
        time.sleep(0.1)
    die(f"the worker for {alias} did not start listening within 30 s", 5)


def turn(alias, text, access, model, effort, timeout_min, wait_min=0):
    """Run one turn of `alias` through its warm worker (started if needed). Returns (code, sid, reply, stats, err)."""
    st = worker_state(alias)
    if st and (st.get("access"), st.get("model"), st.get("effort")) != (access, model, effort):
        stop(alias)  # its process was started with other flags
        st = None
    if st:
        deadline = time.time() + 60 * (wait_min or 0)
        while st.get("busy") and time.time() < deadline:
            time.sleep(1)
            st = worker_state(alias) or {}
        if st.get("busy"):
            return 3, None, "", "busy", f"{alias} is in the middle of a turn ({st['busy']}); nothing sent. Add --wait MIN, or `tell` it."
    if not st or not st.get("address"):
        st = _spawn(alias, access, model, effort)
    try:
        r = _call(st, {"op": "turn", "text": text, "timeout": timeout_min}, (timeout_min * 60 + 30) if timeout_min else None)
    except (OSError, EOFError) as e:
        return 5, None, "", "worker failed", f"lost the worker for {alias}: {e}"
    return r.get("code", 0 if r.get("ok") else 5), r.get("sid"), r.get("reply") or "", r.get("stats") or "", r.get("err") or ""


# ---------- the worker process

class Harness:
    """The harness process in stdin mode, with its stdout read on a thread into a queue."""

    def __init__(self, kind, cwd, sid, model, effort, access):
        self.kind, self.cwd, self.sid = kind, cwd, sid
        self.model, self.effort, self.access = model, effort, access
        self.p = None
        self.q = queue.Queue()
        self.err_tail = []

    def start(self):
        cmd = stream_argv(self.kind, self.cwd, self.sid, self.model, self.effort, self.access)
        self.p = subprocess.Popen(cmd, cwd=str(self.cwd), env=child_env(self.cwd), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                  errors="replace", bufsize=1, creationflags=NO_WINDOW)
        threading.Thread(target=self._pump, args=(self.p.stdout, True), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.p.stderr, False), daemon=True).start()

    def _pump(self, stream, is_out):
        for line in stream:
            if is_out:
                self.q.put(line)
            else:
                self.err_tail = (self.err_tail + [line.rstrip()])[-20:]
        if is_out:
            self.q.put(None)

    def alive(self):
        return self.p is not None and self.p.poll() is None

    def turn(self, text, timeout_min):
        if not self.alive():
            self.start()
        try:
            self.p.stdin.write(stream_line(self.kind, text))
            self.p.stdin.flush()
        except OSError as e:
            return False, self.sid, "", "stdin closed", f"{self.kind} stopped reading: {e}; {' | '.join(self.err_tail[-5:])}"
        deadline = time.time() + 60 * timeout_min if timeout_min else None
        while True:
            left = None if deadline is None else deadline - time.time()
            if left is not None and left <= 0:
                return False, self.sid, "", "timeout", f"no result within {timeout_min} min; the turn may still be running"
            try:
                line = self.q.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                return False, self.sid, "", f"exit {self.p.poll()}", f"{self.kind} exited mid-turn: {' | '.join(self.err_tail[-5:])}"
            for e in json_lines(line):
                self.sid = stream_session(self.kind, e) or self.sid
                end = stream_event(self.kind, e)
                if end:
                    ok, sid, reply, stats, err = end
                    self.sid = sid or self.sid
                    return ok, self.sid, reply, stats, err

    def close(self):
        if self.alive():
            try:
                self.p.stdin.close()
                self.p.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self.p.kill()


def serve(alias, access=None, model=None, effort=None):
    """The worker's main loop (run by `relay.py _worker`)."""
    entry = store.agent(alias)
    if not entry:
        die(f"no agent named {alias}")
    kind = entry["kind"]
    if kind not in WARM_KINDS:
        die(f"{kind} has no warm worker")
    h = Harness(kind, entry.get("cwd") or str(HOME), entry.get("session"), model, effort, access)
    address = _address(alias)
    listener = Listener(address, authkey=_key())
    conns = queue.Queue()

    def accept():
        while True:
            try:
                conns.put(listener.accept())
            except (OSError, EOFError):
                if stopping.is_set():
                    return
                continue  # a client that failed the key check

    stopping = threading.Event()
    state = {"pid": os.getpid(), "alias": alias, "kind": kind, "address": address, "access": access, "model": model,
             "effort": effort, "started": now(), "busy": None, "turns": 0, "session": entry.get("session")}

    def save(**kw):
        state.update(kw)
        write_atomic(state_file(alias), json.dumps(state))

    def run_turn(text, timeout, why):
        save(busy=f"{why} since {now()}")
        try:
            ok, sid, reply, stats, err = h.turn(text, timeout)
        finally:
            state["turns"] += 1
            save(busy=None)
        if sid and sid != entry.get("session"):
            entry["session"] = sid
            store.save_agent(alias, session=sid)
            save(session=sid)
        return ok, sid, reply, stats, err

    save()
    threading.Thread(target=accept, daemon=True).start()
    last = time.time()
    try:
        while time.time() - last < IDLE_MIN * 60:
            try:
                conn = conns.get(timeout=0.5)
            except queue.Empty:
                conn = None
            if conn is None:
                if entry.get("session") and store.flag_path(kind, entry["session"]).exists():
                    _answer_mail(alias, run_turn)
                    last = time.time()
                continue
            try:
                req = conn.recv()
                if req.get("op") == "stop":
                    conn.send({"ok": True})
                    break
                if req.get("op") == "turn":
                    ok, sid, reply, stats, err = run_turn(req["text"], req.get("timeout"), "a relayed turn")
                    conn.send({"ok": ok, "code": 0 if ok else 5, "sid": sid, "reply": reply, "stats": stats, "err": err})
                else:
                    conn.send({"ok": True, "state": state})
            except (OSError, EOFError):
                pass
            finally:
                conn.close()
            last = time.time()
    finally:
        stopping.set()
        h.close()
        try:
            listener.close()
        except OSError:
            pass
        try:
            state_file(alias).unlink()
        except OSError:
            pass


def _answer_mail(alias, run_turn):
    """Mail for a headless session: run it as a turn, send the reply back to each sender."""
    from .deliver import push, render_mail  # late: deliver imports workers
    mail = store.claim(alias, "worker turn")
    if not mail:
        return
    ok, sid, reply, stats, err = run_turn(render_mail(alias, mail, turn=True), 30, f"mail from {mail[0]['sender']}")
    text = (reply or "").strip() or f"(no reply: {short(err, 400)})"
    for m in mail:
        mid = store.queue(alias, m["sender"], text, reply_to=m["id"])
        push(mid)
    log("worker", ", ".join(sorted({m["sender"] for m in mail})), alias, "worker", render_mail(alias, mail), text, stats)

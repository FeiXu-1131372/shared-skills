"""agent-relay 2: messages between coding-agent sessions in Claude Code, Codex, OpenCode, Factory Droid and Google
Antigravity CLI (agy), on Windows and macOS. Local only; Python standard library only.

Usage: python -I relay.py <command> ...
  names                          who can be reached, how mail reaches each, who is busy, what waits
  register <alias> [--kind K --session ID --cwd DIR]
                                 name this session (or another existing one) so others can reach it
  tell <to> [--re ID] (MESSAGE... | --file F)
                                 leave a message and return at once; it is pushed in natively where the recipient
                                 allows (Claude Code's inbox pipe, OpenCode's server, a warm worker) and otherwise
                                 handed over by the recipient's hooks at its next tool call or prompt
  send <alias> [opts] (MESSAGE... | --file F)
                                 a turn with a reply: a session open in a window gets it as mail and the reply is
                                 waited for; a relay-run session gets it through its warm worker (or a cold run)
  new <kind> --cwd DIR --alias A [opts] (MESSAGE... | --file F)
                                 start a session with a task and print its reply
  inbox [name] [--peek]          print waiting mail (default: this session's) and mark it delivered
  watch [name] [--hours H]       wait for mail, print it, exit 0 (2 if none came)
  status [name | #id]            recent messages and how each was delivered
  hooks install|remove|status [--only kinds]
                                 relay's hooks in Claude Code, Codex, Droid and agy (mail at the next tool call)
  workers [stop ALIAS | stop-all]
                                 warm workers (one resident process per relay-run Claude, agy or Droid session)
  panel --brief F --cwd DIR --party kind[:model[:effort]] (2 to 6 times) [--rounds N] [--moderator kind[:model]]
  doctor | whoami | forget <alias>
opts (new/send): --from NAME  --access read|write|full  --model M  --effort E  --timeout MIN  --wait MIN  --cold
                 --force  --json
kinds: claude, codex, opencode, droid, agy
State: $AGENT_RELAY_HOME or ~/.agent-relay (relay.db, log.md, messages/, flags/, presence/, run/)."""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from . import VERSION, store
from .deliver import deliver_now, push, render_mail
from .hooks import INSTALL, config_path, install, installed
from .panel import cmd_panel as _panel
from .proc import harness_proc, is_kind_pid, oc_get, pid_alive, session_cwd, whoami
from .runners import COLD, EFFORTS
from .util import (HOME, KINDS, MAC, RELAY, WIN, RelayError, die, find_bin, log, name_ok, now, relay_cmd, run, safe,
                   shim, short, write_atomic, read_json)
from . import workers

BUSY = HOME / "busy"
WAITING = HOME / "waiting"


# ---------- who is speaking

def _here_fields(kind):
    """What this session's environment says about how to reach it."""
    k, pid = harness_proc(kind)
    f = {"window_pid": pid if k == kind and kind != "opencode" else None, "tmux_pane": os.environ.get("TMUX_PANE")}
    if kind == "claude":
        f["socket"] = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
        f["token"] = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")
    return f


def me(register=True):
    """This session's agent name (registered on first use as <kind>-<id8>, so replies can reach it), or None."""
    kind, sid, cwd = whoami()
    if not kind:
        return None
    a = store.agent_by_session(kind, sid)
    if a:
        here = _here_fields(kind)
        changed = {k: v for k, v in here.items() if v and a.get(k) != v}
        if changed:
            store.save_agent(a["name"], **changed)
        return a["name"]
    if not register:
        return None
    name = f"{kind}-{sid[:8]}"
    store.save_agent(name, kind=kind, session=sid, cwd=str(cwd), **_here_fields(kind))
    return name


def sender_of(a):
    if getattr(a, "from_", None):
        return name_ok(a.from_, "--from")
    return me() or "user"


def body_of(a):
    body = Path(a.file).read_text(encoding="utf-8") if getattr(a, "file", None) else " ".join(a.message or [])
    if not body.strip():
        die("empty message")
    return body.strip()


def compose(sender, body):
    """The text of a relayed turn: who it is from, and how to answer later."""
    kind, sid, cwd = whoami()
    origin = f" ({kind} session {sid}, in {cwd})" if kind else ""
    head = f"[agent-relay: a message from \"{sender}\"{origin}, another agent on this machine.]"
    foot = (f"[agent-relay: answer simply by replying in this turn: the reply is returned to \"{sender}\" "
            f"automatically, so do not run any relay command to answer. Only to reach them after this turn has ended "
            f"(for example when a long job finishes), run: {relay_cmd('tell', sender, '<text>')}]")
    return f"{head}\n{body}\n\n{foot}"


# ---------- busy marks: a session waiting on a relay reply (sending to it now would deadlock or split it)

def _busy_dir(kind, sid):
    return BUSY / f"{kind}-{safe(sid)}"


def busy_holder(kind, sid):
    folder = _busy_dir(kind, sid)
    for p in sorted(folder.glob("*.json")) if folder.exists() else []:
        d = read_json(p) or {}
        if pid_alive(d.get("pid")):
            return d
        p.unlink(missing_ok=True)
    return None


class Busy:
    def __init__(self, kind, sid, why):
        self.f = _busy_dir(kind, sid) / f"{os.getpid()}.json" if kind and sid else None
        self.why = why

    def __enter__(self):
        if self.f:
            write_atomic(self.f, json.dumps({"pid": os.getpid(), "since": now(), "why": self.why}))
        return self

    def __exit__(self, *_):
        if self.f:
            self.f.unlink(missing_ok=True)


# ---------- turns

def run_turn(alias, kind, cwd, text, model, effort, access, timeout, wait=0, cold=False, extra=None):
    """One turn of a relay-run (headless) session; registers a new alias. Warm worker where possible."""
    entry = store.agent(alias)
    if not entry:
        entry = store.save_agent(alias, kind=kind, cwd=str(cwd), access=access, model=model, effort=effort)
    if kind in workers.WARM_KINDS and not cold:
        result = workers.turn(alias, text, access, model, effort, timeout, wait)
    else:
        if entry.get("session") and kind != "opencode":
            holder = workers.worker_state(alias)
            if holder:
                workers.stop(alias)  # a cold turn must not run beside a worker holding the same session
        msg = text
        if shim(find_bin(kind) or "") and kind != "claude":
            from .util import msg_file
            msg = f"Read the message in the file {msg_file(text)} and act on it as if it had been typed here."
        result = COLD[kind](cwd, msg, entry.get("session"), model, effort, access, timeout, **(extra or {}))
    code, sid, reply, stats, err = result
    if sid and sid != store.agent(alias).get("session"):
        store.save_agent(alias, session=sid)
    if not sid and not entry.get("session"):  # a `new` that never got a session
        workers.stop(alias)
        store.forget(alias)
    return code, sid or entry.get("session"), reply, stats, err


def show(a, alias, kind, sid, reply, stats, err, code):
    if getattr(a, "json", False):
        print(json.dumps({"alias": alias, "kind": kind, "session": sid, "exit": code, "reply": reply, "stats": stats,
                          "stderr": short(err, 2000) if code else ""}, ensure_ascii=False))
        return
    print(f"--- reply from {alias} ({kind} {sid}; {stats})")
    print((reply or "").strip() or "(no text)")
    if code != 0 and err:
        print("--- stderr:", short(err, 1200))


def converse(a, alias, entry, access):
    """`send`/`new` to a headless session: a turn, waited for."""
    kind, sid, cwd = entry["kind"], entry.get("session"), entry.get("cwd") or os.getcwd()
    sender = sender_of(a)
    text = compose(sender, body_of(a))
    extra = None
    if sid and not a.force:
        holder = busy_holder(kind, sid)
        if holder:
            print(f"relay: {alias} is waiting on a relay reply itself (pid {holder['pid']}, since {holder['since']}); "
                  f"a turn now would run beside it. Nothing sent. Use `tell {alias}`, or --force.")
            return 3
    if kind == "opencode" and sid:
        oc = oc_get(sid)
        if not oc:
            die(f"OpenCode session {sid} not found (is `opencode` working here?)")
        if oc["parent"] or oc["archived"]:
            die("refused: that OpenCode session is a subagent (child) or archived session")
        extra = {"agent": oc["agent"]}
        a.model = a.model or oc["model"]
        cwd = oc["cwd"] or cwd
    elif kind == "opencode":
        extra = {"agent": getattr(a, "agent", None), "title": alias}
    mk, msid, _ = whoami()
    with Busy(mk, msid, f"waiting on {alias}"):
        code, new_sid, reply, stats, err = run_turn(alias, kind, cwd, text, a.model, a.effort, access, a.timeout,
                                                    a.wait, a.cold, extra)
    if code == 3:
        print(f"relay: {err}")
        return 3
    log("sent", sender, alias, f"{kind} {new_sid}{' (new)' if not sid else ''}", text, reply, stats)
    show(a, alias, kind, new_sid, reply, stats, err, code)
    return 0 if code == 0 and (reply or "").strip() else 5


def send_to_window(a, entry):
    """`send` to a session open in a window: mail it, and wait for the answer it sends with `tell --re`."""
    sender, alias = sender_of(a), entry["name"]
    body = body_of(a)
    mid = store.queue(sender, alias, body)
    WAITING.mkdir(parents=True, exist_ok=True)
    wait_mark = WAITING / f"{mid}.json"
    write_atomic(wait_mark, json.dumps({"pid": os.getpid(), "since": now()}))
    mk, msid, _ = whoami()
    try:
        what = push(mid)
        log("sent", sender, alias, f"mailbox #{mid} (open window)", body, extra=what)
        print(f"relay: {alias} is open in a {entry['kind']} window, so the message went as mail #{mid}. {what}",
              file=sys.stderr, flush=True)
        if a.no_reply:
            return 0
        end = time.time() + 60 * (a.timeout or 30)
        with Busy(mk, msid, f"waiting on {alias}"):
            while time.time() < end:
                rs = [r for r in store.replies_to(mid) if r["state"] == "queued"]
                if rs:
                    for r in rs:
                        store.mark(r["id"], "delivered", via="send (waited)")
                    reply = "\n\n".join(r["body"] for r in rs)
                    log("reply", alias, sender, f"mailbox #{rs[0]['id']}", reply)
                    show(a, alias, entry["kind"], entry.get("session"), reply, f"mail #{rs[0]['id']}", "", 0)
                    return 0
                time.sleep(0.5)
        print(f"relay: no reply from {alias} within {a.timeout or 30} min; mail #{mid} is "
              f"{store.message(mid)['state']}. A later reply lands in {sender}'s mailbox.")
        return 5
    finally:
        wait_mark.unlink(missing_ok=True)


# ---------- commands

def cmd_names(a):
    rows = store.agents()
    if not rows:
        print("no agents registered")
    for e in rows:
        kind, sid = e["kind"], e.get("session") or ""
        window = is_kind_pid(e.get("window_pid"), kind)
        w = workers.worker_state(e["name"])
        pres = store.presence(kind, sid) if sid else None
        if w:
            path = f"warm worker (pid {w['pid']}{', busy' if w.get('busy') else ', idle'})"
        elif kind == "claude" and e.get("socket") and window:
            path = "inbox pipe (native)"
        elif kind == "opencode":
            path = "OpenCode server (native)"
        elif window and e.get("hooks"):
            path = "hooks + doorbell (open window)"
        elif window:
            path = "open window, no hooks yet (doorbell + inbox)"
        elif e.get("hooks") or kind in workers.WARM_KINDS or kind in ("codex",):
            path = "headless: send runs a turn" + (", warm worker on demand" if kind in workers.WARM_KINDS else "")
        else:
            path = "mailbox only"
        waiting, old = len(store.pending(e["name"])), store.count_old(e["name"])
        bits = [path]
        twins = store.names_of(e["name"])[1:]
        if twins:
            bits.append("same session as " + ", ".join(twins))
        if pres and pres.get("state") in ("busy", "idle") and (window or kind == "claude" and e.get("socket")):
            bits.append(f"{pres['state']} {time.strftime('%H:%M', time.localtime(pres['at']))}")
        if waiting:
            bits.append(f"{waiting} waiting")
        if old:
            bits.append(f"{old} old from relay 1 (inbox shows them)")
        if e.get("model") or e.get("access"):
            bits.append(" ".join(x for x in (e.get("access"), e.get("model")) if x))
        print(f"{e['name']}: {kind} {sid[:8] or '-'} in {e.get('cwd')} — {'; '.join(bits)}")
    return 0


def cmd_register(a):
    alias = name_ok(a.alias, "alias")
    if bool(a.kind) != bool(a.session):
        die("give both --kind and --session, or neither (to register this session)")
    if a.kind:
        kind, sid = a.kind, a.session
        cwd = a.cwd or session_cwd(kind, sid)
        fields = {}
    else:
        kind, sid, cwd = whoami()
        if not kind:
            die("this is not an agent session relay recognises; give --kind and --session")
        cwd = a.cwd or cwd
        fields = _here_fields(kind)
    if kind == "opencode":
        d = oc_get(sid)
        if not d:
            die(f"no OpenCode session {sid}")
        if d["parent"]:
            die("refused: that is an OpenCode subagent (child) session")
        cwd = cwd or d["cwd"]
    if not cwd:
        die("give --cwd, the folder the session works in")
    held = store.agent(alias)
    if held and held.get("session") and (held.get("kind"), held.get("session")) != (kind, sid) and not a.force:
        n = 2
        while store.agent(f"{alias}-{n}"):
            n += 1
        die(f"{alias} already belongs to another {held['kind']} session (in {held.get('cwd')}); "
            f"use {alias}-{n}, or add --force to take the name over")
    auto = f"{kind}-{sid[:8]}"
    had_auto = store.agent(auto) if auto != alias else None
    store.save_agent(alias, kind=kind, session=sid, cwd=str(cwd), **{k: v for k, v in fields.items() if v})
    if had_auto and had_auto.get("session") == sid:  # the automatic name gives way; other aliases are kept
        store.db().execute("UPDATE messages SET recipient=? WHERE recipient=? AND state IN ('queued', 'old')",
                           (alias, auto))
        store.forget(auto)
        store.refresh_flag(alias)
    e = store.agent(alias)
    print(f"{alias}: {kind} {sid} in {cwd}")
    if kind == "claude" and e.get("socket"):
        print(f"Mail for {alias} goes straight into this session through its own inbox pipe: busy, it is read between "
              "tool calls; idle, it starts a turn.")
    elif kind == "opencode":
        print(f"Mail for {alias} goes in through OpenCode's server; `send {alias}` runs a turn that shows in the window.")
    elif fields.get("window_pid"):
        hooked = installed(kind) if kind in INSTALL else False
        print(f"Mail for {alias} is handed over by relay's hooks at the next tool call or prompt"
              + ("" if hooked else f" (not installed yet: run `hooks install --only {kind}` and restart this session)")
              + "; while this window sits idle, a one-line doorbell is typed into it.")
    return 0


def cmd_forget(a):
    if not store.forget(a.alias):
        die(f"no agent named {a.alias}")
    workers.stop(a.alias)
    print(f"forgot {a.alias}")
    return 0


def cmd_new(a):
    alias = name_ok(a.alias, "--alias")
    if store.agent(alias) and not a.force:
        die(f"{alias} is already registered; pick another alias, `forget` it, or add --force")
    if a.force and store.agent(alias):
        workers.stop(alias)
        store.forget(alias)
    cwd = Path(a.cwd).resolve()
    if not cwd.is_dir():
        die(f"no such folder: {cwd}")
    entry = store.save_agent(alias, kind=a.kind, cwd=str(cwd), access=a.access or "read", model=a.model, effort=a.effort)
    entry["name"] = alias
    return converse(a, alias, entry, a.access or "read")


def cmd_send(a):
    entry = store.agent(a.alias)
    if not entry:
        die(f"no agent named {a.alias}; see `names`")
    if entry.get("model") and not a.model and entry["kind"] != "opencode":
        a.model = entry["model"]
    if entry.get("effort") and not a.effort:
        a.effort = entry["effort"]
    if entry["kind"] != "opencode" and is_kind_pid(entry.get("window_pid"), entry["kind"]) and not a.force:
        return send_to_window(a, entry)
    # A session relay started keeps the access it started with; a registered one keeps its own settings.
    return converse(a, a.alias, entry, a.access or entry.get("access"))


def cmd_tell(a):
    to, sender = name_ok(a.to, "<to>"), sender_of(a)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", body_of(a))[:100000]
    re_id = a.re
    if re_id:
        waiter = read_json(WAITING / f"{re_id}.json")
        if waiter and pid_alive(waiter.get("pid")):  # the asker is blocked in `send`: it takes the reply itself
            mid = store.queue(sender, to, text, reply_to=re_id)
            log("told", sender, to, f"mailbox #{mid}", text, extra="reply to a waiting send")
            print(f"Message #{mid} to {to}: {to} is waiting for this reply in `send`; it has it now.")
            return 0
    mid, what = deliver_now(sender, to, text, reply_to=re_id, wake=not a.no_wake)
    print(f"Message #{mid} to {to}: {what}")
    return 0


def cmd_type(a):
    import base64
    from .doorbell import type_into_console
    ok, why = type_into_console(a.pid, base64.b64decode(a.line).decode("utf-8"))
    print(why)
    return 0 if ok else 1


def _who(name):
    if name:
        return name_ok(name, "<name>")
    m = me(register=False)
    if not m:
        die("give a name (this is not a registered agent session)")
    return m


def cmd_inbox(a):
    name = _who(a.name)
    mail = store.pending(name, old=True) if a.peek else store.claim(name, "inbox", old=True)
    if not mail:
        print(f"no mail for {name}")
        return 2
    print(render_mail(name, mail))
    return 0


def cmd_watch(a):
    name = _who(a.name)
    e = store.agent(name)
    flag = store.flag_path(e["kind"], e["session"]) if e and e.get("session") else None
    mark = HOME / "watchers" / name / f"{os.getpid()}.json"  # while it runs, no doorbell is typed into the window
    write_atomic(mark, json.dumps({"pid": os.getpid(), "since": now()}))
    end, last_db = time.time() + a.hours * 3600, 0
    try:
        while time.time() < end:
            if (flag and flag.exists()) or (not flag and time.time() - last_db > 2):
                last_db = time.time()
                mail = store.claim(name, "watch")
                if mail:
                    print(render_mail(name, mail))
                    return 0
            time.sleep(0.3)
        print(f"no mail for {name} in {a.hours} h")
        return 2
    finally:
        mark.unlink(missing_ok=True)


def cmd_status(a):
    if a.what and a.what.lstrip("#").isdigit():
        m = store.message(int(a.what.lstrip("#")))
        if not m:
            die(f"no message {a.what}")
        rows = [m] + store.replies_to(m["id"])
    else:
        rows = list(reversed(store.recent(a.what, a.limit)))
    for m in rows:
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(m["created"]))
        how = f"{m['state']}" + (f" via {m['via']}" if m.get("via") else "")
        if m.get("delivered_at"):
            how += f" after {m['delivered_at'] - m['created']:.1f} s"
        re_ = f" (re #{m['reply_to']})" if m.get("reply_to") else ""
        print(f"#{m['id']} {when} {m['sender']} -> {m['recipient']}{re_}: {how} | {short(m['body'], 90)}")
    if not rows:
        print("no messages")
    return 0


def cmd_hooks(a):
    kinds = [k.strip() for k in (a.only or ",".join(INSTALL)).split(",") if k.strip()]
    bad = [k for k in kinds if k not in INSTALL]
    if bad:
        die(f"hooks exist for {', '.join(INSTALL)} only (OpenCode needs none); not {', '.join(bad)}")
    for k in kinds:
        if a.action == "status":
            print(f"{k}: {'installed' if installed(k, a.project) else 'not installed'} ({config_path(k, a.project)})")
        elif a.action == "install":
            if not find_bin(k) and not a.project and not a.only:
                print(f"{k}: CLI not found here; skipped (name it with --only to install anyway)")
                continue
            print(install(k, project=a.project))
        else:
            print(install(k, remove=True, project=a.project))
    return 0


def cmd_workers(a):
    if a.action == "stop":
        if not a.alias:
            die("give the alias to stop")
        print(f"stopped {a.alias}" if workers.stop(a.alias) else f"no worker for {a.alias}")
        return 0
    if a.action == "stop-all":
        for w in workers.all_workers():
            workers.stop(w["alias"])
            print(f"stopped {w['alias']}")
        return 0
    ws = workers.all_workers()
    for w in ws:
        print(f"{w['alias']}: {w['kind']} pid {w['pid']}, since {w['started']}, {w['turns']} turn(s), "
              f"{'busy: ' + w['busy'] if w.get('busy') else 'idle'}; access {w.get('access')}, model {w.get('model')}")
    if not ws:
        print(f"no warm workers (each exits after {workers.IDLE_MIN:g} min idle)")
    return 0


def cmd_whoami(a):
    kind, sid, cwd = whoami()
    if not kind:
        print(f"this is not an agent session that relay recognises (folder {cwd})")
        return 2
    e = store.agent_by_session(kind, sid)
    print(f"{kind} session {sid} in {cwd}" + (f", registered as {e['name']}" if e else ", not registered yet "
                                               "(it gets a name the first time it sends)"))
    if kind == "claude":
        print("inbox pipe: " + ("available" if os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET") else
                                "not exported by this Claude Code (2.1.234+ on Windows needed)"))
    return 0


def cmd_doctor(a):
    print(f"agent-relay {VERSION}, Python {sys.version.split()[0]}, {sys.platform}; home {HOME}")
    store.check_mailbox_writable()
    print(f"mailbox filesystem access: writable ({store.DB})")
    for kind in KINDS:
        b = find_bin(kind)
        ver = ""
        if b:
            code, out, err = run([b, "--version"], Path.home(), timeout_min=1)
            ver = short((out or err).strip().splitlines()[0] if (out or err).strip() else f"exit {code}", 60)
        hk = ("hooks " + ("installed" if installed(kind) else "not installed")) if kind in INSTALL else "no hooks needed"
        print(f"{kind:9} {b or 'not found'}  {ver}  [{hk}]")
    with store.inspection(migrate_legacy=False):
        ws = workers.all_workers()
        waiting = store.db().execute("SELECT COUNT(*) FROM messages WHERE state='queued'").fetchone()[0]
        print(f"warm workers: {len(ws)}; agents: {len(store.agents())}; waiting mail: {waiting}"
              f" (+{store.count_old()} old from relay 1, shown only by inbox)")
        errs = HOME / "hook-errors.log"
        if errs.exists() and errs.stat().st_size:
            print(f"hook errors logged in {errs}: last: {short(errs.read_text(encoding='utf-8').splitlines()[-1], 200)}")
        cmd_whoami(a)
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="relay.py", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    sub.add_parser("whoami")
    sub.add_parser("names")
    r = sub.add_parser("register")
    r.add_argument("alias")
    r.add_argument("--kind", choices=KINDS)
    r.add_argument("--session")
    r.add_argument("--cwd")
    r.add_argument("--force", action="store_true", help="take over a name another session holds")
    sub.add_parser("forget").add_argument("alias")
    for name in ("new", "send"):
        q = sub.add_parser(name)
        if name == "new":
            q.add_argument("kind", choices=KINDS)
            q.add_argument("--cwd", required=True)
            q.add_argument("--alias", required=True)
            q.add_argument("--agent", help="OpenCode: the agent to start with")
        else:
            q.add_argument("alias")
            q.add_argument("--no-reply", action="store_true", help="open window: deliver and return without waiting")
        q.add_argument("--from", dest="from_", help="your name, for the header and for replies by mail")
        q.add_argument("--access", choices=("read", "write", "full"),
                       help="what the agent may do (new: default read; send: what the session started with)")
        q.add_argument("--model")
        q.add_argument("--effort", choices=EFFORTS)
        q.add_argument("--timeout", type=float, help="minutes before giving up on the turn or the reply")
        q.add_argument("--wait", type=float, default=0, help="minutes to wait for a busy session")
        q.add_argument("--cold", action="store_true", help="one process for this turn, no warm worker")
        q.add_argument("--force", action="store_true", help="send even if the session looks busy or is open in a window")
        q.add_argument("--json", action="store_true", help="print the result as one JSON object")
        q.add_argument("--file")
        q.add_argument("message", nargs="*")
    t = sub.add_parser("tell")
    t.add_argument("to")
    t.add_argument("--from", dest="from_")
    t.add_argument("--re", type=int, help="the message number this answers")
    t.add_argument("--file")
    t.add_argument("--no-wake", action="store_true", help="do not type a doorbell into the recipient's open window")
    t.add_argument("message", nargs="*")
    i = sub.add_parser("inbox")
    i.add_argument("name", nargs="?")
    i.add_argument("--peek", action="store_true")
    w = sub.add_parser("watch")
    w.add_argument("name", nargs="?")
    w.add_argument("--hours", type=float, default=8)
    s = sub.add_parser("status")
    s.add_argument("what", nargs="?", help="an agent name, or a message number like #12")
    s.add_argument("--limit", type=int, default=20)
    h = sub.add_parser("hooks")
    h.add_argument("action", choices=("install", "remove", "status"))
    h.add_argument("--only", help="comma-separated kinds (default: claude,codex,droid,agy)")
    h.add_argument("--project", help="install into this folder's own config instead of the user's (only sessions "
                                     "working in that folder use them)")
    wk = sub.add_parser("workers")
    wk.add_argument("action", nargs="?", choices=("list", "stop", "stop-all"), default="list")
    wk.add_argument("alias", nargs="?")
    pn = sub.add_parser("panel")
    pn.add_argument("--brief", required=True, help="file with the question and everything a newcomer needs")
    pn.add_argument("--cwd", required=True, help="the folder the parties may read (the repository)")
    pn.add_argument("--party", action="append", required=True, help="kind[:model[:effort]], given 2 to 6 times")
    pn.add_argument("--rounds", type=int, default=2, help="1 = blind answers only; 2+ adds cross-examination")
    pn.add_argument("--moderator", help="kind[:model[:effort]] of a fresh session that writes the synthesis")
    pn.add_argument("--topic")
    pn.add_argument("--timeout", type=float, default=30, help="minutes per turn")
    pn.add_argument("--out", help="transcript file (default ~/.agent-relay/panels/...)")
    pn.add_argument("--from", dest="from_")
    ty = sub.add_parser("_type")  # internal: the console-less helper of the Windows doorbell
    ty.add_argument("pid", type=int)
    ty.add_argument("line")
    wo = sub.add_parser("_worker")  # internal: a warm worker's process
    wo.add_argument("alias")
    wo.add_argument("--access")
    wo.add_argument("--model")
    wo.add_argument("--effort")
    # Before Python 3.12, argparse leaves words after an option (tell bob --from me hello) unparsed; they belong to
    # the message, as newer versions parse them.
    a, extra = p.parse_known_args(argv)
    if extra:
        if not hasattr(a, "message") or any(x.startswith("-") and len(x) > 1 for x in extra):
            p.error(f"unrecognized arguments: {' '.join(extra)}")
        a.message = [*(a.message or []), *extra]
    handlers = {"doctor": cmd_doctor, "whoami": cmd_whoami, "names": cmd_names, "register": cmd_register,
                "forget": cmd_forget, "new": cmd_new, "send": cmd_send, "tell": cmd_tell, "inbox": cmd_inbox,
                "watch": cmd_watch, "status": cmd_status, "hooks": cmd_hooks, "workers": cmd_workers, "_type": cmd_type,
                "panel": lambda a: _panel(a, sender_of(a), lambda *x: run_turn(*x)),
                "_worker": lambda a: workers.serve(a.alias, a.access, a.model, a.effort) or 0}
    try:
        if a.cmd in ("names", "status", "whoami"):
            with store.inspection():
                return handlers[a.cmd](a) or 0
        return handlers[a.cmd](a) or 0
    except RelayError as e:
        print(f"relay: {e}", file=sys.stderr)
        return e.code

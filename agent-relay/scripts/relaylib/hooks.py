"""Hooks: `relay.py hook <kind> <event>` runs inside Claude Code, Codex, Droid and agy at their lifecycle events. It
  - records where a session can be reached (window process, Claude's inbox pipe and token, tmux pane) at start,
  - reports busy/idle presence (presence/<kind>-<session>),
  - hands over waiting mail: as context at the next prompt or tool call, or by keeping the turn going at its end.
The common case (no mail) is one stat() of a flag file and no database. Output formats, per harness docs and checks of
the installed CLIs (29 Nov 2026):
  claude/codex/droid  {"hookSpecificOutput": {"hookEventName": E, "additionalContext": T}}; Stop: {"decision": "block",
                      "reason": T} (the reason becomes the next instruction)
  agy                 {"injectSteps": [{"systemMessage": {"systemMessage": T}}]}; Stop: {"decision": "continue", "reason": T}
OpenCode needs no hook: its server takes the message directly (deliver.py)."""
import json
import os
import sys
import time
from pathlib import Path

from .util import HOME, PY, RELAY, SESSION_VAR, USER, WIN, read_json, safe, stamp, write_atomic

FLAGS, PRESENCE = HOME / "flags", HOME / "presence"
INLINE_MAX = 8000  # longer mail goes to a file, and the context gets its start and the path (Codex caps context ~2.5k tokens)

# event name per harness -> what it means here
EVENTS = {
    "claude": {"SessionStart": "start", "UserPromptSubmit": "prompt", "PostToolUse": "tool", "Stop": "stop"},
    "codex": {"SessionStart": "start", "UserPromptSubmit": "prompt", "PostToolUse": "tool", "Stop": "stop"},
    "droid": {"SessionStart": "start", "UserPromptSubmit": "prompt", "PostToolUse": "tool", "Stop": "stop"},
    "agy": {"SessionStart": "start", "PreInvocation": "prompt", "Stop": "stop"},
}
# what each harness gets installed (Claude's mail arrives by its own pipe, so it needs no per-tool hook)
INSTALL = {"claude": ("SessionStart", "UserPromptSubmit", "Stop"),
           "codex": ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"),
           "droid": ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"),
           "agy": ("SessionStart", "PreInvocation", "Stop")}


def _emit(kind, event, text, stop=False):
    if kind == "agy":
        out = {"decision": "continue", "reason": text} if stop else {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    else:
        out = {"decision": "block", "reason": text} if stop else \
              {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()


def _presence(kind, sid, state, **extra):
    f = PRESENCE / f"{kind}-{safe(sid)}"
    old = read_json(f) or {}
    if old.get("state") == state and not extra:
        return
    write_atomic(f, json.dumps({**old, "state": state, "at": time.time(), **extra}))


def _take_mail(kind, sid, via):
    """Claim this session's waiting mail and render it, or "" (no database opened unless the flag is set)."""
    if not (FLAGS / f"{kind}-{safe(sid)}").exists():
        return ""
    from . import store
    from .deliver import render_mail
    a = store.agent_by_session(kind, sid)
    if not a:
        return ""
    mail = store.claim(a["name"], via)
    if not mail:
        return ""
    text = render_mail(a["name"], mail)
    if len(text) > INLINE_MAX:
        f = HOME / "messages" / f"{stamp()}-{safe(a['name'])}-mail.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        text = text[:INLINE_MAX // 2] + f"\n[... the mail is longer; read all of it in {f}]"
    return text


def _record_start(kind, sid, data):
    from . import store
    if not store.exists():
        return
    from .proc import harness_proc
    a = store.agent_by_session(kind, sid)
    if not a:
        return
    fields = {"hooks": 1}
    k, pid = harness_proc(kind)
    if k == kind and kind != "opencode":
        fields["window_pid"] = pid
    if kind == "claude":  # the inbox pipe changes on every resume (new process), so record it on every start
        fields["socket"] = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET") or None
        fields["token"] = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN") or None
    fields["tmux_pane"] = os.environ.get("TMUX_PANE") or None
    cwd = data.get("cwd") or ((data.get("workspacePaths") or [None])[0])
    if cwd:
        fields["cwd"] = cwd
    store.save_agent(a["name"], **fields)


def handle(kind, event):
    """Entry point. Never fails loudly: a broken relay must not break the agent's session."""
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        data = json.loads(raw) if raw.strip() else {}
    except (ValueError, OSError):
        data = {}
    sid = data.get("session_id") or data.get("conversationId") or os.environ.get(SESSION_VAR.get(kind, ""), "")
    what = EVENTS.get(kind, {}).get(event)
    if not sid or not what:
        return 0
    try:
        if what == "start":
            _record_start(kind, sid, data)
            _presence(kind, sid, "idle")
            text = _take_mail(kind, sid, f"{kind} {event} hook")
            if text:
                _emit(kind, event, text)
        elif what in ("prompt", "tool"):
            if what == "prompt":
                _presence(kind, sid, "busy")
            text = _take_mail(kind, sid, f"{kind} {event} hook")
            if text:
                _emit(kind, event, text)
        elif what == "stop":
            text = _take_mail(kind, sid, f"{kind} Stop hook")
            if text:
                _emit(kind, event, text, stop=True)
                _presence(kind, sid, "busy")
            elif data.get("fullyIdle") is not False:
                _presence(kind, sid, "idle")
                _mark_hooks(kind, sid)
    except Exception as e:  # noqa: BLE001 - log and stay silent towards the harness
        try:
            with (HOME / "hook-errors.log").open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {kind} {event} {sid}: {type(e).__name__}: {e}\n")
        except OSError:
            pass
    return 0


def _mark_hooks(kind, sid):
    """Note once that this session's hooks work (an agent registered mid-session has not had a SessionStart)."""
    seen = PRESENCE / f"{kind}-{safe(sid)}.hooks"
    if seen.exists():
        return
    from . import store
    if not store.exists():
        return
    a = store.agent_by_session(kind, sid)
    if a:
        store.save_agent(a["name"], hooks=1)
        seen.touch()


# ---------- installing into each harness's config

def _q_sh(s):
    s = str(s)
    return s if s and all(c.isalnum() or c in "/\\:._-+=@%" for c in s) else '"' + s.replace('"', '\\"') + '"'


def _argv(kind, event):
    return [PY, "-I", "-S", str(RELAY), "hook", kind, event]


def _cmd_plain(kind, event):
    """For sh (macOS/Linux) and cmd.exe (Droid on Windows): quotes only where a path needs them."""
    return " ".join(_q_sh(a) for a in _argv(kind, event))


def _cmd_powershell(kind, event):
    a = _argv(kind, event)
    return "& " + " ".join("'" + str(x).replace("'", "''") + "'" for x in a)


def _ours(handler):
    """A handler relay installed: it runs `.../agent-relay/scripts/relay.py hook ...`."""
    if not isinstance(handler, dict):
        return False
    words = " ".join(str(x) for x in [handler.get("command", "")] + list(handler.get("args") or []))
    return "agent-relay" in words and "relay.py" in words and " hook " in f" {words} "


def _handler(kind, event):
    if kind == "claude":
        a = _argv(kind, event)
        return {"type": "command", "command": a[0], "args": a[1:], "timeout": 15}
    h = {"type": "command", "command": _cmd_plain(kind, event), "timeout": 15}
    if kind == "codex":
        h["commandWindows"] = _cmd_powershell(kind, event)  # Codex runs Windows hook commands through PowerShell
    return h


def config_path(kind, project=None):
    """The user-level hooks file, or with `project`, that folder's own (used only by sessions working there)."""
    if project:
        p = Path(project)
        return {"claude": p / ".claude" / "settings.json", "codex": p / ".codex" / "hooks.json",
                "droid": p / ".factory" / "hooks.json", "agy": p / ".agents" / "hooks.json"}[kind]
    return {"claude": USER / ".claude" / "settings.json", "codex": Path(os.environ.get("CODEX_HOME") or USER / ".codex") / "hooks.json",
            "droid": USER / ".factory" / "hooks.json", "agy": USER / ".gemini" / "config" / "hooks.json"}[kind]


def _backup(path):
    if path.exists():
        b = path.with_name(path.name + ".relay-backup")
        if not b.exists():
            b.write_bytes(path.read_bytes())


def _strip(groups):
    """Remove our handlers from a list of matcher groups (or of bare handlers, as agy uses)."""
    out = []
    for g in groups or []:
        if isinstance(g, dict) and "hooks" in g:
            hs = [h for h in g.get("hooks") or [] if not _ours(h)]
            if hs:
                out.append({**g, "hooks": hs})
        elif isinstance(g, dict) and _ours(g):
            continue
        else:
            out.append(g)
    return out


def install(kind, remove=False, project=None):
    """Add (or with remove=True take out) relay's hooks in `kind`'s config. Returns a sentence."""
    path = config_path(kind, project)
    cfg = read_json(path, None)
    if cfg is None:
        if path.exists():
            return f"{kind}: {path} is not valid JSON; left it alone"
        cfg = {}
    _backup(path)
    if kind == "agy":  # named hook objects at the top level; ours is "agent-relay"
        cfg.pop("agent-relay", None)
        if not remove:
            cfg["agent-relay"] = {e: [_handler(kind, e)] for e in INSTALL[kind]}
    else:
        events = cfg.setdefault("hooks", {}) if kind in ("claude", "codex") else cfg
        for e in list(events):
            if isinstance(events[e], list):
                events[e] = _strip(events[e])
                if not events[e]:
                    del events[e]
        if not remove:
            for e in INSTALL[kind]:
                group = {"hooks": [_handler(kind, e)]}
                if e == "PostToolUse":
                    group = {"matcher": "*" if kind == "droid" else "", **group}
                events.setdefault(e, []).append(group)
        if kind in ("claude", "codex") and not cfg["hooks"]:
            del cfg["hooks"]
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    if remove:
        return f"{kind}: removed relay's hooks from {path}"
    more = " Codex runs a new hook only after you trust it: open Codex and approve them in /hooks." if kind == "codex" else ""
    return f"{kind}: hooks for {', '.join(INSTALL[kind])} in {path}.{more} Sessions started from now on use them."


def installed(kind, project=None):
    cfg = read_json(config_path(kind, project), {}) or {}
    if kind == "agy":
        return bool(cfg.get("agent-relay"))
    events = cfg.get("hooks", {}) if kind in ("claude", "codex") else cfg
    return any(_ours(h) for groups in events.values() if isinstance(groups, list)
               for g in groups if isinstance(g, dict) for h in (g.get("hooks") or [g]))

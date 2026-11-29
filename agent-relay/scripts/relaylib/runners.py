"""Running one turn in a harness. Two ways:
  cold   one process per turn (`claude -p`, `codex exec`, `opencode run`, `droid exec`, `agy -p`): used for Codex and
         OpenCode always, and for the others when no warm worker can be used.
  stream the argv and wire format of each harness's long-lived stdin mode, which workers.py keeps running so that a
         follow-up skips the process start and the history reload. Measured 29 Nov 2026 on Windows 11 (one run each):
         Claude 4.3 s cold -> 1.1 s warm, Droid 6.8 s -> 1.5 s, agy 8.1 s -> 3.3 s (and ~2k new input tokens, not ~16k).
Each cold runner returns (exit code, session id, reply text, stats, stderr)."""
import json
import shutil
import tempfile
from pathlib import Path

from .util import ARGV_MAX, HOME, json_lines, last_json, msg_file, need_bin, run

ACCESS = {  # what --access means in each harness
    "claude": {"read": ["--permission-mode", "default"],
               "write": ["--permission-mode", "acceptEdits", "--allowedTools", "Bash"],
               "full": ["--permission-mode", "bypassPermissions"]},
    "codex": {"read": "read-only", "write": "workspace-write", "full": "danger-full-access"},
    "opencode": {"read": [], "write": ["--auto"], "full": ["--auto"]},
    "droid": {"read": [], "write": ["--auto", "medium"], "full": ["--auto", "high"]},
    # agy headless: accept-edits auto-denies every command, and auto is not offered to every account (measured
    # 26 Nov 2026, agy 1.5.18), so write is agy's default mode, which runs commands its policy finds safe.
    "agy": {"read": ["--mode", "plan"], "write": [], "full": ["--dangerously-skip-permissions"]},
}
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def run_claude(cwd, msg, sid, model, effort, access, timeout, **_):
    cmd = [need_bin("claude"), "-p", "--output-format", "json"]
    cmd += (["--resume", sid] if sid else []) + (["--model", model] if model else [])
    cmd += (["--effort", effort] if effort else []) + (ACCESS["claude"][access] if access else [])
    code, out, err = run(cmd, cwd, stdin_text=msg, timeout_min=timeout)  # by stdin: no argv quoting or length limit
    d = last_json(out)
    if d.get("is_error") and code == 0:
        code = 1
    stats = f"exit {code}, cost ${d.get('total_cost_usd')}, turns {d.get('num_turns')}"
    return code, d.get("session_id") or sid, d.get("result") or "", stats, err


def run_codex(cwd, msg, sid, model, effort, access, timeout, **_):
    exe = need_bin("codex")
    out_file = Path(tempfile.mkdtemp(prefix="relay-cx-")) / "last.txt"
    cmd = [exe, "exec", "--json", "--skip-git-repo-check", "-o", str(out_file)]
    sandbox = ACCESS["codex"].get(access) if access else None
    for key, value in (("model", model), ("model_reasoning_effort", effort), ("sandbox_mode", sandbox)):
        if value:
            cmd += ["-c", f'{key}="{value}"']
    if sandbox:
        cmd += ["-c", 'approval_policy="never"']  # exec cannot ask; never hang waiting for an approval
    if sandbox == "workspace-write":  # let it write its replies into the relay's home
        cmd += ["-c", f"sandbox_workspace_write.writable_roots=['{HOME}']"]
    long = len(msg) > ARGV_MAX  # a long message goes on stdin ("-" as the prompt), past the command-line limit
    cmd += (["resume", sid] if sid else ["-C", str(cwd)]) + ["-" if long else msg]
    code, out, err = run(cmd, cwd, stdin_text=msg if long else None, timeout_min=timeout)
    tid, usage, errors = sid, {}, []
    for e in json_lines(out):
        tid = e.get("thread_id") or tid
        if e.get("type") == "turn.completed":
            usage = e.get("usage") or usage
        if e.get("type") in ("error", "turn.failed"):
            errors.append(str(e.get("message") or e.get("error")))
    reply = out_file.read_text(encoding="utf-8", errors="replace") if out_file.exists() else ""
    shutil.rmtree(out_file.parent, ignore_errors=True)
    stats = f"exit {code}, tokens in {usage.get('input_tokens')} out {usage.get('output_tokens')}"
    return code, tid, reply, stats, (err + ("\n" + "\n".join(errors) if errors else "")).strip()


def run_opencode(cwd, msg, sid, model, effort, access, timeout, agent=None, title=None, **_):
    cmd = [need_bin("opencode"), "run", "--format", "json"]
    if model and effort and "#" not in model:
        model = f"{model}#{effort}"  # OpenCode names a model's effort as its variant
    for flag, value in (("--session", sid), ("-m", model), ("--agent", agent), ("--title", title)):
        if value:
            cmd += [flag, value]
    if len(msg) > ARGV_MAX:  # attach a long message as a file: attachments need no read permission
        cmd += ["-f", str(msg_file(msg))]
        msg = "The whole message is in the attached file. Act on it as if it had been typed here."
    cmd += (ACCESS["opencode"][access] if access else []) + [msg]
    code, out, err = run(cmd, cwd, timeout_min=timeout)
    texts, cost, tokens, new_sid = [], 0.0, {}, sid
    for e in json_lines(out):
        part = e.get("part") or {}
        new_sid = e.get("sessionID") or new_sid
        if e.get("type") == "text" and part.get("text"):
            texts.append(part["text"])
        if e.get("type") == "step_finish":
            cost += part.get("cost") or 0
            tokens = part.get("tokens") or tokens
        if e.get("type") == "error":
            err += "\n" + json.dumps(e.get("error") or e)[:600]
    stats = f"exit {code}, cost {cost}, tokens in {tokens.get('input')} out {tokens.get('output')}"
    return code, new_sid, "\n".join(texts), stats, err


def run_droid(cwd, msg, sid, model, effort, access, timeout, **_):
    cmd = [need_bin("droid"), "exec", "--cwd", str(cwd), "-o", "json"]
    for flag, value in (("-s", sid), ("-m", model), ("-r", effort)):
        if value:
            cmd += [flag, value]
    cmd += (ACCESS["droid"][access] if access else [])
    cmd += ["-f", str(msg_file(msg))] if len(msg) > ARGV_MAX else [msg]  # droid exec -f reads the prompt from a file
    code, out, err = run(cmd, cwd, timeout_min=timeout)
    d = last_json(out)
    usage = d.get("usage") or {}
    stats = f"exit {code}, factory credits {usage.get('factory_credits')}"
    return code, d.get("session_id") or sid, d.get("result") or "", stats, err


def run_agy(cwd, msg, sid, model, effort, access, timeout, **_):
    if len(msg) > ARGV_MAX:
        msg = f"Read the message in the file {msg_file(msg)} and act on it as if it had been typed here."
    cmd = [need_bin("agy"), "-p", msg, "--output-format", "json"]
    for flag, value in (("--conversation", sid), ("--model", model), ("--effort", effort)):
        if value:
            cmd += [flag, value]
    cmd += ACCESS["agy"][access] if access else []
    code, out, err = run(cmd, cwd, timeout_min=timeout)
    d = last_json(out)
    if d.get("status") and d.get("status") != "SUCCESS" and code == 0:
        code = 1
    usage = d.get("usage") or {}
    stats = f"exit {code}, status {d.get('status')}, tokens in {usage.get('input_tokens')} out {usage.get('output_tokens')}"
    err = (err + agy_denied(d)).strip()
    return code, d.get("conversation_id") or sid, d.get("response") or "", stats, err


def agy_denied(d):
    denied = sorted({x.get("action") or "?" for x in d.get("denied_actions") or []})
    # headless agy cannot ask, so it denies; say so instead of returning an unexplained empty reply
    return f"\nagy denied these actions: {', '.join(denied)} (try --access full)" if denied else ""


COLD = {"claude": run_claude, "codex": run_codex, "opencode": run_opencode, "droid": run_droid, "agy": run_agy}


# ---------- long-lived stdin modes, for workers.py

def stream_argv(kind, cwd, sid, model, effort, access):
    """The command that keeps `kind` running and reading one user message per stdin line, or None."""
    if kind == "claude":
        cmd = [need_bin("claude"), "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        cmd += (["--resume", sid] if sid else []) + (["--model", model] if model else [])
        return cmd + (["--effort", effort] if effort else []) + (ACCESS["claude"][access] if access else [])
    if kind == "agy":  # -p needs a value even when the prompts come on stdin: -p= gives it an empty one
        cmd = [need_bin("agy"), "--input-format", "stream-json", "--output-format", "stream-json", "-p="]
        for flag, value in (("--conversation", sid), ("--model", model), ("--effort", effort)):
            if value:
                cmd += [flag, value]
        return cmd + (ACCESS["agy"][access] if access else [])
    if kind == "droid":  # stream-json is marked deprecated in favour of stream-jsonrpc, but works (droid 1.23.0)
        cmd = [need_bin("droid"), "exec", "--input-format", "stream-json", "-o", "stream-json", "--cwd", str(cwd)]
        for flag, value in (("-s", sid), ("-m", model), ("-r", effort)):
            if value:
                cmd += [flag, value]
        return cmd + (ACCESS["droid"][access] if access else [])
    return None


def stream_line(kind, text):
    """One user message in the harness's stdin format (read from each CLI's own parser, 29 Nov 2026)."""
    if kind == "claude":
        obj = {"type": "user", "message": {"role": "user", "content": text}}
    elif kind == "agy":
        obj = {"event": "user", "message": {"content": text}}
    else:  # droid
        obj = {"role": "user", "content": text}
    return json.dumps(obj, ensure_ascii=False) + "\n"


def stream_event(kind, e):
    """Read one stdout event. Returns None while the turn goes on, or the turn's end as
    (ok, session id, reply, stats, error)."""
    if kind == "claude":
        if e.get("type") == "result":
            ok = not e.get("is_error") and e.get("subtype") == "success"
            stats = f"cost ${e.get('total_cost_usd')}, turns {e.get('num_turns')}"
            return ok, e.get("session_id"), e.get("result") or "", stats, "" if ok else str(e.get("result") or e)[:800]
        return None
    if kind == "agy":
        if e.get("event") == "result":
            r = e.get("result") or {}
            ok = r.get("status") == "SUCCESS"
            u = r.get("usage") or {}
            stats = f"status {r.get('status')}, tokens in {u.get('input_tokens')} out {u.get('output_tokens')}"
            return ok, r.get("conversation_id"), r.get("response") or "", stats, ((r.get("error") or "") + agy_denied(r)).strip()
        return None
    if kind == "droid":
        if e.get("type") == "completion":
            u = e.get("usage") or {}
            stats = f"turns {e.get('numTurns')}, tokens in {u.get('input_tokens')} out {u.get('output_tokens')}"
            return True, e.get("session_id"), e.get("finalText") or "", stats, ""
        if e.get("type") == "error" and e.get("source") == "cli":  # the turn's end when it fails
            return False, e.get("session_id"), "", "error", str(e.get("message"))[:800]
        return None
    return None


def stream_session(kind, e):
    """A session id announced before the turn ends (init events), or None."""
    if kind == "claude" and e.get("type") == "system" and e.get("subtype") == "init":
        return e.get("session_id")
    if kind == "agy" and e.get("event") == "init":
        return e.get("conversation_id")
    if kind == "droid" and e.get("type") == "system" and e.get("subtype") == "init":
        return e.get("session_id")
    return None

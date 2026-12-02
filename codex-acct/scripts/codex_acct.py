#!/usr/bin/env python3
"""codex-acct: manage and rotate ChatGPT logins for OpenAI Codex CLI.

Cross-platform (Windows, macOS, Linux), Python 3.9+ standard library only.
Snapshots live in ~/.codex-accounts/<name>/auth.json (live secrets: mode 0600, never commit/sync).

Commands:
  status [--quota]       list saved accounts, active (*), email/plan, last_refresh, cooldown
  quota                  query live 5h and 7d usage for every saved account
  save <name>            snapshot current ~/.codex/auth.json under <name>
  login <name> [args]    run `codex login` in an isolated CODEX_HOME (does NOT revoke existing logins)
  use <name> [--force]   activate <name> (syncs outgoing refreshed tokens first)
  next [--any] [--force] rotate to the next available saved account
  best [--force]         activate the saved account with the most live quota headroom
  run [codex args...]    run codex; on usage-limit error rotate to another account and retry
  remove <name>          delete a saved snapshot locally (never calls `codex logout`)
  rename <old> <new>     rename a saved snapshot
  doctor                 check platform, codex binary, file-store setting, and auth files
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
LIMIT_RE = re.compile(
    r"usage limit|hit your .{0,30}limit|rate.?limit|limit reached|upgrade to (plus|pro)|try again (at|in|later)",
    re.I,
)
REVOKED_RE = re.compile(r"refresh token (was )?revoked|token_revoked|sign in again", re.I)
NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))


def auth_path():
    return codex_home() / "auth.json"


def store_dir():
    return Path(os.environ.get("CODEX_ACCOUNTS_HOME") or (Path.home() / ".codex-accounts"))


def state_path():
    return store_dir() / "state.json"


def cooldown_seconds():
    return int(os.environ.get("CODEX_ACCT_COOLDOWN_H", "5")) * 3600


def die(msg, code=1):
    print(f"codex-acct: {msg}", file=sys.stderr)
    sys.exit(code)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def private(path):
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def ensure_store():
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except Exception:
        pass
    return d


def valid_name(name):
    if not NAME_RE.fullmatch(name):
        die("account name must use letters, digits, '-' or '_' only")


def identity(auth):
    """Return (account_id, display_label) from an auth.json dict without exposing tokens."""
    if not isinstance(auth, dict):
        return (None, None)
    tokens = auth.get("tokens") or {}
    if not isinstance(tokens, dict):
        return (None, None)
    label = None
    id_tok = tokens.get("id_token") or ""
    if id_tok.count(".") >= 2:
        try:
            seg = id_tok.split(".")[1]
            seg += "=" * (-len(seg) % 4)
            claims = json.loads(base64.urlsafe_b64decode(seg))
            email = claims.get("email")
            plan = (claims.get("https://api.openai.com/auth") or {}).get("chatgpt_plan_type")
            if email and plan:
                label = f"{email} [{plan}]"
            elif email:
                label = email
            elif plan:
                label = f"[{plan}]"
        except Exception:
            pass
    return (tokens.get("account_id"), label)


def names():
    d = store_dir()
    if not d.exists():
        return []
    return sorted(
        p.name for p in d.iterdir()
        if p.is_dir() and not p.name.startswith(".") and (p / "auth.json").exists()
    )


def active_name():
    cur_id = identity(read_json(auth_path()))[0]
    if not cur_id:
        return None
    for n in names():
        if identity(read_json(store_dir() / n / "auth.json"))[0] == cur_id:
            return n
    return None


def codex_running():
    """Return True if another codex CLI/desktop process is running."""
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, check=False,
            ).stdout
            for line in out.splitlines():
                low = line.strip().lower()
                if low.startswith('"codex.exe"') or low.startswith('"codex '):
                    return True
            return False
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,comm="],
            capture_output=True, text=True, check=False,
        ).stdout
        ignore = {str(os.getpid()), str(os.getppid())}
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) < 2:
                continue
            pid, comm = parts
            if pid in ignore:
                continue
            base = os.path.basename(comm.strip()).lower()
            if base == "codex" or (base.startswith("codex-") and not base.startswith("codex-acct")):
                return True
        return False
    except Exception:
        return False


def codex_cmd():
    if os.name == "nt":
        p = shutil.which("codex.cmd") or shutil.which("codex.exe") or shutil.which("codex")
    else:
        p = shutil.which("codex")
    if not p:
        die("codex binary not found on PATH")
    if p.lower().endswith(".ps1"):
        return ["powershell", "-NoProfile", "-File", p]
    return [p]


def read_state():
    data = read_json(state_path(), {})
    return data if isinstance(data, dict) else {}


def write_state(data):
    ensure_store()
    tmp = state_path().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    private(tmp)
    os.replace(tmp, state_path())


def mark_limited(name):
    s = read_state()
    s[name] = {"limited_at": int(time.time())}
    write_state(s)


def clear_limited(name):
    s = read_state()
    if name in s:
        del s[name]
        write_state(s)


def cooling(name):
    t = (read_state().get(name) or {}).get("limited_at")
    return bool(t) and (time.time() - t) < cooldown_seconds()


def save(name, quiet=False, src=None):
    valid_name(name)
    src_p = Path(src) if src else auth_path()
    if not src_p.exists():
        die(f"no {src_p} found - log in first (or check `codex-acct doctor` on macOS for Keychain storage)")
    au = read_json(src_p)
    acct_id, label = identity(au)
    if not acct_id:
        die(f"{src_p} has no ChatGPT OAuth tokens (API-key auth is not managed by codex-acct)")
    for other in names():
        if other != name and identity(read_json(store_dir() / other / "auth.json"))[0] == acct_id:
            print(f"WARNING: '{other}' already holds this exact account_id ({label}) - no extra quota", file=sys.stderr)
    dest_dir = ensure_store() / name
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "auth.json"
    tmp = dest.with_suffix(".json.tmp")
    shutil.copy2(src_p, tmp)
    private(tmp)
    os.replace(tmp, dest)
    if not quiet:
        print(f"saved login as '{name}' ({label or acct_id[:8]})")


def sync_active():
    """Write live auth.json back to the active account snapshot so refreshed tokens are kept."""
    cur = active_name()
    if cur and auth_path().exists():
        save(cur, quiet=True)
    return cur


def use(name, force=False):
    valid_name(name)
    src = store_dir() / name / "auth.json"
    if not src.exists():
        die(f"no such account '{name}'. saved: {', '.join(names()) or '(none)'}")
    if codex_running() and not force:
        die("a codex process is running; close it or pass --force (codex rewrites auth.json on token refresh)", 3)
    cur = active_name()
    if cur and cur != name:
        save(cur, quiet=True)
    auth_p = auth_path()
    auth_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = auth_p.with_suffix(".json.tmp")
    shutil.copy2(src, tmp)
    private(tmp)
    os.replace(tmp, auth_p)
    _, label = identity(read_json(auth_p))
    print(f"active: {name} ({label or '?'})")


def pick_next(skip_cooling=True):
    ns = names()
    cur = active_name()
    if len(ns) < 2:
        die("need at least 2 saved accounts to rotate")
    idx = ns.index(cur) if cur in ns else -1
    for step in range(1, len(ns) + 1):
        cand = ns[(idx + step) % len(ns)]
        if cand != cur and not (skip_cooling and cooling(cand)):
            return cand
    return None


def fetch_usage(name, timeout=12):
    """Query ChatGPT's unofficial wham/usage endpoint for a saved account."""
    au = read_json(store_dir() / name / "auth.json")
    tokens = (au or {}).get("tokens") or {}
    access = tokens.get("access_token")
    acct_id = tokens.get("account_id")
    if not access or not acct_id:
        return {"error": "missing tokens"}
    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {access}",
            "ChatGPT-Account-Id": acct_id,
            "User-Agent": "codex_cli_rs",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        rl = data.get("rate_limit") or {}
        p = rl.get("primary_window") or {}
        s = rl.get("secondary_window") or {}
        return {
            "plan": data.get("plan_type"),
            "allowed": bool(rl.get("allowed", True)),
            "limit_reached": bool(rl.get("limit_reached", False)),
            "used_5h": p.get("used_percent"),
            "reset_5h_s": p.get("reset_after_seconds"),
            "used_7d": s.get("used_percent"),
            "reset_7d_s": s.get("reset_after_seconds"),
        }
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}"}
    except Exception as e:
        return {"error": str(e)}


def fmt_duration(sec):
    if sec is None:
        return "?"
    sec = max(0, int(sec))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{mins:02d}m"
    return f"{mins}m"


def status(with_quota=False):
    cur = active_name()
    ns = names()
    for n in ns:
        au = read_json(store_dir() / n / "auth.json") or {}
        _, label = identity(au)
        mark = "*" if n == cur else " "
        extra = ""
        if cooling(n):
            left = cooldown_seconds() - (time.time() - read_state()[n]["limited_at"])
            extra += f"  LIMITED (~{int(max(0, left) // 60)}m cooldown)"
        if with_quota:
            q = fetch_usage(n)
            if "error" in q:
                extra += f"  quota=ERR({q['error']})"
            else:
                state_tag = "OK" if (q["allowed"] and not q["limit_reached"]) else "LIMITED"
                u5 = "?" if q["used_5h"] is None else f"{q['used_5h']}%"
                u7 = "?" if q["used_7d"] is None else f"{q['used_7d']}%"
                extra += f"  [{state_tag} 5h:{u5}({fmt_duration(q['reset_5h_s'])}) 7d:{u7}({fmt_duration(q['reset_7d_s'])})]"
        print(f"{mark} {n:12} {(label or '?'):34} refreshed {au.get('last_refresh', '?')}{extra}")
    if not ns:
        print("(no saved accounts)")
    if cur is None and auth_path().exists():
        _, label = identity(read_json(auth_path()))
        print(f"! current login ({label or '?'}) is not saved - run: codex-acct save <name>")


def pick_best():
    """Return the saved account name with the most live quota headroom."""
    ns = names()
    if not ns:
        die("no saved accounts")
    cur = active_name()
    scored = []
    for n in ns:
        q = fetch_usage(n)
        if "error" in q:
            scored.append((2, 100, 100, 0 if n == cur else 1, n, q))
            continue
        avail = 0 if (q["allowed"] and not q["limit_reached"]) else 1
        u5 = q["used_5h"] if q["used_5h"] is not None else 50
        u7 = q["used_7d"] if q["used_7d"] is not None else 50
        worst = max(u5, u7)
        if avail == 0:
            clear_limited(n)
        scored.append((avail, worst, u5 + u7, 0 if n == cur else 1, n, q))
    scored.sort(key=lambda x: x[:4])
    best = scored[0]
    return best[4], best[5], best[0]


def cmd_best(force=False):
    name, q, tier = pick_best()
    if tier == 1:
        die("every saved account reports limit_reached via live quota", 4)
    if name == active_name():
        _, label = identity(read_json(auth_path()))
        print(f"already on best account: {name} ({label or '?'})")
        return 0
    use(name, force=force)
    return 0


def run(args):
    if not args:
        die("usage: codex-acct run <codex args...>")
    tried = set()
    while True:
        cur = active_name()
        tried.add(cur)
        proc = subprocess.Popen(
            codex_cmd() + args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        buf = []
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            buf.append(line)
        rc = proc.wait()
        if cur:
            sync_active()
        text = "".join(buf)
        if rc != 0 and REVOKED_RE.search(text):
            print(
                f"\n[codex-acct] login for '{cur}' was revoked. Re-run: codex-acct login {cur}",
                file=sys.stderr,
            )
            return 76
        if rc != 0 and LIMIT_RE.search(text):
            if cur:
                mark_limited(cur)
            nxt = pick_next() if len(names()) >= 2 else None
            if nxt and nxt not in tried:
                print(f"\n[codex-acct] '{cur}' hit its limit -> switching to '{nxt}' and retrying", file=sys.stderr)
                use(nxt, force=True)
                continue
            print("\n[codex-acct] usage limit hit and no other account is available", file=sys.stderr)
            return 75
        return rc


def login(name, extra_args=None):
    valid_name(name)
    extras = list(extra_args or [])
    activate = "--use" in extras
    extras = [a for a in extras if a != "--use"]
    # CRITICAL: `codex login` runs clear_existing_auth_before_login() -> logout_with_revoke(),
    # which POSTs /oauth/revoke for any existing credentials in CODEX_HOME!
    # Always run login inside a fresh empty CODEX_HOME under ~/.codex-accounts (not /tmp)
    # with cli_auth_credentials_store="file" so existing logins are never revoked.
    base = ensure_store()
    tmpdir = Path(tempfile.mkdtemp(prefix=".tmp-login-", dir=str(base)))
    try:
        env = os.environ.copy()
        env["CODEX_HOME"] = str(tmpdir)
        cmd = codex_cmd() + ["-c", 'cli_auth_credentials_store="file"', "login"] + extras
        rc = subprocess.run(cmd, env=env).returncode
        tmp_auth = tmpdir / "auth.json"
        if rc == 0 and tmp_auth.exists():
            save(name, src=tmp_auth)
            if activate or not auth_path().exists():
                use(name, force=True)
        elif rc == 0:
            die("login succeeded but no auth.json was written in isolated CODEX_HOME")
        return rc
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def remove(name):
    valid_name(name)
    d = store_dir() / name
    if not d.exists():
        die(f"no such account '{name}'")
    shutil.rmtree(d)
    clear_limited(name)
    print(f"removed snapshot '{name}' (remote session untouched; live ~/.codex/auth.json untouched)")


def rename(old, new):
    valid_name(old)
    valid_name(new)
    src = store_dir() / old
    dst = store_dir() / new
    if not src.exists():
        die(f"no such account '{old}'")
    if dst.exists():
        die(f"account '{new}' already exists")
    src.rename(dst)
    s = read_state()
    if old in s:
        s[new] = s.pop(old)
        write_state(s)
    print(f"renamed '{old}' -> '{new}'")


def doctor():
    ok = True
    print(f"platform:   {sys.platform} (Python {sys.version.split()[0]})")
    print(f"CODEX_HOME: {codex_home()}")
    print(f"store:      {store_dir()}")
    try:
        print("codex:     ", " ".join(codex_cmd()))
    except SystemExit:
        ok = False
    ap = auth_path()
    if ap.exists():
        acct_id, label = identity(read_json(ap))
        print(f"auth.json:  present -> {label or '?'} (id {str(acct_id or '?')[:8]})")
    else:
        ok = False
        print(
            "auth.json:  MISSING. Either not logged in, or credentials live in the OS keyring (macOS default).\n"
            f'  Fix: add  cli_auth_credentials_store = "file"  to {codex_home() / "config.toml"}, '
            "then run `codex-acct login <name> --use`."
        )
    cfg = codex_home() / "config.toml"
    txt = cfg.read_text(encoding="utf-8", errors="ignore") if cfg.exists() else ""
    if not re.search(r'cli_auth_credentials_store\s*=\s*"file"', txt):
        sev = "WARNING (macOS defaults to Keychain!)" if sys.platform == "darwin" else "note"
        print(f'{sev}: {cfg} does not set cli_auth_credentials_store = "file"')
        if sys.platform == "darwin":
            ok = False
    print("codex live:", "YES (close before swapping)" if codex_running() else "no")
    print("saved:     ", ", ".join(names()) or "(none)")
    return 0 if ok else 1


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd in ("list", "status"):
        status(with_quota=("-q" in rest or "--quota" in rest))
    elif cmd == "quota":
        status(with_quota=True)
    elif cmd == "save" and rest:
        save(rest[0])
    elif cmd == "use" and rest:
        use(rest[0], force="--force" in rest)
    elif cmd == "next":
        nxt = pick_next(skip_cooling="--any" not in rest)
        if not nxt:
            die("all other accounts are cooling down from a limit (use `next --any` to override)", 4)
        use(nxt, force="--force" in rest)
    elif cmd == "best":
        return cmd_best(force="--force" in rest)
    elif cmd == "run":
        return run(rest)
    elif cmd == "login" and rest:
        return login(rest[0], rest[1:])
    elif cmd == "remove" and rest:
        remove(rest[0])
    elif cmd == "rename" and len(rest) >= 2:
        rename(rest[0], rest[1])
    elif cmd == "doctor":
        return doctor()
    else:
        die("unknown command or missing argument; try --help")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

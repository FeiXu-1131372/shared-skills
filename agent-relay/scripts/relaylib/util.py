"""Paths, small helpers, child processes. Imported by everything, so it imports nothing heavy."""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

KINDS = ("claude", "codex", "opencode", "droid", "agy")
WIN = os.name == "nt"
MAC = sys.platform == "darwin"
USER = Path.home()
HOME = Path(os.environ.get("AGENT_RELAY_HOME") or USER / ".agent-relay").expanduser()
LOG, MSGS = HOME / "log.md", HOME / "messages"
RELAY = Path(__file__).resolve().parent.parent / "relay.py"  # the entry script other agents are told to run
PY = sys.executable or ("python" if WIN else "python3")
NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,60}")
SECRET = re.compile(r"\b(sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}"
                    r"|AIza[0-9A-Za-z_-]{30,}|xox[abpr]-[A-Za-z0-9-]{10,})")
ARGV_MAX = 24000  # longer messages go by file or stdin: Windows caps a command line at 32,767 characters

# The variable each harness sets for the tools it runs, naming the session they run in.
SESSION_VAR = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID", "opencode": "OPENCODE_SESSION_ID",
               "droid": "FACTORY_SESSION_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID"}
# A child must not inherit its parent's session identity (it would think it is the parent), nor its tokens.
SCRUB_EXACT = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT", "AGENT", "OPENCODE", "OPENCODE_TERMINAL",
               "DROID_PROTECTED_PID", "FACTORY_DISABLE_SETTINGS_PERSISTENCE", "CODEX_CI", "CODEX_PERMISSION_PROFILE",
               "CODEX_TOOL_CALL_ID", "CODEX_SESSION_ID", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"}
SCRUB_PREFIX = ("CLAUDE_CODE_SESSION", "CLAUDE_CODE_CHILD", "CLAUDE_CODE_MESSAGING", "CLAUDE_CODE_ENTRYPOINT",
                "CLAUDE_CODE_EXECPATH", "ANTIGRAVITY_", "OPENCODE_SESSION", "FACTORY_SESSION")
NO_WINDOW = 0x08000000 if WIN else 0  # CREATE_NO_WINDOW: a child of a hidden worker must not pop a console


def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def stamp():
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]


def mask(text):
    return SECRET.sub("***", text or "")


def short(text, n=160):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


class RelayError(Exception):
    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


def die(msg, code=1):
    raise RelayError(msg, code)


def name_ok(name, what):
    if not NAME_RE.fullmatch(name or ""):
        die(f"{what} must be 1 to 60 letters, digits, dots, dashes or underscores: {name!r}")
    return name


def safe(text):
    """A string usable in a file name."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(text))[:120]


def write_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def log(way, sender, target, where, text, reply=None, extra=""):
    """One line per message in log.md, full texts (secrets masked) in messages/."""
    try:
        MSGS.mkdir(parents=True, exist_ok=True)
        st = stamp()
        (MSGS / f"{st}-{safe(target)}-{way}.txt").write_text(mask(text), encoding="utf-8")
        if reply is not None:
            (MSGS / f"{st}-{safe(target)}-reply.txt").write_text(mask(reply), encoding="utf-8")
        line = f"- {now()} {way} {sender} -> {target} ({where}): {short(mask(text))}"
        if reply is not None:
            line += f" | reply: {short(mask(reply))}"
        if extra:
            line += f" | {short(extra, 300)}"
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def child_env(cwd=None):
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in SCRUB_EXACT and not k.upper().startswith(SCRUB_PREFIX) and k not in SESSION_VAR.values()}
    if cwd:
        env["PWD"] = str(cwd)  # OpenCode takes its project folder from PWD, not from the process's working folder
    return env


def run(cmd, cwd, stdin_text=None, timeout_min=None):
    """Run a command to completion: (exit code, stdout, stderr). Never through a shell."""
    try:
        r = subprocess.run(cmd, cwd=str(cwd), input=stdin_text, stdin=None if stdin_text is not None else subprocess.DEVNULL,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", env=child_env(cwd),
                           timeout=timeout_min * 60 if timeout_min else None, creationflags=NO_WINDOW)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, out, f"timed out after {timeout_min} min; the turn may still be running in the harness"
    except FileNotFoundError as e:
        return 127, "", str(e)


def json_lines(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except ValueError:
                continue


def last_json(text):
    found = list(json_lines(text))
    if found:
        return found[-1]
    try:
        return json.loads(text)
    except ValueError:
        return {}


def msg_file(text):
    MSGS.mkdir(parents=True, exist_ok=True)
    f = MSGS / f"{stamp()}-message.md"
    f.write_text(text, encoding="utf-8")
    return f


# ---------- where the harness CLIs are

def find_bin(kind):
    override = os.environ.get(f"AGENT_RELAY_{kind.upper()}_BIN")
    if override:
        return override
    if kind == "codex" and WIN:
        # The npm and pnpm `codex` launchers are .cmd/.ps1 shims; message text through cmd.exe is unsafe, so find
        # the native codex.exe they launch.
        pats = ["AppData/Roaming/npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe",
                "AppData/Roaming/npm/node_modules/@openai/codex/vendor/*/bin/codex.exe",
                "AppData/Local/pnpm/global/*/*/node_modules/.pnpm/@openai+codex@*/node_modules/@openai/codex*/vendor/*/bin/codex.exe",
                "AppData/Local/pnpm/global/*/node_modules/.pnpm/@openai+codex@*/node_modules/@openai/codex*/vendor/*/bin/codex.exe"]
        hits = [p for pat in pats for p in USER.glob(pat)]
        if hits:
            # Codex's sandbox starts codex-resources\codex-windows-sandbox-setup.exe beside its vendor folder; a
            # path past MAX_PATH (260) fails with "os error 3", so prefer a copy whose helper path fits, then the newest.
            def rank(p):
                helper = p.parent.parent / "codex-resources" / "codex-windows-sandbox-setup.exe"
                return (len(str(helper)) < 260, p.stat().st_mtime)
            return str(max(hits, key=rank))
    for n in {"agy": ("agy", "antigravity")}.get(kind, (kind,)):
        found = shutil.which(n)
        if found:
            return found
    cands = {"claude": [USER / ".local/bin/claude.exe", USER / ".local/bin/claude", USER / ".claude/local/claude"],
             "agy": [USER / "AppData/Local/agy/bin/agy.exe", USER / ".local/bin/agy"],
             "droid": [USER / "bin/droid.exe", USER / ".local/bin/droid"],
             "opencode": [USER / "bin/opencode.exe", USER / ".opencode/bin/opencode", USER / ".local/bin/opencode"]}
    for cand in cands.get(kind, []):
        if cand.exists():
            return str(cand)
    return None


def need_bin(kind):
    b = find_bin(kind)
    if not b:
        die(f"{kind} CLI not found on PATH (set AGENT_RELAY_{kind.upper()}_BIN to its path)")
    return b


def shim(path):
    return WIN and str(path).lower().endswith((".cmd", ".bat", ".ps1"))


def relay_cmd(*args):
    """The command line another agent runs to reach the relay, quoted for a POSIX shell or PowerShell alike."""
    def q(s):
        s = str(s)
        return f'"{s}"' if re.search(r'[\s"\'&|<>^;$`()]', s) else s
    py = "python" if WIN else "python3"
    return " ".join([py, "-I", q(RELAY)] + [q(a) for a in args])

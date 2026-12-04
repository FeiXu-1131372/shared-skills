#!/usr/bin/env python3
"""agy-acct: manage and rotate Google Antigravity CLI (agy) accounts.

Cross-platform (macOS, Linux, Windows), Python 3.9+ standard library only.
Snapshots live in ~/.agy-accounts/<name>/auth.json (live secrets: mode 0600, never commit/sync).

Commands:
  status [--quota]       list saved accounts, active (*), email/tier, expiry, cooldown
  quota [--probe]        query live quota for saved accounts (--probe refreshes expired inactive ones when agy is closed)
  save <name>            snapshot current keyring credential under <name>
  login <name> [--use]   back up current keyring, clear it locally, sign in via `agy`, save as <name>
  use <name> [--force]   activate <name> into keyring (syncs outgoing refreshed tokens first)
  next [--any] [--force] rotate to the next available saved account
  best [--group all|gemini|3p] [--probe] [--force]
                         activate the saved account with the most live quota headroom
  run [agy args...]      run agy; in print mode (-p), auto-rotate on quota/rate-limit error and retry
  order [names...]       show, or set, the order accounts are tried in (unnamed ones follow, A-Z)
  model [--default|<name>] [<model> [<effort>]] | model <name> --clear
                         show, set or clear the default/per-account model (skill default: gemini-4-hydrogen-xhigh)
  models                 list available models from `agy models`
  remove <name>          delete a saved snapshot locally (never calls `/logout`)
  rename <old> <new>     rename a saved snapshot
  doctor                 check platform, agy binary, keyring access, active auth, and settings
"""
import argparse
import base64
import ctypes
from datetime import datetime, timezone
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

KEYRING_SERVICE = "gemini"
KEYRING_ACCOUNT = "antigravity"
KEYRING_B64_PREFIX = "go-keyring-base64:"

CLOUDCODE_BASE = "https://daily-cloudcode-pa.googleapis.com/v1internal"

LIMIT_RE = re.compile(
    r"RESOURCE_EXHAUSTED|capacity.?exhausted|quota.?(exceeded|exhausted|limit|reached)"
    r"|usage limit|rate.?limit|\b429\b|too many requests|try again (at|in|later)",
    re.I,
)
REVOKED_RE = re.compile(
    r"authentication expired|please sign in again|invalid_grant"
    r"|token has been expired or revoked|refresh token (was )?revoked|not logged into antigravity",
    re.I,
)
NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_MODEL = "gemini-4-hydrogen-xhigh"
DEFAULT_EFFORT = None

SYSTEM_CA_FILES = (
    "/etc/ssl/cert.pem",
    "/opt/homebrew/etc/ca-certificates/cert.pem",
    "/usr/local/etc/ca-certificates/cert.pem",
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
)


def ssl_context():
    """Return an SSL context, falling back to OS CA bundles when Python lacks one."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    has_file = bool(paths.cafile) and os.path.isfile(paths.cafile)
    has_dir = bool(paths.capath) and os.path.isdir(paths.capath) and any(os.scandir(paths.capath))
    if not (has_file or has_dir):
        for cand in SYSTEM_CA_FILES:
            if os.path.isfile(cand):
                return ssl.create_default_context(cafile=cand)
    return ssl.create_default_context()


def gemini_home():
    return Path(os.environ.get("AGY_GEMINI_HOME") or (Path.home() / ".gemini"))


def legacy_token_path():
    return gemini_home() / "jetski-standalone-oauth-token"


def settings_path():
    return gemini_home() / "antigravity-cli" / "settings.json"


def store_dir():
    return Path(os.environ.get("AGY_ACCOUNTS_HOME") or (Path.home() / ".agy-accounts"))


def state_path():
    return store_dir() / "state.json"


def prefs_path():
    return store_dir() / "prefs.json"


def cooldown_seconds():
    return int(os.environ.get("AGY_ACCT_COOLDOWN_H", "5")) * 3600


def die(msg, code=1):
    print(f"agy-acct: {msg}", file=sys.stderr)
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


def atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    private(tmp)
    os.replace(tmp, path)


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


def decode_keyring_secret(raw):
    """Decode a go-keyring secret string into a parsed JSON dict (or None).

    Accepts both forms on every platform: the macOS `go-keyring-base64:` prefix and plain JSON, so
    entries written by older agy-acct versions (which prefixed on every platform) still read correctly.
    """
    if not raw:
        return None
    s = raw.strip()
    if s.startswith(KEYRING_B64_PREFIX):
        b64 = s[len(KEYRING_B64_PREFIX):]
        try:
            s = base64.b64decode(b64).decode("utf-8")
        except Exception:
            return None
    try:
        data = json.loads(s)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def encode_keyring_secret(data, platform=None):
    """Encode an auth dict the way zalando/go-keyring stores it on this platform.

    go-keyring adds the `go-keyring-base64:` prefix only on macOS (keyring_darwin.go). On Windows
    (wincred) and Linux (Secret Service) it stores the string as-is and reads it back without decoding,
    so a prefixed value there makes `agy` fail with "authentication failed or timed out".
    """
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    if (platform or sys.platform) == "darwin":
        return KEYRING_B64_PREFIX + base64.b64encode(text.encode("utf-8")).decode("ascii")
    return text


# ---------------------------------------------------------------------------
# Cross-platform OS keyring access (service="gemini", account="antigravity")
# ---------------------------------------------------------------------------

def _win_target():
    return f"{KEYRING_SERVICE}:{KEYRING_ACCOUNT}"


def _win_cred_read():
    advapi = ctypes.windll.advapi32
    kernel = ctypes.windll.kernel32

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", ctypes.c_uint32),
            ("Type", ctypes.c_uint32),
            ("TargetName", ctypes.c_wchar_p),
            ("Comment", ctypes.c_wchar_p),
            ("LastWritten", ctypes.c_uint64),
            ("CredentialBlobSize", ctypes.c_uint32),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", ctypes.c_uint32),
            ("AttributeCount", ctypes.c_uint32),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", ctypes.c_wchar_p),
            ("UserName", ctypes.c_wchar_p),
        ]

    pcred = ctypes.POINTER(CREDENTIALW)()
    ok = advapi.CredReadW(_win_target(), 1, 0, ctypes.byref(pcred))
    if not ok:
        return None
    try:
        cred = pcred.contents
        size = cred.CredentialBlobSize
        if not size:
            return None
        raw = bytes(cred.CredentialBlob[:size])
        for enc in ("utf-8", "utf-16-le"):
            try:
                text = raw.decode(enc).rstrip("\x00")
                if text.startswith(KEYRING_B64_PREFIX) or text.lstrip().startswith("{"):
                    return text
            except Exception:
                continue
        return raw.decode("utf-8", errors="ignore")
    finally:
        advapi.CredFree(pcred)


def _win_cred_write(secret_text):
    advapi = ctypes.windll.advapi32

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", ctypes.c_uint32),
            ("Type", ctypes.c_uint32),
            ("TargetName", ctypes.c_wchar_p),
            ("Comment", ctypes.c_wchar_p),
            ("LastWritten", ctypes.c_uint64),
            ("CredentialBlobSize", ctypes.c_uint32),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", ctypes.c_uint32),
            ("AttributeCount", ctypes.c_uint32),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", ctypes.c_wchar_p),
            ("UserName", ctypes.c_wchar_p),
        ]

    blob = secret_text.encode("utf-8")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = CREDENTIALW()
    cred.Type = 1  # CRED_TYPE_GENERIC
    cred.TargetName = _win_target()
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = buf
    cred.Persist = 2  # CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = KEYRING_ACCOUNT
    if not advapi.CredWriteW(ctypes.byref(cred), 0):
        raise RuntimeError("CredWriteW failed")


def _win_cred_delete():
    advapi = ctypes.windll.advapi32
    advapi.CredDeleteW(_win_target(), 1, 0)


def read_live_raw():
    """Read raw secret string from the OS keyring, or None if absent."""
    if sys.platform == "darwin":
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYRING_SERVICE, "-a", KEYRING_ACCOUNT, "-w"],
            capture_output=True, text=True, check=False,
        )
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    if os.name == "nt":
        return _win_cred_read()
    # Linux Secret Service
    if not shutil.which("secret-tool"):
        die("secret-tool not found on PATH (install libsecret-tools)")
    r = subprocess.run(
        ["secret-tool", "lookup", "service", KEYRING_SERVICE, "username", KEYRING_ACCOUNT],
        capture_output=True, text=True, check=False,
    )
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def write_live_raw(secret_text):
    """Write raw secret string to the OS keyring without exposing it in process argv."""
    if sys.platform == "darwin":
        # Pass via `security -i` stdin so tokens never appear in `ps` output.
        escaped = secret_text.replace("\\", "\\\\").replace('"', '\\"')
        cmd_line = (
            f'add-generic-password -U -A -s "{KEYRING_SERVICE}" -a "{KEYRING_ACCOUNT}" -w "{escaped}"\n'
        )
        r = subprocess.run(
            ["security", "-i"],
            input=cmd_line, capture_output=True, text=True, check=False,
        )
        if r.returncode != 0:
            die(f"failed to write macOS Keychain entry: {r.stderr.strip() or r.stdout.strip()}")
        return
    if os.name == "nt":
        _win_cred_write(secret_text)
        return
    if not shutil.which("secret-tool"):
        die("secret-tool not found on PATH (install libsecret-tools)")
    r = subprocess.run(
        ["secret-tool", "store", "--label=antigravity", "service", KEYRING_SERVICE, "username", KEYRING_ACCOUNT],
        input=secret_text, capture_output=True, text=True, check=False,
    )
    if r.returncode != 0:
        die(f"failed to write keyring entry via secret-tool: {r.stderr.strip()}")


def delete_live_raw():
    """Delete ONLY the local OS keyring entry (never calls remote logout/revoke)."""
    if sys.platform == "darwin":
        subprocess.run(
            ["security", "delete-generic-password", "-s", KEYRING_SERVICE, "-a", KEYRING_ACCOUNT],
            capture_output=True, text=True, check=False,
        )
        return
    if os.name == "nt":
        _win_cred_delete()
        return
    if shutil.which("secret-tool"):
        subprocess.run(
            ["secret-tool", "clear", "service", KEYRING_SERVICE, "username", KEYRING_ACCOUNT],
            capture_output=True, text=True, check=False,
        )


def read_live_auth():
    return decode_keyring_secret(read_live_raw())


def write_live_auth(auth_dict):
    write_live_raw(encode_keyring_secret(auth_dict))


def keyring_available():
    if sys.platform == "darwin":
        return bool(shutil.which("security"))
    if os.name == "nt":
        return hasattr(ctypes, "windll")
    return bool(shutil.which("secret-tool"))


# ---------------------------------------------------------------------------
# Identity & snapshot helpers
# ---------------------------------------------------------------------------

def _jwt_claims(tok):
    if not tok or tok.count(".") < 2:
        return {}
    try:
        seg = tok.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        data = json.loads(base64.urlsafe_b64decode(seg))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def identity(auth):
    """Return (account_key, email, auth_method, display_label) from an auth dict."""
    if not isinstance(auth, dict):
        return (None, None, None, None)
    tok = auth.get("token")
    if not isinstance(tok, dict) or not (tok.get("access_token") or tok.get("refresh_token")):
        return (None, None, None, None)
    claims = _jwt_claims(auth.get("id_token") or "")
    email = auth.get("id_token_email") or claims.get("email")
    sub = claims.get("sub")
    method = auth.get("auth_method") or ""
    qproj = auth.get("quota_project") or auth.get("quotaProject") or ""
    ident_core = sub or (email.lower() if isinstance(email, str) else None)
    if ident_core:
        acct_key = f"{ident_core}|{method}|{qproj}"
    elif tok.get("refresh_token"):
        acct_key = f"rt:{tok['refresh_token'][:24]}"
    else:
        acct_key = None
    parts = []
    if email:
        parts.append(email)
    if method:
        parts.append(f"[{method}]")
    if qproj:
        parts.append(f"({qproj})")
    label = " ".join(parts) if parts else None
    return (acct_key, email, method, label)


def parse_iso_ts(ts_str):
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        s = ts_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        # Trim sub-second precision > 6 digits (e.g., Go RFC3339Nano) for Python < 3.11
        m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(.*)$", s)
        if m:
            frac = (m.group(2) + "000000")[:6]
            s = f"{m.group(1)}.{frac}{m.group(3)}"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def token_seconds_left(auth):
    if not isinstance(auth, dict):
        return None
    exp = parse_iso_ts((auth.get("token") or {}).get("expiry"))
    if exp is None:
        return None
    return exp - time.time()


def names():
    d = store_dir()
    if not d.exists():
        return []
    return sorted(
        p.name for p in d.iterdir()
        if p.is_dir() and not p.name.startswith(".") and (p / "auth.json").exists()
    )


def read_prefs():
    data = read_json(prefs_path(), {})
    return data if isinstance(data, dict) else {}


def write_prefs(data):
    ensure_store()
    atomic_write_json(prefs_path(), data)


def ordered_names():
    ns = names()
    first = [n for n in (read_prefs().get("order") or []) if n in ns]
    return first + [n for n in ns if n not in first]


def default_model():
    p = read_prefs()
    m = p.get("default") or {}
    return m.get("model") or DEFAULT_MODEL, m.get("effort") or DEFAULT_EFFORT


def account_model(name):
    m = (read_prefs().get("models") or {}).get(name) or {}
    return m.get("model"), m.get("effort")


def effective_model(name):
    model, effort = account_model(name) if name else (None, None)
    if model or effort:
        return model, effort
    return default_model()


def read_meta(name):
    return read_json(store_dir() / name / "meta.json", {}) or {}


def write_meta(name, meta):
    atomic_write_json(store_dir() / name / "meta.json", meta)


def read_cached_quota(name):
    return read_json(store_dir() / name / "quota.json")


def write_cached_quota(name, q):
    atomic_write_json(store_dir() / name / "quota.json", q)


def active_name():
    live = read_live_auth()
    cur_key, cur_email, cur_method, _ = identity(live)
    if not cur_key and not live:
        return None
    live_rt = ((live or {}).get("token") or {}).get("refresh_token")
    for n in names():
        snap = read_json(store_dir() / n / "auth.json")
        s_key, s_email, s_method, _ = identity(snap)
        if cur_key and s_key == cur_key:
            return n
        if cur_email and s_email and cur_email.lower() == s_email.lower() and (cur_method or "") == (s_method or ""):
            return n
        if live_rt and ((snap or {}).get("token") or {}).get("refresh_token") == live_rt:
            return n
    return None


def agy_running():
    """Return True if another agy CLI / Antigravity app / language server process is running."""
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, check=False,
            ).stdout
            for line in out.splitlines():
                low = line.strip().lower()
                if any(low.startswith(p) for p in ('"agy.exe"', '"antigravity.exe"', '"language_server')):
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
            if base in ("agy", "antigravity") or base.startswith("language_server_"):
                return True
        return False
    except Exception:
        return False


def agy_cmd():
    if os.name == "nt":
        p = shutil.which("agy.cmd") or shutil.which("agy.exe") or shutil.which("agy")
    else:
        p = shutil.which("agy") or (
            str(Path.home() / ".local/bin/agy") if (Path.home() / ".local/bin/agy").exists() else None
        )
    if not p:
        die("agy binary not found on PATH")
    if p.lower().endswith(".ps1"):
        return ["powershell", "-NoProfile", "-File", p]
    return [p]


def read_state():
    data = read_json(state_path(), {})
    return data if isinstance(data, dict) else {}


def write_state(data):
    ensure_store()
    atomic_write_json(state_path(), data)


def mark_limited(name, reset_at=None):
    s = read_state()
    entry = {"limited_at": int(time.time())}
    if reset_at:
        entry["reset_at"] = int(reset_at)
    s[name] = entry
    write_state(s)


def clear_limited(name):
    s = read_state()
    if name in s:
        del s[name]
        write_state(s)


def cooling_left(name):
    info = read_state().get(name) or {}
    t = info.get("limited_at")
    if not t:
        return 0
    now = time.time()
    reset_at = info.get("reset_at")
    if reset_at:
        return max(0, reset_at - now)
    return max(0, cooldown_seconds() - (now - t))


def cooling(name):
    return cooling_left(name) > 0


# ---------------------------------------------------------------------------
# Save / Sync / Use / Rotation
# ---------------------------------------------------------------------------

def save(name, quiet=False, src_auth=None):
    valid_name(name)
    au = src_auth if src_auth is not None else read_live_auth()
    if not au:
        die("no active Antigravity credential found in OS keyring - sign in via `agy` first")
    acct_key, email, method, label = identity(au)
    if not acct_key:
        die("keyring entry has no OAuth tokens")
    for other in names():
        if other != name:
            o_key = identity(read_json(store_dir() / other / "auth.json"))[0]
            if o_key == acct_key:
                print(
                    f"WARNING: '{other}' already holds this exact account ({label}) - no extra quota",
                    file=sys.stderr,
                )
    dest_dir = ensure_store() / name
    dest_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(dest_dir / "auth.json", au)
    if not quiet:
        print(f"saved login as '{name}' ({label or acct_key[:12]})")


def sync_active():
    """Write live keyring auth back to the active account snapshot so refreshed tokens are kept."""
    cur = active_name()
    if cur:
        live = read_live_auth()
        if live:
            save(cur, quiet=True, src_auth=live)
    return cur


def use(name, force=False):
    valid_name(name)
    src = store_dir() / name / "auth.json"
    if not src.exists():
        die(f"no such account '{name}'. saved: {', '.join(names()) or '(none)'}")
    if agy_running() and not force:
        die("an agy/Antigravity process is running; close it or pass --force", 3)
    cur = active_name()
    if cur and cur != name:
        sync_active()
    au = read_json(src)
    if not au:
        die(f"corrupt auth.json for '{name}'")
    write_live_auth(au)
    _, _, _, label = identity(au)
    meta = read_meta(name)
    tier = meta.get("tier_name") or meta.get("tier_id")
    tier_s = f" [{tier}]" if tier else ""
    print(f"active: {name} ({label or '?'}{tier_s})")


def pick_next(skip_cooling=True, tried=()):
    ns = ordered_names()
    cur = active_name()
    if len(ns) < 2:
        die("need at least 2 saved accounts to rotate")
    idx = ns.index(cur) if cur in ns else -1
    for step in range(1, len(ns) + 1):
        cand = ns[(idx + step) % len(ns)]
        if cand != cur and cand not in tried and not (skip_cooling and cooling(cand)):
            return cand
    return None


# ---------------------------------------------------------------------------
# Quota fetching (agy usage --json + direct CloudCode API)
# ---------------------------------------------------------------------------

def _parse_agy_usage_json(raw_stdout):
    data = json.loads(raw_stdout)
    if data.get("status") != "SUCCESS":
        return {"error": data.get("error") or data.get("status") or "usage command failed"}
    cmd_data = ((data.get("command") or {}).get("data")) or {}
    buckets = {}
    for g in cmd_data.get("groups") or []:
        for b in g.get("buckets") or []:
            bid = b.get("id")
            if not bid:
                continue
            rem = b.get("remaining_fraction")
            reset_iso = b.get("reset_time")
            reset_ts = parse_iso_ts(reset_iso)
            reset_s = max(0, int(reset_ts - time.time())) if reset_ts and reset_ts > 0 else None
            buckets[bid] = {
                "remaining_fraction": rem,
                "reset_time": reset_iso,
                "reset_in_s": reset_s,
                "window": b.get("window"),
            }
    return {"source": "agy_usage", "fetched_at": int(time.time()), "buckets": buckets}


def _call_agy_usage(timeout=30):
    try:
        r = subprocess.run(
            agy_cmd() + ["usage", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except Exception as e:
        return {"error": str(e)}
    txt = (r.stdout or "").strip()
    if not txt:
        return {"error": (r.stderr or "").strip() or f"exit {r.returncode}"}
    try:
        return _parse_agy_usage_json(txt)
    except Exception as e:
        return {"error": f"invalid usage JSON: {e}"}


def _cloudcode_post(endpoint, access_token, payload=None, timeout=12):
    req = urllib.request.Request(
        f"{CLOUDCODE_BASE}:{endpoint}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": "antigravity",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_direct_http(name, timeout=12):
    """Query CloudCode endpoints directly using snapshot's access_token (if unexpired)."""
    au = read_json(store_dir() / name / "auth.json")
    access = ((au or {}).get("token") or {}).get("access_token")
    if not access:
        return {"error": "missing access_token"}
    left = token_seconds_left(au)
    if left is not None and left <= 60:
        return {"error": "access_token expired"}

    buckets = {}
    meta = read_meta(name)
    project = meta.get("project")
    try:
        ca = _cloudcode_post("loadCodeAssist", access, {}, timeout=timeout)
        paid = ca.get("paidTier") or {}
        cur = ca.get("currentTier") or {}
        tier_id = paid.get("id") or cur.get("id")
        tier_name = paid.get("name") or cur.get("name")
        project = ca.get("cloudaicompanionProject") or project
        if tier_id or tier_name or project:
            meta.update({k: v for k, v in (("tier_id", tier_id), ("tier_name", tier_name), ("project", project)) if v})
            write_meta(name, meta)
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}"}
    except Exception as e:
        return {"error": str(e)}

    try:
        qs = _cloudcode_post("retrieveUserQuotaSummary", access, {}, timeout=timeout)
        for g in qs.get("groups") or []:
            for b in g.get("buckets") or []:
                bid = b.get("bucketId")
                if not bid:
                    continue
                reset_iso = b.get("resetTime")
                reset_ts = parse_iso_ts(reset_iso)
                reset_s = max(0, int(reset_ts - time.time())) if reset_ts and reset_ts > 0 else None
                buckets[bid] = {
                    "remaining_fraction": b.get("remainingFraction"),
                    "reset_time": reset_iso,
                    "reset_in_s": reset_s,
                    "window": b.get("window"),
                }
    except Exception:
        pass

    try:
        fm = _cloudcode_post(
            "fetchAvailableModels",
            access,
            {"project": project} if project else {},
            timeout=timeout,
        )
        for mid, info in (fm.get("models") or {}).items():
            if not mid.startswith("gemini-"):
                continue
            qi = info.get("quotaInfo") or {}
            if "remainingFraction" in qi:
                reset_iso = qi.get("resetTime")
                reset_ts = parse_iso_ts(reset_iso)
                reset_s = max(0, int(reset_ts - time.time())) if reset_ts and reset_ts > 0 else None
                buckets["gemini-5h"] = {
                    "remaining_fraction": qi.get("remainingFraction"),
                    "reset_time": reset_iso,
                    "reset_in_s": reset_s,
                    "window": "5h",
                }
                break
    except Exception:
        pass

    if not buckets:
        return {"error": "empty quota response"}
    return {"source": "direct_http", "fetched_at": int(time.time()), "buckets": buckets, "partial": True}


def _probe_via_agy_usage(name, timeout=30):
    """Temporarily activate `name` to refresh its token & pull full 4-bucket quota via `agy usage --json`.

    Caller MUST ensure `agy_running()` is False (or `--force` was explicitly requested).
    Always restores the original keyring credential in `finally`.
    """
    orig_raw = read_live_raw()
    snap = read_json(store_dir() / name / "auth.json")
    if not snap:
        return {"error": "corrupt snapshot"}
    try:
        write_live_auth(snap)
        res = _call_agy_usage(timeout=timeout)
        refreshed = read_live_auth()
        if refreshed:
            save(name, quiet=True, src_auth=refreshed)
        # Also populate tier metadata if we now have a fresh token
        access = ((refreshed or snap).get("token") or {}).get("access_token")
        if access and "error" not in res:
            try:
                ca = _cloudcode_post("loadCodeAssist", access, {}, timeout=10)
                paid = ca.get("paidTier") or {}
                cur = ca.get("currentTier") or {}
                meta = read_meta(name)
                for k, v in (
                    ("tier_id", paid.get("id") or cur.get("id")),
                    ("tier_name", paid.get("name") or cur.get("name")),
                    ("project", ca.get("cloudaicompanionProject")),
                ):
                    if v:
                        meta[k] = v
                if meta:
                    write_meta(name, meta)
            except Exception:
                pass
        return res
    finally:
        if orig_raw is not None:
            write_live_raw(orig_raw)
        else:
            delete_live_raw()


def fetch_usage(name, probe=False, force=False):
    """Fetch quota for saved account `name`.

    - Active account: queries `agy usage --json` (exact 4 buckets, auto-refreshes token) and syncs snapshot.
    - Inactive account with unexpired access_token (unless probe=True): queries CloudCode API directly.
    - Inactive account with expired access_token (or probe=True):
      If `not agy_running()` (or `force`), temporarily probes via `agy usage --json` and restores keyring.
      Otherwise returns cached `quota.json` (if present) or an error note.
    """
    cur = active_name()
    if name == cur:
        res = _call_agy_usage()
        if "error" not in res:
            sync_active()
            # Also update tier info if missing
            live = read_live_auth()
            access = ((live or {}).get("token") or {}).get("access_token")
            if access and not read_meta(name).get("tier_id"):
                try:
                    ca = _cloudcode_post("loadCodeAssist", access, {}, timeout=8)
                    paid = ca.get("paidTier") or {}
                    cur_t = ca.get("currentTier") or {}
                    meta = read_meta(name)
                    for k, v in (
                        ("tier_id", paid.get("id") or cur_t.get("id")),
                        ("tier_name", paid.get("name") or cur_t.get("name")),
                        ("project", ca.get("cloudaicompanionProject")),
                    ):
                        if v:
                            meta[k] = v
                    if meta:
                        write_meta(name, meta)
                except Exception:
                    pass
            write_cached_quota(name, res)
            return res
        # Fall back to direct HTTP if `agy usage` failed
    au = read_json(store_dir() / name / "auth.json")
    left = token_seconds_left(au)
    token_fresh = left is None or left > 60

    if token_fresh and not probe:
        res = _fetch_direct_http(name)
        if "error" not in res:
            # Merge any previously cached gemini-weekly if direct HTTP didn't return it
            cached = read_cached_quota(name) or {}
            cb = (cached.get("buckets") or {}).get("gemini-weekly")
            if cb and "gemini-weekly" not in res["buckets"]:
                res["buckets"]["gemini-weekly"] = dict(cb, stale=True)
            write_cached_quota(name, res)
            return res

    if (probe or not token_fresh) and (not agy_running() or force):
        res = _probe_via_agy_usage(name)
        if "error" not in res:
            write_cached_quota(name, res)
        return res

    cached = read_cached_quota(name)
    if cached and cached.get("buckets"):
        out = dict(cached)
        out["cached"] = True
        return out
    return {"error": "token expired (close agy or run `quota --probe --force`)" if not token_fresh else "quota unavailable"}


# ---------------------------------------------------------------------------
# Display & Best-account scoring
# ---------------------------------------------------------------------------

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


def _fmt_bucket(b):
    if not b:
        return "?"
    rem = b.get("remaining_fraction")
    pct = "?" if rem is None else f"{int(round(rem * 100))}%"
    rs = b.get("reset_in_s")
    if rs is not None and rs > 0 and (rem is None or rem < 0.999):
        pct += f"({fmt_duration(rs)})"
    if b.get("stale"):
        pct += "~"
    return pct


def _fmt_quota_summary(q):
    if "error" in q:
        return f"quota=ERR({q['error']})"
    bs = q.get("buckets") or {}
    gem = f"Gem[5h:{_fmt_bucket(bs.get('gemini-5h'))} 7d:{_fmt_bucket(bs.get('gemini-weekly'))}]"
    tp = f"3P[5h:{_fmt_bucket(bs.get('3p-5h'))} 7d:{_fmt_bucket(bs.get('3p-weekly'))}]"
    tag = ""
    if q.get("cached") and q.get("fetched_at"):
        tag = f" (cached {fmt_duration(time.time() - q['fetched_at'])} ago)"
    elif q.get("partial") and "gemini-weekly" not in bs:
        tag = " (partial; --probe for Gem 7d)"
    return f"{gem} {tp}{tag}"


def status(with_quota=False, probe=False, force=False):
    cur = active_name()
    ns = ordered_names()
    for i, n in enumerate(ns, 1):
        au = read_json(store_dir() / n / "auth.json") or {}
        _, _, _, label = identity(au)
        meta = read_meta(n)
        tier = meta.get("tier_name") or meta.get("tier_id")
        tier_s = f" [{tier}]" if tier else ""
        mark = "*" if n == cur else " "
        left = token_seconds_left(au)
        if left is None:
            exp_s = "exp ?"
        elif left <= 0:
            exp_s = f"expired {fmt_duration(-left)} ago"
        else:
            exp_s = f"valid {fmt_duration(left)}"
        extra = ""
        model, effort = account_model(n)
        if model or effort:
            extra += f"  model={model or '(default)'}" + (f"/{effort}" if effort else "")
        c_left = cooling_left(n)
        if c_left > 0:
            extra += f"  LIMITED (~{fmt_duration(c_left)} cooldown)"
        if with_quota:
            q = fetch_usage(n, probe=probe, force=force)
            extra += "  " + _fmt_quota_summary(q)
        print(f"{mark} {i}. {n:12} {((label or '?') + tier_s):38} {exp_s:18}{extra}")
    if not ns:
        print("(no saved accounts)")
    if cur is None:
        live = read_live_auth()
        if live:
            _, _, _, label = identity(live)
            print(f"! current keyring login ({label or '?'}) is not saved - run: agy-acct save <name>")


def _bucket_keys_for_group(group):
    if group == "gemini":
        return ("gemini-5h", "gemini-weekly")
    if group in ("3p", "claude", "gpt"):
        return ("3p-5h", "3p-weekly")
    return ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")


def pick_best(group="all", probe=False, force=False):
    ns = ordered_names()
    if not ns:
        die("no saved accounts")
    cur = active_name()
    rank = {n: i for i, n in enumerate(ns)}
    keys = _bucket_keys_for_group(group)
    scored = []
    for n in ns:
        q = fetch_usage(n, probe=probe, force=force)
        if "error" in q:
            scored.append((2, 0.0, 0.0, 0 if n == cur else 1, rank[n], n, q))
            continue
        bs = q.get("buckets") or {}
        vals = [
            float(bs[k]["remaining_fraction"])
            for k in keys
            if k in bs and bs[k].get("remaining_fraction") is not None
        ]
        if not vals:
            scored.append((2, 0.0, 0.0, 0 if n == cur else 1, rank[n], n, q))
            continue
        min_rem = min(vals)
        avg_rem = sum(vals) / len(vals)
        avail = 0 if min_rem > 0.01 else 1
        if avail == 0:
            clear_limited(n)
        # Higher headroom is better -> sort descending on min_rem, avg_rem
        scored.append((avail, -min_rem, -avg_rem, 0 if n == cur else 1, rank[n], n, q))
    scored.sort(key=lambda x: x[:5])
    best = scored[0]
    return best[5], best[6], best[0]


def cmd_best(rest):
    group = "all"
    if "--group" in rest:
        idx = rest.index("--group")
        if idx + 1 >= len(rest):
            die("--group requires one of: all, gemini, 3p")
        group = rest[idx + 1].lower()
    if group not in ("all", "gemini", "3p", "claude", "gpt"):
        die("--group must be one of: all, gemini, 3p")
    probe = "--probe" in rest
    force = "--force" in rest
    name, q, tier = pick_best(group=group, probe=probe, force=force)
    if tier == 2:
        die("could not query live quota for any saved account", 4)
    if tier == 1:
        die(f"every saved account is exhausted for group '{group}'", 4)
    if name == active_name():
        _, _, _, label = identity(read_live_auth())
        print(f"already on best account ({group}): {name} ({label or '?'})")
        return 0
    use(name, force=force)
    return 0


# ---------------------------------------------------------------------------
# Run wrapper & per-account models
# ---------------------------------------------------------------------------

def _is_print_mode(args):
    return any(a in ("-p", "--print", "--prompt") for a in args)


def model_overrides(name, args):
    """Return `--model` / `--effort` flags for `name` unless caller specified them."""
    model, effort = effective_model(name)
    out = []
    if model and not any(a == "--model" or a.startswith("--model=") for a in args):
        out += ["--model", model]
    if effort and not any(a == "--effort" or a.startswith("--effort=") for a in args):
        out += ["--effort", effort]
    return out


def run(args):
    if not args:
        die("usage: agy-acct run <agy args...>")
    print_mode = _is_print_mode(args) or not sys.stdin.isatty()
    tried = set()
    while True:
        cur = active_name()
        tried.add(cur)
        cmd = agy_cmd() + model_overrides(cur, args) + args
        if not print_mode:
            rc = subprocess.run(cmd).returncode
            if cur:
                sync_active()
            return rc

        proc = subprocess.Popen(
            cmd,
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
                f"\n[agy-acct] login for '{cur}' expired/revoked. Re-run: agy-acct login {cur} --use",
                file=sys.stderr,
            )
            return 76
        if rc != 0 and LIMIT_RE.search(text):
            if cur:
                mark_limited(cur)
            nxt = pick_next(tried=tried) if len(names()) >= 2 else None
            if nxt:
                print(
                    f"\n[agy-acct] '{cur}' hit its quota/rate limit -> switching to '{nxt}' and retrying",
                    file=sys.stderr,
                )
                use(nxt, force=True)
                continue
            print("\n[agy-acct] quota/rate limit hit and no other account is available", file=sys.stderr)
            return 75
        return rc


def catalog():
    """Return [(slug, display_name)] from `agy models`, or None on failure."""
    try:
        r = subprocess.run(
            agy_cmd() + ["models"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45,
        )
        if r.returncode != 0:
            return None
    except Exception:
        return None
    out = []
    # `agy models` prints spinner frames separated by `\r` before lines like:
    #   gemini-4-neon-high             Gemini 4 Neon (High)
    ansi_re = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
    cleaned = ansi_re.sub("", r.stdout).replace("\r", "\n")
    for line in cleaned.splitlines():
        line = line.strip()
        if not line or "Fetching available models" in line:
            continue
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]+)(?:\t|\s{2,})(.+)$", line)
        if m:
            out.append((m.group(1), m.group(2).strip()))
    return out if out else None


def cmd_models():
    cat = catalog()
    if cat is None:
        die("could not read the model list from `agy models`")
    cur = active_name()
    print(f"models for the active login ({cur or 'unsaved'}):")
    for slug, display in cat:
        print(f"  {slug:30} {display}")
    print(f"efforts: {', '.join(EFFORTS)}")
    return 0


def cmd_order(rest):
    ns = names()
    if rest:
        unknown = [n for n in rest if n not in ns]
        if unknown:
            die(f"not saved: {', '.join(unknown)}. saved: {', '.join(ns) or '(none)'}")
        if len(set(rest)) != len(rest):
            die("an account is named twice")
        p = read_prefs()
        p["order"] = list(rest)
        write_prefs(p)
    for i, n in enumerate(ordered_names(), 1):
        print(f"{i}. {n}")
    return 0


def _validate_model_choice(model, effort):
    cat = catalog()
    if cat is not None:
        known = {slug for slug, _ in cat}
        if model not in known:
            print(f"WARNING: '{model}' is not in `agy models`: {', '.join(sorted(known))}", file=sys.stderr)
    if effort and effort not in EFFORTS:
        print(f"WARNING: agy --effort expects one of {', '.join(EFFORTS)}, not '{effort}'", file=sys.stderr)


def cmd_model(rest):
    if rest[0] == "--default":
        p = read_prefs()
        if rest[1:] == ["--clear"]:
            p.pop("default", None)
            write_prefs(p)
            dm, de = default_model()
            print(f"default: model {dm}, effort {de or '(none)'}")
            return 0
        if len(rest) >= 2:
            model = rest[1]
            effort = rest[2] if len(rest) >= 3 else None
            _validate_model_choice(model, effort)
            p["default"] = {k: v for k, v in (("model", model), ("effort", effort)) if v}
            write_prefs(p)
        dm, de = default_model()
        print(f"default: model {dm}, effort {de or '(none)'}")
        return 0

    name = rest[0]
    if name not in names():
        die(f"no such account '{name}'. saved: {', '.join(names()) or '(none)'}")
    p = read_prefs()
    models = p.setdefault("models", {})
    if rest[1:] == ["--clear"]:
        models.pop(name, None)
        write_prefs(p)
        dm, de = default_model()
        print(f"{name}: using skill default ({dm}" + (f", effort {de}" if de else "") + ")")
        return 0
    if len(rest) >= 2:
        model = rest[1]
        effort = rest[2] if len(rest) >= 3 else None
        _validate_model_choice(model, effort)
        models[name] = {k: v for k, v in (("model", model), ("effort", effort)) if v}
        write_prefs(p)
    model, effort = account_model(name)
    if model or effort:
        print(f"{name}: model {model or '(none)'}, effort {effort or '(none)'}")
    else:
        dm, de = default_model()
        print(f"{name}: skill default {dm}" + (f", effort {de}" if de else ""))
    return 0


# ---------------------------------------------------------------------------
# Login / Remove / Rename / Doctor
# ---------------------------------------------------------------------------

def login(name, extra_args=None):
    """Add a new Google account without revoking existing saved snapshots."""
    valid_name(name)
    extras = list(extra_args or [])
    activate = "--use" in extras
    force = "--force" in extras
    extras = [a for a in extras if a not in ("--use", "--force")]

    if agy_running() and not force:
        die("an agy/Antigravity process is running; close it or pass --force before `login`", 3)

    base = ensure_store()
    orig_raw = read_live_raw()
    backup_file = base / ".login-backup.secret"
    if orig_raw is not None:
        backup_file.write_text(orig_raw, encoding="utf-8")
        private(backup_file)

    # Temporarily stash legacy file token so ChainedAuth doesn't silently reuse it
    legacy_p = legacy_token_path()
    legacy_stash = base / ".legacy-token.bak"
    moved_legacy = False
    if legacy_p.exists():
        shutil.move(str(legacy_p), str(legacy_stash))
        moved_legacy = True

    restored_orig = False
    try:
        # Delete ONLY locally from OS keyring — never call `/logout` (which can revoke remotely).
        delete_live_raw()
        print(f"[agy-acct] Keychain cleared locally (saved snapshots untouched).")
        print(f"[agy-acct] Sign in inside agy, then exit agy (Ctrl+D or /exit) to save as '{name}'.")
        rc = subprocess.run(agy_cmd() + extras).returncode
        new_auth = read_live_auth()
        orig_auth = decode_keyring_secret(orig_raw) if orig_raw else None
        new_key = identity(new_auth)[0] if new_auth else None
        orig_key = identity(orig_auth)[0] if orig_auth else None
        new_raw_differs = bool(new_key) and (new_key != orig_key or orig_raw is None)
        if new_auth and new_key and new_raw_differs:
            save(name, src_auth=new_auth)
            if activate or orig_raw is None:
                restored_orig = True  # keep newly signed-in account active
                print(f"active: {name} ({identity(new_auth)[3] or '?'})")
            else:
                write_live_raw(orig_raw)
                restored_orig = True
                print(f"restored previous active keyring login (run `agy-acct use {name}` to switch)")
        elif new_auth and new_key:
            print("WARNING: signed in with the same account as before; updating snapshot", file=sys.stderr)
            save(name, src_auth=new_auth)
            if orig_raw is not None:
                write_live_raw(orig_raw)
                restored_orig = True
        else:
            print("[agy-acct] no new login recorded; restoring previous keyring entry", file=sys.stderr)
            if orig_raw is not None:
                write_live_raw(orig_raw)
                restored_orig = True
            return rc or 1
        return rc
    finally:
        if not restored_orig and orig_raw is not None:
            try:
                write_live_raw(orig_raw)
            except Exception as e:
                print(f"WARNING: failed to restore original keyring login (backup at {backup_file}): {e}", file=sys.stderr)
        if backup_file.exists() and (restored_orig or orig_raw is None):
            backup_file.unlink(missing_ok=True)
        if moved_legacy and legacy_stash.exists() and not legacy_p.exists():
            shutil.move(str(legacy_stash), str(legacy_p))


def remove(name):
    valid_name(name)
    d = store_dir() / name
    if not d.exists():
        die(f"no such account '{name}'")
    shutil.rmtree(d)
    clear_limited(name)
    p = read_prefs()
    if name in (p.get("order") or []) or name in (p.get("models") or {}):
        p["order"] = [n for n in (p.get("order") or []) if n != name]
        (p.get("models") or {}).pop(name, None)
        write_prefs(p)
    print(f"removed snapshot '{name}' (remote session untouched; live keyring untouched)")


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
    p = read_prefs()
    p["order"] = [new if n == old else n for n in (p.get("order") or [])]
    if old in (p.get("models") or {}):
        p["models"][new] = p["models"].pop(old)
    write_prefs(p)
    print(f"renamed '{old}' -> '{new}'")


def doctor():
    ok = True
    print(f"platform:   {sys.platform} (Python {sys.version.split()[0]})")
    print(f"store:      {store_dir()}")
    print(f"keyring:    {'available' if keyring_available() else 'UNAVAILABLE'} ({KEYRING_SERVICE}/{KEYRING_ACCOUNT})")
    if not keyring_available():
        ok = False
    try:
        print("agy:       ", " ".join(agy_cmd()))
    except SystemExit:
        ok = False
    live = read_live_auth()
    if live:
        acct_key, _, _, label = identity(live)
        left = token_seconds_left(live)
        exp_note = "valid " + fmt_duration(left) if (left and left > 0) else ("expired" if left is not None else "?")
        print(f"active:     {label or '?'} ({exp_note})")
    else:
        ok = False
        print("active:     NONE in keyring. Launch `agy` to sign in, then run `agy-acct save <name>`.")
    sett = read_json(settings_path(), {}) or {}
    if sett.get("modelProvider") == "gemini":
        print(f"WARNING: {settings_path()} sets modelProvider='gemini' (uses GEMINI_API_KEY instead of OAuth)")
    if os.environ.get("AGY_ADC_AUTH", "").lower() in ("1", "true"):
        print("note: AGY_ADC_AUTH is set (ADC overrides OAuth keyring)")
    if legacy_token_path().exists():
        print(f"note: legacy token file exists at {legacy_token_path()} (keyring takes priority)")
    print("agy live:  ", "YES (close before swapping)" if agy_running() else "no")
    print("saved:     ", ", ".join(names()) or "(none)")
    return 0 if ok else 1


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd in ("list", "status"):
        status(with_quota=("-q" in rest or "--quota" in rest), probe="--probe" in rest, force="--force" in rest)
    elif cmd == "quota":
        status(with_quota=True, probe="--probe" in rest, force="--force" in rest)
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
        return cmd_best(rest)
    elif cmd == "run":
        return run(rest)
    elif cmd == "login" and rest:
        return login(rest[0], rest[1:])
    elif cmd == "remove" and rest:
        remove(rest[0])
    elif cmd == "rename" and len(rest) >= 2:
        rename(rest[0], rest[1])
    elif cmd == "order":
        return cmd_order(rest)
    elif cmd == "model" and rest:
        return cmd_model(rest)
    elif cmd == "models":
        return cmd_models()
    elif cmd == "doctor":
        return doctor()
    else:
        die("unknown command or missing argument; try --help")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

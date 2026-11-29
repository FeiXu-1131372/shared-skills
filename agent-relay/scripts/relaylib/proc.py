"""Processes: is a pid alive, which harness is above us, which session are we. Windows uses the Win32 API through
ctypes (milliseconds, where PowerShell's Get-CimInstance took about a second); macOS and Linux use ps."""
import functools
import json
import os
import re
import subprocess
from pathlib import Path

from .util import USER, WIN, SESSION_VAR, find_bin, last_json, run

# The process names that mark a harness in this process's ancestry (nearest one wins).
PROC = {"claude": ("claude",), "codex": ("codex",), "opencode": ("opencode",), "droid": ("droid",),
        "agy": ("agy", "antigravity")}


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if WIN:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _table_windows():
    import ctypes
    from ctypes import wintypes as w

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = w.HANDLE
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    table = {}
    if not snap or snap == w.HANDLE(-1).value:
        return table
    try:
        e = PE()
        e.dwSize = ctypes.sizeof(PE)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            name = e.szExeFile.lower()
            table[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), name[:-4] if name.endswith(".exe") else name)
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return table


def process_table():
    """{pid: (parent pid, lower-case name without .exe)} for every process, or {} if it cannot be read."""
    try:
        if WIN:
            return _table_windows()
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=30).stdout
        table = {}
        for row in (line.split(None, 2) for line in out.splitlines()):
            if len(row) == 3 and row[0].isdigit() and row[1].isdigit():
                table[int(row[0])] = (int(row[1]), Path(row[2].strip()).name.lower())
        return table
    except (OSError, subprocess.SubprocessError):
        return {}


def kind_of(name):
    for kind, names in PROC.items():
        if name in names or any(name.startswith(n + "-") or name.startswith(n + ".") for n in names):
            return kind
    return None


def harness_proc(kind=None, table=None, start=None):
    """(kind, pid) of the nearest harness process above `start` (default: this process), of `kind` if given; else
    (None, None). The pid is the top of that harness's own chain, because harnesses run commands through helpers."""
    table, pid, seen, found = table or process_table(), start or os.getpid(), set(), None
    while pid in table and pid not in seen:
        seen.add(pid)
        pid = table[pid][0]
        k = kind_of(table.get(pid, (0, ""))[1])
        if found:
            if k != found[0]:
                break
            found = (k, pid)
        elif k and kind in (None, k):
            found = (k, pid)
    return found or (None, None)


def is_kind_pid(pid, kind):
    """True while `pid` is alive and is still a `kind` harness process (not a reused pid)."""
    if not pid or not pid_alive(pid):
        return False
    name = process_table().get(int(pid), (0, ""))[1]
    return kind_of(name) == kind


# ---------- sessions

def oc_get(sid, cwd=None):
    """An OpenCode session's data from the running service (opencode api), or None."""
    b = find_bin("opencode")
    if not b:
        return None
    code, out, _ = run([b, "api", "session.get", "--param", f"sessionID={sid}"], cwd or USER, timeout_min=1)
    d = (last_json(out) or {}).get("data") if code == 0 else None
    if not d:
        return None
    t, m = d.get("time") or {}, d.get("model") or {}
    model = f"{m.get('providerID')}/{m.get('id')}" + (f"#{m['variant']}" if m.get("variant") else "") if m else None
    return {"cwd": (d.get("location") or {}).get("directory") or d.get("directory"), "agent": d.get("agent"),
            "model": model, "parent": d.get("parentID"), "archived": t.get("archived"),
            "busy": (t.get("busy") or 0) > (t.get("idle") or 0)}


def session_cwd(kind, sid):
    """The folder a session started in, from the harness's own session records, or None."""
    try:
        if kind == "claude":
            for f in (USER / ".claude/projects").glob(f"*/{sid}.jsonl"):
                with f.open(encoding="utf-8", errors="replace") as fh:
                    for _, line in zip(range(200), fh):
                        m = re.search(r'"cwd":"((?:[^"\\]|\\.)*)"', line)
                        if m:
                            return json.loads(f'"{m.group(1)}"')
        elif kind == "codex":
            for f in (USER / ".codex/sessions").rglob(f"rollout-*{sid}.jsonl"):
                with f.open(encoding="utf-8") as fh:
                    return (json.loads(fh.readline() or "{}").get("payload") or {}).get("cwd")
        elif kind == "droid":
            for f in (USER / ".factory/sessions").glob(f"*/{sid}.jsonl"):
                with f.open(encoding="utf-8") as fh:
                    return json.loads(fh.readline() or "{}").get("cwd")
        elif kind == "opencode":
            d = oc_get(sid)
            return d and d["cwd"]
    except (OSError, ValueError):
        pass
    return None


@functools.lru_cache(maxsize=1)
def whoami():
    """(kind, session id, folder) of the agent session running this command, or (None, None, cwd)."""
    present = {k: os.environ[v] for k, v in SESSION_VAR.items() if os.environ.get(v)}
    kind = None
    if len(present) == 1:
        kind = next(iter(present))
    elif present:  # several are set when one harness started another: the nearest ancestor is the one we are in
        near = harness_proc()[0]
        kind = near if near in present else next(k for k in ("opencode", "droid", "agy", "codex", "claude")
                                                  if k in present)
    if not kind:
        return None, None, os.getcwd()
    sid = present[kind]
    return kind, sid, session_cwd(kind, sid) or os.getcwd()

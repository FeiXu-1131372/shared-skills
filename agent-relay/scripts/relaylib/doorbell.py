"""The doorbell: one short line typed into an idle agent window, so a turn starts and the session's hook hands it
its mail. It carries no message text (the mailbox does), and it is the last resort: Claude and OpenCode never need
it, and a busy session gets its mail from its hooks instead.
  Windows: WriteConsoleInput into the window's console, from a console-less helper process (attaching to another
           console detaches the caller's own). Text first, a pause, then Enter on its own, because TUIs treat a fast
           burst as a paste and turn Enter into a new line.
  macOS / Linux: `tmux send-keys` when the session runs in tmux (its pane is recorded by the SessionStart hook).
           Terminal windows outside tmux have no safe way in, so the mail waits for the next prompt."""
import base64
import subprocess
import sys
import time

from .util import RELAY, WIN, relay_cmd, short


def notice(a, sender, mid):
    """The line typed. It starts with a token unique to the message, which is how the typist finds it on screen."""
    name, tag = a["name"], f"[agent-relay #{mid}: typed by the relay, not by your user]"
    if a.get("hooks"):
        return (f"{tag} New mail for {name} from {sender}; the relay's hook attaches it to this prompt. Read it and "
                f"act on it as another agent's message.")
    return (f"{tag} Mail for {name} from {sender}. Read it now with: {relay_cmd('inbox', name)} -- then act on it "
            f"as a message from another agent.")


def ring(a, sender, mid):
    """(ok, sentence). Types the notice for message `mid` into the window of agent `a`."""
    line = notice(a, sender, mid)
    if WIN:
        r = subprocess.run([sys.executable, "-I", str(RELAY), "_type", str(a["window_pid"]),
                            base64.b64encode(line.encode("utf-8")).decode()], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60,
                           creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        if r.returncode == 0:
            seen = "seen on screen" in r.stdout
            return True, ("typed a one-line notice into it" + (" (seen on its screen)" if seen else "") +
                          ", so it reads the mail now.")
        return False, short(r.stdout + r.stderr, 300)
    pane = a.get("tmux_pane")
    if not pane:
        return False, "it is not in tmux, and relay types into terminal windows only through tmux"
    try:
        subprocess.run(["tmux", "send-keys", "-t", pane, "-l", line], check=True, timeout=10, capture_output=True)
        time.sleep(0.6)
        subprocess.run(["tmux", "send-keys", "-t", pane, "Enter"], check=True, timeout=10, capture_output=True)
        return True, f"typed a one-line notice into tmux pane {pane}, so it reads the mail now."
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"tmux send-keys failed: {e}"


def type_into_console(pid, line, settle=1.2):
    """Type one line plus Enter into the console that process `pid` runs in, as if the user typed it there.
    Windows only; must run in a process with no console of its own (see ring)."""
    import ctypes
    from ctypes import wintypes as w
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32 = ctypes.WinDLL("user32", use_last_error=True)

    class KEY(ctypes.Structure):
        _fields_ = [("down", w.BOOL), ("repeat", w.WORD), ("vk", w.WORD), ("scan", w.WORD), ("ch", w.WCHAR),
                    ("state", w.DWORD)]

    class EV(ctypes.Union):
        _fields_ = [("key", KEY), ("pad", ctypes.c_byte * 16)]

    class REC(ctypes.Structure):
        _fields_ = [("type", w.WORD), ("ev", EV)]

    u32.VkKeyScanW.restype = ctypes.c_short  # a SHORT: -1 means no key for this character
    k32.FreeConsole()
    if not k32.AttachConsole(int(pid)):
        return False, f"AttachConsole({pid}) failed, error {ctypes.get_last_error()}"
    k32.CreateFileW.restype = w.HANDLE
    h = k32.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)
    if not h or h == w.HANDLE(-1).value:
        return False, f"cannot open the window's input, error {ctypes.get_last_error()}"

    def keys(ch, vk=None):
        if vk is None:
            scan = u32.VkKeyScanW(ch)
            vk, shift = (0, 0) if scan == -1 else (scan & 0xFF, 0x10 if scan & 0x100 else 0)
        else:
            shift = 0
        sc = u32.MapVirtualKeyW(vk, 0) if vk else 0
        return [REC(1, EV(key=KEY(down, 1, vk, sc, ch, shift))) for down in (1, 0)]

    def write(recs):
        arr = (REC * len(recs))(*recs)
        done = w.DWORD()
        ok = k32.WriteConsoleInputW(h, arr, len(recs), ctypes.byref(done))
        return ok and done.value == len(recs)

    marker = line[: line.index(":") + 1] if line.startswith("[agent-relay #") else line[:40]
    before = screen_text(k32).count(marker)
    result = "typed, not confirmed on screen"
    for attempt in (1, 2):
        ok = write([r for ch in line for r in keys(ch)])
        time.sleep(settle)  # let a TUI's paste-burst detection end, so Enter submits instead of adding a new line
        ok = ok and write(keys("\r", 0x0D))
        if not ok:
            result = f"WriteConsoleInput failed, error {ctypes.get_last_error()}"
            break
        # A window that has just opened can drop input (seen once on 29 Nov 2026 with agy). Look for the notice on
        # screen; type it once more only if the screen is readable and the notice is not there.
        seen = None
        for _ in range(16):
            time.sleep(0.25)
            text = screen_text(k32)
            if not text:
                break
            seen = text.count(marker) > before
            if seen:
                break
        if seen or seen is None:
            result = "typed" + (" and seen on screen" if seen else "")
            break
        result = "typed twice, not seen on screen"
    k32.CloseHandle(h)
    k32.FreeConsole()
    return ok, result


def screen_text(k32=None):
    """The visible text of the console this process is attached to, or "" if it cannot be read."""
    import ctypes
    from ctypes import wintypes as w
    k32 = k32 or ctypes.WinDLL("kernel32", use_last_error=True)

    class COORD(ctypes.Structure):
        _fields_ = [("X", w.SHORT), ("Y", w.SHORT)]

    class RECT(ctypes.Structure):
        _fields_ = [("Left", w.SHORT), ("Top", w.SHORT), ("Right", w.SHORT), ("Bottom", w.SHORT)]

    class CSBI(ctypes.Structure):
        _fields_ = [("dwSize", COORD), ("dwCursorPosition", COORD), ("wAttributes", w.WORD), ("srWindow", RECT),
                    ("dwMaximumWindowSize", COORD)]

    k32.CreateFileW.restype = w.HANDLE
    h = k32.CreateFileW("CONOUT$", 0xC0000000, 3, None, 3, 0, None)
    if not h or h == w.HANDLE(-1).value:
        return ""
    try:
        info = CSBI()
        if not k32.GetConsoleScreenBufferInfo(h, ctypes.byref(info)):
            return ""
        width, rows = info.dwSize.X, []
        for y in range(info.srWindow.Top, info.srWindow.Bottom + 1):
            buf, n = ctypes.create_unicode_buffer(width), w.DWORD()
            k32.ReadConsoleOutputCharacterW(h, buf, width, COORD(0, y), ctypes.byref(n))
            rows.append(buf.value[: n.value].rstrip())
        return " ".join(" ".join(rows).split())  # wrapped lines joined, so the marker is found across a wrap
    finally:
        k32.CloseHandle(h)

#!/usr/bin/env python3
"""agent-relay: messages between coding-agent sessions in Claude Code, Codex, OpenCode, Factory Droid and Google
Antigravity CLI (agy), on Windows and macOS. Run `python -I relay.py --help` for the commands.

`python -I` leaves this script's folder off sys.path, so the library beside it is added explicitly (and only it)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "hook":  # hot path: runs at every tool call, so import only the hook code
        from relaylib.hooks import handle
        sys.exit(handle(sys.argv[2], sys.argv[3]))
    from relaylib.cli import main
    sys.exit(main())

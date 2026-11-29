# Harness details

## Relay 2: delivery paths, wire formats, hooks (checked 29 Nov 2026, Windows 11)

Versions: Claude Code 2.1.322, Codex CLI 0.171.0, OpenCode 2.2.5, Factory Droid 1.23.0, agy 1.5.19, Python 3.13.

**Claude Code inbox pipe.** Each session exports `CLAUDE_CODE_MESSAGING_SOCKET` (a named pipe
`\\.\pipe\LOCAL\cc-msg-...` on Windows, a Unix socket elsewhere) and `CLAUDE_CODE_MESSAGING_TOKEN`. It changes on
every resume (new process), so relay's SessionStart hook re-records it; `register` and every `tell`/`send` from
inside the session record it too. One connection carries two JSON lines:
`{"type":"auth","token":T}` then `{"msgV":1,"msg_id":UUID,"type":"user","message":{"role":"user","content":
"<cross-session-message from=\"agent-relay\">...</cross-session-message>"},"priority":"next","from":"agent-relay"}`.
Format as measured by agmsg (fujibee/agmsg, MIT); a plain Python write took 0.1 ms here and arrived in the session.

**OpenCode server.** `opencode api session.prompt --param sessionID=S --data '{"text":T}'` (operation from the
server's own `/openapi.json`): "Durably admit one session input and schedule agent-loop execution".

**Stream modes for warm workers** (formats read from each CLI's own parser):

| kind | argv | one user message on stdin | end of turn on stdout |
|---|---|---|---|
| claude | `-p --input-format stream-json --output-format stream-json --verbose` | `{"type":"user","message":{"role":"user","content":T}}` | `{"type":"result",...,"result":T}` |
| agy | `--input-format stream-json --output-format stream-json -p=` (`-p` needs a value) | `{"event":"user","message":{"content":T}}` | `{"event":"result","result":{"status","response",...}}` |
| droid | `exec --input-format stream-json -o stream-json` (marked deprecated in favour of stream-jsonrpc; works) | `{"role":"user","content":T}` | `{"type":"completion","finalText":T}`; a failed turn ends with `{"type":"error","source":"cli"}` |

Measured cold `-p` turn vs a follow-up in the warm process (one run each, small models): Claude 4.3 s / 1.1 s,
Droid 6.8 s / 1.5 s, agy 8.1 s / 3.3 s with ~2k instead of ~16k new input tokens. Droid takes 5 to 13 s to start.

**Hooks** (`relay.py hook <kind> <event>`, installed by `hooks install`):

| kind | config | events | hand mail over | keep the turn going at Stop |
|---|---|---|---|---|
| claude | `~/.claude/settings.json` `hooks` (exec form: `command` + `args`) | SessionStart, UserPromptSubmit, Stop | `hookSpecificOutput.additionalContext` | `{"decision":"block","reason":T}` |
| codex | `~/.codex/hooks.json` `hooks`; `commandWindows` runs under PowerShell (`& 'python.exe' ...`) | SessionStart, UserPromptSubmit, PostToolUse, Stop | `hookSpecificOutput.additionalContext` | `{"decision":"block","reason":T}` |
| droid | `~/.factory/hooks.json` (keyed by event); Windows runs it through `cmd.exe` | SessionStart, UserPromptSubmit, PostToolUse, Stop | `hookSpecificOutput.additionalContext` | `{"decision":"block","reason":T}` |
| agy | `~/.gemini/config/hooks.json`, a named object `"agent-relay"` | SessionStart, PreInvocation (every model call), Stop | `{"injectSteps":[{"systemMessage":{"systemMessage":T}}]}` | `{"decision":"continue","reason":T}` |

Each was checked live: mail queued before a resumed turn was quoted back by the model (agy via PreInvocation, Droid
and Claude via SessionStart, Codex via SessionStart with hooks given as user-level config). In an open agy window the
doorbell started a turn, PreInvocation attached the mail and agy answered with `tell` (1.4 s from `tell` to
delivery). Codex ignores hooks until trusted in `/hooks`, and did not load a project-level `.codex/hooks.json` from an
untrusted scratch folder. A hook with no mail costs about 45 ms (Python start included) and never opens the database.

**Doorbell (Windows).** WriteConsoleInput from a console-less helper, text then Enter after 1.2 s, then the window's
screen buffer is read back (ReadConsoleOutputCharacter) to confirm the notice landed, typing once more if not. A
freshly opened agy window once dropped the first notice; the check covers that.

## Relay 1 (measured 26 Nov 2026 on Windows 11)

Versions tested: Claude Code 2.1.322, Codex CLI 0.171.0, OpenCode 2.2.5, Factory Droid 1.17.2, agy 1.5.18.
Each harness passed four checks:
1. `new`, then `send` with context kept (a code word was recalled on resume);
2. the agent inside the harness ran `whoami` and named its own session correctly;
3. it ran `tell` back to the caller's inbox;
4. it ran `new` into the next harness, in the ring Claude → Codex → OpenCode → Droid → agy → Claude.

## What `--access` maps to

| kind | read | write | full |
|---|---|---|---|
| claude | `--permission-mode default` (tools that need approval are denied in print mode) | `--permission-mode acceptEdits --allowedTools Bash` | `--permission-mode bypassPermissions` |
| codex | `sandbox_mode="read-only"` | `sandbox_mode="workspace-write"`, plus the relay home as a writable root | `sandbox_mode="danger-full-access"` |
| opencode | (no flag: permission asks are refused) | `--auto` | `--auto` |
| droid | (no `--auto`: read-only) | `--auto medium` | `--auto high` |
| agy | `--mode plan` | default mode (runs the commands its policy finds safe) | `--dangerously-skip-permissions` |

Codex always gets `approval_policy="never"` when `--access` is given, because `exec` cannot ask. With no `--access`
on a resumed session, Codex uses its own `config.toml`, which may be full access.

## How an agent finds its own session (used by `whoami`)

| kind | variable set for the agent's tools | folder looked up from |
|---|---|---|
| claude | `CLAUDE_CODE_SESSION_ID` | `~/.claude/projects/*/<id>.jsonl` (`cwd`) |
| codex | `CODEX_THREAD_ID` | `~/.codex/sessions/**/rollout-*<id>.jsonl`, first line |
| opencode | `OPENCODE_SESSION_ID` | `opencode api session.get` → `location.directory` |
| droid | `FACTORY_SESSION_ID` | `~/.factory/sessions/*/<id>.jsonl`, `session_start.cwd` |
| agy | `ANTIGRAVITY_CONVERSATION_ID` | not stored, so the shell's current folder is used |

Child processes inherit their parent's variables. An OpenCode agent started from Claude Code also sees
`CLAUDE_CODE_SESSION_ID`. When several are set, `whoami` picks the harness that is the nearest ancestor process. The
relay also strips these variables, and the harness's tokens, from every agent it starts.

## Faults found and handled

- **OpenCode takes its project folder from `PWD`, not from the process's working folder.** A session started from a
  shell in another folder was filed there. The relay sets `PWD` for every child.
- **Codex's Windows sandbox fails with "os error 3"** when `codex-resources\codex-windows-sandbox-setup.exe` sits
  past `MAX_PATH`: a pnpm global store path was 265 characters. The relay picks a `codex.exe` whose helper path fits.
  It never runs the npm or pnpm `.cmd` shim, because message text through `cmd.exe` is unsafe.
- **Droid `--auto low` cannot run a script** ("insufficient permission"), so `write` uses `medium`.
- **Headless agy denies every command in `--mode accept-edits`.** `--mode auto` is not offered to every account
  ("not available for this account; continuing in the default mode"). The relay reports agy's `denied_actions`
  instead of returning an unexplained empty reply.
- **A model may refuse a relayed request that looks like data extraction.** An OpenCode/DeepSeek agent declined to
  print environment variables when the header claimed an authority it could not check. Keep the header plain, state
  the purpose, and do not claim to speak for the user.

## Long messages

Windows limits a command line to 32,767 characters. A message over 24,000 characters therefore takes a different
route in each harness:
- Claude Code: stdin, always.
- Codex: stdin, with `-` as the prompt.
- Droid: `exec -f <file>`.
- OpenCode: `run -f <file>`, attached to a short message.
- agy: a pointer to a file.

A 34.5k-character message was read correctly by Codex, OpenCode and Droid.

## Compared with acpx (ACP), 26 Nov 2026

The same machine was tested with acpx 0.22.0, a headless Agent Client Protocol client with profiles for all five
harnesses. Out of the box, `claude` and `droid` worked. `codex` needed `--model`. The `opencode` profile ran a
different OpenCode build through `npx`, which refused the shared database. The `antigravity` profile wanted
`agy_acp_server.exe`, and a custom agent command on Windows needs an argv-array config.

A four-party relay panel on "switch the runners to acpx?" voted unanimously to keep the native runners. Its reasons
were native session IDs, real sandboxes behind `--access`, and no Node dependency. It suggested acpx as a test
client, and an opt-in ACP backend for Droid first.

## Session storage, for finding an id by hand

- Claude Code: `~/.claude/projects/<folder slug>/<session id>.jsonl`. Resume runs in that folder.
- Codex: `~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl`.
- OpenCode: `opencode session list`, or `opencode api session.get --param sessionID=<id>` (on Git Bash, set
  `MSYS_NO_PATHCONV=1`).
- Droid: `~/.factory/sessions/-<folder with : \ / turned into ->/<id>.jsonl`, with the model in `<id>.settings.json`.
- agy: `~/.gemini/antigravity-cli/conversations/<id>.db`.

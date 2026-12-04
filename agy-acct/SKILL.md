---
name: agy-acct
description: Manage and rotate multiple Google Antigravity CLI (`agy`) accounts (Consumer Free/Pro/Ultra or separate Google logins) on macOS, Linux, and Windows. Use when running `agy` (especially `agy -p`), hitting Gemini or Claude/GPT 5h/weekly quota limits, checking live quota across saved accounts, adding another Google login without revoking existing ones, or switching accounts.
---

# agy-acct

`scripts/agy_acct.py` in this skill's folder (Python 3.9+, standard library only) stores named snapshots of
Google Antigravity OAuth credentials in `~/.agy-accounts/<name>/auth.json` and swaps them cleanly into your OS
keyring (`service="gemini"`, `account="antigravity"`).

Run it as `python3 -I <skill folder>/scripts/agy_acct.py ...` (`python -I` on Windows).

## One-time setup

1. **Check setup:**
   ```bash
   python3 -I <skill>/scripts/agy_acct.py doctor
   ```
2. **Save your current login (if already signed in to `agy`):**
   ```bash
   python3 -I <skill>/scripts/agy_acct.py save acct1
   ```
3. **Add more Google accounts (without revoking existing ones):**
   ```bash
   python3 -I <skill>/scripts/agy_acct.py login acct2
   ```
   `agy-acct login` backs up your current keyring entry, deletes **only** the local keyring entry (never calls
   `/logout`), launches `agy` so you can sign in with another Google account, saves the new snapshot once you
   exit `agy` (`Ctrl+D` or `/exit`), and restores your previous active account unless `--use` is passed.

## Everyday commands

```bash
agy_acct.py status                # saved accounts, active (*), email/tier, token expiry, cooldown
agy_acct.py quota                 # live 5h & 7d quota (Gem & 3P) for saved accounts
agy_acct.py quota --probe         # refresh expired inactive snapshots via `agy usage --json` (when agy is closed)
agy_acct.py best                  # switch to the saved account with the most live quota headroom
agy_acct.py best --group gemini   # pick best headroom for Gemini Models (or `--group 3p` for Claude/GPT)
agy_acct.py next                  # rotate to the next non-cooling account
agy_acct.py use <name>            # switch to a specific account (syncs outgoing refreshed tokens first)
agy_acct.py run -p "<task>"       # run `agy -p` (defaults to gemini-4-hydrogen-xhigh); auto-rotates & retries on limit
agy_acct.py order a1 a2           # set preferred rotation order
agy_acct.py model --default <slug> [<eff>]
                                  # inspect or override skill default model (default: gemini-4-hydrogen-xhigh)
agy_acct.py model a1 <slug> <eff> # pin per-account --model / --effort used by `run`
agy_acct.py models                # list available models from `agy models`
agy_acct.py remove <name>         # delete local snapshot only (never revokes remote session)
agy_acct.py rename <old> <new>    # rename a snapshot
agy_acct.py doctor                # verify platform, agy binary, keyring, active auth, and settings
```

Exit codes for `run`: `0` succeeded, `75` quota/rate limit hit and every saved account is exhausted/cooling,
`76` authentication expired/revoked (re-run `agy_acct.py login <name> --use`).

## Rules & side effects

- **Never run `/logout` inside `agy`** on an account you want to keep — use `agy_acct.py login <name>` or `agy_acct.py use <name>` instead.
- **Close running Antigravity sessions before swapping.** `use` / `next` / `best` / `login` refuse while `agy`, `Antigravity`, or `language_server_*` is running (`--force` overrides).
- **Unified local scope:** Antigravity App, Antigravity CLI (`agy`), and Antigravity IDE extensions share the same OS keyring entry (`gemini` / `antigravity`), so switching changes the active account for all of them.
- **Keyring format:** writes follow `agy`'s own go-keyring storage: `go-keyring-base64:`-prefixed JSON on macOS, plain JSON on Windows (Credential Manager `gemini:antigravity`) and Linux. Reads accept both forms; a Windows/Linux entry left prefixed by an older version breaks `agy` until you re-run `agy_acct.py use <name>`.
- **Default model:** `agy_acct.py run` defaults to `gemini-4-hydrogen-xhigh` (`Gemini 4 Hydrogen (XHigh)`) unless overridden per-account (`agy_acct.py model <name> ...`), via `agy_acct.py model --default ...`, or by passing `--model` directly to `run`.
- **Files written:** `~/.agy-accounts/<name>/auth.json` (mode `0600` on macOS/Linux), `~/.agy-accounts/<name>/meta.json` and `quota.json`, `~/.agy-accounts/state.json`, and `~/.agy-accounts/prefs.json`. Treat every `auth.json` as a live secret — never print, commit, or sync it across machines.
- **Quota querying:** Active accounts use `agy usage --json` (all 4 buckets: `gemini-5h`, `gemini-weekly`, `3p-5h`, `3p-weekly`). Unexpired inactive snapshots query `daily-cloudcode-pa.googleapis.com` directly; pass `--probe` (when `agy` is closed) to refresh expired inactive snapshots via `agy usage --json` and pull all 4 buckets.
- **Install into all harnesses:** `python3 -I <skill>/scripts/install.py` links (or copies for `agy`) this skill into Claude Code, Codex, OpenCode, Factory Droid, and Antigravity CLI.

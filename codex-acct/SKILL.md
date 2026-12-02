---
name: codex-acct
description: Manage and rotate multiple ChatGPT OAuth logins (including separate workspaces under the same email, e.g. Personal Plus + Business/Team) for OpenAI Codex CLI on Windows, macOS, and Linux. Use when running `codex` (especially `codex exec`) and hitting usage limits, checking live 5h/7d quota across Codex accounts, adding another Codex login without revoking existing ones, or switching accounts.
---

# codex-acct

`scripts/codex_acct.py` in this skill's folder (Python 3.9+, standard library only) keeps named snapshots of
Codex CLI ChatGPT logins in `~/.codex-accounts/<name>/auth.json` and rotates between them safely.

Run it as `python -I <skill folder>/scripts/codex_acct.py ...` (`python3 -I` on macOS/Linux).

## One-time setup (important on macOS!)

1. **Force file credential storage.** On macOS, Codex defaults to the OS Keychain, so swapping `auth.json` has no effect unless file storage is enabled. Add this line to `~/.codex/config.toml`:
   ```toml
   cli_auth_credentials_store = "file"
   ```
2. **Check setup:** `codex_acct.py doctor`
3. **Save your current login (if already signed in to `auth.json`):**
   ```
   python -I <skill>/scripts/codex_acct.py save acct1
   ```
4. **Add more accounts (or another workspace under the same email, e.g. Plus + Team):**
   ```
   python -I <skill>/scripts/codex_acct.py login acct2
   ```
   For headless/SSH machines, pass `--device-auth`: `codex_acct.py login acct2 --device-auth`.
   **Why `codex-acct login` instead of bare `codex login`?** In newer Codex CLI releases (`codex-rs`), bare `codex login` runs `clear_existing_auth_before_login()` → `logout_with_revoke()`, which calls `/oauth/revoke` on whatever `auth.json` is already in `~/.codex` and kills your previous snapshot server-side. `codex_acct.py login` runs `codex login` inside an empty temporary `CODEX_HOME`, so existing logins are never revoked — even when two workspaces share the same email.

## Everyday commands

```
codex_acct.py status              # saved accounts, active (*), email + plan, last_refresh, cooldown
codex_acct.py quota               # live 5h & 7d usage % and reset countdown for every saved account
codex_acct.py best                # switch to the saved account with the most live quota headroom
codex_acct.py next                # rotate to the next non-cooling account
codex_acct.py use <name>          # switch to a specific account (syncs outgoing refreshed tokens first)
codex_acct.py run exec "<task>"   # run codex non-interactively; auto-rotates & retries on usage limit
codex_acct.py remove <name>       # delete local snapshot only (never revokes remote session)
codex_acct.py rename <old> <new>  # rename a snapshot
codex_acct.py doctor              # verify platform, codex binary, config.toml, auth.json
```

Exit codes for `run`: `0` succeeded, `75` usage limit hit and every saved account is exhausted/cooling, `76` refresh token revoked (re-run `codex_acct.py login <name>`).

## Rules & side effects

- **Never run `codex logout`** on an account you want to keep — it revokes the refresh token server-side.
- **Never run bare `codex login`** while `~/.codex/auth.json` holds a saved account you want to keep — use `codex_acct.py login <name>` instead.
- **Close running Codex sessions before swapping.** `use`/`next`/`best` refuse while a `codex` process is running (`--force` overrides). Codex rotates single-use refresh tokens on disk; swapping under a live process risks token divergence (`refresh_token_reused` / revoked).
- **Global scope:** `~/.codex/auth.json` is shared by Codex CLI, IDE extensions, and Desktop on this machine, so switching changes the active account for all of them.
- **Files written:** `~/.codex-accounts/<name>/auth.json` (mode `0600` on macOS/Linux), `~/.codex-accounts/state.json` (cooldown timestamps), and `~/.codex/auth.json` (atomic replace on `use`/`next`/`best`/`run`). Treat every `auth.json` as a live secret — never print, commit, or sync it across machines.
- **Unofficial quota endpoint:** `quota` and `best` query `https://chatgpt.com/backend-api/wham/usage` using each snapshot's own `access_token` and `account_id`. If OpenAI changes that endpoint, `status`, `use`, `next`, and `run` continue to work without it.
- **Install into all harnesses:** `python -I <skill>/scripts/install.py` links (or copies for `agy`) this skill into Claude Code, Codex, OpenCode, Factory Droid, and Antigravity CLI.

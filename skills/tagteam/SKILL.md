---
name: tagteam
description: "Run and troubleshoot tagteam, the wrapper that keeps one Claude Code session going across several Claude accounts by switching to the next account when a usage limit is hit. Use when the user mentions tagteam, account rotation, several Claude accounts, a session that did not switch accounts, 'limit reached' with rotation, or asks to add, log in, remove or check an account."
---

# tagteam

`tagteam` starts Claude Code like `claude` does (same options). Each account has its own config folder (`CLAUDE_CONFIG_DIR`) in `~/.tagteam/accounts/<name>/`, linked to `~/.claude`. When the session hits a usage limit, the wrapper stops Claude Code and runs `claude --resume <session>` on the next free account.

## Commands

- `tagteam status`: accounts, email, limit and reset time, `[in use]`, last problems from `events.log`. Start here.
- `tagteam add NAME [--email ADDR]` / `tagteam login NAME [--email ADDR]`: browser login for a new or expired account (`--email` pre-fills the login page and avoids landing on the account the browser already knows). It needs the user in front of the browser: say so, run it once, do not loop on it.
- `tagteam unblock [NAME]`: forget a recorded limit.
- `tagteam remove NAME`: logs out and deletes the account folder safely.
- `tagteam use NAME`: start a session on a given account.

## Diagnose "it did not switch"

1. `tagteam status`, then the last lines of `~/.tagteam/events.log` (`start`, `limit`, `api-error`, `ANOMALY`). No `limit` line means the limit line was never seen.
2. Was the session started with `tagteam`? A plain `claude` session is not watched. Inside a rotated session, the environment has `TAGTEAM_CHILD=1` and `CLAUDE_CONFIG_DIR` points into `~/.tagteam/accounts/`.
3. "the session hook did not run" in the terminal: hooks are disabled (`disableAllHooks` or managed policy), so `/clear` and `/resume` are not followed.
4. Every account limited: it waits for the earliest reset shown in `status`. `unblock` ends the wait if the user bought more usage.
5. "Login expired" or "Please run /login": `tagteam login NAME`, or `/login` inside that account's session.

## Rules

- Never read, print or copy `~/.tagteam/accounts/*/.credentials.json`: it holds login tokens.
- Never delete an account folder by hand. Its entries are links and junctions into `~/.claude`; PowerShell 5 `Remove-Item -Recurse` follows them and would wipe the user's config. Use `tagteam remove NAME`.
- Do not edit `accounts/*/.claude.json` or `base-snapshot.json`: tagteam merges them back into `~/.claude.json` when a session ends.
- Global config changes (MCP servers, plugins) are best made with plain `claude mcp ...` / `claude plugin ...`: they land in `~/.claude.json` and every account gets them at its next launch.
- Switching accounts to work past usage limits may break Anthropic's terms (no account sharing, no bypassing protective measures). Remind the user if they widen its use, for example to shared or borrowed accounts.

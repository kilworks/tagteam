# tagteam

When one Claude account taps out, the next one tags in.

tagteam wraps Claude Code so that one session can run across several Claude accounts. When the account you are on hits a usage limit, tagteam stops Claude Code, picks the next free account and resumes the same conversation with `claude --resume`. Same context, same task, nothing to retype.

```
$ tagteam
  ...Claude works...
[tagteam] 'work' hit its 5-hour limit (free again Tue 14:20)
[tagteam] resuming on 'personal'
  ...Claude continues the same task...
```

- One Python file, standard library only, Python 3.9+, Windows, macOS and Linux.
- It never reads, copies or prints a login token. Each account keeps its own login, managed by Claude Code itself.
- It edits none of your Claude Code settings files. The hook it needs is passed on the command line.

## Read this first

Anthropic's [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) (version of Oct 8, 2025) do not mention running several accounts. They do forbid sharing an account and "bypassing any of our systems or protective measures", and they describe usage limits as technical limitations of each plan. Switching accounts to keep working past a limit may be read as exactly that, and accounts can be suspended. Use only accounts you own and pay for, and decide for yourself. This project is not affiliated with or endorsed by Anthropic.

## Contents

- [Install](#install)
- [Quick start](#quick-start)
- [Commands](#commands)
- [Architecture](#architecture)
- [Limit detection](#limit-detection)
- [Session tracking](#session-tracking)
- [The switch](#the-switch)
- [Shared configuration](#shared-configuration)
- [Account selection](#account-selection)
- [Concurrency and crash safety](#concurrency-and-crash-safety)
- [Security model](#security-model)
- [Design decisions and rejected alternatives](#design-decisions-and-rejected-alternatives)
- [Verification](#verification)
- [Limitations](#limitations)
- [Configuration](#configuration)
- [Files](#files)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [Uninstall](#uninstall)
- [Claude Code skill](#claude-code-skill)
- [Development](#development)

## Install

```sh
pipx install git+https://github.com/kilworks/tagteam
# or
uv tool install git+https://github.com/kilworks/tagteam
# or, without installing anything
curl -O https://raw.githubusercontent.com/kilworks/tagteam/main/tagteam.py && python tagteam.py --help
```

You need Python 3.9 or later and Claude Code on your `PATH`. tagteam was built and tested against Claude Code 2.1.337. On versions that do not write `quotaLimits` in the transcript, detection falls back to the message text (see [Limit detection](#limit-detection)).

## Quick start

```sh
tagteam add work --email you@work.example       # browser opens, log in with the first account
tagteam add personal --email you@home.example   # then the second one
tagteam use work                                 # open each account once, answer its first-run prompts
tagteam use personal
tagteam                                          # from now on, start sessions with tagteam instead of claude
```

`--email` is passed to `claude auth login` and pre-fills the login page. Without it, the browser often logs you straight back into the account it already knows: sign out of claude.ai first, or open the login link in a private window. `tagteam add` warns you when two names end up on the same account.

Open each account once interactively. Some prompts show up once per account (theme, terms update, data-sharing choice). If one of them appears during an automatic switch, the resumed session waits for you instead of continuing.

## Commands

| Command | What it does |
|---|---|
| `tagteam [claude options] [prompt]` | Start or resume a session with rotation. Any `claude` option works. |
| `tagteam use NAME [claude options]` | Same, starting on account `NAME`. |
| `tagteam add NAME [--email ADDR]` | Create account `NAME` and run `claude auth login` in its config folder. Extra options go to `claude auth login` (`--email`, `--console`, `--sso`). |
| `tagteam login NAME [--email ADDR]` | Log an existing account in again (expired login, other account). Clears its recorded block. |
| `tagteam status` | Accounts with email and organization, current block and reset time, `[in use]`, same-account warnings, the last 3 problems from `events.log`. |
| `tagteam unblock [NAME]` | Forget a recorded limit, for one account or all. Useful after buying extra usage. |
| `tagteam remove NAME` | `claude auth logout` in the account folder, merge its config changes back, delete the folder. |
| `tagteam help`, `tagteam --version` | Help, and the versions of tagteam and Claude Code. |

Anything else runs as plain `claude` against your normal config, without rotation:

- Claude Code subcommands (`mcp`, `plugin`, `doctor`, `update`, `auth`, `agents`, `purge`...). The list is read from `claude --help`, so new subcommands are recognized without an update.
- `-h`, `--help`, `-v`, `--version`, `--bg`, `--background`, `--cloud`, `--teleport`. Background, cloud and teleport sessions do not run in this terminal, so there is nothing to rotate.
- Any `tagteam` started from inside a tagteam session (`TAGTEAM_CHILD=1`), so that a nested call never starts a second rotation.

With no account set up, `tagteam` behaves exactly like `claude`.

## Architecture

```
                 your terminal
                      |
                  tagteam  (stays in the foreground, reads the transcript once per second)
                      |
      CLAUDE_CONFIG_DIR=~/.tagteam/accounts/<name>
      --settings ~/.tagteam/run/<pid>.settings.json   (adds one SessionStart hook)
                      |
                    claude  (inherits the terminal: the TUI is untouched)
                      |
   writes  ~/.tagteam/accounts/<name>/projects/<cwd>/<session>.jsonl
           = ~/.claude/projects/<cwd>/<session>.jsonl   (the projects folder is a link)
```

Claude Code reads all of its state from `CLAUDE_CONFIG_DIR`. tagteam gives every account its own folder there and links your `~/.claude` content into it:

```
~/.tagteam/accounts/work/
  .credentials.json        own file: this account's login (Linux, Windows)
  .claude.json             own file: global config, rebuilt from yours at launch
  base-snapshot.json       own file: what tagteam wrote, used by the three-way merge
  statsig/ backups/ ...    own folders: per-account caches and runtime state
  projects/     -> ~/.claude/projects       transcripts: what makes --resume work across accounts
  settings.json -> ~/.claude/settings.json
  CLAUDE.md     -> ~/.claude/CLAUDE.md
  skills/ agents/ commands/ plugins/ hooks/ file-history/ todos/ plans/ ... -> ~/.claude/...
```

On macOS, Claude Code stores the login in the keychain, and when `CLAUDE_CONFIG_DIR` is set it suffixes the item name with the first 8 hex characters of `sha256(CLAUDE_CONFIG_DIR)`. Every account folder therefore gets its own keychain item without any work from tagteam. On Linux and Windows, the login is the `.credentials.json` inside the folder. Either way tagteam never opens it.

How the links are made:

| Entry | Windows | macOS, Linux |
|---|---|---|
| Folder | directory junction (no admin right or Developer Mode needed) | symlink |
| File | symlink if allowed, else hard link, else copy | symlink |

Some entries of `~/.claude` are never linked, because they belong to one login or one running process. They match this pattern (case-insensitive):

```
^(\.claude\.json.*|\.config\.json|backups|cache|daemon.*|debug|jobs|sessions|statsig)$
|credential|oauth|auth|\.lock|^remote-settings|policy
```

That covers the login itself, OAuth refresh locks, MCP auth caches, the background-session daemon and its jobs, the running-session registry, org policy caches and `.claude.json` backups.

The folders a resumed session needs (`projects`, `file-history`, `todos`, `plans`, `session-env`, `shell-snapshots`) are created in `~/.claude` before linking, so they are shared even on a fresh install.

## Limit detection

Claude Code appends a line to the session transcript when an API error stops a turn. For a usage limit it looks like this (fields trimmed):

```json
{
  "type": "assistant",
  "isApiErrorMessage": true,
  "isSidechain": false,
  "error": "rate_limit",
  "quotaLimits": {
    "status": "rejected",
    "resetsAt": 1789345200,
    "rateLimitType": "five_hour"
  },
  "message": {"content": [{"type": "text", "text": "You've hit your session limit · resets 2:20am (Europe/Berlin)"}]}
}
```

tagteam reads only new complete lines (it keeps a byte offset) and classifies them like this:

| Line | Result |
|---|---|
| `error: "rate_limit"`, `quotaLimits.status` is `rejected` | Limit. Reset time = `quotaLimits.resetsAt` (Unix seconds), kind = `rateLimitType` (`five_hour`, `seven_day`, `seven_day_opus`, `overage`...). |
| `error: "rate_limit"` without `quotaLimits` (older Claude Code) | Limit only if the text says "hit your", "reached your", "usage limit", "limit reached" or "out of usage". The reset time is parsed from the text ("resets 2:20am (Europe/Berlin)", "resets Dec 8, 9am (UTC)"), or set to one hour if there is none. Without those words it is short burst throttling, which Claude Code retries by itself. |
| `quotaLimits.status` is anything else (`allowed_warning`...) | Ignored: the request went through. |
| `error` is `authentication_failed`, `oauth_org_not_allowed`, `account_on_hold`, `verification_required` or `billing_error` | The account is unusable: switch, and rest it for 6 hours or until `tagteam login`. |
| `isSidechain: true` | Ignored: a subagent hit the limit. The main thread hits it next, and that line triggers the switch. |
| Any other API error (overloaded, invalid request...) | Logged to `events.log` as `api-error`, no action. |

The reading fails safe: a line tagteam does not understand never stops Claude Code. If Claude Code changes its format one day, the worst case is that no switch happens and you get plain Claude Code behavior.

## Session tracking

To read the right transcript, tagteam needs to know which session the Claude Code it launched is writing. That session changes under it with `/clear`, `/resume`, the `--resume` picker, `--continue` and `--fork-session`.

tagteam passes `--settings <file>` with one extra hook:

```json
{"hooks": {"SessionStart": [{"hooks": [{"type": "command",
  "command": "\"/path/to/python\" \"/path/to/tagteam.py\" __hook"}]}]}}
```

Hooks from all settings sources add up, so your own hooks keep running (checked on Claude Code 2.1.337). If you pass your own `--settings`, as a file or as inline JSON, tagteam adds its hook to a copy of it. On every session start (`startup`, `resume`, `clear`, `compact`), Claude Code runs the hook with a JSON payload on stdin that includes `session_id`, `transcript_path` and `source`. The hook writes them, plus the current transcript size, to `~/.tagteam/run/<pid>.session.json` (the path comes from the `TAGTEAM_SESSION` environment variable it inherits). It prints nothing, because the stdout of a `SessionStart` hook is added to the model's context, and it never fails.

Fallback: on a new session tagteam passes `--session-id <uuid4>`, and with `--resume <id>` it already knows the id. If hooks are disabled (`disableAllHooks`, or a managed policy that allows managed hooks only), it still follows that first session, and tells you once that `/clear` and `/resume` will not be followed.

## The switch

When a limit line shows up:

1. Stop Claude Code and everything it started. The npm launcher runs the native binary as a child process, so killing one process is not enough. Windows: `taskkill /PID <pid> /T /F`. macOS and Linux: `SIGTERM` to the whole tree (built from `ps`) so that Claude Code can restore the terminal, then `SIGKILL` after 5 seconds for whatever is left.
2. Restore the terminal: console input mode on Windows, `termios` on POSIX, then leave the alternate screen and reset the cursor, colors, mouse reporting, bracketed paste and the kitty keyboard protocol.
3. Record the block: the account rests until `resetsAt` plus 60 seconds. Every other name logged in to the same user in the same organization is blocked with it, since they share one quota.
4. Merge the account's config changes back into yours (see [Shared configuration](#shared-configuration)).
5. Pick the next account. If none is free, wait for the earliest reset, re-reading the state every 30 seconds, so that `tagteam unblock` in another terminal ends the wait.
6. Relaunch on the new account: `claude [your options] --effort <last> --permission-mode <last> --resume <session> "<resume note>"`.

What the relaunch keeps and drops:

- Your options are re-parsed with the option table read from `claude --help`, which tells which options take a value, an optional value or several values (commander semantics). New Claude Code flags keep working without a tagteam update.
- Dropped: your prompt (it is already in the transcript), `--resume`, `--continue`, `--session-id`, `--fork-session`, `--from-pr`, and your `--settings` (its content is already in the merged settings file).
- Carried over from the end of the transcript (last 4 MB): the effort level of the last answer (`low`, `medium`, `high`, `xhigh`, `max`) and the last permission mode (`acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`), since `/effort` and shift+tab change them during a session.
- Folder trust: Claude Code does not save the trust answer for your home folder, so a resumed session there would stop on the trust prompt. If the session got past that prompt (its transcript grew), tagteam marks the folder trusted in the next account's config and in its snapshot, so that the merge never carries that flag into your own config.
- The note sent on resume defaults to: "The previous Claude account hit its usage limit, so this session moved to another account. Continue exactly where you left off, without redoing work that is already done." `TAGTEAM_RESUME_PROMPT` changes it.

Thinking blocks are signed for the organization that produced them. Current Claude Code handles a resume under another organization by itself and keeps the transcript intact, so tagteam never rewrites a transcript.

Print mode (`-p`): stdout is captured per attempt, and only the attempt that finished without a limit reaches your stdout, so `--output-format json` stays one valid document. stdin goes to the first attempt only. With `--output-format stream-json` the output streams as it comes, cut attempt included. In print mode the transcript is read one last time after Claude Code exits, since it exits right after writing the error.

Interactive mode: if you quit Claude Code yourself, tagteam exits with its exit code. It never relaunches a session you closed.

Errors that make an account unusable (expired login and the like) also trigger a switch. With no other account free, the session stays open and tagteam tells you to run `/login` in it. That `/login` writes into the account's own folder, so it fixes that account.

## Shared configuration

`~/.claude.json` is one file that holds both shared settings (MCP servers, trusted folders, onboarding state, preferences) and account data (identity, plan, feature-flag caches). It cannot be a link, since every account needs its own identity in it. tagteam keeps one copy per account and synchronizes it.

Keys that belong to the account match this pattern (case-insensitive):

```
oauth|account|subscription|org|cache|grove|passes|overage|experiment|feature|consent|firsttoken|privacy|claudeai|extrausage
```

At launch, when no other tagteam session is using that account:

1. Merge back any changes left by an earlier session (crash recovery).
2. Account config = your config without account keys, plus the account's own account keys.
3. Save that exact content as `base-snapshot.json`.

When the last session on that account ends, every top-level key that is not an account key gets a three-way merge between the snapshot (`old`), the account copy (`mine`) and your current config (`theirs`):

```python
def merge3(old, mine, theirs):
    if mine == old: return theirs                       # the session did not touch it
    if theirs == old or theirs == mine: return mine     # only the session changed it
    if old, mine and theirs are all dicts: merge each key the same way
    else: return theirs                                 # both changed it: your config wins
```

So an MCP server added from inside a rotated session (`claude mcp add -s user`, or Claude running it), a folder trusted there or a `/config` change reaches your config and every account. Edits made meanwhile by a plain `claude` are not undone, and account data never crosses over. If your config cannot be parsed (half written), nothing is merged and the snapshot is kept for the next attempt. The write is atomic, follows `realpath` (a symlinked `~/.claude.json` stays a symlink), and the previous version is copied to `~/.tagteam/backups/` first.

Linked files of `~/.claude` need none of this. If Claude Code replaced one (an atomic save writes a new file over the link), or if links were not allowed and it is a copy, tagteam syncs it at the next launch: the newer content wins and is written back to `~/.claude`, the other version goes to `backups/` (10 copies per file name), and the link is made again.

## Account selection

1. The account given to `tagteam use NAME`, or the last one used, when a session starts.
2. Otherwise round-robin, starting after the account that just stopped.
3. If every account is blocked, the one that resets first, after a wait.

Logged-out accounts (no `oauthAccount` in their config) are skipped. Identity is the pair `(accountUuid, organizationUuid)`: a personal plan and a Team seat under the same email are two accounts, two names logged in to the same account are one.

## Concurrency and crash safety

- Several terminals can run tagteam at the same time, on the same account or on different ones. Each process registers in `~/.tagteam/run/<pid>.json`, and the files of dead processes are removed whenever the list is read.
- An account's config is rebuilt only when no other session uses it, and merged back only by the last one out. A running Claude Code never has its config rewritten under it.
- State changes take a lock file (`O_CREAT | O_EXCL`), held for milliseconds. A lock older than 30 seconds is treated as left by a crash.
- Every JSON write goes to a temporary file first, then replaces the target (retried while Windows reports the file as busy).
- A crash at any point leaves at worst a snapshot, which the next launch merges.
- While Claude Code runs, tagteam ignores `SIGINT`: Ctrl+C belongs to Claude Code. During a wait, Ctrl+C quits with exit code 130.

## Security model

- No token handling. tagteam never reads `.credentials.json` or the keychain. Login and logout are `claude auth login` and `claude auth logout` run in the account folder. Token refresh is done by Claude Code, each account in its own folder, so a refreshed token can never be overwritten by a stale copy.
- What tagteam reads from an account: `oauthAccount` in its `.claude.json` (email, account and organization ids, no secret).
- `~/.tagteam` is `chmod 700` on macOS and Linux. On Windows it inherits the private ACL of your profile.
- `backups/` holds copies of the files tagteam overwrote, `~/.claude.json` included. That file can contain MCP server environment values such as API keys. Treat `~/.tagteam` like `~/.claude` and never commit it.
- `events.log` holds account names, limit types and API error texts, never an email or a token. `tagteam status` prints emails to your terminal only.
- The hook command is the Python interpreter and the `tagteam.py` file you are running, with absolute paths. Nothing is downloaded or installed at run time.

## Design decisions and rejected alternatives

**Swapping credentials inside one config folder.** That is what most account switchers do, and how this project started. Dropped because:

- Claude Code rotates OAuth refresh tokens. A copy kept aside goes stale and ends in "Login expired", unless every refresh is captured, including those made by other windows.
- Every other `claude` window sharing the folder silently changes account too.
- Credential storage differs by OS: a file on Linux and Windows, the keychain on macOS.
- It means handling tokens at all.

Separate config folders avoid all of that, and give parallel sessions on different accounts for free.

**Rewriting transcripts to strip thinking blocks.** Thinking signatures are bound to an organization, and early versions removed those blocks before resuming elsewhere. Claude Code now handles this itself, so rewriting would only destroy data.

**Parsing the terminal output.** The TUI repaints, wraps lines and changes wording. The transcript is structured, and its error line carries the exact reset timestamp.

**Polling a usage endpoint with the account's token.** It would show the remaining quota before the limit is hit, but it needs token reads and an undocumented API. The rejected request itself is enough to switch.

**Watching every transcript of the project folder.** Another `claude` window in the same folder would trigger your rotation. The hook names the exact file of the process tagteam launched.

**A hard-coded table of Claude Code options.** It goes stale with every release. The table is read from `claude --help` (one call, cached for the process) when a relaunch needs it. A small built-in table covers the session options needed before that.

**Compacting the conversation before resuming.** The prompt cache is per organization, so the first turn on the new account writes the whole context to cache again. Compacting first saves usage on large contexts but loses detail, and Claude Code already auto-compacts near the context limit. It is left to you (`/compact`).

## Verification

| Check | How |
|---|---|
| 23 unit and integration tests | `python -m unittest discover -s tests`. A scripted fake `claude` (`tests/fake_claude.py`) writes transcripts in the real format and executes the injected `SessionStart` hook command, so the hook-to-wrapper path is exercised. Everything runs in a temporary folder. |
| The tests can fail | Five mutations, each caught by at least one test: detection disabled, a stale hook report replayed on relaunch, a deletion that follows junctions, account keys leaking into your config, no hook. |
| Real Claude Code, no login | Claude Code 2.1.337 on Windows, account folder linked to a real `~/.claude`: `claude mcp list` sees the user MCP servers, `claude plugin list` sees the installed plugins, `claude auth status` reports `loggedIn: false` (no login inherited). The real config was unchanged afterwards. |
| Real switch between two real accounts | Windows, two accounts in different organizations, print mode, Haiku. A code word was given on account 1, then a real-shaped limit line was appended to its transcript after the real turn, so no quota was burnt. tagteam blocked account 1, resumed the same session on account 2 with `--resume` and the carried effort level, and account 2 answered with the code word. stdout held only that final answer. Removing both accounts logged them out and left the base config, its login and its MCP servers unchanged. |
| Linux | The same 23 tests pass on Linux (WSL2, Python 3.12): symlinks instead of junctions, process tree stopped with `SIGTERM` then `SIGKILL`. |
| Hooks add up | With `--settings` on Claude Code 2.1.337, the injected `SessionStart` hook ran together with the user's own `SessionStart` hooks. |

Not run yet: an interactive TUI switch on the real binary (covered by the fake only; a private predecessor of this tool ran the same kill-and-resume loop daily on Windows), a run against real Claude Code on Linux, and anything on macOS (keychain separation is done by Claude Code itself). Reports are welcome.

## Limitations

- The prompt cache belongs to an organization: the first turn after a switch reads the whole context again and counts against the new account.
- A model picked with `/model` during the session is not carried over. The relaunch uses your flags and settings.
- Claude in Chrome is paired with one claude.ai account: after a switch, browser tools may say the extension is not connected.
- Remote MCP servers that use OAuth need one login per account.
- Background (`--bg`), cloud and teleport sessions run as plain `claude`.
- `--no-session-persistence` writes no transcript, so there is nothing to watch.
- In print mode with `--output-format stream-json`, the cut attempt has already been streamed.
- An account with extra usage enabled spends it before it ever hits a limit.
- Sessions started with plain `claude` are not watched.
- Do not move `~/.tagteam` after adding accounts: on macOS the keychain item name comes from the folder path. Set `TAGTEAM_HOME` before the first `add` if you want it elsewhere.
- Windows without Developer Mode: files are hard-linked, which needs `~/.claude` and `~/.tagteam` on the same volume. Otherwise they are copied and synced at each launch.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TAGTEAM_HOME` | `~/.tagteam` | Data folder. |
| `TAGTEAM_CLAUDE` | `claude` from `PATH` | Claude Code to run: a path, or a JSON list such as `["node", "/path/cli.js"]`. |
| `TAGTEAM_RESUME_PROMPT` | see [The switch](#the-switch) | Note sent to the model when a session resumes on another account. |
| `TAGTEAM_POLL` | `1` | Seconds between two transcript reads. |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | If you use a custom Claude Code folder, tagteam treats it as your config, with `.claude.json` inside it, as Claude Code does. |

Set by tagteam for the processes it starts: `CLAUDE_CONFIG_DIR` (the account folder), `TAGTEAM_BASE_DIR` and `TAGTEAM_BASE_CFG` (your real config, for nested calls), `TAGTEAM_SESSION` (where the hook writes), `TAGTEAM_CHILD=1`, and `TAGTEAM_DEPTH`, which stops a loop when the `claude` on `PATH` is itself a script that starts tagteam.

Exit codes: Claude Code's own exit code; `130` after Ctrl+C during a wait; `1` when no logged-in account is left or the session id is unknown.

## Files

```
~/.tagteam/
  accounts/<name>/        config folder of each account (links to ~/.claude, own login and config)
  run/<pid>.json          running tagteam sessions and their account
  run/<pid>.session.json  last hook report (session id, transcript path, offset)
  run/<pid>.settings.json settings passed with --settings (yours, if any, plus the hook)
  state.json              blocks {account: {until, why}} and the last account used
  events.log              start, limit, api-error and ANOMALY lines, trimmed past 1 MB
  backups/                copies of every file tagteam overwrote, 10 per name
  lock                    state lock (milliseconds)
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| A limit was hit and nothing switched | Was the session started with `tagteam`? Plain `claude` is not watched. Then check `tagteam status` and the end of `~/.tagteam/events.log`: no `limit` line means the line was not seen (hooks disabled and the session changed with `/clear`, or `--no-session-persistence`). |
| "the session hook did not run" | Hooks are disabled in your settings or by policy. Rotation follows the first session only. |
| The resumed session stops on a prompt | A first-run prompt of that account (theme, terms, data sharing). Answer it once with `tagteam use NAME`. |
| "Login expired" or "Please run /login" | `tagteam login NAME`, or `/login` inside that account's session. |
| Every account is waiting | `tagteam status` shows each reset time. `tagteam unblock` if you bought more usage. |
| Two names always switch together | They are the same account (`tagteam status` warns). Log one of them in again with another account: `tagteam login NAME --email ...`. |
| tagteam keeps starting itself | The `claude` on your `PATH` is a script that calls tagteam. Point `TAGTEAM_CLAUDE` at the real binary. |
| Browser tools "not connected" after a switch | Claude in Chrome is paired with another claude.ai account. Go back with `tagteam use NAME`, or pair the extension with this account. |

## FAQ

**Which plans does it work with?** Any login `claude auth login` supports. Rotation matters where there are usage limits: Pro, Max and Team seats.

**Does it slow Claude Code down?** Claude Code inherits the terminal directly, and tagteam reads the new bytes of one file once per second. Each launch links the folders and rewrites one JSON file.

**Can I keep using plain `claude`?** Yes. It keeps its own login and config. tagteam only reads that config and merges changes into it.

**What happens to my `~/.claude` if I uninstall?** Nothing. Account folders only hold links to it, and `tagteam remove` deletes the links, never what they point to.

**Does it switch models?** No. Only the account changes.

## Uninstall

```sh
tagteam remove work
tagteam remove personal
rm -rf ~/.tagteam          # safe once no account folder is left
pipx uninstall tagteam     # or: uv tool uninstall tagteam
```

On Windows, never delete an account folder with PowerShell 5 `Remove-Item -Recurse`: it follows directory junctions and would empty your `~/.claude`. `tagteam remove` and Explorer are safe.

## Claude Code skill

The repository is also a Claude Code plugin. Its skill teaches Claude how to run tagteam, read its state, diagnose a missed switch, and which files it must never touch:

```
/plugin marketplace add kilworks/tagteam
/plugin install tagteam@tagteam
```

## Development

```sh
git clone https://github.com/kilworks/tagteam && cd tagteam
python -m unittest discover -s tests
```

`tagteam.py` is the whole program. `tests/fake_claude.py` stands in for Claude Code, with one scripted behavior per account (`ok`, `limit`, `limit_text`, `auth`, `clear_limit`, `sidechain`), and records every call it receives. The tests never touch your real `~/.claude` or `~/.tagteam`.

## License

MIT

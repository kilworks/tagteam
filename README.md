# tagteam

When one Claude account taps out, the next one tags in.

One Claude Code session, several Claude accounts. When the account you are on hits its usage limit, the session moves to the next one and picks up exactly where it stopped. Same conversation, same context, nothing to retype.

```
$ tagteam
  ...Claude works...
[tagteam] 'work' hit its 5-hour limit (free again Tue 14:20)
[tagteam] resuming on 'personal'
  ...Claude continues the same task...
```

Single Python file, no dependencies, Windows, macOS and Linux. It never reads, copies or prints a login token.

## Read this first

Anthropic's [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) do not mention running several accounts. They do forbid sharing an account and "bypassing any of our systems or protective measures", and they describe usage limits as technical limitations of each plan. Switching accounts to keep working past a limit may be read as exactly that, and accounts can be suspended. Use only accounts you own and pay for, and decide for yourself. This project is not affiliated with Anthropic.

## Install

```sh
pipx install git+https://github.com/kilworks/tagteam
# or: uv tool install git+https://github.com/kilworks/tagteam
# or download tagteam.py and run it with: python tagteam.py
```

You need Python 3.9+ and a recent Claude Code (tested with 2.1.337).

## Set up

```sh
tagteam add work         # your browser opens: log in with the first account
tagteam add personal     # then the second one
tagteam use work         # open each account once and answer its first-run prompts
```

Add `--email you@example.com` to pre-fill the login page. If the browser logs you straight back into the account you already added, sign out of claude.ai first or open the login link in a private window. `tagteam add` warns you when two names point to the same account.

## Use

`tagteam` takes the same options as `claude`:

```sh
tagteam
tagteam "fix the failing tests"
tagteam -p "summarize this repo" --output-format json
tagteam --resume
tagteam status
```

| Command | What it does |
|---|---|
| `tagteam [claude options] [prompt]` | Start or resume a session with rotation |
| `tagteam use NAME [...]` | Same, starting on account `NAME` |
| `tagteam add NAME [--email ADDR]` | Log in a new account |
| `tagteam login NAME [--email ADDR]` | Log an account in again (expired login) |
| `tagteam status` | Accounts, limits, recent problems |
| `tagteam unblock [NAME]` | Forget a recorded limit, for example after buying more usage |
| `tagteam remove NAME` | Log out and delete an account |

Other `claude` commands (`mcp`, `plugin`, `doctor`, `update`...) run as plain `claude`.

## How it works

- **One config folder per account.** Claude Code reads its config from `CLAUDE_CONFIG_DIR`. Each account gets its own folder in `~/.tagteam/accounts/`, where everything from your `~/.claude` is linked: settings, `CLAUDE.md`, skills, plugins, hooks, transcripts. Only the login and a few caches stay per account. On macOS, Claude Code already keeps one keychain entry per config folder, so the logins never mix.
- **Shared global config.** Your `~/.claude.json` (MCP servers, trusted folders, onboarding) is copied into each account at launch, and whatever a session changes there is merged back key by key when it ends, without undoing edits made meanwhile. Account-specific fields (identity, plan, caches) never cross over.
- **Detection.** Claude Code writes a line to the transcript when a limit stops it, including the exact reset time. A `SessionStart` hook, added on the command line and never written to your settings, tells tagteam which transcript to watch, so `/clear`, `/resume` and `--continue` are followed.
- **Switch.** Claude Code is stopped, the account is marked busy until its reset, and `claude --resume <session> "<short note>"` starts on the next free account. The effort level and permission mode you had are carried over. When every account is limited, it waits for the first reset and resumes by itself.
- **Print mode.** With `-p`, only the final answer reaches stdout. The output of an attempt cut by a limit is dropped.
- **Errors that block an account** (expired login, billing, account on hold) also trigger a switch. With no other account free, the session stays open so you can run `/login` in it.

## Good to know

- The prompt cache belongs to an account, so the first turn after a switch reads the whole context again and counts against the new account's usage.
- The model comes from your flags and settings. A model picked with `/model` for this session only is not carried over.
- Claude in Chrome is paired with one claude.ai account: after a switch, browser tools may report that the extension is not connected.
- Remote MCP servers that use OAuth need one login per account.
- Background (`--bg`), cloud and teleport sessions run as plain `claude`, without rotation.
- In print mode with `--output-format stream-json`, the cut attempt has already been streamed.
- An account with extra usage turned on spends it before it ever hits a limit.
- Sessions started with plain `claude` are not watched. If your settings disable hooks, `/clear` and `/resume` inside a session are not followed (tagteam tells you).
- Do not move `~/.tagteam` after adding accounts (on macOS the keychain entry is tied to the folder path). Set `TAGTEAM_HOME` before the first `add` to put it elsewhere.

## Files

```
~/.tagteam/
  accounts/<name>/   config folder of each account (links to ~/.claude + its own login)
  state.json         limits and last account used
  events.log         switches, limits, API errors (account names only)
  backups/           copies of any file tagteam overwrote
```

Settings through environment variables: `TAGTEAM_HOME` (data folder), `TAGTEAM_CLAUDE` (path to `claude`), `TAGTEAM_RESUME_PROMPT` (note sent after a switch).

## Uninstall

Run `tagteam remove NAME` for each account, then delete `~/.tagteam` and uninstall the package. On Windows, never delete an account folder with PowerShell 5 `Remove-Item -Recurse`: it follows the folder links and would empty your `~/.claude`. `tagteam remove` is safe.

## Claude Code skill

The repo is also a Claude Code plugin with a skill that teaches Claude to run and troubleshoot tagteam:

```
/plugin marketplace add kilworks/tagteam
/plugin install tagteam@tagteam
```

## Development

```sh
python -m unittest discover -s tests
```

The tests drive a scripted fake `claude` in a temporary folder and never touch your real config.

## License

MIT

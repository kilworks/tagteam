"""Stand-in for the claude CLI in tests: writes transcripts and runs SessionStart hooks like Claude Code does.

FAKE_PLAN: JSON {account name: behavior}, the account being the basename of CLAUDE_CONFIG_DIR.
  ok           answer and exit 0
  limit        hit the 5-hour limit (exit 1 in print mode, otherwise wait to be killed)
  limit_text   same, but an older error line: no quotaLimits, reset time only in the text
  auth         login expired, then exit 3 after FAKE_AUTH_WAIT seconds
  clear_limit  /clear (new session id, hook source "clear"), then hit the limit in the new transcript
  sidechain    a subagent hits a limit (must be ignored), then answer and exit 0
FAKE_LOG: every invocation appends {"account", "args"} to this file. FAKE_UUID: account id written at login.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

HELP = """Usage: claude [options] [command] [prompt]

Options:
  --add-dir <directories...>            More directories Claude can access
  -c, --continue                        Continue the most recent conversation
  --effort <level>                      Effort level
  --fork-session                        When resuming, create a new session ID
  --model <model>                       Model for the current session
  --newflag <value>                     A flag the builtin table does not know
  -p, --print                           Print response and exit
  --permission-mode <mode>              Permission mode
  -r, --resume [value]                  Resume a conversation
  --session-id <uuid>                   Use a specific session ID
  --settings <file-or-json>             Settings file or JSON string

Commands:
  auth                                  Manage authentication
  mcp                                   Configure and manage MCP servers
  plugin|plugins                        Manage Claude Code plugins
"""

args = sys.argv[1:]
cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
account = cfg.name
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"account": account, "args": args}) + "\n")


def opt(name):
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else None


if args[:1] == ["--help"]:
    print(HELP)
    sys.exit(0)
if args[:1] in (["mcp"], ["--version"]):
    sys.exit(0)
if args[:1] == ["auth"]:
    c = cfg / ".claude.json"
    d = json.loads(c.read_text(encoding="utf-8")) if c.exists() else {}
    if args[1:2] == ["login"]:
        uid = os.environ.get("FAKE_UUID") or f"uuid-{account}"
        d["oauthAccount"] = {"accountUuid": uid, "organizationUuid": f"org-{uid}",
                             "emailAddress": f"{account}@example.com", "organizationName": "Personal"}
        (cfg / ".credentials.json").write_text('{"claudeAiOauth": {"accessToken": "fake"}}', encoding="utf-8")
    else:
        d.pop("oauthAccount", None)
        (cfg / ".credentials.json").unlink(missing_ok=True)
    c.write_text(json.dumps(d), encoding="utf-8")
    sys.exit(0)

printing = "-p" in args or "--print" in args
settings = opt("--settings")
sid = opt("--session-id") or opt("--resume") or str(uuid.uuid4())
proj = cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
proj.mkdir(parents=True, exist_ok=True)


def hook(session, source):
    for group in json.loads(Path(settings).read_text(encoding="utf-8")).get("hooks", {}).get("SessionStart", []):
        for h in group["hooks"]:
            payload = {"session_id": session, "transcript_path": str(proj / f"{session}.jsonl"), "source": source,
                       "hook_event_name": "SessionStart", "cwd": os.getcwd()}
            subprocess.run(shlex.split(h["command"]), input=json.dumps(payload).encode())  # bash-like parsing


def write(session, obj):
    with open(proj / f"{session}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(dict(obj, sessionId=session, timestamp=datetime.now(timezone.utc).isoformat())) + "\n")


def limit_line(with_quota=True, sidechain=False):
    line = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit", "isSidechain": sidechain,
            "requestId": f"req_{uuid.uuid4().hex}",
            "message": {"role": "assistant", "content": [{"type": "text", "text":
                        "You've hit your session limit · resets 2:20am (Europe/Berlin)"}]}}
    if with_quota:
        line["quotaLimits"] = {"status": "rejected", "resetsAt": int(time.time()) + int(os.environ.get("FAKE_RESET", 3600)),
                               "rateLimitType": "five_hour"}
    return line


def stop_after_limit():
    print("You've hit your session limit")
    sys.stdout.flush()
    if printing:
        sys.exit(1)
    time.sleep(60)  # an interactive session stays open at the limit
    sys.exit(9)


plan = json.loads(os.environ.get("FAKE_PLAN") or "{}").get(account, "ok")
if settings:
    hook(sid, "resume" if "--resume" in args else "startup")
write(sid, {"type": "user", "permissionMode": "plan", "message": {"role": "user", "content": "work"}})
write(sid, {"type": "assistant", "effort": "high", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}})
if plan in ("limit", "limit_text"):
    write(sid, limit_line(with_quota=plan == "limit"))
    stop_after_limit()
if plan == "clear_limit":
    new = str(uuid.uuid4())
    hook(new, "clear")
    write(new, {"type": "user", "message": {"role": "user", "content": "after clear"}})
    write(new, limit_line())
    stop_after_limit()
if plan == "auth":
    write(sid, {"type": "assistant", "isApiErrorMessage": True, "error": "authentication_failed",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Login expired · Please run /login"}]}})
    time.sleep(float(os.environ.get("FAKE_AUTH_WAIT", 2)))
    sys.exit(3)
if plan == "sidechain":
    write(sid, limit_line(sidechain=True))
print(f"answer from {account}")
sys.exit(0)

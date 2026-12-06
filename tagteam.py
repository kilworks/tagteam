#!/usr/bin/env python3
"""tagteam: one Claude Code session, several Claude accounts.

Each account gets its own Claude Code config directory (CLAUDE_CONFIG_DIR) in ~/.tagteam/accounts/<name>.
Everything in your normal ~/.claude (settings, CLAUDE.md, skills, plugins, transcripts...) is linked into it, so every
account sees the same setup and the same conversations, while each keeps its own login. tagteam never reads,
copies or prints a login token.

When the running session hits a usage limit, tagteam stops Claude Code, picks the next free account and resumes
the same conversation with `claude --resume`. When every account is limited, it waits for the first reset.
"""
import contextlib
import functools
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

__version__ = "1.0.0"

RESUME_PROMPT = os.environ.get("TAGTEAM_RESUME_PROMPT") or (
    "The previous Claude account hit its usage limit, so this session moved to another account. "
    "Continue exactly where you left off, without redoing work that is already done.")
POLL = float(os.environ.get("TAGTEAM_POLL") or 1)
MARGIN = 60  # seconds added to the announced reset time
UNKNOWN_RESET = 3600  # how long an account rests when the limit message gives no reset time
ACCOUNT_ERROR_REST = 6 * 3600  # expired login, billing problem...: retried after this, or after `tagteam login`
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# Entries of your config dir that stay per account: login, its locks and caches, background-service state, org policy.
PRIVATE = re.compile(r"(?i)^(\.claude\.json.*|\.config\.json|backups|cache|daemon.*|debug|jobs|sessions|statsig)$"
                     r"|credential|oauth|auth|\.lock|^remote-settings|policy")
# Global-config keys that belong to the logged-in account (identity, plan, org caches): never copied between accounts.
ACCOUNT_KEY = re.compile(r"(?i)oauth|account|subscription|org|cache|grove|passes|overage|experiment|feature|"
                         r"consent|firsttoken|privacy|claudeai|extrausage")
# Session folders that must be shared so that --resume, rewind and todos still work after a switch.
SHARED_DIRS = ("projects", "file-history", "todos", "plans", "session-env", "shell-snapshots")
ACCOUNT_ERRORS = {"authentication_failed", "oauth_org_not_allowed", "account_on_hold", "verification_required",
                  "billing_error"}
LABELS = {"five_hour": "5-hour limit", "seven_day": "weekly limit", "seven_day_opus": "weekly Opus limit",
          "seven_day_sonnet": "weekly Sonnet limit", "overage": "extra usage limit"}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
MODES = {"acceptEdits", "plan", "auto", "dontAsk", "bypassPermissions"}
# claude invocations that are not a session of ours: run as plain claude.
PASSTHROUGH_FLAGS = {"-h", "--help", "-v", "--version", "--bg", "--background", "--cloud", "--teleport"}
BUILTIN_COMMANDS = {"accept-program", "agents", "attach", "auth", "auto-mode", "config", "doctor", "gateway", "import",
                    "install", "logs", "mcp", "migrate-installer", "plugin", "plugins", "purge", "respawn", "rm",
                    "setup-token", "update", "upgrade"}
# Options that take values, used until `claude --help` has been read (it is, before any relaunch).
BUILTIN_OPTIONS = dict(
    {o: "one" for o in ("--session-id", "--settings", "--model", "--effort", "--permission-mode", "--output-format",
                        "--input-format", "--append-system-prompt", "--system-prompt", "--agent", "--agents",
                        "--fallback-model", "--max-turns", "-n", "--name", "--setting-sources", "--max-budget-usd",
                        "--debug-file", "--append-system-prompt-file", "--system-prompt-file")},
    **{o: "opt" for o in ("-r", "--resume", "-d", "--debug", "-w", "--worktree", "--from-pr", "--cloud", "--teleport",
                          "--remote-control", "--prompt-suggestions")},
    **{o: "many" for o in ("--add-dir", "--allowedTools", "--allowed-tools", "--disallowedTools",
                           "--disallowed-tools", "--mcp-config", "--plugin-dir", "--betas", "--tools", "--file")})
MISSING = object()
Event = namedtuple("Event", "kind what reset text")


def setup():
    """Paths, from the environment (tests call it again after changing it)."""
    global VAULT, ACCOUNTS, RUN, BACKUPS, STATE, LOCK, EVENTS, BASE, BASE_CFG
    VAULT = Path(os.environ.get("TAGTEAM_HOME") or Path.home() / ".tagteam").absolute()
    ACCOUNTS, RUN, BACKUPS = VAULT / "accounts", VAULT / "run", VAULT / "backups"
    STATE, LOCK, EVENTS = VAULT / "state.json", VAULT / "lock", VAULT / "events.log"
    # Your normal config, the one plain `claude` uses. Inside a rotated session CLAUDE_CONFIG_DIR is an account dir,
    # so the real one is passed down in TAGTEAM_BASE_*. Claude Code keeps .claude.json in the home folder only
    # when CLAUDE_CONFIG_DIR is unset.
    if os.environ.get("TAGTEAM_BASE_DIR"):
        BASE = Path(os.environ["TAGTEAM_BASE_DIR"])
        BASE_CFG = Path(os.environ.get("TAGTEAM_BASE_CFG") or Path.home() / ".claude.json")
    elif os.environ.get("CLAUDE_CONFIG_DIR", "").strip():
        BASE = Path(os.environ["CLAUDE_CONFIG_DIR"].strip()).absolute()
        BASE_CFG = BASE / ".claude.json"
    else:
        BASE, BASE_CFG = Path.home() / ".claude", Path.home() / ".claude.json"


setup()


# ---------- files ----------
def read_json(p, default=None):
    """Missing file -> default. A corrupt file raises ValueError: callers decide, nothing gets overwritten blindly."""
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(p, obj):
    """Atomic write (temporary file, then replace), retried while Windows reports the target as busy."""
    p = Path(p)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    for i in range(20):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.1)


def backup(p):
    """Copy `p` to the vault before it gets overwritten; keeps the last 10 copies of each file."""
    p = Path(p)
    BACKUPS.mkdir(parents=True, exist_ok=True)
    shutil.copy2(p, BACKUPS / f"{p.name}.{time.strftime('%Y%m%d-%H%M%S')}")
    for old in sorted(BACKUPS.glob(glob.escape(p.name) + ".*"))[:-10]:
        old.unlink()


def ensure_vault():
    for d in (ACCOUNTS, RUN, BACKUPS):
        d.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(VAULT, 0o700)  # account dirs hold logins


@contextlib.contextmanager
def locked():
    """Exclusive lock on the vault state, held for milliseconds at a time."""
    VAULT.mkdir(parents=True, exist_ok=True)
    end = time.time() + 20
    while True:
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            with contextlib.suppress(FileNotFoundError):
                if time.time() - LOCK.stat().st_mtime > 30:  # left by a crashed process
                    os.unlink(LOCK)
            if time.time() > end:
                raise SystemExit(f"tagteam: {LOCK} stays locked; delete it if no tagteam is running")
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(LOCK)


def log(kind, msg):
    """events.log: switches, limits, API errors. Account names only, never a token or an email."""
    ensure_vault()
    if EVENTS.exists() and EVENTS.stat().st_size > 1_000_000:
        EVENTS.write_text("\n".join(EVENTS.read_text(encoding="utf-8").splitlines()[-2000:]) + "\n", encoding="utf-8")
    with open(EVENTS, "a", encoding="utf-8", newline="\n") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')}\t{kind}\t{' '.join(str(msg).split())[:300]}\n")


def say(msg):
    print(f"[tagteam] {msg}", file=sys.stderr, flush=True)


def when(ts):
    return datetime.fromtimestamp(ts).strftime("%a %H:%M")


# ---------- state ----------
def load_state():
    try:
        s = read_json(STATE, {}) or {}
    except ValueError:
        s = {}
    s.setdefault("accounts", {})
    s.setdefault("last", None)
    return s


def save_state(s):
    write_json(STATE, s)


def until(s, name):
    return (s["accounts"].get(name) or {}).get("until") or 0


# ---------- accounts ----------
def account_dir(name):
    return ACCOUNTS / name


def names():
    return sorted(p.name for p in ACCOUNTS.iterdir() if p.is_dir() and NAME_RE.match(p.name)) if ACCOUNTS.exists() else []


def identity(name):
    """oauthAccount of the account's global config (email, account and org ids), or None when logged out."""
    try:
        a = (read_json(account_dir(name) / ".claude.json", {}) or {}).get("oauthAccount") or {}
    except ValueError:
        return None
    return a if a.get("accountUuid") else None


def same_account(a, b):
    """Same quota: same user in the same organization."""
    return bool(a and b) and (a.get("accountUuid"), a.get("organizationUuid")) == (
        b.get("accountUuid"), b.get("organizationUuid"))


def check_name(name):
    if not NAME_RE.match(name or ""):
        raise SystemExit(f"invalid account name {name!r}: letters, digits, '.', '_' or '-', 32 characters at most")


def claude_cmd():
    c = os.environ.get("TAGTEAM_CLAUDE")
    if c:
        return json.loads(c) if c.lstrip().startswith("[") else [c]
    p = shutil.which("claude")
    if not p:
        raise SystemExit("tagteam: `claude` is not on PATH. Install Claude Code first, "
                         "or set TAGTEAM_CLAUDE to its path.")
    return [p]


def child_env(name, session_file=None):
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(account_dir(name)), TAGTEAM_BASE_DIR=str(BASE),
               TAGTEAM_BASE_CFG=str(BASE_CFG), TAGTEAM_CHILD="1")
    if session_file:
        env["TAGTEAM_SESSION"] = str(session_file)
    return env


# ---------- shared content: links ----------
def is_link(p):
    """Symlink or Windows junction (os.readlink reads both)."""
    try:
        os.readlink(p)
        return True
    except (OSError, ValueError, NotImplementedError):
        return False


def same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def make_link(dst, src):
    if src.is_dir():
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(src), str(dst))  # needs no admin right, unlike a symlink
        else:
            os.symlink(src, dst, target_is_directory=True)
        return
    for make in (os.symlink, os.link):
        try:
            make(src, dst)
            return
        except OSError:
            pass
    shutil.copy2(src, dst)  # shortcut: a plain copy is only synced at each launch; allow symlinks or hard links to avoid it


def drop_link(p):
    """Remove a link or junction itself, never what it points to (rmdir refuses a real folder that is not empty)."""
    try:
        os.unlink(p)
    except OSError:
        os.rmdir(p)


def sync_links(d):
    """Link every shared entry of your config dir into account dir `d`. A file whose link Claude Code replaced (atomic
    save, or a copy when links are not allowed) is first synced back to your config dir, newer content winning."""
    BASE.mkdir(parents=True, exist_ok=True)
    for s in SHARED_DIRS:
        (BASE / s).mkdir(exist_ok=True)
    d.mkdir(parents=True, exist_ok=True)
    for e in list(d.iterdir()):
        if is_link(e) and not e.exists():  # its target left your config dir
            drop_link(e)
    for src in BASE.iterdir():
        if PRIVATE.search(src.name) or not src.exists():
            continue
        dst = d / src.name
        if os.path.lexists(dst) and not same_file(dst, src):
            if is_link(dst):
                drop_link(dst)
            elif src.is_file() and dst.is_file():
                if dst.stat().st_mtime > src.stat().st_mtime:
                    backup(src)
                    shutil.copy2(dst, src)
                else:
                    backup(dst)
                os.unlink(dst)
            else:
                continue  # a real folder Claude Code made here before your config dir had one: left alone
        if not os.path.lexists(dst):
            make_link(dst, src)


# ---------- shared content: global config (.claude.json) ----------
def cfg_paths(name):
    d = account_dir(name)
    return d / ".claude.json", d / "base-snapshot.json"


def read_base_cfg():
    """Your global config, or None when it cannot be parsed (then nothing is merged into it)."""
    try:
        return read_json(BASE_CFG, {}) or {}
    except ValueError:
        return None


def merge3(old, mine, theirs):
    """Three-way merge of JSON values: keep the change of whichever side changed; both changed: keep `theirs`."""
    if mine == old:
        return theirs
    if theirs == old or theirs == mine:
        return mine
    if all(isinstance(x, dict) for x in (old, mine, theirs)):
        out = {}
        for k in {**old, **mine, **theirs}:
            v = merge3(old.get(k, MISSING), mine.get(k, MISSING), theirs.get(k, MISSING))
            if v is not MISSING:
                out[k] = v
        return out
    return theirs


def merge_back(name):
    """Copy what the account's sessions changed in their global config (MCP servers, trusted folders, /config
    choices...) into yours, key by key, without undoing concurrent edits. Call under locked()."""
    cfg, snap_p = cfg_paths(name)
    try:
        snap = read_json(snap_p)
        acc = read_json(cfg, {}) or {}
    except ValueError:
        return  # snapshot kept: retried at the next launch
    base = read_base_cfg()
    if snap is None or base is None:
        return
    out = dict(base)
    for k in {**snap, **acc}:
        if ACCOUNT_KEY.search(k):
            continue
        v = merge3(snap.get(k, MISSING), acc.get(k, MISSING), base.get(k, MISSING))
        if v is MISSING:
            out.pop(k, None)
        else:
            out[k] = v
    if out != base:
        real = Path(os.path.realpath(BASE_CFG))  # keeps a symlinked ~/.claude.json a symlink
        if real.exists():
            backup(real)
        write_json(real, out)
    os.unlink(snap_p)


def trust_folder(cfg, cwd):
    """Mark `cwd` trusted. Only used once you accepted the trust prompt in this session: Claude Code does not save that
    answer for your home folder, so a resume after a switch would stop on the prompt again."""
    key = Path(cwd).as_posix() if os.name == "nt" else str(cwd)
    norm = (lambda s: s.rstrip("/").lower()) if os.name == "nt" else (lambda s: s.rstrip("/"))
    projects = cfg.setdefault("projects", {})
    key = next((k for k in projects if norm(k) == norm(key)), key)
    projects.setdefault(key, {})["hasTrustDialogAccepted"] = True


def build_config(name, trust=None):
    """Account global config = yours without its account keys + this account's own keys, saved again as a snapshot so
    that merge_back() knows later what the session changed. Call under locked()."""
    cfg, snap = cfg_paths(name)
    merge_back(name)  # changes left by a session that crashed
    base = read_base_cfg()
    if base is None:
        say(f"cannot parse {BASE_CFG}: '{name}' keeps its last copy of your config")
        return
    try:
        acc = read_json(cfg, {}) or {}
    except ValueError:
        acc = {}
    new = {k: v for k, v in base.items() if not ACCOUNT_KEY.search(k)}
    new.update({k: v for k, v in acc.items() if ACCOUNT_KEY.search(k)})
    if trust:
        trust_folder(new, trust)
    write_json(cfg, new)
    write_json(snap, new)


# ---------- running sessions ----------
def pid_alive(pid):
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32  # os.kill(pid, 0) would terminate the process on Windows
        h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def live_runs():
    """{pid: {"account": name}} of the running tagteam sessions; files of dead ones are removed."""
    out = {}
    for f in RUN.glob("*.json") if RUN.exists() else []:
        if not f.stem.isdigit():
            continue
        pid = int(f.stem)
        if pid != os.getpid() and not pid_alive(pid):
            for g in RUN.glob(f"{pid}.*"):
                g.unlink(missing_ok=True)
            continue
        with contextlib.suppress(ValueError):
            out[pid] = read_json(f, {}) or {}
    return out


def others_on(name, runs=None):
    runs = live_runs() if runs is None else runs
    return [p for p, r in runs.items() if p != os.getpid() and r.get("account") == name]


def prepare(name, trust=None):
    """Make account dir `name` ready to launch and register this process on it."""
    with locked():
        d = account_dir(name)
        sync_links(d)
        if not others_on(name):
            build_config(name, trust)
        elif trust:  # another session uses this account: only add the trust, also to the snapshot (not a change)
            for p in cfg_paths(name):
                with contextlib.suppress(ValueError):
                    c = read_json(p)
                    if c is not None:
                        trust_folder(c, trust)
                        write_json(p, c)
        write_json(RUN / f"{os.getpid()}.json", {"account": name, "since": time.time()})
        s = load_state()
        s["last"] = name
        save_state(s)


def release(name):
    """The session on `name` ended: the last one out merges the account's config changes back into yours."""
    with locked():
        if not others_on(name):
            merge_back(name)


def block(name, ts, why):
    """`name` cannot be used before `ts`, nor any other name logged in to the same account."""
    with locked():
        s, me = load_state(), identity(name)
        for n in names():
            if n == name or same_account(me, identity(n)):
                a = s["accounts"].setdefault(n, {})
                if (a.get("until") or 0) < ts:
                    a.update(until=ts, why=why)
        save_state(s)


def pick(prefer=None, after=None):
    """(account, seconds to wait): `prefer` if free, else the next free one after `after`, else the first to reset."""
    s, now = load_state(), time.time()
    ready = [n for n in names() if identity(n)]
    if not ready:
        return None, 0
    if after in ready:
        i = ready.index(after)
        ready = ready[i + 1:] + ready[:i + 1]
    if prefer in ready:
        ready.remove(prefer)
        ready.insert(0, prefer)
    free = [n for n in ready if until(s, n) <= now]
    if free:
        return free[0], 0
    n = min(ready, key=lambda x: until(s, x))
    return n, until(s, n) - now


def free_other(name):
    """Is another account (not the same login) usable right now?"""
    s, now, me = load_state(), time.time(), identity(name)
    return any(n != name and identity(n) and not same_account(me, identity(n)) and until(s, n) <= now for n in names())


def wait_for(prefer=None, after=None):
    told = False
    while True:
        name, wait = pick(prefer, after)
        if not name or wait <= 0:
            return name
        if not told:
            say(f"every account is at its limit; resuming on '{name}' at {when(time.time() + wait)} (Ctrl+C to quit)")
            told = True
        time.sleep(min(wait, 30))  # state re-read: `tagteam unblock` in another terminal ends the wait


# ---------- transcript ----------
def line_text(o):
    c = (o.get("message") or {}).get("content")
    return c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict))


def parse_reset(text, ts_iso=None):
    """Fallback when the error line has no quotaLimits: 'resets 4:20am (Europe/Berlin)' or 'resets May 16, 12pm
    (Europe/Berlin)' -> epoch seconds, or None."""
    m = re.search(r"resets\s+(?:([A-Za-z]{3,9})\s+(\d{1,2}),?\s*)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)"
                  r"(?:\s*\(([^)]+)\))?", text or "", re.I)
    if not m:
        return None
    mon, day, hh, mm, ap, tzname = m.groups()
    try:
        ts = datetime.fromisoformat(ts_iso.replace("Z", "+00:00")) if ts_iso else datetime.now(timezone.utc)
    except ValueError:
        ts = datetime.now(timezone.utc)
    tz = None
    if tzname:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tzname)
        except Exception:  # unknown zone, or no tz database (Windows without tzdata): local time
            tz = None
    local = ts.astimezone(tz) if tz else ts.astimezone()
    h = int(hh) % 12 + (12 if ap.lower() == "pm" else 0)
    try:
        cand = local.replace(hour=h, minute=int(mm or 0), second=0, microsecond=0)
        if mon:
            cand = cand.replace(month=datetime.strptime(mon[:3].title(), "%b").month, day=int(day))
            if cand <= local:
                cand = cand.replace(year=cand.year + 1)
        elif cand <= local:
            cand += timedelta(days=1)
    except ValueError:
        return None
    return cand.timestamp()


def classify(raw):
    """Transcript line -> Event("limit" | "account", ...) or None. Other API errors are only logged."""
    if b"isApiErrorMessage" not in raw:
        return None
    try:
        o = json.loads(raw)
    except ValueError:
        return None
    if not o.get("isApiErrorMessage") or o.get("isSidechain"):
        return None
    err, text, q = o.get("error"), line_text(o), o.get("quotaLimits") or {}
    if err == "rate_limit":
        if q.get("status") not in (None, "rejected"):
            return None  # a warning, the request went through
        if not q and not re.search(r"(?i)hit your|reached your|usage limit|limit reached|out of usage", text):
            return None  # short burst throttling: Claude Code retries by itself
        reset = q.get("resetsAt") or parse_reset(text, o.get("timestamp"))
        return Event("limit", q.get("rateLimitType") or "usage limit", reset, text)
    if err in ACCOUNT_ERRORS:
        return Event("account", err, None, text)
    log("api-error", f"{err}: {text}")  # kept for diagnosis (thinking signature, organization...)
    return None


class Watcher:
    """Follows the transcript of the session this process launched. The SessionStart hook names it (start, /clear,
    /resume, --continue...); without the hook, the session id we know is used."""

    def __init__(self, session_file, sid, cfg_dir):
        self.session_file, self.sid, self.cfg_dir = Path(session_file), sid, Path(cfg_dir)
        self.path, self.off, self.mtime, self.hooked, self.grew = None, 0, None, False, False
        self.find()
        if self.path:
            self.off = self.path.stat().st_size  # resumed session: its old lines are history

    def find(self):
        if self.sid and not self.path:
            hits = list((self.cfg_dir / "projects").glob(f"*/{self.sid}.jsonl"))
            if hits:
                self.path = hits[0]

    def poll(self):
        """First event in the new complete lines, or None."""
        try:
            m = self.session_file.stat().st_mtime_ns
        except OSError:
            m = None
        if m and m != self.mtime:
            self.mtime = m
            try:
                info = read_json(self.session_file)
            except ValueError:
                info = None
            if info:
                self.hooked, self.sid = True, info["session_id"]
                p = Path(info["transcript_path"])
                if not self.path or os.path.normcase(str(p)) != os.path.normcase(str(self.path)):
                    self.path, self.off = p, int(info.get("offset") or 0)
        self.find()
        if not self.path:
            return None
        try:
            size = self.path.stat().st_size
        except OSError:
            return None
        if size < self.off:
            self.off = 0
        if size == self.off:
            return None
        with open(self.path, "rb") as f:
            f.seek(self.off)
            chunk = f.read(size - self.off)
        end = chunk.rfind(b"\n")
        if end < 0:
            return None
        self.off += end + 1
        self.grew = True
        for line in chunk[:end].split(b"\n"):
            ev = classify(line)
            if ev:
                return ev
        return None


def session_modes(path):
    """Last effort level and permission mode of the transcript (changed by /effort or shift+tab during the session)."""
    effort = mode = None
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 4_000_000))
            data = f.read()
    except (OSError, TypeError):
        return None, None
    for raw in data.split(b"\n"):
        if b'"effort"' not in raw and b'"permissionMode"' not in raw:
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        if o.get("isSidechain"):
            continue
        if o.get("type") == "assistant" and isinstance(o.get("effort"), str):
            effort = o["effort"]
        if isinstance(o.get("permissionMode"), str):
            mode = o["permissionMode"]
    return effort, mode


# ---------- claude arguments ----------
def help_spec(text):
    """Options (name -> 'flag' | 'one' | 'opt' | 'many') and subcommands from `claude --help`."""
    opts, cmds, section = dict(BUILTIN_OPTIONS), set(BUILTIN_COMMANDS), None
    for line in text.splitlines():
        if line.startswith(("Options:", "Commands:", "Arguments:")):
            section = line[0]
            continue
        if section == "O":
            m = re.match(r"  (-[\w-]+(?:, -[\w-]+)*)(?: ([<\[])[^>\]]*?(\.\.\.)?[>\]])?(?:\s|$)", line)
            if m:
                kind = "flag" if not m[2] else "many" if m[3] else "one" if m[2] == "<" else "opt"
                for n in m[1].split(", "):
                    opts[n] = kind
        elif section == "C":
            m = re.match(r"  ([a-z][\w-]*(?:\|[\w-]+)*)", line)
            if m:
                cmds.update(m[1].split("|"))
    return opts, cmds


@functools.lru_cache(maxsize=None)
def claude_spec():
    try:
        out = subprocess.run(claude_cmd() + ["--help"], capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        out = ""
    return help_spec(out)


def parse_args(argv, opts):
    """claude argv -> (flags to keep on a relaunch, first-launch argv without --settings, session id, resuming?,
    --settings value, {option: values}). Like commander, an optional value takes the next word unless it starts
    with '-', and a variadic option takes every following word that does not."""
    keep, first, seen, sid, resuming, settings, i = [], [], {}, None, False, None, 0
    while i < len(argv):
        a = argv[i]
        i += 1
        if a == "--":
            first += argv[i - 1:]
            break
        if not a.startswith("-") or a == "-":
            first.append(a)  # the prompt: not sent again on a relaunch
            continue
        name, eq, inline = a.partition("=") if a.startswith("--") else (a, "", "")
        kind, vals = opts.get(name, "flag"), ([inline] if eq else [])
        if not eq:
            if kind == "one" and i < len(argv):
                vals = [argv[i]]
                i += 1
            elif kind in ("opt", "many"):
                while i < len(argv) and not argv[i].startswith("-") and (kind == "many" or not vals):
                    vals.append(argv[i])
                    i += 1
        seen[name] = vals
        token = [a] + ([] if eq else vals)
        if name == "--settings":
            settings = (vals or [None])[0]
            continue
        first += token
        if name in ("--resume", "-r", "--continue", "-c", "--from-pr"):
            resuming = True
            if name in ("--resume", "-r") and vals and UUID_RE.match(vals[0]):
                sid = vals[0]
        elif name == "--session-id":
            sid = (vals or [None])[0]
        elif name != "--fork-session":
            keep += token
    return keep, first, sid, resuming, settings, seen


def with_opt(flags, name, value):
    out, i = [], 0
    while i < len(flags):
        if flags[i] == name:
            i += 2
            continue
        if not flags[i].startswith(name + "="):
            out.append(flags[i])
        i += 1
    return out + [name, value]


def hook_cmd():
    py, me = Path(sys.executable).as_posix(), Path(os.path.abspath(__file__)).as_posix()
    return f'"{py}" "{me}" __hook'


def settings_file(user_value):
    """--settings file for claude: yours if you gave one, plus our SessionStart hook (hooks of all sources add up)."""
    s = {}
    if user_value:
        try:
            s = json.loads(user_value) if user_value.lstrip().startswith("{") else read_json(Path(user_value))
        except (OSError, ValueError) as e:
            raise SystemExit(f"tagteam: cannot read --settings {user_value}: {e}")
        if not isinstance(s, dict):
            raise SystemExit(f"tagteam: --settings {user_value} is not a JSON object")
    s.setdefault("hooks", {}).setdefault("SessionStart", []).append(
        {"hooks": [{"type": "command", "command": hook_cmd()}]})
    p = RUN / f"{os.getpid()}.settings.json"
    write_json(p, s)
    return p


def cmd_hook():
    """SessionStart hook: tell our process which transcript the session writes to. Prints nothing (stdout of a
    SessionStart hook is added to the model's context) and never fails."""
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
        out, tp = os.environ.get("TAGTEAM_SESSION"), data.get("transcript_path")
        if out and tp and data.get("session_id"):
            write_json(out, {"session_id": data["session_id"], "transcript_path": tp, "source": data.get("source"),
                             "offset": os.path.getsize(tp) if os.path.exists(tp) else 0})
    except Exception:
        pass
    return 0


# ---------- process and terminal ----------
def descendants(pid):
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    kids = {}
    for line in out.splitlines():
        p = line.split()
        if len(p) == 2 and p[0].isdigit() and p[1].isdigit():
            kids.setdefault(int(p[1]), []).append(int(p[0]))
    found, todo = [], [pid]
    while todo:
        for c in kids.get(todo.pop(), []):
            found.append(c)
            todo.append(c)
    return found


def stop(proc):
    """Stop claude and everything it started (the npm launcher runs the real binary as a child)."""
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            pids = [proc.pid] + descendants(proc.pid)
            alive = lambda p: proc.poll() is None if p == proc.pid else pid_alive(p)
            for p in pids:
                with contextlib.suppress(OSError):
                    os.kill(p, signal.SIGTERM)  # lets claude save and restore the terminal
            end = time.time() + 5
            while time.time() < end and any(alive(p) for p in pids):
                time.sleep(0.1)
            for p in pids:
                if alive(p):
                    with contextlib.suppress(OSError):
                        os.kill(p, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(10)


def term_save():
    try:
        if os.name == "nt":
            import ctypes
            k, m = ctypes.windll.kernel32, ctypes.c_uint32()
            h = k.GetStdHandle(-10)
            return ("nt", h, m.value) if k.GetConsoleMode(h, ctypes.byref(m)) else None
        import termios
        return ("posix", termios.tcgetattr(sys.stdin.fileno()))
    except Exception:
        return None


def term_restore(saved):
    """Undo what a killed TUI leaves behind: input mode, alternate screen, hidden cursor, mouse and key modes."""
    with contextlib.suppress(Exception):
        if saved and saved[0] == "nt":
            import ctypes
            k, m = ctypes.windll.kernel32, ctypes.c_uint32()
            k.SetConsoleMode(saved[1], saved[2])
            out = k.GetStdHandle(-11)
            if k.GetConsoleMode(out, ctypes.byref(m)):
                k.SetConsoleMode(out, m.value | 0x4)  # escape sequences below need VT processing
        elif saved:
            import termios
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved[1])
    if sys.stdout.isatty():
        sys.stdout.write("\x1b[?1049l\x1b[?25h\x1b[0m\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[<u\r\n")
        sys.stdout.flush()


# ---------- the session ----------
def run_session(argv, prefer=None):
    ensure_vault()
    if not any(identity(n) for n in names()):
        say("no account yet (tagteam add NAME): running plain claude")
        return subprocess.call(claude_cmd() + argv)
    keep, first_argv, sid, resuming, user_settings, seen = parse_args(argv, BUILTIN_OPTIONS)
    printing = "-p" in seen or "--print" in seen
    capture = printing and (seen.get("--output-format") or [""])[0] != "stream-json"
    if not sid and not resuming:
        sid = str(uuid.uuid4())
        first_argv = ["--session-id", sid] + first_argv  # before the argv: after a `--` it would be prompt text
    sfile = settings_file(user_settings)
    session_file = RUN / f"{os.getpid()}.session.json"
    term = term_save()
    first, prev, trust, warned, w = True, None, None, False, None
    try:
        while True:
            name = wait_for((prefer or load_state()["last"]) if first else None, prev)
            if not name:
                say("no logged-in account left (tagteam status)")
                return 1
            if first:
                cmd = first_argv
            else:
                cmd, (effort, mode) = list(claude_relaunch_flags(argv)), session_modes(w.path)
                if effort in EFFORTS:
                    cmd = with_opt(cmd, "--effort", effort)
                if mode in MODES:
                    cmd = with_opt(cmd, "--permission-mode", mode)
                cmd += ["--resume", w.sid, RESUME_PROMPT]
            prepare(name, trust)
            session_file.unlink(missing_ok=True)  # else the previous launch's hook report replays its limit line
            w = Watcher(session_file, sid if first else w.sid, account_dir(name))
            if not first:
                say(f"resuming on '{name}'")
            log("start", f"{name} session {w.sid or '?'}")
            proc = subprocess.Popen(claude_cmd() + ["--settings", str(sfile)] + cmd, env=child_env(name, session_file),
                                    stdin=subprocess.DEVNULL if printing and not first else None,
                                    stdout=subprocess.PIPE if capture else None)
            out = []
            reader = threading.Thread(target=lambda: out.append(proc.stdout.read()), daemon=True) if capture else None
            if reader:
                reader.start()
            old = signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C belongs to claude while it runs
            ev, told = None, False
            try:
                while proc.poll() is None and not ev:
                    time.sleep(POLL)
                    ev = w.poll()
                    if ev and ev.kind == "account" and not free_other(name):
                        if not told:
                            say(f"'{name}' cannot be used ({ev.text.strip()[:120]}) and no other account is free: "
                                "run /login in this session")
                            log("ANOMALY", f"{name}: {ev.what}, no other account free")
                            told = True
                        ev = None
                    if w.grew and not w.hooked and not warned:
                        say("the session hook did not run (hooks disabled?): /clear and /resume inside this session "
                            "will not be followed")
                        warned = True
                if not ev and printing:
                    ev = w.poll()  # print mode exits right after the error line
            finally:
                signal.signal(signal.SIGINT, old)
            if ev:
                stop(proc)
            else:
                proc.wait()
            if reader:
                reader.join()
            release(name)
            if not ev:
                if capture and out and out[0]:
                    sys.stdout.buffer.write(out[0])
                    sys.stdout.flush()
                return proc.returncode
            if not printing:
                term_restore(term)
            if ev.kind == "limit":
                ts = max(ev.reset or time.time() + UNKNOWN_RESET - MARGIN, time.time()) + MARGIN
                block(name, ts, ev.what)
                say(f"'{name}' hit its {LABELS.get(ev.what, ev.what)} (free again {when(ts)})")
                log("limit", f"{name}: {ev.what} until {datetime.fromtimestamp(ts).isoformat(timespec='minutes')}")
            else:
                block(name, time.time() + ACCOUNT_ERROR_REST, ev.what)
                say(f"'{name}' cannot be used ({ev.text.strip()[:120]}); fix it with: tagteam login {name}")
                log("ANOMALY", f"{name}: {ev.what}")
            if not w.sid:
                say("the session id is unknown (hooks disabled?), nothing to resume")
                return 1
            trust = os.getcwd() if w.grew else None
            prev, first = name, False
    except KeyboardInterrupt:
        return 130
    finally:
        for f in RUN.glob(f"{os.getpid()}.*"):
            f.unlink(missing_ok=True)


def claude_relaunch_flags(argv):
    return parse_args(argv, claude_spec()[0])[0]


# ---------- commands ----------
def cmd_login(name, new, extra=()):
    check_name(name)
    ensure_vault()
    if new and identity(name):
        raise SystemExit(f"'{name}' already exists. To log it in again: tagteam login {name}")
    if not new and not account_dir(name).is_dir():
        raise SystemExit(f"no account named '{name}' (tagteam add {name})")
    with locked():
        sync_links(account_dir(name))
        if not others_on(name):
            build_config(name)  # your onboarding and settings, so login does not start from a blank Claude Code
    subprocess.call(claude_cmd() + ["auth", "login", *extra], env=child_env(name))  # extra: --email ADDRESS...
    me = identity(name)
    if not me:
        raise SystemExit(f"login did not complete. Try again: tagteam login {name}")
    with locked():
        s = load_state()
        s["accounts"].pop(name, None)
        save_state(s)
    print(f"'{name}' is logged in as {me.get('emailAddress', '?')} ({me.get('organizationName') or '?'}).")
    dup = [n for n in names() if n != name and same_account(me, identity(n))]
    if dup:
        print(f"Warning: '{dup[0]}' is the same account, so both names share one usage limit. To log in another "
              f"account, sign out of claude.ai in your browser (or open the login link in a private window), then: "
              f"tagteam login {name}")
    elif new:
        print(f"Next: open it once with `tagteam use {name}` and answer any first-run prompt, so that a later "
              "switch never stops on one.")
    return 0


def cmd_remove(name):
    check_name(name)
    if not account_dir(name).is_dir():
        raise SystemExit(f"no account named '{name}'")
    if others_on(name):
        raise SystemExit(f"'{name}' is in use by a running session")
    subprocess.call(claude_cmd() + ["auth", "logout"], env=child_env(name))  # also deletes its macOS keychain item
    with locked():
        merge_back(name)
        shutil.rmtree(account_dir(name))  # unlinks links and junctions inside, never follows them (Python 3.8+)
        s = load_state()
        s["accounts"].pop(name, None)
        if s.get("last") == name:
            s["last"] = None
        save_state(s)
    print(f"removed '{name}'")
    return 0


def cmd_status():
    s, now, runs = load_state(), time.time(), live_runs()
    rows = names()
    if not rows:
        print("no account yet: tagteam add NAME")
        return 0
    for n in rows:
        me, a = identity(n), s["accounts"].get(n) or {}
        who = f"{me.get('emailAddress', '?')} ({me.get('organizationName') or '?'})" if me else "-"
        state = "free"
        if not me:
            state = f"logged out: tagteam login {n}"
        elif (a.get("until") or 0) > now:
            why = a.get("why")
            state = (f"unusable ({why}) until {when(a['until'])}: tagteam login {n}" if why in ACCOUNT_ERRORS
                     else f"{LABELS.get(why, why)} until {when(a['until'])}")
        busy = "  [in use]" if any(r.get("account") == n for r in runs.values()) else ""
        print(f"{'*' if s.get('last') == n else ' '} {n:<12} {who:<44} {state}{busy}")
    for i, n in enumerate(rows):
        for m in rows[i + 1:]:
            if same_account(identity(n), identity(m)):
                print(f"\nWarning: '{n}' and '{m}' are the same account and share one usage limit.")
    if EVENTS.exists():
        bad = [l for l in EVENTS.read_text(encoding="utf-8").splitlines() if "\tANOMALY\t" in l or "\tapi-error\t" in l]
        if bad:
            print(f"\nLast problems ({EVENTS}):")
            for l in bad[-3:]:
                print("  " + l)
    return 0


def cmd_unblock(name=None):
    with locked():
        s = load_state()
        for n in [name] if name else list(s["accounts"]):
            s["accounts"].pop(n, None)
        save_state(s)
    print(f"cleared the recorded limit of {repr(name) if name else 'every account'}")
    return 0


HELP = f"""tagteam {__version__}: one Claude Code session, several Claude accounts.
When the session hits a usage limit, it moves to the next free account and resumes the same conversation.

  tagteam [claude options] [prompt]   start or resume a session (same options as claude)
  tagteam use NAME [claude options]   same, starting on account NAME
  tagteam add NAME [--email ADDR]     log in a new account (opens your browser)
  tagteam login NAME [--email ADDR]   log an account in again (expired login...)
  tagteam status                      accounts, limits, recent problems
  tagteam unblock [NAME]              forget a recorded limit (after buying more usage...)
  tagteam remove NAME                 log out and delete an account

Other claude commands (mcp, plugin, doctor, update...) run as plain claude.
Data: {VAULT} (set TAGTEAM_HOME to move it before adding accounts)."""


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    head, rest = (argv[0], argv[1:]) if argv else (None, [])
    if head == "__hook":
        return cmd_hook()
    depth = int(os.environ.get("TAGTEAM_DEPTH") or 0)
    if depth > 3:
        raise SystemExit("tagteam: `claude` starts tagteam again. Set TAGTEAM_CLAUDE to the real claude.")
    os.environ["TAGTEAM_DEPTH"] = str(depth + 1)
    if head in ("help", "-h", "--help") and not rest:
        print(HELP)
        return 0
    if head == "--version" and not rest:
        print(f"tagteam {__version__}", flush=True)  # else it prints after claude
        return subprocess.call(claude_cmd() + ["--version"])
    commands = {"add": (-1, lambda: cmd_login(rest[0], True, rest[1:])),
                "login": (-1, lambda: cmd_login(rest[0], False, rest[1:])),
                "remove": (1, lambda: cmd_remove(rest[0])), "status": (0, cmd_status), "list": (0, cmd_status),
                "unblock": (None, lambda: cmd_unblock(*rest[:1]))}
    if head in commands and (commands[head][0] in (None, len(rest)) or commands[head][0] == -1 and rest):
        return commands[head][1]()
    if head == "use" and rest:
        check_name(rest[0])
        if not identity(rest[0]):
            raise SystemExit(f"'{rest[0]}' is not a logged-in account (tagteam status)")
        return run_session(rest[1:], prefer=rest[0])
    plain = any(a in PASSTHROUGH_FLAGS for a in argv) or (
        head and not head.startswith("-") and " " not in head
        and (head in BUILTIN_COMMANDS or head in claude_spec()[1]))
    if plain or os.environ.get("TAGTEAM_CHILD"):  # inside a rotated session: no nested rotation
        return subprocess.call(claude_cmd() + argv)
    return run_session(argv)


if __name__ == "__main__":
    sys.exit(main())

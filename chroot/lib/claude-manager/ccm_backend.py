#!/usr/bin/env python3
"""Claude Manager backend: data, actions and UI images.

Runs as root inside the Ubuntu chroot. The Termux GUI (claude-manager.py) starts it once via
`su -c "busybox chroot … python3 ccm_backend.py serve"` and talks one JSON message per line
over stdin/stdout; the backend exits by itself when stdin closes (GUI quit).

Test from a shell (as root):
  ccm_backend.py ui <tab> [png-folder]   JSON summary (+ save PNGs to the folder)
  ccm_backend.py act <name> [arg]        run one action
  ccm_backend.py log <source> [n]        read a log
  ccm_backend.py config                  settings in use on this phone (format of /etc/claude-manager.conf)
  ccm_backend.py attach <pane-pid>       attach this terminal to the chroot tmux pane (View button)
"""
import base64
import datetime as dt
import fcntl
import glob
import hashlib
import importlib.util
import io
import json
import os
import pwd
import queue
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque

DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIR)
import ccm_draw as D  # noqa: E402

VERSION = "2.0.0"
ANDROID = "/proc/1/root"
MODULE_A = "/data/adb/modules/claude_rc"          # path on the Android side (for sh via nsenter)
MODULE = ANDROID + MODULE_A                        # same path as seen from the chroot
TERMUX = ANDROID + "/data/data/com.termux/files"
SESI_PY = "/root/bin/claude-sesi.py"
LOG_DIR = "/var/log/claude-manager"
ACTION_LOG = LOG_DIR + "/actions.log"
CACHE_DIR = "/var/cache/claude-manager"
RC_OFF_FLAG = "/etc/claude-rc.disabled"
HZ = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
ANSI = re.compile(r"\x1b\[[0-9;?<>=!]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[@-Z\\-_]|[\x00-\x08\x0b-\x1f\x7f]")


# ---------------------------------------------------------------- per-device configuration
CONFIG = os.environ.get("CCM_CONFIG") or "/etc/claude-manager.conf"
CONFIG_KEYS = ("CCM_DEVICE", "CCM_USER", "CCM_RC_LOG")


def device_code():
    """Codename of this phone (beryllium, vayu, ...); vendor comes first: a custom ROM can rename the others."""
    found = {}
    for f in ("vendor/build.prop", "odm/etc/build.prop", "vendor/odm/etc/build.prop", "product/etc/build.prop",
              "system/build.prop"):
        try:
            with open(f"{ANDROID}/{f}", errors="replace") as fh:
                for l in fh:
                    k, sep, v = l.strip().partition("=")
                    if sep and v:
                        found.setdefault(k, v)
        except OSError:
            pass
    for k in ("ro.product.vendor.device", "ro.product.odm.device", "ro.product.device", "ro.build.product"):
        if found.get(k):
            return found[k].strip().lower()
    return ""


def _config():
    """KEY=VALUE lines of CONFIG (written by install.sh). A file made for another phone is ignored:
    a chroot copied from one phone to the other must not carry its settings along."""
    c = {}
    try:
        with open(CONFIG) as f:
            for l in f:
                k, sep, v = l.strip().partition("=")
                if sep and k.strip() in CONFIG_KEYS:
                    c[k.strip()] = v.strip().strip('"')
    except OSError:
        return {}
    if c.get("CCM_DEVICE") and DEVICE and c["CCM_DEVICE"] != DEVICE:
        print(f"{CONFIG} is for {c['CCM_DEVICE']}, this is {DEVICE}: ignored", file=sys.stderr)
        return {}
    return c


DEVICE = device_code()
CONF = _config()


# ---------------------------------------------------------------- basics
def _user():
    if CONF.get("CCM_USER"):
        try:
            return pwd.getpwnam(CONF["CCM_USER"])
        except KeyError:
            print(f"{CONFIG}: user {CONF['CCM_USER']} does not exist, detecting", file=sys.stderr)
    for d in sorted(glob.glob("/home/*/.claude")):
        try:
            return pwd.getpwnam(d.split("/")[2])
        except KeyError:
            pass
    return pwd.getpwnam("root")


PW = _user()
USER, HOME, UID = PW.pw_name, PW.pw_dir, PW.pw_uid
CLAUDE_BIN = f"{HOME}/.local/bin/claude"
RC_STATE = f"{HOME}/.local/state/claude-rc"
RC_LOG = CONF.get("CCM_RC_LOG") or next(
    (p for p in (f"{RC_STATE}/claude-rc.log", ANDROID + "/data/local/chroot/ksu-claude-rc.log") if os.path.exists(p)),
    f"{RC_STATE}/claude-rc.log")
try:
    TERMUX_UID = os.stat(TERMUX).st_uid
except OSError:
    TERMUX_UID = -1
try:
    ROOT_STAT = os.stat("/")
except OSError:
    ROOT_STAT = None


def _load_cs():
    """Reuse claude-sesi.py (session titles, tmux panes, device) when installed."""
    try:
        spec = importlib.util.spec_from_file_location("claude_sesi", SESI_PY)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    except Exception:
        return None


CS = _load_cs()


def read_text(path, default="", max_bytes=None):
    try:
        with open(path, "rb") as f:
            if max_bytes:
                f.seek(0, 2)
                n = f.tell()
                f.seek(max(0, n - max_bytes))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return default


def read_json(path, default=None):
    try:
        with open(path, "rb") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {} if default is None else default


def clean(s):
    return ANSI.sub("", s.replace("\r\n", "\n"))


def run_proc(args, timeout=30, env=None):
    try:
        r = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, env=env)
        return r.returncode, clean(r.stdout.decode("utf-8", "replace")).strip()
    except subprocess.TimeoutExpired:
        return -9, f"timed out ({timeout} s)"
    except OSError as e:
        return -1, str(e)


def android(cmd, timeout=30):
    """Shell command on the Android side (root, init mount namespace)."""
    env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}      # a chroot library breaks Android's linker
    return run_proc(["nsenter", "-t", "1", "-m", "--", "/system/bin/sh", "-c", cmd], timeout, env)


def user_args(cmd):
    """argv for a shell command as the Claude user (login shell: PATH from ~/.profile)."""
    cmd = f"export NO_COLOR=1 TERM=dumb; {cmd}"
    if UID == os.getuid():      # runuser's pam_keyinit drops the FBE key (ENOKEY on /data files)
        return ["bash", "-lc", cmd]
    return ["runuser", "-l", USER, "-c", cmd]


def as_user(cmd, timeout=60):
    return run_proc(user_args(cmd), timeout)


def log_action(text):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.path.exists(ACTION_LOG) and os.path.getsize(ACTION_LOG) > 512_000:
            os.replace(ACTION_LOG, ACTION_LOG + ".1")
        with open(ACTION_LOG, "a") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except OSError:
        pass


def home(p):
    p = str(p)
    return "~" + p[len(HOME):] if p == HOME or p.startswith(HOME + "/") else p


def from_home(p):
    return HOME + p[1:] if p.startswith("~") else p


def fmt_size(b):
    b = float(b or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(b)} B"
            s = f"{b:.1f}" if b < 10 else f"{b:.0f}"
            return f"{s} {unit}"
        b /= 1024


def number(n):
    n = float(n or 0)
    for limit, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= limit:
            v = n / limit
            s = f"{v:.2f}" if v < 10 else f"{v:.1f}" if v < 100 else f"{v:.0f}"
            return s + unit
    return f"{int(n)}"


def duration(seconds):
    s = int(max(0, seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60:02d}m"
    return f"{s // 86400}d {s % 86400 // 3600}h"


def ago(ts):
    if not ts:
        return "—"
    s = time.time() - ts
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} d ago"


def uptime():
    try:
        return float(read_text("/proc/uptime", "0").split()[0])
    except (ValueError, IndexError):
        return 0.0


def folder_size(path, file_limit=60000):
    """Total bytes of a folder (a single file is fine too)."""
    total = 0
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if not os.path.isdir(path) or os.path.islink(path):
        return st.st_size
    stack, n = [path], 0
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    n += 1
                    if n > file_limit:
                        return total
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def latest(pattern):
    """Newest file matching a glob pattern (or None)."""
    candidates = []
    for p in glob.glob(from_home(pattern)):
        try:
            if os.path.isfile(p):
                candidates.append((os.path.getmtime(p), p))
        except OSError:
            pass
    return max(candidates)[1] if candidates else None


# ---------------------------------------------------------------- background work
class BgCache:
    """Queue for slow jobs (folder sizes, versions, token usage). Results are cached."""

    def __init__(self):
        self.cache, self.enqueue, self.q = {}, set(), queue.Queue()
        self.lock = threading.Lock()
        threading.Thread(target=self._work, daemon=True).start()

    def fetch(self, lock, fn, age=60, default=None):
        with self.lock:
            ent = self.cache.get(lock)
            if (ent is None or time.time() - ent[0] > age) and lock not in self.enqueue:
                self.enqueue.add(lock)
                self.q.put((lock, fn))
        return ent[1] if ent else default

    def drop(self, prefix=""):
        with self.lock:
            for k in [k for k in self.cache if k.startswith(prefix)]:
                del self.cache[k]

    def busy(self):
        return bool(self.enqueue)

    def _work(self):
        while True:
            lock, fn = self.q.get()
            try:
                v = fn()
            except Exception as e:                      # one failing job must not kill the queue
                print(f"bg {lock}: {e!r}", file=sys.stderr, flush=True)
                v = None
            with self.lock:
                self.cache[lock] = (time.time(), v)
                self.enqueue.discard(lock)


BG_CACHE = BgCache()


# ---------------------------------------------------------------- processes
class Scanner:
    def __init__(self):
        self.prev, self.prev_t = {}, None
        self.history = {}
        self.procs = {}

    def scan(self):
        t = time.monotonic()
        procs = {}
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/stat", "rb") as f:
                    s = f.read().decode("utf-8", "replace")
                with open(f"/proc/{d}/cmdline", "rb") as f:
                    cmd = f.read()
                uid = os.stat(f"/proc/{d}").st_uid
            except OSError:
                continue
            if not cmd:
                continue
            r = s.rfind(")")
            f_ = s[r + 2:].split()
            try:
                p = {"pid": int(d), "comm": s[s.find("(") + 1:r], "state": f_[0], "ppid": int(f_[1]),
                     "tty": int(f_[4]), "ticks": int(f_[11]) + int(f_[12]), "nice": int(f_[16]),
                     "threads": int(f_[17]), "start": int(f_[19]), "rss": int(f_[21]) * PAGE, "uid": uid,
                     "args": cmd.rstrip(b"\0").decode("utf-8", "replace").split("\0"), "cpu": 0.0}
            except (IndexError, ValueError):
                continue
            procs[p["pid"]] = p
        dtt = None if self.prev_t is None else t - self.prev_t
        if dtt is not None and dtt >= 1.0:
            for p in procs.values():
                old = self.prev.get(p["pid"])
                if old and old[1] == p["start"]:
                    p["cpu"] = max(0.0, (p["ticks"] - old[0]) / HZ / dtt * 100)
        else:                       # interval too short (10 ms/tick resolution): reuse the previous value
            for p in procs.values():
                old = self.procs.get(p["pid"])
                if old and old["start"] == p["start"]:
                    p["cpu"] = old["cpu"]
        if dtt is None or dtt >= 1.0:
            self.prev = {p["pid"]: (p["ticks"], p["start"]) for p in procs.values()}
            self.prev_t = t
        self.procs = procs
        return procs

    def record_history(self, pids):
        for pid in pids:
            p = self.procs.get(pid)
            if p:
                self.history.setdefault(pid, deque(maxlen=40)).append(round(p["cpu"]))
        for pid in [x for x in self.history if x not in self.procs]:
            del self.history[pid]


SCANNER = Scanner()


def argv0(p):
    return os.path.basename(p["args"][0]) if p["args"] else ""


def process_age(p):
    return uptime() - p["start"] / HZ


def tty_name(n):
    if not n:
        return ""
    major, minor = (n >> 8) & 0xFFF, (n & 0xFF) | ((n >> 12) & 0xFFF00)
    if 136 <= major <= 143:
        return f"pts/{(major - 136) * 256 + minor}"
    if major == 4:
        return f"tty{minor}"
    return f"tty({major}:{minor})"


def environment(p):
    if p["uid"] == TERMUX_UID or p["args"][0].startswith("/data/data/com.termux"):
        return "termux"
    try:
        st = os.stat(f"/proc/{p['pid']}/root/")
        if ROOT_STAT and (st.st_dev, st.st_ino) == (ROOT_STAT.st_dev, ROOT_STAT.st_ino):
            return "chroot"
    except OSError:
        pass
    return "android"


def tmux_pane(pid, procs):
    """(pane pid, 'chroot'|'termux') for the tmux pane that contains pid."""
    while pid > 1:
        p = procs.get(pid)
        if not p:
            break
        try:
            exe = os.readlink(f"/proc/{p['ppid']}/exe")
        except OSError:
            exe = ""
        if exe.endswith("/tmux") or "tmux" in os.path.basename(exe):
            return pid, ("termux" if "com.termux" in exe else "chroot")
        pid = p["ppid"]
    return None, None


def children(pid, procs):
    """All descendants of pid (BFS)."""
    by_parent = {}
    for p in procs.values():
        by_parent.setdefault(p["ppid"], []).append(p)
    result, queued = [], [pid]
    while queued:
        for c in by_parent.get(queued.pop(0), []):
            result.append(c)
            queued.append(c["pid"])
    return result


# ---------------------------------------------------------------- Claude: sessions & RC
IGNORED_TITLES = {"", "Attached", "Sesi baru", "New session"}
_title_cache = [0.0, {}]
_prompt_cache = {}


def judul_rc():
    if time.time() - _title_cache[0] > 15:
        _title_cache[0] = time.time()
        try:
            _title_cache[1] = CS.judul_rc() if CS else {}
        except Exception:
            _title_cache[1] = {}
    return _title_cache[1]


def prompt_awal(sid):
    if sid not in _prompt_cache:
        try:
            _prompt_cache[sid] = CS.prompt_awal(sid) if CS else ""
        except Exception:
            _prompt_cache[sid] = ""
    return _prompt_cache[sid]


def short(text, max_bytes=40):
    text = " ".join(str(text).split())
    return text if len(text) <= max_bytes else text[:max_bytes].rsplit(" ", 1)[0] + "…"


def claude_sessions(procs):
    rc, session = [], []
    for p in procs.values():
        a = p["args"]
        a0 = argv0(p)
        if a0 == "claude" and a[1:2] == ["remote-control"]:
            parent = procs.get(p["ppid"])
            loop = bool(parent and any("claude-rc" in x for x in parent["args"]))
            rc.append({"pid": p["pid"], "loop": loop, "rss": p["rss"], "age": process_age(p)})
        elif "/claude/versions/" in a[0] or a0 == "claude":
            meta = read_json(f"{HOME}/.claude/sessions/{p['pid']}.json", {})
            name = meta.get("name", "")
            if name in IGNORED_TITLES:
                name = judul_rc().get(meta.get("bridgeSessionId", ""), "") or ""
            if name in IGNORED_TITLES:
                name = short(prompt_awal(meta.get("sessionId", "")) or "", 48) or "(no prompt yet)"
            st = meta.get("status", "?")
            if p["state"] == "T":
                st = "paused"
            pane, tmx = tmux_pane(p["pid"], procs)
            cwd = meta.get("cwd") or ""
            if not cwd:
                try:
                    cwd = os.readlink(f"/proc/{p['pid']}/cwd")
                except OSError:
                    cwd = ""
            session.append({"pid": p["pid"], "name": name, "status": st if st in ("busy", "idle", "paused") else "?",
                         "kind": "remote" if "--sdk-url" in a else "local", "rss": p["rss"], "cpu": p["cpu"],
                         "age": process_age(p), "cwd": cwd, "pane": pane, "tmux": tmx, "tty": tty_name(p["tty"]),
                         "sid": meta.get("sessionId", ""), "rcsid": meta.get("bridgeSessionId", ""),
                         "env": environment(p), "start": p["start"]})
    session.sort(key=lambda x: x["start"])
    return rc, session


# What a line of the claude-rc log says about the link to the server; the last line that matches wins.
RC_LINK = (
    ("retry", re.compile(r"Reconnecting\b")),
    ("start", re.compile(r"menjalankan:|starting:|ditolak server|claude keluar|\] berhenti|rejected|exited|stopped|giving up|Shutting down")),
    ("up", re.compile(r"Connected ·|Reconnected after|Serving /|\bReady\b")),      # "Ready" = older versions of Claude Code
)


def rc_link(text):
    """Returns "up", "retry" (connection lost, trying again) or "start" (not connected yet)."""
    for l in reversed(text.splitlines()):
        if re.search(r"\bSession (failed|disconnected)\b", l):   # one session, not the link itself
            continue
        for state, pattern in RC_LINK:
            if pattern.search(l):
                return state
    return "start"


def rc_status(procs, rc):
    off = os.path.exists(RC_OFF_FLAG) or os.path.exists(f"{MODULE}/rc_off")
    sup = read_text(f"{RC_STATE}/supervisor.pid").strip()
    running = bool(rc) or (sup.isdigit() and int(sup) in procs)
    link = rc_link(read_text(RC_LOG, max_bytes=40000)) if running else ""
    return {"off": off, "running": running, "link": link, "connected": link == "up", "loop": sum(1 for r in rc if r["loop"]),
            "orphan": sum(1 for r in rc if not r["loop"]), "sup": sup if sup.isdigit() else "",
            "module_disabled": os.path.exists(f"{MODULE}/disable"), "module_exists": os.path.isdir(MODULE)}


def rc_text(r):
    if r["off"]:
        return "OFF", "red"
    if r["connected"]:
        return "Connected", "green"
    if r["running"]:
        return "Reconnecting" if r["link"] == "retry" else "Connecting", "amber"
    return "Off", "red"


# ---------------------------------------------------------------- other agents
AGENTS_DEF = [
    dict(id="claude", name="Claude Code", vendor="Anthropic", style="claude", bin=["claude"], run_proc="claude",
         mode=[["local", "Local (tmux)", ""], ["remote", "Remote control", "--remote-control"],
               ["resume", "Resume last", "--continue"]],
         data=["~/.claude", "~/.claude.json", "~/.local/share/claude"], log=["rc"],
         version="claude --version", update="claude update",
         command=[["mcp", "MCP", "plug", "claude mcp list", 90]]),
    dict(id="antigravity", name="Antigravity CLI", vendor="Google", style="antigravity", bin=["agy"],
         exe=["/antigravity-cli/"], run_proc="agy",
         mode=[["local", "Local (tmux)", ""], ["resume", "Resume last", "-c"],
               ["remote", "Remote control", "--remote-control"], ["hub", "Web UI (--hub)", "--hub"]],
         data=["~/.gemini/antigravity-cli", "~/.config/antigravity", "~/.cache/antigravity"],
         log=["agy", "agy_crash"], version="agy --version", update="agy update",
         command=[["usage", "Quota", "gauge", "agy usage", 45], ["server", "Server", "hub", "agy server status", 30],
                   ["rc", "Remote", "radio", "agy remote-control status", 30],
                   ["conv", "Conversations", "message", "agy conversations list", 45],
                   ["mcp", "MCP", "plug", "agy mcp list", 45], ["models", "Model", "cpu", "agy models", 45]]),
    dict(id="gemini", name="Gemini CLI", vendor="Google", style="gemini", bin=["gemini"], npm="@google/gemini-cli",
         run_proc="gemini", data=["~/.gemini/settings.json", "~/.gemini/tmp"], version="gemini --version",
         update="npm i -g @google/gemini-cli@latest"),
    dict(id="codex", name="Codex CLI", vendor="OpenAI", style="codex", bin=["codex"], npm="@openai/codex",
         run_proc="codex", data=["~/.codex"], log=["codex"], version="codex --version",
         update="npm i -g @openai/codex@latest"),
    dict(id="aider", name="Aider", vendor="Aider AI", style="aider", bin=["aider"], py="aider", run_proc="aider",
         data=["~/.aider", "~/.aider.conf.yml"], version="aider --version"),
    dict(id="opencode", name="OpenCode", vendor="SST", style="opencode", bin=["opencode"], npm="opencode-ai",
         run_proc="opencode", data=["~/.local/share/opencode", "~/.config/opencode"], version="opencode --version",
         update="opencode upgrade"),
    dict(id="qwen", name="Qwen Code", vendor="Alibaba", style="qwen", bin=["qwen"], npm="@qwen-code/qwen-code",
         run_proc="qwen", data=["~/.qwen"], version="qwen --version", update="npm i -g @qwen-code/qwen-code@latest"),
    dict(id="cursor", name="Cursor Agent", vendor="Anysphere", style="cursor", bin=["cursor-agent"],
         run_proc="cursor-agent", data=["~/.cursor"], version="cursor-agent --version", update="cursor-agent update"),
    dict(id="copilot", name="Copilot CLI", vendor="GitHub", style="copilot", bin=["copilot"], npm="@github/copilot",
         run_proc="copilot", data=["~/.copilot"], version="copilot --version", update="npm i -g @github/copilot@latest"),
    dict(id="goose", name="Goose", vendor="Block", style="goose", bin=["goose"], run_proc="goose session",
         data=["~/.config/goose", "~/.local/share/goose"], version="goose --version", update="goose update"),
    dict(id="amp", name="Amp", vendor="Sourcegraph", style="amp", bin=["amp"], npm="@sourcegraph/amp",
         run_proc="amp", data=["~/.config/amp"], version="amp --version", update="npm i -g @sourcegraph/amp@latest"),
    dict(id="crush", name="Crush", vendor="Charm", style="crush", bin=["crush"], run_proc="crush",
         data=["~/.config/crush", "~/.local/share/crush"], version="crush --version"),
    dict(id="kiro", name="Kiro CLI", vendor="AWS", style="kiro", bin=["kiro-cli"], run_proc="kiro-cli",
         data=["~/.kiro"], version="kiro-cli --version"),
    dict(id="droid", name="Factory Droid", vendor="Factory", style="droid", bin=["droid"], run_proc="droid",
         data=["~/.factory"], version="droid --version"),
    dict(id="cline", name="Cline CLI", vendor="Cline", style="cline", bin=["cline"], npm="cline", run_proc="cline",
         data=["~/.cline"], version="cline --version"),
    dict(id="ollama", name="Ollama", vendor="local model server", style="ollama", bin=["ollama"],
         run_proc="ollama serve", data=["~/.ollama"], log=["ollama"], version="ollama --version", server=True),
    dict(id="llamacpp", name="llama.cpp", vendor="local model server", style="llama", bin=["llama-server"],
         run_proc="llama-server", data=[], version="llama-server --version", server=True),
]
AGENT_ID = {a["id"]: a for a in AGENTS_DEF}
NODE = {"node", "nodejs", "bun", "deno", "python", "python3"}

APPS = [["com.anthropic.claude", "Claude", "app_claude"], ["com.openai.chatgpt", "ChatGPT", "app_chatgpt"],
        ["com.google.android.apps.bard", "Gemini", "app_gemini"], ["com.microsoft.copilot", "Copilot", "app_copilot"],
        ["ai.perplexity.app.android", "Perplexity", "app_perplexity"], ["com.deepseek.chat", "DeepSeek", "app_deepseek"],
        ["ai.x.grok", "Grok", "app_grok"], ["ai.mistral.chat", "Le Chat", "app_other"]]


def folder_bin():
    hs = [HOME] + (["/root"] if HOME != "/root" else [])
    dirs = []
    for h in hs:
        dirs += [f"{h}/.local/bin", f"{h}/bin", f"{h}/.npm-global/bin", f"{h}/.bun/bin", f"{h}/.cargo/bin",
                 f"{h}/.deno/bin", f"{h}/go/bin", f"{h}/.opencode/bin"]
    dirs += ["/usr/local/bin", "/usr/bin", "/bin", "/opt/bin", "/snap/bin"]
    return dirs


def find_bin(a):
    """[(path, environment)] agent binaries in the chroot (and Termux)."""
    result = []
    for name in a["bin"]:
        for d in folder_bin():
            p = os.path.join(d, name)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                result.append((p, "chroot"))
                break
        for d in (f"{TERMUX}/usr/bin", f"{TERMUX}/home/.local/bin"):
            p = os.path.join(d, name)
            if os.path.isfile(p):
                result.append((p, "termux"))
    return result


def match_agent(a, p):
    if a["id"] == "claude":
        return False
    args = p["args"]
    a0 = argv0(p)
    if a0 in a["bin"]:
        return True
    if any(x in args[0] for x in a.get("exe", [])):
        return True
    if a0 in NODE and len(args) > 1:
        a1 = os.path.basename(args[1])
        if a1 in a["bin"]:
            return True
        if a.get("npm") and any(f"/{a['npm']}/" in x for x in args[1:3]):
            return True
        if a.get("py") and args[1:3] == ["-m", a["py"]]:
            return True
    return False


def agent_processes(a, procs):
    result = [p for p in procs.values() if match_agent(a, p) and p["pid"] != os.getpid()]
    pids = {p["pid"] for p in result}
    primary = [p for p in result if p["ppid"] not in pids]          # agent parent process (not a child/helper)
    return result, primary


def bin_version(path):
    """Version from '<bin> --version' (cached per path+mtime, run in the background)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    lock = f"version:{path}:{int(st.st_mtime)}:{st.st_size}"
    store = read_json(f"{CACHE_DIR}/versions.json", {})
    if lock in store:
        return store[lock]

    def work():
        rc, out = run_proc(["runuser", "-u", USER, "--", "env", f"HOME={HOME}", "NO_COLOR=1", "TERM=dumb",
                            f"PATH={HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin", path, "--version"], 20)
        m = re.search(r"\d+\.\d+(?:\.\d+)?(?:[-+.][0-9A-Za-z.]+)?", out)
        v = m.group(0) if m else (out.splitlines()[0][:30] if out else "?")
        d = read_json(f"{CACHE_DIR}/versions.json", {})
        d = {k: x for k, x in d.items() if not k.startswith(f"version:{path}:")}
        d[lock] = v
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(f"{CACHE_DIR}/versions.json", "w") as f:
            json.dump(d, f)
        return v
    return BG_CACHE.fetch(lock, work, 10 ** 9)


def detect_agents(procs):
    result = []
    for a in AGENTS_DEF:
        bins = find_bin(a)
        all_items, primary = agent_processes(a, procs)
        data = [p for p in (from_home(x) for x in a.get("data", [])) if os.path.exists(p)]
        if a["id"] == "claude":
            status = "installed" if bins else ("trace" if data else "no")
        else:
            status = "running" if primary else "installed" if bins else "trace" if data else "no"
        result.append({"a": a, "bins": bins, "all_items": all_items, "primary": primary, "data": data, "status": status})
    return result


def data_size(paths):
    lock = "du:" + "|".join(paths)
    return BG_CACHE.fetch(lock, lambda: sum(folder_size(p) for p in paths), 600)


LOG_SOURCES = OrderedDict([
    ("actions", ("Claude Manager actions", ACTION_LOG)),
    ("rc", ("Claude remote-control", RC_LOG)),
    ("wakelock", ("claude_rc module · wakelock", MODULE + "/wakelock.log")),
    ("boot", ("claude_rc module · boot", MODULE + "/boot.log")),
    ("agy", ("Antigravity · latest log", "~/.gemini/antigravity-cli/log/*.log")),
    ("agy_cli", ("Antigravity · cli.log", "~/.gemini/antigravity-cli/cli.log")),
    ("agy_crash", ("Antigravity · latest crash", "~/.gemini/antigravity-cli/crashes/*.log")),
    ("mcp", ("Claude · latest MCP log", "~/.cache/claude-cli-nodejs/*/mcp-logs-*/*")),
    ("codex", ("Codex · log", "~/.codex/log/*.log")),
    ("ollama", ("Ollama · server", "~/.ollama/logs/server.log")),
    ("vnc", ("VNC on-demand", "/var/log/vnc-ondemand.log")),
    ("gui", ("GUI Claude Manager (Termux)", TERMUX + "/home/.cache/claude-manager.log")),
    ("backend", ("Backend (stderr)", TERMUX + "/home/.cache/claude-manager-backend.log")),
    ("sesi_gui", ("Claude Session GUI (Termux)", TERMUX + "/home/.cache/sesi-claude-gui.log")),
    ("dmesg", ("Kernel (dmesg)", "cmd:dmesg")),
])


def path_log(src):
    if src not in LOG_SOURCES:
        return None
    pattern = LOG_SOURCES[src][1]
    if pattern.startswith("cmd:"):
        return pattern
    if any(c in pattern for c in "*?["):
        return latest(pattern)
    p = from_home(pattern)
    return p if os.path.isfile(p) else None


def source_exists():
    return [[k, v[0]] for k, v in LOG_SOURCES.items() if k == "actions" or path_log(k)]


def read_log(src, n=200, q=""):
    p = path_log(src)
    if not p:
        return {"text": "(no log yet)", "info": LOG_SOURCES.get(src, ("?", ""))[0]}
    if p == "cmd:dmesg":
        rc, out = run_proc(["dmesg"], 10)
        rows, info = out.splitlines(), "dmesg (kernel buffer)"
    else:
        st = os.stat(p)
        raw = read_text(p, max_bytes=4_000_000 if q else max(200_000, n * 400))
        rows = [l.rstrip() for l in clean(raw).splitlines()]
        info = f"{home(p)} · {fmt_size(st.st_size)} · modified {ago(st.st_mtime)}"
    result, empty = [], False
    for l in rows:                                     # collapse runs of blank lines (TUI screen logs)
        if not l.strip():
            if empty:
                continue
            empty = True
        else:
            empty = False
        result.append(l[:400])
    if q:
        ql = q.lower()
        result = [l for l in result if ql in l.lower()]
        info += f" · filter “{q}”: {len(result)} lines"
    return {"text": "\n".join(result[-n:]) or "(empty)", "info": info}


# ---------------------------------------------------------------- Claude data
def claude_info():
    s = read_json(f"{HOME}/.claude/settings.json", {})
    c = read_json(f"{HOME}/.claude.json", {})
    cr = read_json(f"{HOME}/.claude/.credentials.json", {}).get("claudeAiOauth", {})
    version = os.path.basename(os.path.realpath(CLAUDE_BIN)) if os.path.exists(CLAUDE_BIN) else "?"
    proj = c.get("projects") or {}
    mcp = sorted(set(list((c.get("mcpServers") or {}).keys()) +
                     [k for v in proj.values() for k in (v.get("mcpServers") or {}).keys()]))
    mcp += [os.path.basename(p).replace("mcp-logs-", "") for p in glob.glob(f"{HOME}/.cache/claude-cli-nodejs/*/mcp-logs-*")]
    mcp = sorted(set(mcp))
    skills = sorted(os.path.basename(p) for p in glob.glob(f"{HOME}/.claude/skills/*") if os.path.isdir(p))
    agents = sorted(os.path.basename(p)[:-3] for p in glob.glob(f"{HOME}/.claude/agents/*.md"))
    cmds = sorted(os.path.basename(p)[:-3] for p in glob.glob(f"{HOME}/.claude/commands/*.md"))
    plugins = sorted((s.get("enabledPlugins") or {}).keys())
    hooks = sorted((s.get("hooks") or {}).keys())
    memory = glob.glob(f"{HOME}/.claude/projects/*/memory/*.md")
    cmd_md = read_text(f"{HOME}/.claude/CLAUDE.md")
    perm = s.get("permissions") or {}
    return {"version": version, "s": s, "model": s.get("model") or "default", "effort": s.get("effortLevel") or "default",
            "mode": perm.get("defaultMode") or "default", "deny": len(perm.get("deny") or []),
            "allow": len(perm.get("allow") or []), "env": sorted((s.get("env") or {}).keys()),
            "package": cr.get("subscriptionType") or (c.get("oauthAccount") or {}).get("billingType") or "?",
            "tier": cr.get("rateLimitTier") or "", "expires": (cr.get("expiresAt") or 0) / 1000,
            "login": bool(cr.get("accessToken")), "method": c.get("installMethod") or "?",
            "autoupdate": not ((s.get("env") or {}).get("DISABLE_AUTOUPDATER") or c.get("autoUpdates") is False),
            "startup": c.get("numStartups", 0), "mcp": mcp, "skills": skills, "agents": agents, "cmds": cmds,
            "plugins": plugins, "hooks": hooks, "memory": len(memory), "claude_md": len(cmd_md.splitlines()),
            "project_n": len(proj)}


def list_projects():
    result = []
    for d in glob.glob(f"{HOME}/.claude/projects/*"):
        if not os.path.isdir(d):
            continue
        files = glob.glob(f"{d}/*.jsonl")
        if not files:
            continue
        mt = max(os.path.getmtime(f) for f in files)
        total = sum(os.path.getsize(f) for f in files)
        cwd = ""
        for f in sorted(files, key=os.path.getmtime, reverse=True)[:3]:
            m = re.search(r'"cwd":"([^"]+)"', read_text(f, max_bytes=None)[:200000] if os.path.getsize(f) < 2_000_000 else
                          open(f, "rb").read(200000).decode("utf-8", "replace"))
            if m:
                cwd = m.group(1)
                break
        if not cwd:
            cwd = "/" + os.path.basename(d).lstrip("-").replace("-", "/")
        result.append({"dir": d, "cwd": cwd, "n": len(files), "fmt_size": total, "mtime": mt,
                      "memory": len(glob.glob(f"{d}/memory/*.md"))})
    result.sort(key=lambda x: -x["mtime"])
    return result


def storage():
    root = f"{HOME}/.claude"
    content = []
    try:
        for e in os.scandir(root):
            content.append((folder_size(e.path), e.name))
    except OSError:
        pass
    content.sort(reverse=True)
    version = []
    for p in glob.glob(f"{HOME}/.local/share/claude/versions/*"):
        version.append((os.path.basename(p), folder_size(p)))
    can = sum(folder_size(p) for p in candidate_cache())
    return {"total": sum(x[0] for x in content), "content": content, "version": version, "cache": can}


def candidate_cache(days=7):
    limit = time.time() - days * 86400
    result = []
    for pattern in ("~/.claude/shell-snapshots/*", "~/.claude/paste-cache/*", "~/.claude/debug/*",
                 "~/.claude/telemetry/*", "~/.cache/claude-cli-nodejs/*/mcp-logs-*/*"):
        for p in glob.glob(from_home(pattern)):
            try:
                if os.path.getmtime(p) < limit:
                    result.append(p)
            except OSError:
                pass
    return result


def old_version(procs):
    use = {os.path.realpath(CLAUDE_BIN)}
    for p in procs.values():
        try:
            use.add(os.path.realpath(f"/proc/{p['pid']}/exe"))
        except OSError:
            pass
    return [p for p in glob.glob(f"{HOME}/.local/share/claude/versions/*") if os.path.realpath(p) not in use]


class Usage:
    """Tokens from transcripts ~/.claude/projects/**/*.jsonl (incremental, only files from the last 26 h)."""

    def __init__(self):
        self.file = {}

    def count(self):
        limit = time.time() - 26 * 3600
        active = set()
        for root, _, files in os.walk(f"{HOME}/.claude/projects"):
            for fn in files:
                if not fn.endswith(".jsonl"):
                    continue
                p = os.path.join(root, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_mtime < limit:
                    continue
                active.add(p)
                ent = self.file.get(p)
                if not ent or ent["ino"] != st.st_ino or st.st_size < ent["off"]:
                    ent = self.file[p] = {"ino": st.st_ino, "off": 0, "msg": {}}
                if st.st_size == ent["off"]:
                    continue
                with open(p, "rb") as f:
                    f.seek(ent["off"])
                    data = f.read()
                end = data.rfind(b"\n") + 1
                ent["off"] += end
                for line in data[:end].split(b"\n"):
                    if b'"usage"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    m = d.get("message") or {}
                    u = m.get("usage")
                    if not isinstance(u, dict):
                        continue
                    try:
                        ts = dt.datetime.fromisoformat(d.get("timestamp", "").replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        continue
                    mid = m.get("id") or d.get("uuid")
                    ent["msg"][mid] = (ts, m.get("model") or "?", u.get("input_tokens") or 0, u.get("output_tokens") or 0,
                                       u.get("cache_creation_input_tokens") or 0, u.get("cache_read_input_tokens") or 0)
        for p in [p for p in self.file if p not in active]:
            del self.file[p]
        now = time.time()
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        this_hour = now - (lt.tm_min * 60 + lt.tm_sec)
        begin = this_hour - 23 * 3600
        hours = [0] * 24
        days = {"in": 0, "out": 0, "cw": 0, "cr": 0, "message": 0}
        model = {}
        for ent in self.file.values():
            for ts, mod, i, o, cw, crr in ent["msg"].values():
                if ts >= begin:
                    hours[min(23, max(0, int((ts - begin) // 3600)))] += i + o + cw
                if ts >= midnight:
                    days["in"] += i
                    days["out"] += o
                    days["cw"] += cw
                    days["cr"] += crr
                    days["message"] += 1
                    model[mod] = model.get(mod, 0) + i + o + cw
        label = [time.strftime("%H", time.localtime(begin + i * 3600)) if i % 6 == 0 else "" for i in range(24)]
        return {"hours": hours, "label": label, "days": days, "model": model}


USAGE = Usage()


# ---------------------------------------------------------------- system
def sysf(path, default=""):
    return read_text(path, default).strip()


def battery():
    b = "/sys/class/power_supply/battery"
    try:
        percent = int(sysf(f"{b}/capacity", "0") or 0)
    except ValueError:
        percent = 0
    st = sysf(f"{b}/status", "?")
    try:
        temp = int(sysf(f"{b}/temp", "0")) / 10
    except ValueError:
        temp = 0
    try:
        current = int(sysf(f"{b}/current_now", "0")) / 1000
    except ValueError:
        current = 0
    try:
        volt = int(sysf(f"{b}/voltage_now", "0")) / 1e6
    except ValueError:
        volt = 0
    return {"percent": percent, "status": st, "charging": st in ("Charging", "Full"), "temp": temp, "current": current,
            "volt": volt, "healthy": sysf(f"{b}/health", "?"), "cycle": sysf(f"{b}/cycle_count", "")}


def memory():
    m = {}
    for l in read_text("/proc/meminfo").splitlines():
        k, _, v = l.partition(":")
        try:
            m[k] = int(v.split()[0]) * 1024
        except (IndexError, ValueError):
            pass
    return m


def cpu_info():
    result = []
    name = {0: "Little", 1: "Big", 2: "Prime"}
    pol = sorted(glob.glob("/sys/devices/system/cpu/cpufreq/policy*"), key=lambda x: int(re.sub(r"\D", "", x) or 0))
    for i, p in enumerate(pol):
        try:
            cur = int(sysf(f"{p}/scaling_cur_freq", "0")) / 1000
            mx = int(sysf(f"{p}/cpuinfo_max_freq", "0")) / 1000
            lim = int(sysf(f"{p}/scaling_max_freq", "0")) / 1000
        except ValueError:
            continue
        result.append({"name": name.get(i, f"Cluster {i}") if len(pol) == 3 else f"Cluster {i}",
                      "cpus": sysf(f"{p}/related_cpus").replace(" ", ","), "cur": cur, "max": mx, "lim": lim})
    return result


_zone = []


def cpu_temp():
    if not _zone:
        for z in glob.glob("/sys/class/thermal/thermal_zone*"):
            t = sysf(f"{z}/type").lower()
            if "cpu" in t and "usr" in t or t.startswith("cpu"):
                _zone.append(z)
        if not _zone:
            _zone.append("")
    value = []
    for z in _zone:
        if z:
            try:
                v = int(sysf(f"{z}/temp", "0"))
                value.append(v / 1000 if v > 1000 else v)
            except ValueError:
                pass
    return max(value) if value else 0


def ip_iface(name):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        a = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))
        s.close()
        return socket.inet_ntoa(a[20:24])
    except OSError:
        return ""


def network():
    result = {"wlan": "", "tun": "", "mobile": False}
    for n in os.listdir("/sys/class/net"):
        up = sysf(f"/sys/class/net/{n}/operstate") in ("up", "unknown")
        if n == "wlan0" and up:
            result["wlan"] = ip_iface(n)
        elif n.startswith("tun") and up:
            result["tun"] = f"{n} {ip_iface(n)}".strip()
        elif n.startswith("rmnet_data") and sysf(f"/sys/class/net/{n}/operstate") == "up" and ip_iface(n):
            result["mobile"] = True
    return result


def port_listening(port):
    hx = f":{port:04X} "
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        for l in read_text(f).splitlines()[1:]:
            parts = l.split()
            if len(parts) > 3 and parts[1].endswith(hx.strip()) and parts[3] == "0A":
                return True
    return False


def port_open(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, port), 0.3):
            return True
    except OSError:
        return False


def rc_module():
    if not os.path.isdir(MODULE):
        return None
    conf = {}
    for l in read_text(f"{MODULE}/config.conf").splitlines():
        k, _, v = l.partition("=")
        if k.strip() and not k.startswith("#"):
            conf[k.strip()] = v.strip().strip('"')
    pid = sysf(f"{MODULE}/run/service.pid")
    return {"disabled": os.path.exists(f"{MODULE}/disable"), "off": os.path.exists(f"{MODULE}/rc_off"),
            "service": pid if pid.isdigit() and os.path.exists(f"/proc/{pid}") else "",
            "wl": sysf(f"{MODULE}/run/wakelock") or sysf(f"{MODULE}/.wl_state") or "?",
            "power": sysf(f"{MODULE}/run/power") or "?", "desc": sysf(f"{MODULE}/run/desc"),
            "pulse": conf.get("PULSE_ENABLED") == "1", "saver": conf.get("SAVER_ENABLED") == "1",
            "pulse_int": conf.get("PULSE_INTERVAL", "?"),
            "wl_lock": [w for w in read_text("/sys/power/wake_lock").split() if w.startswith("claude")]}


PROP_KEYS = ["ro.build.version.release", "ro.build.version.security_patch", "ro.product.model",
              "ro.product.marketname", "ro.crdroid.build.version", "ro.modversion", "ro.lineage.version",
              "ro.build.display.id"]


def _getprop():
    rc, out = android("; ".join(f"echo \"{k}=$(getprop {k})\"" for k in PROP_KEYS), 15)
    return dict(l.split("=", 1) for l in out.splitlines() if "=" in l)


def android_info():
    return BG_CACHE.fetch("getprop", _getprop, 3600, {}) or {}


def device_name():
    return DEVICE or socket.gethostname()


def vnc_status():
    if not os.path.exists("/usr/local/bin/vnc"):
        return None
    rc, out = run_proc(["/usr/local/bin/vnc", "status"], 20)
    d = {}
    for l in out.splitlines():
        k, _, v = l.partition(":")
        d[k.strip().lower()] = v.strip()
    return d


# ---------------------------------------------------------------- jobs (long-running actions)
def job_elapsed(t):
    return f"{t:.1f} s" if t < 60 else duration(t)


class Job:
    _n = 0
    all_items = {}

    def __init__(self, title):
        self.finished_at = None
        Job._n += 1
        self.id = Job._n
        self.title = title
        self.rows = deque(maxlen=600)
        self.done, self.rc, self.begin = False, None, time.time()
        Job.all_items[self.id] = self
        for k in [k for k in Job.all_items if k < self.id - 20]:
            del Job.all_items[k]

    def write_out(self, s):
        for l in clean(s).splitlines():
            self.rows.append(l[:500])

    def run_cmd(self, args, timeout=600, end=None):
        def work():
            try:
                pr = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, start_new_session=True)
                limit = time.time() + timeout
                fd = pr.stdout.fileno()
                os.set_blocking(fd, False)
                remaining = b""
                while True:
                    try:
                        data = os.read(fd, 65536)
                    except BlockingIOError:
                        data = None
                    if data:
                        remaining += data
                        *full, remaining = remaining.split(b"\n")
                        for l in full:
                            self.write_out(l.decode("utf-8", "replace"))
                    elif data == b"" and pr.poll() is not None:
                        break
                    else:
                        if time.time() > limit:
                            os.killpg(pr.pid, signal.SIGKILL)
                            self.write_out(f"⚠ timed out ({timeout} s), stopped")
                            break
                        time.sleep(0.15)
                if remaining:
                    self.write_out(remaining.decode("utf-8", "replace"))
                self.rc = pr.wait()
            except Exception as e:
                self.write_out(f"failed: {e}")
                self.rc = -1
            if end:
                try:
                    end(self)
                except Exception as e:
                    self.write_out(f"failed: {e}")
            self.finished_at = time.time()
            self.done = True
            log_action(f"{self.title}: done (exit {self.rc})")
        threading.Thread(target=work, daemon=True).start()
        return self

    def status(self):
        return {"title": self.title, "text": "\n".join(self.rows) or "…", "done": self.done, "rc": self.rc,
                "duration": job_elapsed((self.finished_at or time.time()) - self.begin)}


def job_user(title, cmd, timeout=600, end=None):
    t = Job(title)
    t.write_out(f"$ {cmd}")
    return t.run_cmd(user_args(cmd), timeout, end)


def job_root(title, args, timeout=300, end=None):
    t = Job(title)
    t.write_out("$ " + " ".join(args))
    return t.run_cmd(args, timeout, end)


# ---------------------------------------------------------------- shared data per refresh
def collect():
    procs = SCANNER.scan()
    rc, session = claude_sessions(procs)
    agent = detect_agents(procs)
    pids = [s["pid"] for s in session] + [p["pid"] for g in agent for p in g["primary"]]
    SCANNER.record_history(pids)
    mem = memory()
    return {"procs": procs, "rc": rc, "session": session, "rcs": rc_status(procs, rc), "agent": agent, "mem": mem,
            "bat": battery()}


def choice(d):
    ag = [[g["a"]["id"], g["a"]["name"]] for g in d["agent"]
          if g["a"].get("run_proc") and any(e == "chroot" for _, e in g["bins"])]
    folder = []
    for p in [f"{HOME}/workspace", HOME] + [x["cwd"] for x in (BG_CACHE.fetch("project", list_projects, 120, []) or [])] + \
            sorted(glob.glob(f"{HOME}/projects/*/")) + sorted(glob.glob(f"{HOME}/workspace/*/")):
        p = p.rstrip("/") or "/"
        if os.path.isdir(p) and (p == HOME or p.startswith(HOME + "/")) and home(p) not in folder:
            folder.append(home(p))
    mode = {a["id"]: [[m[0], m[1]] for m in a.get("mode", [["local", "Local (tmux)", ""]])] for a in AGENTS_DEF}
    return {"agent": ag, "folder": folder[:14], "mode": mode, "log": source_exists()}


# ---------------------------------------------------------------- UI builders
class UI:
    def __init__(self, have):
        self.have = have
        self.render_n = 0

    def img(self, k, kind, param, act=None, ask=None, ask2=None, danger=True):
        h = hashlib.md5(json.dumps([kind, param, D.VERSION], sort_keys=True, ensure_ascii=False,
                                   default=str).encode()).hexdigest()[:16]
        it = {"k": k, "t": "img", "h": h}
        if act:
            it["act"] = act
        if ask:
            it["ask"], it["ask2"], it["danger"] = ask, ask2 or "", danger
        if h not in self.have:
            im = D.render(kind, param)
            buf = io.BytesIO()
            im.save(buf, "PNG", compress_level=3)
            it["png"] = base64.b64encode(buf.getvalue()).decode()
            it["w"], it["hp"] = im.size
            self.render_n += 1
            self.have.add(h)
        return it

    def row(self, k, items):
        return {"k": k, "t": "row", "items": items}

    def text(self, k, s, size=12, color="#9AA3B2", sel=True):
        return {"k": k, "t": "text", "s": s, "size": size, "c": color, "sel": sel}

    def tiles(self, k, specs, h=200):
        """specs: dict(i=icon, l=label, c=color, act=, ask=, ask2=, sub=, st=, inactive=, style=)."""
        n = len(specs)
        out = []
        for i, s in enumerate(specs):
            param = {"icon_name": s["i"], "label": s["l"], "c": s.get("c", "orange"), "pos": [i, n], "h": h}
            for a, b in (("sub", "sub"), ("st", "status"), ("inactive", "inactive"), ("style", "style")):
                if s.get(a):
                    param[b] = s[a]
            act = None if s.get("inactive") else s.get("act")
            out.append(self.img(f"{k}_{i}", "tile", param, act, None if s.get("inactive") else s.get("ask"),
                                s.get("ask2"), s.get("danger", True)))
        return self.row(k, out)

    def section(self, k, title, icon, c="orange", right=None):
        p = {"title": title, "icon_name": icon, "c": c}
        if right:
            p["right"] = right
        return self.img(k, "section", p)


TABS = [["overview", "Overview", "dashboard"], ["session", "Sessions", "terminal"], ["agent", "Agents", "bot"],
        ["claude", "Claude", "spark"], ["log", "Log", "log"], ["system", "System", "cpu"]]


def balance(entries, max_bytes=4):
    """Split tiles into rows as even as possible (9 -> 3+3+3, 5 -> 3+2)."""
    if not entries:
        return []
    rows = -(-len(entries) // max_bytes)
    per = -(-len(entries) // rows)
    return [entries[i:i + per] for i in range(0, len(entries), per)]


def warning(d):
    out = []
    r = d["rcs"]
    if r["orphan"]:
        out.append(["caution", f"{r['orphan']} orphaned remote-control — tap Tidy up"])
    if r["off"]:
        out.append(["info", "Remote control OFF" + (" · claude_rc module disabled in KernelSU" if r["module_disabled"] else "")])
    elif r["running"] and not r["connected"]:
        out.append(["caution", "Remote control lost the connection, trying again" if r["link"] == "retry" else
                    "Remote control not connected to the server yet"])
    b = d["bat"]
    if b["percent"] <= 15 and not b["charging"]:
        out.append(["danger", f"Battery {b['percent']}% and not charging"])
    if b["temp"] >= 42:
        out.append(["danger" if b["temp"] >= 46 else "caution", f"Battery hot {b['temp']:.1f}°C"])
    av = d["mem"].get("MemAvailable", 0)
    if av and av < 600 * 2 ** 20:
        out.append(["caution", f"Available RAM down to {fmt_size(av)}"])
    try:
        st = os.statvfs("/")
        free = st.f_bavail * st.f_frsize
        if free < 2 * 2 ** 30:
            out.append(["caution", f"Free space down to {fmt_size(free)}"])
    except OSError:
        pass
    for s in d["session"]:
        if s["status"] == "paused":
            out.append(["info", f"Session “{short(s['name'], 30)}” is paused"])
    for g in d["agent"]:
        for p in g["primary"]:
            if p["state"] == "T":
                out.append(["info", f"{g['a']['name']} (PID {p['pid']}) is paused"])
    return out


def session_card_param(s, agent="Claude Code"):
    return {"s": {"name": s["name"], "status": s["status"], "kind": s["kind"], "ram": fmt_size(s["rss"]),
                  "cpu": round(s["cpu"]), "age": duration(s["age"]), "cwd": home(s["cwd"]), "pid": s["pid"],
                  "tmux": s.get("tmux") or "", "tty": s.get("tty") or "", "agent": agent,
                  "history": list(SCANNER.history.get(s["pid"], [])) or [0]}}


def b_overview(u, d, options):
    s, r = d["session"], d["rcs"]
    sib = sum(1 for x in s if x["status"] == "busy")
    rt, rcw = rc_text(r)
    running = [g for g in d["agent"] if g["a"]["id"] != "claude" and g["primary"]]
    ram_cl = sum(x["rss"] for x in s) + sum(x["rss"] for x in d["rc"])
    m = d["mem"]
    tot, av = m.get("MemTotal", 1), m.get("MemAvailable", 0)
    b = d["bat"]
    pk = BG_CACHE.fetch("use", USAGE.count, 120)
    if pk:
        h = pk["days"]
        tok, tok_sub = number(h["in"] + h["out"] + h["cw"]), f"out {number(h['out'])} · {h['message']} messages"
    else:
        tok, tok_sub = "…", "counting"
    items = [
        u.row("kpi1", [
            u.img("kpi_sessions", "kpi", {"icon_name": "terminal", "c": "orange", "label": "Claude sessions", "value": str(len(s)),
                                      "sub": f"{sib} busy · {len(s) - sib} ready" if s else "no sessions", "pos": [0, 2]},
                  "tab:session"),
            u.img("kpi_rc", "kpi", {"icon_name": "radio", "c": rcw, "label": "Remote Control", "value": rt,
                                    "value_c": D.color(rcw), "pos": [1, 2],
                                    "sub": f"{r['loop']} loops · {r['orphan']} orphaned" if r["running"] else
                                    ("turned off" if r["off"] else "supervisor down")}, "tab:session")]),
        u.row("kpi2", [
            u.img("kpi_agen", "kpi", {"icon_name": "bot", "c": "violet", "label": "Other agents",
                                      "value": f"{len(running)} running" if running else "none",
                                      "sub": ", ".join(g["a"]["name"] for g in running) or
                                      f"{sum(1 for g in d['agent'] if g['status'] in ('installed', 'running') and g['a']['id'] != 'claude')} installed",
                                      "pos": [0, 2]}, "tab:agent"),
            u.img("kpi_ram", "kpi", {"icon_name": "database", "c": "blue", "label": "RAM Claude", "value": fmt_size(ram_cl),
                                     "sub": f"available {fmt_size(av)} of {fmt_size(tot)}", "frac": 1 - av / tot,
                                     "pos": [1, 2]}, "tab:system")]),
        u.row("kpi3", [
            u.img("kpi_bat", "kpi", {"icon_name": "battery", "c": "green" if b["percent"] > 20 else "red",
                                     "label": "Battery", "value": f"{b['percent']}%",
                                     "sub": f"{b['temp']:.1f}°C · {'charging' if b['charging'] else 'not charging'}",
                                     "frac": b["percent"] / 100, "pos": [0, 2]}, "tab:system"),
            u.img("kpi_tok", "kpi", {"icon_name": "chart", "c": "amber", "label": "Tokens today", "value": tok,
                                     "sub": tok_sub, "pos": [1, 2]}, "tab:claude")]),
    ]
    w = warning(d)
    if w:
        items.append(u.img("warning", "warning", {"items": w}))
    items.append(u.section("sec_actions", "Quick actions", "zap"))
    ic = claude_info_cache()
    items.append(u.tiles("actions1", [
        dict(i="plus", l="New session", c="orange", act="tab:session"),
        dict(i="refresh", l="Restart RC", c="blue", act="be:rc_restart", ask="Restart remote control?",
             ask2="All remote sessions connected to the Claude app will drop and reconnect.",
             inactive=r["off"]),
        dict(i="power", l="RC " + ("ON" if r["off"] else "OFF"), c="green" if r["off"] else "red",
             act="be:rc_onoff", st=D.RED if r["off"] else D.GREEN,
             ask=None if r["off"] else "Turn off remote control?",
             ask2="Remote sessions drop; the claude_rc module stops holding the wakelock."),
        dict(i="sparkles", l="Tidy RC", c="violet", act="be:rc_tidy", sub=f"{r['orphan']} orphaned",
             inactive=not r["orphan"]),
    ]))
    items.append(u.tiles("actions2", [
        dict(i="download", l="Update", c="cyan", sub=ic.get("version", ""), act="be:claude_update",
             ask="Update Claude Code now?", ask2="Runs `claude update` as " + USER + ".", danger=False),
        dict(i="activity", l="Check phone", c="pink", act="be:check_phone", inactive=not os.path.exists(f"{HOME}/bin/cek-hp")),
        dict(i="log", l="Log RC", c="amber", act="ui:log:rc"),
        dict(i="refresh", l="Refresh", c="teal", act="ui:load"),
    ]))
    items.append(u.section("sec_act", "Recent activity", "clock", "muted"))
    recent = [l for l in read_text(ACTION_LOG, max_bytes=20000).splitlines() if l.strip()][-6:]
    items.append(u.text("recent", "\n".join(recent) or "No actions yet.", 12))
    return {"overview.main": items}


def claude_info_cache():
    return BG_CACHE.fetch("claude_info", claude_info, 20, {}) or {}


def b_sessions(u, d, options):
    pl = choice(d)
    ag = options.get("agent") or "claude"
    a = AGENT_ID.get(ag, AGENT_ID["claude"])
    md = dict((m[0], m[1]) for m in a.get("mode", [["local", "Local (tmux)", ""]]))
    sub = f"{a['name']} · {options.get('folder') or (pl['folder'][0] if pl['folder'] else '~')} · " \
          f"{md.get(options.get('mode'), next(iter(md.values())))}"
    top = [u.section("sec_new", "New session", "plus", "orange", "pick agent · folder · mode")]
    begin = [u.img("begin", "wide_buttons", {"icon_name": "play", "label": "Start session", "sub": sub, "c": "orange"},
                   "ui:begin")]
    s = d["session"]
    main = [u.section("sec_sessions", "Claude sessions", "terminal", "orange",
                    f"{len(s)} sessions · {fmt_size(sum(x['rss'] for x in s))}" if s else "none")]
    if not s:
        main.append(u.img("empty", "empty", {"icon_name": "terminal", "title": "No Claude sessions",
                                                "sub": "Start a new session with the button above"}))
    for x in s:
        k = f"s{x['pid']}"
        nm = short(x["name"], 34)
        main.append(u.img(k, "session_card", session_card_param(x), f"be:session_detail:{x['pid']}"))
        pause = x["status"] == "paused"
        main.append(u.tiles(k + "t", [
            dict(i="eye", l="View", c="blue", act=f"ui:view:{x['pane']}:{x['tmux']}", inactive=not x["pane"]),
            dict(i="info", l="Detail", c="cyan", act=f"be:session_detail:{x['pid']}"),
            dict(i="play" if pause else "pause", l="Resume" if pause else "Pause", c="green" if pause else "amber",
                 act=f"be:proc_{'resume' if pause else 'pause'}:{x['pid']}"),
            dict(i="stop", l="Close", c="orange", act=f"be:session_close:{x['pid']}", ask=f"Close session “{nm}”?",
                 ask2=f"PID {x['pid']} gets SIGTERM (normal exit). Conversation history is kept."),
            dict(i="kill", l="Kill", c="red", act=f"be:session_kill:{x['pid']}", ask=f"Force-kill “{nm}”?",
                 ask2=f"PID {x['pid']} and everything it started get SIGKILL. Use only if the session is stuck."),
        ], h=164))
    other = [(g, p) for g in d["agent"] if g["a"]["id"] != "claude" for p in g["primary"]]
    if other:
        main.append(u.section("sec_other", "Other agent sessions", "bot", "violet", f"{len(other)} processes"))
        for g, p in other:
            k = f"a{p['pid']}"
            pane, tmx = tmux_pane(p["pid"], d["procs"])
            cwd = ""
            try:
                cwd = os.readlink(f"/proc/{p['pid']}/cwd")
            except OSError:
                pass
            all_items = [p] + children(p["pid"], d["procs"])
            x = {"name": g["a"]["name"], "status": "paused" if p["state"] == "T" else ("busy" if p["cpu"] >= 5 else "idle"),
                 "kind": "local", "rss": sum(q["rss"] for q in all_items), "cpu": sum(q["cpu"] for q in all_items),
                 "age": process_age(p), "cwd": cwd, "pid": p["pid"], "tmux": tmx, "tty": tty_name(p["tty"])}
            main.append(u.img(k, "session_card", session_card_param(x, " ".join(p["args"])[:40]), f"be:proc_detail:{p['pid']}"))
            pause = p["state"] == "T"
            main.append(u.tiles(k + "t", [
                dict(i="eye", l="View", c="blue", act=f"ui:view:{pane}:{tmx}", inactive=not pane),
                dict(i="info", l="Detail", c="cyan", act=f"be:proc_detail:{p['pid']}"),
                dict(i="play" if pause else "pause", l="Resume" if pause else "Pause", c="green" if pause else "amber",
                     act=f"be:proc_{'resume' if pause else 'pause'}:{p['pid']}"),
                dict(i="stop", l="Close", c="orange", act=f"be:proc_close:{p['pid']}",
                     ask=f"Close {g['a']['name']} (PID {p['pid']})?", ask2="Sends SIGTERM."),
                dict(i="kill", l="Kill", c="red", act=f"be:proc_kill:{p['pid']}",
                     ask=f"Force-kill {g['a']['name']} (PID {p['pid']})?", ask2="Sends SIGKILL."),
            ], h=164))
    r = d["rcs"]
    rt, rcw = rc_text(r)
    rcx = [u.section("sec_rc", "Remote Control", "radio", rcw, rt)]
    mod = rc_module() or {}
    rows = [["Status", rt, rcw],
             ["Supervisor", f"PID {r['sup']}" if r["sup"] else "not running", None],
             ["Remote-control processes", f"{r['loop']} loops · {r['orphan']} orphaned", "amber" if r["orphan"] else None],
             ["claude_rc KSU module", ("disabled" if mod.get("disabled") else "active") if mod else "none",
              "amber" if mod.get("disabled") else None],
             ["Wakelock", ", ".join(mod.get("wl_lock") or []) or "not held", None]]
    rcx.append(u.img("rc_kv", "kv_card", {"title": "claude-rc", "icon_name": "radio", "c": rcw, "rows": rows,
                                          "right": [rt, rcw]}))
    rcx.append(u.tiles("rc_t", [
        dict(i="power", l="RC " + ("ON" if r["off"] else "OFF"), c="green" if r["off"] else "red", act="be:rc_onoff",
             st=D.RED if r["off"] else D.GREEN, ask=None if r["off"] else "Turn off remote control?",
             ask2="Remote sessions drop; the module stops holding the wakelock."),
        dict(i="refresh", l="Restart", c="blue", act="be:rc_restart", inactive=r["off"], ask="Restart remote control?",
             ask2="All remote sessions drop and reconnect."),
        dict(i="sparkles", l="Tidy up", c="violet", act="be:rc_tidy", inactive=not r["orphan"]),
        dict(i="log", l="Log RC", c="amber", act="ui:log:rc"),
    ]))
    return {"session.top": top, "session.begin": begin, "session.main": main, "session.rc": rcx}


def b_agents(u, d, options):
    present = [g for g in d["agent"] if g["status"] != "no"]
    running = sum(1 for g in present if g["primary"])
    items = [u.section("sec_agents", "AI agents on this device", "bot", "violet",
                     f"{sum(1 for g in present if g['bins'])} installed · {running} running")]
    ic = claude_info_cache()
    for g in present:
        a = g["a"]
        k = f"ag_{a['id']}"
        rows = []
        if g["bins"]:
            p0, env = g["bins"][0]
            v = bin_version(p0) if env == "chroot" else "(Termux)"
            rows.append(["Version", v or "checking…", None])
            rows.append(["Location", home(p0) + (" (Termux)" if env == "termux" else ""), None])
        if g["data"]:
            sz_ = data_size(g["data"])
            rows.append(["Data", home(g["data"][0]) + (f" · {fmt_size(sz_)}" if sz_ is not None else " · …"), None])
        lg = [s for s in a.get("log", []) if path_log(s)]
        if lg:
            pth = path_log(lg[0])
            rows.append(["Log", f"{os.path.basename(pth)} · {ago(os.path.getmtime(pth))}", None])
        notes = None
        if a["id"] == "claude":
            r = d["rcs"]
            rows.append(["Sessions", f"{len(d['session'])} running", "green" if d["session"] else None])
            rows.append(["Remote control", rc_text(r)[0], rc_text(r)[1]])
            status = "running" if d["session"] else g["status"]
        else:
            status = g["status"]
        if g["status"] == "trace":
            notes = "Program not found; only the data folder is left"
        process = []
        for p in g["primary"][:4]:
            all_items = [p] + children(p["pid"], d["procs"])
            process.append(f"PID {p['pid']} · {fmt_size(sum(q['rss'] for q in all_items))} · CPU {round(sum(q['cpu'] for q in all_items))}% · "
                          f"{duration(process_age(p))}" + (f" · {tty_name(p['tty'])}" if p["tty"] else "") +
                          (" · paused" if p["state"] == "T" else "") + f" · {environment(p)}")
        if len(g["primary"]) > 4:
            process.append(f"+{len(g['primary']) - 4} more processes")
        items.append(u.img(k, "agent_card", {"a": {"style": a["style"], "name": a["name"],
                                                  "vendor": f"{a['vendor']} · {' / '.join(a['bin'])}", "status": status,
                                                  "rows": rows, "process": process, "notes": notes}},
                           f"be:agent_detail:{a['id']}"))
        can = any(e == "chroot" for _, e in g["bins"])
        has_proc = bool(g["primary"]) if a["id"] != "claude" else bool(d["session"])
        pause = any(p["state"] == "T" for p in g["primary"])
        if a["id"] == "claude":
            row1 = [dict(i="plus", l="New session", c="orange", act="ui:new:claude", inactive=not can),
                      dict(i="terminal", l="View session", c="blue", act="tab:session"),
                      dict(i="log", l="Log RC", c="amber", act="ui:log:rc"),
                      dict(i="info", l="Detail", c="cyan", act="be:agent_detail:claude")]
            old = old_version(d["procs"])
            row2 = [dict(i="tag", l="Version", c="teal", act="be:agent_version:claude"),
                      dict(i="download", l="Update", c="cyan", act="be:claude_update", ask="Update Claude Code now?",
                           ask2="Runs `claude update`.", danger=False),
                      dict(i="plug", l="MCP", c="violet", act="be:agent_cmd:claude:mcp"),
                      dict(i="layers", l="Old versions", c="red", sub=f"{len(old)} files", inactive=not old,
                           act="be:version_clean", ask=f"Delete {len(old)} old Claude Code versions?",
                           ask2="The version used by running sessions is kept.")]
        else:
            row1 = [dict(i="plus", l="New session", c="orange", act=f"ui:new:{a['id']}", inactive=not can),
                      dict(i="stop", l="Stop", c="red", act=f"be:agent_close:{a['id']}", inactive=not has_proc,
                           ask=f"Stop all processes of {a['name']}?", ask2=f"{len(g['primary'])} processes get SIGTERM."),
                      dict(i="play" if pause else "pause", l="Resume" if pause else "Pause", c="green" if pause else "amber",
                           act=f"be:agent_{'resume' if pause else 'pause'}:{a['id']}", inactive=not has_proc),
                      dict(i="log", l="Log", c="amber", act=f"ui:log:{lg[0]}" if lg else None, inactive=not lg),
                      dict(i="info", l="Detail", c="cyan", act=f"be:agent_detail:{a['id']}")]
            row2 = [dict(i="tag", l="Version", c="teal", act=f"be:agent_version:{a['id']}", inactive=not can)]
            if a.get("update"):
                row2.append(dict(i="download", l="Update", c="cyan", act=f"be:agent_update:{a['id']}", inactive=not can,
                                   ask=f"Update {a['name']}?", ask2=f"Runs `{a['update']}`.", danger=False))
            if g["status"] == "running" or a.get("server"):
                row2.append(dict(i="kill", l="Kill", c="red", act=f"be:agent_kill:{a['id']}", inactive=not has_proc,
                                   ask=f"Force-kill {a['name']}?", ask2="All processes get SIGKILL."))
            for pid_, lab, ik, _, _ in a.get("command", []):
                row2.append(dict(i=ik, l=lab, c="violet", act=f"be:agent_cmd:{a['id']}:{pid_}", inactive=not can))
        items.append(u.tiles(k + "_t1", row1, h=164 if len(row1) == 5 else 200))
        for j, cut in enumerate(balance(row2, 4)):
            items.append(u.tiles(f"{k}_t2_{j}", cut))
    no = [g["a"]["name"] for g in d["agent"] if g["status"] == "no"]
    items.append(u.section("sec_app", "Android AI apps", "phone", "teal"))
    apps = []
    for pkg, name, style in APPS:
        if os.path.isdir(f"{ANDROID}/data/data/{pkg}"):
            is_running = any(p["args"][0] == pkg or p["args"][0].startswith(pkg + ":") for p in d["procs"].values()
                         if p["uid"] >= 10000)
            apps.append(dict(i="phone", l=name, c="teal", sub="running" if is_running else "not running",
                             st=D.GREEN if is_running else None, act=f"be:app_info:{pkg}", style=style))
    if apps:
        for j, cut in enumerate(balance(apps, 4)):
            items.append(u.tiles(f"apps_{j}", cut))
    else:
        items.append(u.text("apps_empty", "No known AI apps.", 12))
    items.append(u.section("sec_not", "Not detected", "search", "muted", f"{len(no)} agents"))
    items.append(u.text("no", ", ".join(no) or "—", 12))
    items.append(u.tiles("scan", [dict(i="refresh", l="Rescan", c="teal", act="be:agent_scan"),
                                    dict(i="search", l="AI processes", c="violet", act="be:ai_processes")]))
    return {"agent.main": items}


def b_claude(u, d, options):
    ic = claude_info_cache()
    if not ic:
        return {"claude.main": [u.img("loading", "empty", {"icon_name": "spark", "title": "Loading Claude info…"})]}
    exp = ic["expires"]
    if not ic["login"]:
        tok, tc = "not logged in", "red"
    elif exp and exp > time.time():
        tok, tc = f"valid until {time.strftime('%H:%M', time.localtime(exp))}", None
    else:
        tok, tc = "expired (auto-renewed)", "amber"
    items = [u.section("sec_cc", "Claude Code", "spark", "orange", f"v{ic['version']}")]
    items.append(u.img("account", "kv_card", {"title": "Account & install", "icon_name": "key", "c": "orange", "rows": [
        ["Plan", str(ic["package"]).capitalize(), "green" if ic["login"] else "red"],
        ["Rate tier", ic["tier"] or "—", None], ["Access token", tok, tc],
        ["Install", f"{ic['method']} · auto-update {'on' if ic['autoupdate'] else 'off'}", None],
        ["Launches", f"{ic['startup']}× · {ic['project_n']} projects", None]], "right": [f"v{ic['version']}", "orange"]}))
    old = old_version(d["procs"])
    items.append(u.tiles("cc_t", [
        dict(i="download", l="Update", c="cyan", act="be:claude_update", ask="Update Claude Code now?",
             ask2="Runs `claude update`.", danger=False),
        dict(i="tag", l="Version", c="teal", act="be:agent_version:claude"),
        dict(i="plug", l="MCP", c="violet", act="be:agent_cmd:claude:mcp"),
        dict(i="layers", l="Old versions", c="red", sub=f"{len(old)} files", inactive=not old, act="be:version_clean",
             ask=f"Delete {len(old)} old versions?", ask2="The version used by running sessions is not deleted.")]))
    items.append(u.img("settings", "kv_card", {"title": "Settings (settings.json)", "icon_name": "gear", "c": "blue", "rows": [
        ["Model", ic["model"], None], ["Effort", ic["effort"], None], ["Permission mode", ic["mode"], None],
        ["Permission rules", f"{ic['allow']} allow · {ic['deny']} deny", None],
        ["Env", ", ".join(ic["env"]) or "—", None],
        ["Bash output limit", str(ic["s"].get("bashOutputMaxChars", "default")), None]],
        "notes": "Applies to new sessions · automatic backup settings.json.bak-ccm-*"}))
    items.append(u.tiles("set_t", [
        dict(i="cpu", l="Model", c="blue", sub=ic["model"], act="be:set_model"),
        dict(i="gauge", l="Effort", c="amber", sub=ic["effort"], act="be:set_effort"),
        dict(i="shield", l="Permission mode", c="green", sub=ic["mode"], act="be:set_mode"),
        dict(i="log", l="View JSON", c="muted", act="be:view_settings")]))
    pk = BG_CACHE.fetch("use", USAGE.count, 120)
    if pk:
        h = pk["days"]
        tot = sum(pk["hours"])
        items.append(u.img("chart", "chart", {"title": "Tokens, last 24 hours", "icon_name": "chart", "c": "amber",
                                                "value": pk["hours"], "label_x": pk["label"], "total": number(tot),
                                                "sub": "input + output + cache writes, per hour"}))
        mod = sorted(pk["model"].items(), key=lambda x: -x[1])
        items.append(u.img("use", "kv_card", {"title": "Usage today", "icon_name": "activity", "c": "amber",
                                                 "rows": [["Input", number(h["in"]), None], ["Output", number(h["out"]), None],
                                                           ["Cache write", number(h["cw"]), None],
                                                           ["Cache read", number(h["cr"]), None],
                                                           ["Assistant messages", str(h["message"]), None],
                                                           ["Main model", mod[0][0] if mod else "—", None]]}))
    else:
        items.append(u.img("chart_m", "empty", {"icon_name": "chart", "title": "Counting token usage…",
                                                  "sub": "reading transcripts from the last 24 hours"}))
    ek = [["MCP servers", f"{len(ic['mcp'])}: " + ", ".join(ic["mcp"]) if ic["mcp"] else "—", None],
          ["Enabled plugins", str(len(ic["plugins"])), None], ["Skills", f"{len(ic['skills'])}: " + ", ".join(ic["skills"]) if ic["skills"] else "0", None],
          ["Hooks", ", ".join(ic["hooks"]) or "—", None], ["Custom agents & commands", f"{len(ic['agents'])} agents · {len(ic['cmds'])} commands", None],
          ["CLAUDE.md & memory", f"{ic['claude_md']} lines · {ic['memory']} memories", None]]
    items.append(u.img("extensions", "kv_card", {"title": "Extensions & memory", "icon_name": "package", "c": "violet", "rows": ek}))
    sp = BG_CACHE.fetch("store", storage, 600)
    if sp:
        tot = max(1, sp["total"])
        palette = ["blue", "violet", "teal", "pink", "amber"]
        bars = [[n, fmt_size(b), b / tot, palette[i % 5]] for i, (b, n) in enumerate(sp["content"][:5])]
        remaining = sum(b for b, _ in sp["content"][5:])
        if remaining:
            bars.append(["others", fmt_size(remaining), remaining / tot, "muted"])
        items.append(u.img("store", "bar_card", {"title": "Storage ~/.claude", "icon_name": "database", "c": "blue",
                                                   "bars": bars, "right": fmt_size(sp["total"])}))
        vtot = sum(b for _, b in sp["version"])
        items.append(u.tiles("save_t", [
            dict(i="trash", l="Clean cache", c="red", sub=fmt_size(sp["cache"]), inactive=not sp["cache"],
                 act="be:cache_clean", ask=f"Delete old cache ({fmt_size(sp['cache'])})?",
                 ask2="Contents of shell-snapshots, paste-cache, debug, telemetry and MCP logs older than 7 days."),
            dict(i="layers", l="Version", c="teal", sub=f"{len(sp['version'])} · {fmt_size(vtot)}", act="be:agent_detail:claude"),
            dict(i="refresh", l="Recount", c="blue", act="be:recount")]))
    pr = BG_CACHE.fetch("project", list_projects, 120)
    if pr:
        items.append(u.section("sec_projects", "Projects", "folder", "blue", f"{len(pr)} projects"))
        for i, p in enumerate(pr[:8]):
            items.append(u.img(f"pr{i}", "project_card", {"p": {"path": home(p["cwd"]),
                                                               "sub": f"{p['n']} sessions · {fmt_size(p['fmt_size'])} · {ago(p['mtime'])}"
                                                               + (f" · {p['memory']} memories" if p["memory"] else "")}},
                               f"be:project_info:{i}"))
    return {"claude.main": items}


def b_log(u, d, options):
    ik = bool(options.get("follow"))
    return {"log.tools": [u.tiles("log_t", [
        dict(i="refresh", l="Load", c="blue", act="ui:logload"),
        dict(i="arrow_down", l="Follow", c="green", sub="on · 3 s" if ik else "off", st=D.GREEN if ik else None,
             act="ui:follow"),
        dict(i="search", l="Search", c="violet", act="ui:logsearch"),
        dict(i="trash", l="Clear", c="red", sub="action log", act="be:action_log_clean", ask="Clear the action log?",
             ask2="Only the Claude Manager log (/var/log/claude-manager/actions.log).")])]}


def b_system(u, d, options):
    b = d["bat"]
    mod = rc_module()
    wl = ", ".join(mod["wl_lock"]) if mod and mod["wl_lock"] else "not held"
    items = [u.img("power", "power_card", {"d": {"percent": b["percent"], "charging": b["charging"],
                                               "status_text": {"Charging": "CHARGING", "Full": "FULL", "Discharging": "NOT CHARGING",
                                                               "Not charging": "NOT CHARGING"}.get(b["status"], b["status"].upper()),
                                               "rows": [["Temperature", f"{b['temp']:.1f}°C", "red" if b["temp"] >= 42 else None],
                                                         ["Current", f"{b['current']:.0f} mA", None],
                                                         ["Voltage", f"{b['volt']:.2f} V", None],
                                                         ["Health", b["healthy"] + (f" · {b['cycle']} cycles" if b["cycle"] else ""), None],
                                                         ["Wakelock", wl, "amber" if mod and mod["wl_lock"] else "green"]]}})]
    cl = cpu_info()
    la = read_text("/proc/loadavg").split()[:3]
    bars = [[f"{c['name']} (cpu {c['cpus']})", f"{c['cur']:.0f} / {c['lim']:.0f} MHz", c["cur"] / max(1, c["max"]),
             ["teal", "blue", "violet"][i % 3]] for i, c in enumerate(cl)]
    tc = cpu_temp()
    items.append(u.img("cpu", "bar_card", {"title": "CPU", "icon_name": "cpu", "c": "blue", "bars": bars,
                                            "right": f"load {' '.join(la)}" + (f" · {tc:.0f}°C" if tc else "")}))
    m = d["mem"]
    tot, av = m.get("MemTotal", 1), m.get("MemAvailable", 0)
    st, sf = m.get("SwapTotal", 0), m.get("SwapFree", 0)
    bars = [["RAM", f"{fmt_size(tot - av)} / {fmt_size(tot)}", 1 - av / tot, "blue"]]
    if st:
        bars.append(["Swap (zram)", f"{fmt_size(st - sf)} / {fmt_size(st)}", 1 - sf / st, "violet"])
    view = set()
    for lab, p in (("Chroot (/)", "/"), ("Android data", ANDROID + "/data"), ("Storage (sdcard)", ANDROID + "/storage/emulated/0")):
        try:
            v = os.statvfs(p)
        except OSError:
            continue
        fingerprint = (v.f_blocks, v.f_frsize)              # sdcard (FUSE) = the same /data partition
        if fingerprint in view or not v.f_blocks:
            continue
        view.add(fingerprint)
        if p == "/" and os.path.realpath(ANDROID + "/data") and lab == "Chroot (/)":
            lab = "Chroot / data (shared with sdcard)"
        tt, bb = v.f_blocks * v.f_frsize, v.f_bavail * v.f_frsize
        bars.append([lab, f"free {fmt_size(bb)} of {fmt_size(tt)}", 1 - bb / tt, "amber" if bb / tt < 0.1 else "teal"])
    items.append(u.img("mem", "bar_card", {"title": "Memory & storage", "icon_name": "database", "c": "violet",
                                            "bars": bars}))
    if mod:
        items.append(u.section("sec_mod", "KernelSU module claude_rc", "shield", "green"))
        items.append(u.img("mod", "kv_card", {"title": "claude_rc", "icon_name": "shield", "c": "green", "rows": [
            ["Module", "disabled (KernelSU)" if mod["disabled"] else "active", "amber" if mod["disabled"] else "green"],
            ["Remote control", "OFF" if mod["off"] else "ON", "red" if mod["off"] else "green"],
            ["service.sh service", f"PID {mod['service']}" if mod["service"] else "stopped", None if mod["service"] else "amber"],
            ["Wakelock status", mod["wl"], None], ["Power mode", mod["power"], None],
            ["Pulse", f"{'on' if mod['pulse'] else 'off'} · every {mod['pulse_int']} s", None],
            ["CPU saver", "on" if mod["saver"] else "off", None]], "right": [mod["desc"] or "?", "muted"]}))
        items.append(u.tiles("mod_t", [
            dict(i="info", l="Status", c="cyan", act="be:rcmod:status"),
            dict(i="radio", l="Pulse", c="violet", sub="turn off" if mod["pulse"] else "turn on",
                 st=D.GREEN if mod["pulse"] else None, act=f"be:rcmod:pulse {'off' if mod['pulse'] else 'on'}"),
            dict(i="moon", l="CPU saver", c="amber", sub="turn off" if mod["saver"] else "turn on",
                 st=D.GREEN if mod["saver"] else None, act=f"be:rcmod:saver {'off' if mod['saver'] else 'on'}"),
            dict(i="refresh", l="Restart", c="red", act="be:rcmod:restart", ask="Restart the claude_rc module service?",
                 ask2="service.sh is stopped and started again.")]))
    net = network()
    vnc = BG_CACHE.fetch("vnc", vnc_status, 30)
    vnc_on = bool(vnc) and vnc.get("vnc server", "").startswith("on")
    items.append(u.section("sec_net", "Network & remote access", "globe", "cyan"))
    items.append(u.img("net", "kv_card", {"title": "Network", "icon_name": "wifi", "c": "cyan", "rows": [
        ["Wi-Fi", net["wlan"] or "not connected", None if net["wlan"] else "amber"],
        ["Mobile data", "active" if net["mobile"] else "—", None],
        ["Tailscale", net["tun"] or (vnc or {}).get("tailscale", "off"), "green" if net["tun"] else None],
        ["VNC", (vnc or {}).get("vnc server", "…") if vnc is not None else "not installed", "green" if vnc_on else None],
        ["ADB TCP :5555", "listening" if port_listening(5555) else "off", None],
        ["PulseAudio :4713", "running" if port_open(4713) else "off", None]]}))
    items.append(u.tiles("net_t", [
        dict(i="monitor", l="VNC " + ("OFF" if vnc_on else "ON"), c="teal", st=D.GREEN if vnc_on else None,
             act=f"be:vnc:{'off' if vnc_on else 'on'}", ask=None if vnc_on else "Turn on VNC + Tailscale?",
             ask2="VNC server (port 5900) stays on until 10 minutes without clients.", danger=False,
             inactive=vnc is None),
        dict(i="activity", l="Check phone", c="pink", act="be:check_phone", inactive=not os.path.exists(f"{HOME}/bin/cek-hp")),
        dict(i="terminal", l="Termux", c="green", act="be:open_termux"),
        dict(i="refresh", l="Refresh", c="blue", act="be:refresh_system")]))
    pr = android_info()
    up = uptime()
    items.append(u.img("about", "kv_card", {"title": "Device", "icon_name": "phone", "c": "orange", "rows": [
        ["Device", f"{device_name()} · {pr.get('ro.product.marketname') or pr.get('ro.product.model', '')}".strip(" ·"), None],
        ["Android", f"{pr.get('ro.build.version.release', '?')} · patch {pr.get('ro.build.version.security_patch', '?')}", None],
        ["ROM", (f"crDroid {pr['ro.crdroid.build.version']}" if pr.get("ro.crdroid.build.version") else
                 pr.get("ro.modversion") or pr.get("ro.lineage.version") or pr.get("ro.build.display.id") or "—"), None],
        ["Kernel", os.uname().release, None], ["Uptime", duration(up), None],
        ["Claude Manager", f"backend {VERSION} · style {D.VERSION} · {USER}", None]]}))
    return {"system.main": items}


BUILDERS = {"overview": b_overview, "session": b_sessions, "agent": b_agents, "claude": b_claude, "log": b_log, "system": b_system}


def ui(req):
    tab = req.get("tab", "overview")
    u = UI(set(req.get("have", [])))
    d = collect()
    options = req.get("options") or {}
    ic = claude_info_cache()
    r = d["rcs"]
    rt, rcw = rc_text(r)
    sib = sum(1 for x in d["session"] if x["status"] == "busy")
    chips = [[f"RC {rt.lower()}", D.color(rcw)],
             [f"{len(d['session'])} sessions" + (f" · {sib} busy" if sib else ""), D.AMBER if sib else D.GREEN]]
    hdr = u.img("hdr", "header", {"title": "Claude Manager",
                                 "sub": f"{device_name()} · Claude Code {ic.get('version', '…')} · {time.strftime('%H:%M')}",
                                 "chips": chips})
    nav = [u.img(f"nav_{t}", "nav", {"icon_name": ik, "label": lab, "active": t == tab, "w": D.DESIGN_W // 6 +
                                     (D.DESIGN_W % 6 if i == 5 else 0)}, f"tab:{t}") for i, (t, lab, ik) in enumerate(TABS)]
    regions = BUILDERS.get(tab, b_overview)(u, d, options)
    out = {"hdr": hdr, "nav": nav, "regions": regions, "again": BG_CACHE.busy(), "render": u.render_n}
    if req.get("choice") or tab in ("session", "log"):
        out["choice"] = choice(d)
    if req.get("logo"):
        out["line"] = u.img("line", "accent_line", {})
        buf = io.BytesIO()
        D.widget_icon(128).save(buf, "PNG")
        out["logo"] = base64.b64encode(buf.getvalue()).decode()
    return out


# ---------------------------------------------------------------- actions
class ActionError(Exception):
    pass


def _pid(arg, d, kind="session"):
    try:
        pid = int(arg)
    except (TypeError, ValueError):
        raise ActionError("invalid PID")
    if kind == "session":
        valid = {s["pid"]: s for s in d["session"]}
    else:
        valid = {p["pid"]: p for g in d["agent"] for p in g["primary"]}
        valid.update({s["pid"]: s for s in d["session"]})
    if pid not in valid:
        raise ActionError(f"PID {pid} is not a known session/agent (already stopped?)")
    return pid, valid[pid]


def is_alive(pid):
    """False once the process is gone or a zombie its parent has not reaped (tmux can leave those)."""
    return read_text(f"/proc/{pid}/stat").rpartition(")")[2].split()[:1] not in ([], ["Z"], ["X"])


def send_signal(pids, sig, wait_for=6):
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass
    if sig in (signal.SIGSTOP, signal.SIGCONT):
        return []
    limit = time.time() + wait_for
    while time.time() < limit:
        alive = [p for p in pids if is_alive(p)]
        if not alive:
            return []
        time.sleep(0.2)
    return [p for p in pids if is_alive(p)]


def stop_tree(pids, sig, procs):
    """Stop pids, then whatever they started that is still running (shells, servers, MCP helpers):
    a killed session cannot clean those up itself. Returns the pids that are still alive."""
    started = {c["pid"]: c["start"] for p in pids for c in children(p, procs)
               if c["pid"] not in pids and c["pid"] != os.getpid()}
    remaining = send_signal(pids, sig)
    if remaining:
        return remaining
    now = SCANNER.scan()                            # same pid + same start time = not a recycled pid
    left = [p for p, start in started.items() if p in now and now[p]["start"] == start and is_alive(p)]
    return send_signal(left, sig, 3) if left else []


def write_settings(change):
    path = f"{HOME}/.claude/settings.json"
    with open(path) as f:
        s = json.load(f)
    st = os.stat(path)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, f"{path}.bak-ccm-{stamp}")
    os.chown(f"{path}.bak-ccm-{stamp}", st.st_uid, st.st_gid)
    for old in sorted(glob.glob(f"{path}.bak-ccm-*"))[:-5]:
        os.remove(old)
    result = change(s)
    tmp = path + ".ccm-tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.chown(tmp, st.st_uid, st.st_gid)
    os.chmod(tmp, st.st_mode & 0o777)
    os.replace(tmp, path)
    BG_CACHE.drop("claude_info")
    return result


def rotate(entries, now):
    return entries[(entries.index(now) + 1) % len(entries)] if now in entries else entries[0]


def session_detail(pid, d):
    s = next(x for x in d["session"] if x["pid"] == pid)
    p = d["procs"][pid]
    parent = d["procs"].get(p["ppid"])
    rows = [f"Name: {s['name']}",
             f"PID / parent: {pid} / {p['ppid']} ({argv0(parent) if parent else '?'})",
             f"Status: {s['status']} · state {p['state']} · nice {p['nice']}",
             f"Kind: {s['kind']} · {s['env']}" + (f" · {s['tty']}" if s["tty"] else "") +
             (f" · tmux {s['tmux']} (pane {s['pane']})" if s["pane"] else ""),
             f"Folder: {s['cwd']}",
             f"Age: {duration(s['age'])} · {p['threads']} threads",
             f"RAM / CPU: {fmt_size(p['rss'])} · {p['cpu']:.0f}%"]
    try:
        rows.append(f"Program: {os.readlink(f'/proc/{pid}/exe')}")
    except OSError:
        pass
    if s["sid"]:
        rows.append(f"Session ID: {s['sid']}")
        tr = glob.glob(f"{HOME}/.claude/projects/*/{s['sid']}.jsonl")
        if tr:
            stt = os.stat(tr[0])
            rows.append(f"Transcript: {home(tr[0])}")
            rows.append(f"              {fmt_size(stt.st_size)} · modified {ago(stt.st_mtime)}")
            last = ""
            for l in reversed(read_text(tr[0], max_bytes=400000).splitlines()):
                if '"type":"user"' not in l:
                    continue
                try:
                    m = json.loads(l).get("message", {})
                except ValueError:
                    continue
                c = m.get("content")
                if isinstance(c, str):
                    last = c
                elif isinstance(c, list):
                    last = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
                if last.strip() and not last.startswith("<"):
                    break
                last = ""
            if last:
                rows.append(f"Last prompt: {short(last, 300)}")
    if s["rcsid"]:
        rows.append(f"Remote ID: {s['rcsid']}")
    rows.append(f"Command: {' '.join(p['args'])[:400]}")
    ch = children(pid, d["procs"])
    if ch:
        rows.append(f"Child processes ({len(ch)}):")
        for c in ch[:25]:
            rows.append(f"  • {c['pid']} · {fmt_size(c['rss'])} · {c['cpu']:.0f}% · {' '.join(c['args'])[:110]}")
    return "\n".join(rows)


def process_detail(pid, d):
    p = d["procs"][pid]
    rows = [f"PID / parent: {pid} / {p['ppid']}", f"Environment: {environment(p)} · uid {p['uid']}",
             f"State: {p['state']} · nice {p['nice']} · {p['threads']} threads",
             f"Age: {duration(process_age(p))}", f"RAM / CPU: {fmt_size(p['rss'])} · {p['cpu']:.0f}%"]
    for k, f in (("Folder", "cwd"), ("Program", "exe")):
        try:
            rows.append(f"{k:<12}: {os.readlink(f'/proc/{pid}/{f}')}")
        except OSError:
            pass
    if p["tty"]:
        rows.append(f"Terminal: {tty_name(p['tty'])}")
    rows.append(f"Command: {' '.join(p['args'])[:500]}")
    ch = children(pid, d["procs"])
    if ch:
        rows.append(f"Child processes ({len(ch)}):")
        for c in ch[:25]:
            rows.append(f"  • {c['pid']} · {fmt_size(c['rss'])} · {c['cpu']:.0f}% · {' '.join(c['args'])[:110]}")
    return "\n".join(rows)


def agent_detail(aid, d):
    g = next(x for x in d["agent"] if x["a"]["id"] == aid)
    a = g["a"]
    rows = [f"{a['name']} — {a['vendor']}", f"Status: {g['status']}"]
    for p, env in g["bins"]:
        try:
            tgt = os.path.realpath(p)
            sz = fmt_size(os.path.getsize(tgt))
        except OSError:
            tgt, sz = p, "?"
        rows.append(f"Program: {home(p)} ({env})" + (f" -> {home(tgt)}" if tgt != p else "") + f" · {sz}")
        if env == "chroot":
            rows.append(f"Version: {bin_version(p) or 'checking…'}")
    for p in g["data"]:
        rows.append(f"Data: {home(p)} · {fmt_size(folder_size(p))}")
    for s in a.get("log", []):
        pth = path_log(s)
        if pth:
            rows.append(f"Log: {home(pth)} · {ago(os.path.getmtime(pth))}")
    if a.get("run_proc"):
        rows.append(f"Run: {a['run_proc']}  (mode: {', '.join(m[1] for m in a.get('mode', [['', 'local']]))})")
    if a.get("update"):
        rows.append(f"Update: {a['update']}")
    if aid == "claude":
        for v in sorted(glob.glob(f"{HOME}/.local/share/claude/versions/*")):
            active = os.path.realpath(CLAUDE_BIN) == os.path.realpath(v)
            rows.append(f"  version {os.path.basename(v)} · {fmt_size(folder_size(v))}" + ("  ← active" if active else ""))
        rows.append(f"Sessions: {len(d['session'])} running")
    if g["all_items"]:
        rows.append(f"Processes ({len(g['all_items'])}):")
        for p in g["all_items"][:30]:
            rows.append(f"  {p['pid']:>6} {fmt_size(p['rss']):>7} {p['cpu']:4.0f}% {p['state']} {duration(process_age(p)):>7}  "
                         f"{' '.join(p['args'])[:100]}")
    return "\n".join(rows)


def ai_processes(d):
    words = re.compile(r"claude|agy|antigravity|gemini|codex|aider|opencode|qwen|cursor|copilot|goose|ollama|llama|mcp|"
                      r"openai|anthropic|crush|kiro|droid|cline|amp\b", re.I)
    rows = []
    for p in sorted(d["procs"].values(), key=lambda x: -x["rss"]):
        cmd = " ".join(p["args"])
        if p["pid"] == os.getpid() or not words.search(cmd):
            continue
        rows.append(f"• {p['pid']} · {fmt_size(p['rss'])} · {p['cpu']:.0f}% · {environment(p)} · {cmd[:120]}")
    return "\n".join(rows[:80]) or "No matching processes."


def close_all_agents(aid, d, sig):
    g = next((x for x in d["agent"] if x["a"]["id"] == aid), None)
    if not g or aid == "claude":
        raise ActionError("unknown agent")
    pids = [p["pid"] for p in g["primary"]]
    if not pids:
        raise ActionError(f"{g['a']['name']} is not running")
    stop = sig in (signal.SIGTERM, signal.SIGKILL)
    remaining = stop_tree(pids, sig, d["procs"]) if stop else send_signal(pids, sig)
    return pids, remaining


def act(req):
    name = req.get("name", "")
    arg = req.get("arg") or ""
    options = req.get("options") or {}
    d = collect()
    try:
        result = _act(name, arg, options, d)
    except ActionError as e:
        result = {"ok": False, "message": str(e)}
    except Exception as e:
        result = {"ok": False, "message": f"Failed: {e!r}"}
    if isinstance(result.get("text"), str):        # the GUI uses a proportional font: drop space alignment
        result["text"] = re.sub(r"(?m)^(\S[^\n:]{0,22}?) +: ", r"\1: ", result["text"])
        result["text"] = re.sub(r"(?m)^ {6,}(?=\S)", "   ", result["text"])
    if not name.startswith(("session_detail", "proc_detail", "agent_detail", "app_info", "project_info", "view_settings",
                            "ai_processes")):
        log_action(f"{name}{(' ' + arg) if arg else ''}: {result.get('message') or ('job #' + str(result.get('jid')) if result.get('jid') else 'ok')}")
    return result


def _act(name, arg, options, d):
    if name in ("session_close", "session_kill"):
        pid, s = _pid(arg, d)
        sig = signal.SIGTERM if name == "session_close" else signal.SIGKILL
        if s["status"] == "paused":
            os.kill(pid, signal.SIGCONT)
        remaining = stop_tree([pid], sig, d["procs"])
        if not remaining:
            result = "closed" if name == "session_close" else "killed"
        elif pid in remaining:
            result = "not stopped yet" + (" — try Kill" if name == "session_close" else "")
        else:
            result = f"stopped, but {len(remaining)} of its processes still run (PID {', '.join(map(str, remaining))})"
        return {"ok": not remaining, "message": f"Session “{short(s['name'], 30)}” {result}"}
    if name in ("proc_close", "proc_kill", "proc_pause", "proc_resume"):
        pid, _ = _pid(arg, d, "process")
        sig = {"proc_close": signal.SIGTERM, "proc_kill": signal.SIGKILL, "proc_pause": signal.SIGSTOP,
               "proc_resume": signal.SIGCONT}[name]
        if sig in (signal.SIGTERM, signal.SIGKILL) and d["procs"][pid]["state"] == "T":
            os.kill(pid, signal.SIGCONT)
        stop = sig in (signal.SIGTERM, signal.SIGKILL)
        remaining = stop_tree([pid], sig, d["procs"]) if stop else send_signal([pid], sig)
        text = {"proc_close": "closed", "proc_kill": "force-killed", "proc_pause": "paused (SIGSTOP)",
                "proc_resume": "resumed"}[name]
        return {"ok": not remaining, "message": f"PID {pid} " + (text if not remaining else "not stopped yet")}
    if name == "session_detail":
        pid, s = _pid(arg, d)
        return {"ok": True, "title": f"Session: {short(s['name'], 40)}", "text": session_detail(pid, d),
                "buttons": ([["View", f"ui:view:{s['pane']}:{s['tmux']}"]] if s["pane"] else []) +
                [["Close session", f"be:session_close:{pid}", f"Close session “{short(s['name'], 30)}”?"]]}
    if name == "proc_detail":
        pid, _ = _pid(arg, d, "process")
        return {"ok": True, "title": f"Process {pid}", "text": process_detail(pid, d)}
    if name == "new_session":
        a = AGENT_ID.get(options.get("agent") or "claude")
        if not a or not a.get("run_proc"):
            raise ActionError("unknown agent")
        g = next(x for x in d["agent"] if x["a"]["id"] == a["id"])
        if not any(e == "chroot" for _, e in g["bins"]):
            raise ActionError(f"{a['name']} is not installed in the chroot")
        folder = os.path.realpath(from_home(options.get("folder") or
                                            ("~/workspace" if os.path.isdir(f"{HOME}/workspace") else "~")))
        if not os.path.isdir(folder) or not (folder == HOME or folder.startswith(HOME + "/")):
            raise ActionError(f"Invalid folder: {folder}")
        mode = {m[0]: m[2] for m in a.get("mode", [["local", "", ""]])}
        flag = mode.get(options.get("mode") or "local", "")
        session_name = f"{a['id'][:6]}-{time.strftime('%H%M%S')}"
        cmd = (a["run_proc"] + (" " + flag if flag else "")).strip()
        rc, out = as_user(f"tmux new-session -d -P -F '#{{pane_pid}}' -s {session_name} -x 200 -y 50 "
                          f"-c {shlex.quote(folder)} {shlex.quote(cmd)}", 25)
        if rc != 0:
            raise ActionError(f"tmux failed: {out[-200:]}")
        pane = out.strip().splitlines()[-1] if out.strip() else ""
        return {"ok": True, "message": f"{a['name']} started in tmux “{session_name}” ({home(folder)})",
                "title": f"New session: {a['name']}",
                "text": f"tmux: {session_name}\nfolder: {folder}\ncommand: {cmd}\npane pid: {pane}\n\n"
                        "Tap View to open a Termux terminal attached to this session.",
                "buttons": [["View", f"ui:view:{pane}:chroot"]] if pane.isdigit() else []}
    if name == "rc_onoff":
        rc, out = android(f"sh {MODULE_A}/action.sh", 60)
        r = rc_status(SCANNER.scan(), claude_sessions(SCANNER.procs)[0])
        return {"ok": rc == 0, "message": f"Remote control is now {'OFF' if r['off'] else 'ON'}",
                "title": "Module Action button", "text": out or "(no output)"} if out else \
            {"ok": rc == 0, "message": f"Remote control is now {'OFF' if r['off'] else 'ON'}"}
    if name == "rc_restart":
        if d["rcs"]["off"]:
            raise ActionError("Remote control is OFF; turn it on first")

        def end(t):
            pass
        t = Job("Restart remote control")

        def work():
            t.write_out("stopping (action.sh)…")
            t.write_out(android(f"sh {MODULE_A}/action.sh", 60)[1])
            for _ in range(15):
                rc_, _s = claude_sessions(SCANNER.scan())
                if not rc_:
                    break
                time.sleep(1)
            remaining = [r["pid"] for r in claude_sessions(SCANNER.scan())[0]]
            if remaining:
                t.write_out(f"force-killing leftovers: {remaining}")
                send_signal(remaining, signal.SIGKILL, 3)
            t.write_out("starting (action.sh)…")
            t.write_out(android(f"sh {MODULE_A}/action.sh", 60)[1])
            t.rc = 0
            t.done = True
            log_action("Restart remote control: done")
        threading.Thread(target=work, daemon=True).start()
        return {"ok": True, "jid": t.id}
    if name == "rc_tidy":
        loop = [r for r in d["rc"] if r["loop"]]
        orphan = [r["pid"] for r in d["rc"] if not r["loop"]]
        if not loop:
            raise ActionError("No remote-control from the claude-rc loop; use Restart")
        if not orphan:
            return {"ok": True, "message": "No orphaned remote-control"}
        send_signal(orphan, signal.SIGTERM, 3)
        return {"ok": True, "message": f"{len(orphan)} orphaned remote-control stopped"}
    if name == "set_model":
        v = write_settings(lambda s: _set(s, "model", rotate([None, "opus", "sonnet", "haiku"], s.get("model"))))
        return {"ok": True, "message": f"Model: {v or 'default'} (for new sessions)"}
    if name == "set_effort":
        v = write_settings(lambda s: _set(s, "effortLevel", rotate(["low", "medium", "high"], s.get("effortLevel"))))
        return {"ok": True, "message": f"Effort: {v} (for new sessions)"}
    if name == "set_mode":
        def change(s):
            perm = s.setdefault("permissions", {})
            perm["defaultMode"] = rotate(["default", "acceptEdits", "plan", "auto"], perm.get("defaultMode", "default"))
            return perm["defaultMode"]
        return {"ok": True, "message": f"Permission mode: {write_settings(change)} (for new sessions)"}
    if name == "view_settings":
        s = read_json(f"{HOME}/.claude/settings.json", {})
        if isinstance(s.get("env"), dict):
            s["env"] = {k: ("•••" if re.search(r"KEY|TOKEN|SECRET|PASS", k, re.I) else v) for k, v in s["env"].items()}
        return {"ok": True, "title": "~/.claude/settings.json", "text": json.dumps(s, indent=2, ensure_ascii=False)}
    if name == "claude_update":
        def end(t):
            BG_CACHE.drop("claude_info")
        return {"ok": True, "jid": job_user("Update Claude Code", "claude update", 900, end).id}
    if name == "version_clean":
        old = old_version(d["procs"])
        if not old:
            return {"ok": True, "message": "No old versions"}
        total = 0
        for p in old:
            total += folder_size(p)
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                os.remove(p)
        BG_CACHE.drop("store")
        return {"ok": True, "message": f"{len(old)} old versions deleted ({fmt_size(total)})"}
    if name == "cache_clean":
        total, n = 0, 0
        for p in candidate_cache():
            try:
                total += folder_size(p)
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
                n += 1
            except OSError:
                pass
        BG_CACHE.drop("store")
        return {"ok": True, "message": f"{n} cache files deleted ({fmt_size(total)})"}
    if name == "recount":
        BG_CACHE.drop("store")
        BG_CACHE.drop("project")
        BG_CACHE.drop("use")
        BG_CACHE.drop("du:")
        BG_CACHE.drop("claude_info")
        return {"ok": True, "message": "Recounting in the background…"}
    if name == "project_info":
        pr = BG_CACHE.fetch("project", list_projects, 120) or list_projects()
        try:
            p = pr[int(arg)]
        except (ValueError, IndexError):
            raise ActionError("project not found")
        present = os.path.isdir(p["cwd"])
        text = (f"Folder: {p['cwd']}" + ("" if present else " (no longer exists)") +
                f"\nTranscripts: {home(p['dir'])}\nSessions: {p['n']}\nSize: {fmt_size(p['fmt_size'])}"
                f"\nLast: {ago(p['mtime'])}\nMemory: {p['memory']} files")
        tb = []
        if present and (p["cwd"] == HOME or p["cwd"].startswith(HOME + "/")):
            tb = [["New session here", f"be:new_session_in:{arg}:local"], ["Resume last", f"be:new_session_in:{arg}:resume"]]
        return {"ok": True, "title": home(p["cwd"]), "text": text, "buttons": tb}
    if name == "new_session_in":
        idx, _, mode = arg.partition(":")
        pr = BG_CACHE.fetch("project", list_projects, 120) or []
        try:
            p = pr[int(idx)]
        except (ValueError, IndexError):
            raise ActionError("project not found")
        return _act("new_session", "", {"agent": "claude", "folder": p["cwd"], "mode": mode}, d)
    if name in ("agent_close", "agent_kill", "agent_pause", "agent_resume"):
        sig = {"agent_close": signal.SIGTERM, "agent_kill": signal.SIGKILL, "agent_pause": signal.SIGSTOP,
               "agent_resume": signal.SIGCONT}[name]
        if sig in (signal.SIGTERM, signal.SIGKILL):
            g = next((x for x in d["agent"] if x["a"]["id"] == arg), None)
            for p in (g["primary"] if g else []):
                if p["state"] == "T":
                    os.kill(p["pid"], signal.SIGCONT)
        pids, remaining = close_all_agents(arg, d, sig)
        text = {"agent_close": "closed", "agent_kill": "force-killed", "agent_pause": "paused",
                "agent_resume": "resumed"}[name]
        return {"ok": not remaining, "message": f"{sum(1 for p in pids if p not in remaining)} processes {AGENT_ID[arg]['name']} {text}" +
                (f"; {len(remaining)} still alive" if remaining else "")}
    if name == "agent_detail":
        if arg not in AGENT_ID:
            raise ActionError("unknown agent")
        return {"ok": True, "title": AGENT_ID[arg]["name"], "text": agent_detail(arg, d)}
    if name == "agent_version":
        a = AGENT_ID.get(arg)
        if not a:
            raise ActionError("unknown agent")
        return {"ok": True, "jid": job_user(f"Version {a['name']}", a["version"], 60, lambda t: BG_CACHE.drop("version:")).id}
    if name == "agent_update":
        a = AGENT_ID.get(arg)
        if not a or not a.get("update"):
            raise ActionError("no update command for this agent")
        return {"ok": True, "jid": job_user(f"Update {a['name']}", a["update"], 900).id}
    if name == "agent_cmd":
        aid, _, cid = arg.partition(":")
        a = AGENT_ID.get(aid)
        c = next((x for x in (a or {}).get("command", []) if x[0] == cid), None)
        if not c:
            raise ActionError("unknown command")
        return {"ok": True, "jid": job_user(f"{a['name']}: {c[1]}", c[3], c[4]).id}
    if name == "agent_scan":
        BG_CACHE.drop("du:")
        BG_CACHE.drop("version:")
        return {"ok": True, "message": f"{sum(1 for g in d['agent'] if g['status'] != 'no')} agents detected"}
    if name == "ai_processes":
        return {"ok": True, "title": "AI-related processes", "text": ai_processes(d)}
    if name == "app_info":
        app = next((x for x in APPS if x[0] == arg), None)
        if not app:
            raise ActionError("unknown app")
        ps = [p for p in d["procs"].values() if p["uid"] >= 10000 and (p["args"][0] == arg or p["args"][0].startswith(arg + ":"))]
        text = f"Package: {arg}\nStatus: {'running' if ps else 'not running'}\n"
        for p in ps:
            text += f"  PID {p['pid']} · {p['args'][0]} · {fmt_size(p['rss'])} · {duration(process_age(p))}\n"
        return {"ok": True, "title": app[1], "text": text.strip(),
                "buttons": [["Open", f"be:app_open:{arg}"]] + ([["Force stop", f"be:app_stop:{arg}", f"Force-stop {app[1]}?"]] if ps else [])}
    if name == "app_open":
        if not any(x[0] == arg for x in APPS):
            raise ActionError("unknown app")
        rc, out = android(f"monkey -p {arg} -c android.intent.category.LAUNCHER 1", 20)
        return {"ok": rc == 0, "message": "Opening app" if rc == 0 else out[-150:]}
    if name == "app_stop":
        if not any(x[0] == arg for x in APPS):
            raise ActionError("unknown app")
        rc, out = android(f"am force-stop {arg}", 20)
        return {"ok": rc == 0, "message": "App stopped" if rc == 0 else out[-150:]}
    if name == "rcmod":
        if arg not in ("status", "pulse on", "pulse off", "saver on", "saver off", "restart"):
            raise ActionError("unknown module command")
        if not os.path.isdir(MODULE):
            raise ActionError("claude_rc module not found")
        if arg == "status":
            return {"ok": True, "title": "rcmod.sh status", "text": android(f"sh {MODULE_A}/rcmod.sh status", 30)[1]}
        rc, out = android(f"sh {MODULE_A}/rcmod.sh {arg}", 40)
        return {"ok": rc == 0, "message": out.splitlines()[-1] if out else f"rcmod {arg}: exit {rc}"}
    if name == "vnc":
        if arg not in ("on", "off", "status"):
            raise ActionError("unknown VNC command")
        if not os.path.exists("/usr/local/bin/vnc"):
            raise ActionError("vnc script not installed")
        return {"ok": True, "jid": job_root(f"VNC {arg}", ["/usr/local/bin/vnc", arg], 120, lambda t: BG_CACHE.drop("vnc")).id}
    if name == "check_phone":
        check = f"{HOME}/bin/cek-hp"
        if not os.path.exists(check):
            raise ActionError("cek-hp not found")
        return {"ok": True, "jid": job_user("Check phone", check, 90).id}
    if name == "open_termux":
        rc, out = android("am start --user 0 -n com.termux/com.termux.app.TermuxActivity", 15)
        return {"ok": rc == 0, "message": "Opening Termux" if rc == 0 else out[-150:]}
    if name == "refresh_system":
        BG_CACHE.drop("vnc")
        return {"ok": True, "message": "Refreshed"}
    if name == "action_log_clean":
        open(ACTION_LOG, "w").close()
        return {"ok": True, "message": "Action log cleared"}
    raise ActionError(f"unknown action: {name}")


def _set(s, k, v):
    if v is None:
        s.pop(k, None)
    else:
        s[k] = v
    return v


# ---------------------------------------------------------------- stdin/stdout server
def handle(req):
    cmd = req.get("cmd")
    if cmd == "ui":
        return ui(req)
    if cmd == "act":
        return act(req)
    if cmd == "job":
        t = Job.all_items.get(req.get("jid"))
        if not t:
            return {"title": "?", "text": "job not found", "done": True, "rc": -1, "duration": ""}
        return t.status()
    if cmd == "log":
        return read_log(req.get("src", "actions"), int(req.get("n", 200)), req.get("q", ""))
    if cmd == "ping":
        return {"version": VERSION, "user": USER}
    raise ActionError(f"unknown command: {cmd}")


def serve():
    SCANNER.scan()
    BG_CACHE.fetch("claude_info", claude_info, 20)
    BG_CACHE.fetch("use", USAGE.count, 120)
    out = sys.stdout
    lock = threading.Lock()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        begin = time.time()
        try:
            res = {"id": req.get("id"), "ok": True, "data": handle(req)}
        except ActionError as e:
            res = {"id": req.get("id"), "ok": False, "err": str(e)}
        except Exception as e:
            import traceback
            traceback.print_exc(file=sys.stderr)
            res = {"id": req.get("id"), "ok": False, "err": f"{type(e).__name__}: {e}"}
        res["ms"] = round((time.time() - begin) * 1000)
        with lock:
            out.write(json.dumps(res, ensure_ascii=False) + "\n")
            out.flush()


def main():
    a = sys.argv[1:] or ["serve"]
    if a[0] == "serve":
        serve()
    elif a[0] == "ui":
        SCANNER.scan()
        BG_CACHE.fetch("claude_info", claude_info, 20)
        BG_CACHE.fetch("use", USAGE.count, 120)
        BG_CACHE.fetch("project", list_projects, 120)
        BG_CACHE.fetch("store", storage, 600)
        time.sleep(1.0)
        for _ in range(100):
            if not BG_CACHE.busy():
                break
            time.sleep(0.1)
        t0 = time.time()
        res = ui({"tab": a[1] if len(a) > 1 else "overview", "have": [], "choice": True})
        dur = time.time() - t0
        folder = a[2] if len(a) > 2 else None
        n = 0

        def strip_png(it):
            nonlocal n
            if it["t"] == "row":
                return {"row": [strip_png(x) for x in it["items"]]}
            if it["t"] == "img":
                if folder and it.get("png"):
                    with open(os.path.join(folder, f"{it['k']}.png"), "wb") as f:
                        f.write(base64.b64decode(it["png"]))
                n += 1
                return {k: v for k, v in it.items() if k != "png"}
            return it
        print(json.dumps({"regions": {k: [strip_png(i) for i in v] for k, v in res["regions"].items()},
                          "choice": res.get("choice"), "render": res["render"]}, ensure_ascii=False, indent=1)[:6000])
        if folder:
            for it in [res["hdr"]] + res["nav"]:
                strip_png(it)
        print(f"{n} images, {dur:.2f} s", file=sys.stderr)
    elif a[0] == "act":
        print(json.dumps(act({"name": a[1], "arg": a[2] if len(a) > 2 else ""}), ensure_ascii=False, indent=1))
    elif a[0] == "log":
        print(read_log(a[1], int(a[2]) if len(a) > 2 else 50)["text"])
    elif a[0] == "config":
        print(f"CCM_DEVICE={DEVICE}\nCCM_USER={USER}\nCCM_RC_LOG={RC_LOG}")
    elif a[0] == "attach" and len(a) == 2 and a[1].isdigit():
        sys.exit(attach(int(a[1])))
    else:
        print(__doc__)
        sys.exit(1)


def attach(pane):
    """Run in a Termux terminal (View button, via claude-manager-attach): attach to the chroot tmux
    server that owns pane `pane`, as that server's user."""
    for sock in glob.glob("/tmp/tmux-*/*"):
        try:
            st = os.stat(sock)
        except OSError:
            continue
        pw = pwd.getpwuid(st.st_uid)
        tm = ["tmux", "-S", sock]
        out = subprocess.run(tm + ["list-panes", "-a", "-F", "#{pane_pid}\t#{session_name}:#{window_index}.#{pane_index}"],
                             capture_output=True, text=True).stdout
        target = next((t for p, _, t in (l.partition("\t") for l in out.splitlines()) if p == str(pane)), None)
        if not target:
            continue
        os.setgroups(os.getgrouplist(pw.pw_name, pw.pw_gid))
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)
        os.environ.update(HOME=pw.pw_dir, USER=pw.pw_name, TERM=os.environ.get("TERM", "xterm-256color"))
        sess, win = target.rsplit(":", 1)[0], target.rsplit(".", 1)[0]
        subprocess.run(tm + ["select-window", "-t", win])
        subprocess.run(tm + ["select-pane", "-t", target])
        os.execvp("tmux", tm + ["attach-session", "-t", sess])
    print(f"Pane {pane} not found in any chroot tmux server")
    time.sleep(3)
    return 1


if __name__ == "__main__":
    main()

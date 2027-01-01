#!/data/data/com.termux/files/usr/bin/python
"""Claude Manager — manage Claude Code and other AI agents on an Android phone (Termux:GUI).

The "pretty" parts (cards, icons, charts) are drawn by the backend in the chroot (ccm_backend.py +
ccm_draw.py, Pillow) as PNGs and shown in ImageViews; inputs (Spinner, EditText, logs,
confirmation sheet) use native Termux:GUI widgets. The backend is started once via su
(chroot, root) and spoken to with one JSON message per line over a pipe; it exits when the GUI quits.

Every UI change runs on one worker thread (a queue), so there are no races.
"""
import base64
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from collections import OrderedDict

import termuxgui as tg

HOME = os.path.expanduser("~")
PREFIX = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")


def _config():
    """KEY=VALUE lines from ~/.config/claude-manager.conf (written by install.sh); env vars win."""
    c = {}
    try:
        with open(os.path.join(HOME, ".config/claude-manager.conf")) as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and not k.startswith("#"):
                    c[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    for k in ("CCM_ROOTFS", "CCM_BUSYBOX"):
        if os.environ.get(k):
            c[k] = os.environ[k]
    return c


CONF = _config()
ROOTFS = CONF.get("CCM_ROOTFS", "/data/local/chroot/ubuntu")
# busybox that provides `chroot` on the Android side (first one found, as root)
BUSYBOX = [CONF["CCM_BUSYBOX"]] if CONF.get("CCM_BUSYBOX") else [
    "/data/adb/ksu/bin/busybox", "/data/adb/ap/bin/busybox", "/data/adb/magisk/busybox", "/system/xbin/busybox"]
BACKEND = "/usr/local/lib/claude-manager/ccm_backend.py"
ATTACH = os.path.join(HOME, "bin/claude-manager-attach")
LOG_BE = os.path.join(HOME, ".cache/claude-manager-backend.log")
TEST_MODE = os.environ.get("CCM_TEST") == "1"     # test mode: show above the lock screen
DESIGN_W = 1080                               # design width of the backend images

BG, TEXT, MUTED = 0xFF0B0D12, 0xFFE8EAF0, 0xFF9AA3B2
ORANGE, RED, GREEN, YELLOW, CARD = 0xFFD97757, 0xFFEF4444, 0xFF22C55E, 0xFFF59E0B, 0xFF262C3A

TABS = ["overview", "session", "agent", "claude", "log", "system"]
REGIONS = {"overview": ["overview.main"], "session": ["session.top", "#form_sesi", "session.begin", "session.main", "session.rc"],
           "agent": ["agent.main"], "claude": ["claude.main"], "log": ["#form_log", "log.tools", "#log"],
           "system": ["system.main"]}
INTERVAL = {"overview": 8, "session": 5, "agent": 10, "claude": 30, "log": 0, "system": 6}
LOG_LINES = ["200 lines", "500 lines", "1000 lines", "100 lines"]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def argb(s, default=MUTED):
    try:
        return 0xFF000000 | int(str(s).lstrip("#"), 16)
    except ValueError:
        return default


def chroot_cmd(command):
    """Shell line for `su -c`: run command as root inside the chroot with a clean environment."""
    bbs = " ".join(BUSYBOX)
    return (f"for b in {bbs}; do [ -x \"$b\" ] && break; done; "
            f"exec \"$b\" chroot {ROOTFS} /usr/bin/env -i HOME=/root LANG=C.UTF-8 TERM=${{TERM:-xterm-256color}} "
            f"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin {command}")


def _tmux(*args):
    try:
        return subprocess.run([os.path.join(PREFIX, "bin/tmux"), *args], capture_output=True, text=True,
                              timeout=5).stdout
    except Exception:
        return ""


def _su(cmd, timeout=15):
    try:
        subprocess.run(["su", "-c", cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=timeout)
    except Exception:
        pass


def view_session(pane_pid, where=None):
    """View button: bring Termux to the front on the session's tmux pane.
    where="termux": select the pane in Termux's own tmux. where="chroot": open a new Termux terminal
    that attaches to the chroot tmux (claude-manager-attach, sent as root via start-foreground-service:
    Android refuses startservice while Termux is idle). Unknown: try Termux tmux first, then chroot."""
    msg = "Opening Termux"
    if where != "chroot":
        for line in _tmux("list-panes", "-a", "-F",
                          "#{pane_pid}\t#{session_name}:#{window_index}.#{pane_index}\t#{session_attached}").splitlines():
            p, t, attached = (line.split("\t") + ["", "", "0"])[:3]
            if p == str(pane_pid):
                sess, win = t.rsplit(":", 1)[0], t.rsplit(".", 1)[0]
                _tmux("select-window", "-t", win)
                _tmux("select-pane", "-t", t)
                clients = _tmux("list-clients", "-F", "#{client_tty}").split()
                if not int(attached or 0) and clients:
                    _tmux("switch-client", "-c", clients[0], "-t", sess)
                _su("am start --user 0 -n com.termux/com.termux.app.TermuxActivity")
                return f"Opening tmux {win}"
    if where != "termux" and os.path.exists(ATTACH):
        _su("am start-foreground-service --user 0 -n com.termux/.app.TermuxService -a com.termux.service_execute "
            f"-d file://{ATTACH} --esa com.termux.execute.arguments {pane_pid} "
            "--ez com.termux.execute.background false")
        msg = "Opening the session in a new Termux terminal"
    _su("am start --user 0 -n com.termux/com.termux.app.TermuxActivity")
    return msg


# ------------------------------------------------------------------ backend
class Backend:
    def __init__(self):
        self.p, self.q, self.n = None, None, 0
        self.lock = threading.Lock()

    def _start(self):
        cmd = chroot_cmd(f"PYTHONUNBUFFERED=1 /usr/bin/python3 -u {BACKEND} serve")
        err = open(LOG_BE, "a")
        err.write(f"== {time.strftime('%F %T')} backend start\n")
        err.flush()
        self.p = subprocess.Popen(["su", "-c", cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
        self.q = queue.Queue()
        threading.Thread(target=self._read, args=(self.p, self.q), daemon=True).start()
        log("backend started, su pid", self.p.pid)

    @staticmethod
    def _read(p, q):
        for line in p.stdout:
            q.put(line)
        q.put(None)

    def turn_off(self):
        if self.p:
            try:
                self.p.stdin.close()
                self.p.kill()
            except Exception:
                pass
        self.p = None

    def call(self, cmd, timeout=60, **kw):
        with self.lock:
            if self.p is None or self.p.poll() is not None:
                self._start()
            self.n += 1
            n = self.n
            try:
                self.p.stdin.write((json.dumps({"id": n, "cmd": cmd, **kw}) + "\n").encode())
                self.p.stdin.flush()
            except OSError:
                self.turn_off()
                raise RuntimeError("backend stopped")
            limit = time.time() + timeout
            while True:
                remaining = limit - time.time()
                if remaining <= 0:
                    self.turn_off()
                    raise RuntimeError(f"backend not answering {timeout} s")
                try:
                    line = self.q.get(timeout=remaining)
                except queue.Empty:
                    continue
                if line is None:
                    self.turn_off()
                    raise RuntimeError("backend stopped — is the chroot mounted? (see the Backend log)")
                try:
                    res = json.loads(line)
                except ValueError:
                    continue
                if res.get("id") == n:
                    break
        if not res.get("ok"):
            raise RuntimeError(res.get("err") or "backend failed")
        return res.get("data") or {}


# ------------------------------------------------------------------ image regions (server-driven)
class Region:
    """Items from the backend (img/row/text) in one LinearLayout. Rebuilt only when the
    layout changes; otherwise only changed images/texts are replaced."""

    def __init__(self, app, parent):
        self.app, self.a = app, app.a
        self.box = tg.LinearLayout(self.a, parent)
        self.sig, self.v, self.show, self.dim, self.ids = None, {}, {}, {}, []

    def apply(self, items):
        sig = [(it["k"], it["t"], tuple(x["k"] for x in it.get("items", ()))) for it in items]
        if sig != self.sig:
            self.box.clearchildren()
            for i in self.ids:
                self.app.click.pop(i, None)
            self.ids, self.v, self.show, self.dim = [], {}, {}, {}
            for it in items:
                self._build(it, self.box)
            self.sig = sig
        for it in items:
            self._fill(it)

    def _build(self, it, parent):
        t = it["t"]
        if t == "row":
            row = tg.LinearLayout(self.a, parent, vertical=False)
            self.v[it["k"]] = row
            for x in it["items"]:
                self._build(x, row)
        elif t == "img":
            v = tg.ImageView(self.a, parent)
            v.setlinearlayoutparams(0)
            v.sendclickevent(True)
            self.v[it["k"]] = v
            self.ids.append(v.id)
        elif t == "text":
            v = tg.TextView(self.a, "", parent, selectabletext=bool(it.get("sel")))
            v.settextsize(it.get("size", 12))
            v.setmargin(14, "left")
            v.setmargin(14, "right")
            v.setmargin(4, "bottom")
            self.v[it["k"]] = v
            self.show[it["k"]] = None

    def _fill(self, it):
        t, k = it["t"], it["k"]
        if t == "row":
            for x in it["items"]:
                self._fill(x)
        elif t == "img":
            v = self.v[k]
            ent = self.app.draw(it)
            if ent and self.show.get(k) != it["h"]:
                png, w, h = ent
                v.setimage(png)
                d = (round(w * self.app.scale), round(h * self.app.scale))
                if self.dim.get(k) != d:
                    v.setwidth(d[0], True)
                    v.setheight(d[1], True)
                    self.dim[k] = d
                self.show[k] = it["h"]
            self.app.click[v.id] = it
        elif t == "text":
            v = self.v[k]
            sk = (it["s"], it.get("c"))
            if self.show.get(k) != sk:
                v.settext(it["s"])
                v.settextcolor(argb(it.get("c")))
                self.show[k] = sk


# ------------------------------------------------------------------ app
class App:
    def __init__(self, c):
        self.c = c
        self.be = Backend()
        self.q = queue.Queue()
        self.click = {}                      # view id -> item (act/ask) or sheet button
        self.cache = OrderedDict()          # hash -> (png, w, h)
        self.tab = "overview"
        self.active = True
        self.last = {}
        self.load_queue = False
        self.scale = 1.0
        self.choice = {}
        self.select = {"agent": "claude", "folder": "", "mode": "local", "log": "actions", "n": 200}
        self.follow = False
        self.job = None
        self.confirm = None
        self.ready = False
        self.logo_ok = False
        self.status_view = True
        self.remember = {}

        a = self.a = tg.Activity(c, lockscreen=True) if TEST_MODE else tg.Activity(c)
        a.settheme(BG, BG, BG, TEXT, ORANGE)
        a.settaskdescription("Claude Manager", "")
        a.interceptbackbutton(True)
        root = self.root = tg.LinearLayout(a)
        self.hdr = tg.ImageView(a, root)
        self.hdr.setlinearlayoutparams(0)          # Termux:GUI LinearLayout children default to weight 1
        self.hdr.sendclickevent(True)
        self.swipe = tg.SwipeRefreshLayout(a, root)
        self.swipe.setlinearlayoutparams(1)
        self.swipe.setheight(0)
        self.scroll = tg.NestedScrollView(a, self.swipe)
        self.content = tg.LinearLayout(a, self.scroll)
        self.status = tg.TextView(a, "Connecting to the backend in the chroot…", self.content)
        self.status.settextsize(14)
        self.status.settextcolor(MUTED)
        self.status.setmargin(18)
        self.page, self.region = {}, {}
        for t in TABS:
            box = tg.LinearLayout(a, self.content)
            box.setvisibility(2 if t == self.tab else 0)
            self.page[t] = box
            for w in REGIONS[t]:
                if w == "#form_sesi":
                    self._form_session(box)
                elif w == "#form_log":
                    self._form_log(box)
                elif w == "#log":
                    self.log_info = tg.TextView(a, "", box)
                    self.log_info.settextsize(11)
                    self.log_info.settextcolor(MUTED)
                    self.log_info.setmargin(14, "left")
                    self.log_info.setmargin(14, "right")
                    self.log_text = tg.TextView(a, "Pick a source, then tap Load.", box, selectabletext=True)
                    self.log_text.settextsize(11)
                    self.log_text.settextcolor(TEXT)
                    self.log_text.setmargin(14, "left")
                    self.log_text.setmargin(14, "right")
                    self.log_text.setmargin(24, "bottom")
                else:
                    self.region[w] = Region(self, box)
        self._sheet(root)
        self.nav = tg.LinearLayout(a, root, vertical=False)
        self.nav.setlinearlayoutparams(0)
        self.nav_v = {}
        for t in TABS:
            v = tg.ImageView(a, self.nav)
            v.setlinearlayoutparams(0)
            v.sendclickevent(True)
            self.nav_v[t] = v
        self.nav_regions = None

    # ---------- native parts
    def _label_row(self, parent, label):
        row = tg.LinearLayout(self.a, parent, vertical=False)
        row.setmargin(14, "left")
        row.setmargin(14, "right")
        t = tg.TextView(self.a, label, row)
        t.settextsize(13)
        t.settextcolor(MUTED)
        t.setlinearlayoutparams(0)
        t.setwidth(78)
        t.setgravity(0, 1)
        return row

    def _form_session(self, box):
        self.sp = {}
        for lock, label in (("agent", "Agent"), ("folder", "Folder"), ("mode", "Mode")):
            row = self._label_row(box, label)
            sp = tg.Spinner(self.a, row)
            sp.setlinearlayoutparams(1)
            self.sp[lock] = sp
        self.sp_fill = {"agent": [], "folder": [], "mode": []}

    def _form_log(self, box):
        row = self._label_row(box, "Source")
        self.sp_log = tg.Spinner(self.a, row)
        self.sp_log.setlinearlayoutparams(1)
        row = self._label_row(box, "Show")
        self.sp_n = tg.Spinner(self.a, row)
        self.sp_n.setlinearlayoutparams(1)
        self.sp_n.setlist(LOG_LINES)
        row = self._label_row(box, "Filter")
        self.et = tg.EditText(self.a, "", row, singleline=True)
        self.et.setlinearlayoutparams(1)
        self.et.settextsize(14)
        self.log_src = []

    def _sheet(self, root):
        a = self.a
        self.sheet = tg.LinearLayout(a, root)
        self.sheet.setlinearlayoutparams(0)
        self.sheet.setvisibility(0)
        self.l_line = tg.ImageView(a, self.sheet)
        self.l_title = tg.TextView(a, "", self.sheet)
        self.l_title.settextsize(17)
        self.l_title.settextcolor(TEXT)
        self.l_title.setmargin(14, "left")
        self.l_title.setmargin(14, "right")
        self.l_title.setmargin(6, "top")
        self.l_scroll = tg.NestedScrollView(a, self.sheet)
        self.l_text = tg.TextView(a, "", self.l_scroll, selectabletext=True)
        self.l_text.settextsize(12)
        self.l_text.settextcolor(MUTED)
        self.l_text.setmargin(14, "left")
        self.l_text.setmargin(14, "right")
        self.l_buttons = tg.LinearLayout(a, self.sheet, vertical=False)
        self.l_buttons.setmargin(8, "left")
        self.l_buttons.setmargin(8, "right")
        self.l_buttons.setmargin(4, "bottom")
        self.l_ids = []
        self.l_open = False

    # ---------- images
    def draw(self, it):
        h = it["h"]
        if it.get("png"):
            self.cache[h] = (base64.b64decode(it["png"]), it["w"], it["hp"])
        ent = self.cache.get(h)
        if ent:
            self.cache.move_to_end(h)
        while len(self.cache) > 260:
            self.cache.popitem(last=False)
        return ent

    def _set_img(self, v, it, remember):
        ent = self.draw(it)
        if not ent or remember.get("h") == it["h"]:
            return
        png, w, h = ent
        v.setimage(png)
        d = (round(w * self.scale), round(h * self.scale))
        if remember.get("d") != d:
            v.setwidth(d[0], True)
            v.setheight(d[1], True)
        remember.update(h=it["h"], d=d)

    # ---------- work queue
    def send(self, *job):
        self.q.put(job)

    def worker(self):
        while True:
            t = self.q.get()
            try:
                getattr(self, "k_" + t[0])(*t[1:])
            except Exception as e:
                log("work", t[0], "failed:", repr(e))
                traceback.print_exc()
                if t[0] == "load":
                    self.status.settext(f"⚠️ {e}\n\nPull down to try again.")
                    self.status.settextcolor(RED)
                    self.status.setvisibility(2)
                    self.status_view = True
                    try:
                        self.swipe.setrefreshing(False)
                    except Exception:
                        pass
                else:
                    self.c.toast(f"Failed: {e}"[:160], True)
            finally:
                if t[0] == "load":
                    self.load_queue = False

    def ticker(self):
        while True:
            time.sleep(0.5)
            if not self.active:
                continue
            iv = INTERVAL.get(self.tab, 10)
            if iv and not self.load_queue and time.time() - self.last.get(self.tab, 0) >= iv:
                self.request_load()
            if self.tab == "log" and self.follow and time.time() - self.last.get("logtext", 0) >= 3:
                self.last["logtext"] = time.time()
                self.send("log_load", False)
            if self.job and time.time() - self.job[1] >= 1:
                self.job[1] = time.time() + 99
                self.send("job_check")

    def request_load(self, soon=False):
        if not self.load_queue:
            self.load_queue = True
            self.last[self.tab] = time.time()
            self.send("load", soon)

    # ---------- loading
    def options(self):
        return {"agent": self.select["agent"], "folder": self.select["folder"], "mode": self.select["mode"],
                "follow": self.follow}

    def k_load(self, soon=False):
        tab = self.tab
        if self.scale == 1.0 and not self.ready:
            try:
                w = self.root.getdimensions()[0]
                if w > 200:
                    self.scale = w / DESIGN_W
            except Exception:
                pass
        res = self.be.call("ui", tab=tab, have=list(self.cache), options=self.options(),
                              choice=not self.choice, logo=not self.logo_ok)
        if res.get("logo") and not self.logo_ok:
            self.a.settaskdescription("Claude Manager", res["logo"])
            self.logo_ok = True
        if res.get("line"):
            self._set_img(self.l_line, res["line"], self.remember.setdefault("line", {}))
        if res.get("choice"):
            self.apply_choice(res["choice"])
        self._set_img(self.hdr, res["hdr"], self.remember.setdefault("hdr", {}))
        self.click[self.hdr.id] = {"act": "ui:load"}
        for t, it in zip(TABS, res["nav"]):
            v = self.nav_v[t]
            self._set_img(v, it, self.remember.setdefault("nav_" + t, {}))
            self.click[v.id] = it
        for name, items in res["regions"].items():
            if name in self.region:
                self.region[name].apply(items)
        if self.status_view:
            self.status.setvisibility(0)
            self.status_view = False
        if not self.ready:
            self.ready = True
            self.upward()
            if tab == "log":
                self.send("log_load", True)
        self.last[tab] = time.time()
        if res.get("again"):                       # background data (versions, folder sizes) not finished yet
            self.last[tab] = time.time() - INTERVAL.get(tab, 10) + 2
        self.swipe.setrefreshing(False)
        log(f"load {tab}: {res.get('render', 0)} new images")

    def apply_choice(self, p):
        self.choice = p
        self._fill_spinner("agent", [x[1] for x in p.get("agent", [])], [x[0] for x in p.get("agent", [])])
        self._fill_spinner("folder", p.get("folder", []), p.get("folder", []))
        self._fill_mode()
        src = p.get("log", [])
        if [x[0] for x in src] != [x[0] for x in self.log_src]:
            self.log_src = src
            self.sp_log.setlist([x[1] for x in src] or ["(none)"])
            ids = [x[0] for x in src]
            if self.select["log"] in ids:
                self.sp_log.selectitem(ids.index(self.select["log"]))

    def _fill_spinner(self, lock, label, ids):
        if not label:
            label, ids = ["(none)"], [""]
        if self.sp_fill.get(lock) == ids:
            return
        self.sp_fill[lock] = ids
        self.sp_label = getattr(self, "sp_label", {})
        self.sp_label[lock] = label
        self.sp[lock].setlist(label)
        cur = self.select.get(lock)
        if cur in ids:
            self.sp[lock].selectitem(ids.index(cur))
        else:
            self.select[lock] = ids[0]

    def _fill_mode(self):
        mode = (self.choice.get("mode") or {}).get(self.select["agent"]) or [["local", "Local (tmux)"]]
        self._fill_spinner("mode", [m[1] for m in mode], [m[0] for m in mode])

    @staticmethod
    def scroll_to(view, y, smooth=False):
        """Scroll now and once more after layout (new text/images are not measured yet)."""
        def running():
            try:
                view.setscrollposition(0, y, smooth)
            except Exception:
                pass
        running()
        threading.Timer(0.45, running).start()

    def upward(self):
        self.scroll_to(self.scroll, 0)

    # ---------- tab
    def k_tab(self, tab):
        if tab not in TABS or tab == self.tab:
            if tab == self.tab:
                self.upward()
            return
        self.page[self.tab].setvisibility(0)
        self.page[tab].setvisibility(2)
        self.tab = tab
        self.upward()
        self.request_load(True)
        if tab == "log" and self.ready and not self.last.get("logtext"):
            self.send("log_load", False)

    # ---------- clicks
    def k_click(self, vid):
        it = self.click.get(vid)
        if not it:
            return
        log("click", it.get("act"))
        if it.get("sheet"):                      # bottom sheet buttons
            self.run_proc(it["act"], it.get("ask"), it.get("ask2", ""), it.get("danger", True))
            return
        if it.get("act"):
            self.run_proc(it["act"], it.get("ask"), it.get("ask2", ""), it.get("danger", True))

    def run_proc(self, act, ask=None, ask2="", danger=True):
        if not act:
            return
        if act == "ui:close_sheet":
            self.close_sheet()
            return
        if act.startswith("ui:yes:"):
            self.close_sheet()
            act, ask = act.removeprefix("ui:yes:"), None
        if ask:
            self.open_sheet(ask, ask2 or "Continue?", [["Cancel", "ui:close_sheet"],
                                                        ["Yes, continue", "ui:yes:" + act]],
                             primary_red=danger, without_close=True)
            return
        kind, _, remaining = act.partition(":")
        if kind == "tab":
            self.k_tab(remaining)
        elif kind == "be":
            self.backend_action(*remaining.partition(":")[::2])
        elif kind == "ui":
            self.ui_action(remaining)
        else:                                     # never drop a tap silently
            log("unknown action", act)
            self.c.toast(f"Unknown action: {act}", True)

    def ui_action(self, s):
        name, _, arg = s.partition(":")
        if name == "load":
            self.swipe.setrefreshing(True)
            self.request_load(True)
        elif name == "view":
            pane, _, tmx = arg.partition(":")
            if not pane.isdigit():
                self.c.toast("This session is not running in tmux")
            else:
                self.c.toast(view_session(int(pane), tmx if tmx in ("chroot", "termux") else None))
        elif name == "new":
            self.select["agent"] = arg
            ids = self.sp_fill.get("agent", [])
            if arg in ids:
                self.sp["agent"].selectitem(ids.index(arg))
            self._fill_mode()
            self.k_tab("session")
            self.c.toast("Pick a folder & mode, then tap Start session")
        elif name == "begin":
            self.backend_action("new_session", "")
        elif name == "log":
            self.select["log"] = arg
            ids = [x[0] for x in self.log_src]
            if arg in ids:
                self.sp_log.selectitem(ids.index(arg))
            self.k_tab("log")
            self.send("log_load", True)
        elif name == "logload":
            self.send("log_load", True)
        elif name == "logsearch":
            if (self.et.gettext() or "").strip():
                self.send("log_load", True)
            else:
                self.et.focus(True)
                self.c.toast("Type a keyword, then tap Search again")
        elif name == "follow":
            self.follow = not self.follow
            self.c.toast("Follow log: " + ("on (every 3 s)" if self.follow else "off"))
            self.request_load(True)
            if self.follow:
                self.send("log_load", True)

    def backend_action(self, name, arg):
        self.swipe.setrefreshing(True)
        try:
            r = self.be.call("act", name=name, arg=arg, options=self.options(), timeout=120)
        finally:
            self.swipe.setrefreshing(False)
        if r.get("jid"):
            self.job = [r["jid"], 0]
            self.open_sheet("⏳ Running…", "…", [], blue=True)
        elif r.get("text"):
            self.open_sheet(r.get("title", ""), r["text"], r.get("buttons", []))
        if r.get("message"):
            self.c.toast(r["message"][:200], not r.get("ok", True))
        self.choice = {} if name in ("new_session", "agent_scan") else self.choice
        self.request_load(True)

    # ---------- jobs (long commands with output)
    def k_job_check(self):
        if not self.job:
            return
        s = self.be.call("job", jid=self.job[0])
        done = s.get("done")
        icon = "⏳" if not done else ("✅" if s.get("rc") == 0 else "⚠️")
        title = f"{icon} {s.get('title', '')} · {s.get('duration', '')}" + (f" · exit {s.get('rc')}" if done and s.get("rc") else "")
        if self.l_open:
            self.l_title.settext(title)
            self.l_text.settext(s.get("text", ""))
            self._sheet_height(s.get("text", ""))
            self.scroll_to(self.l_scroll, 10 ** 6)
        if done:
            self.job = None
            self.request_load(True)
        else:
            self.job[1] = time.time()

    # ---------- bottom sheet (confirmation / details / output)
    def _sheet_height(self, text):
        rows = sum(1 + len(l) // 52 for l in (text or "").splitlines()) or 1
        self.l_scroll.setheight(min(300, max(40, rows * 17 + 8)))

    def open_sheet(self, title, text, buttons, primary_red=False, without_close=False, blue=False):
        self.l_title.settext(title)
        self.l_title.settextcolor(TEXT)
        self.l_text.settext(text)
        self._sheet_height(text)
        self.l_buttons.clearchildren()
        for i in self.l_ids:
            self.click.pop(i, None)
        self.l_ids = []
        entries = list(buttons) + ([] if without_close else [["Close", "ui:close_sheet"]])
        for i, tb in enumerate(entries):
            label, act = tb[0], tb[1]
            ask = tb[2] if len(tb) > 2 else None
            b = tg.Button(self.a, label, self.l_buttons)
            b.setlinearlayoutparams(1)
            b.setmargin(4)
            b.settextsize(13)
            primary = act.startswith("ui:yes:") or (i == 0 and not act.startswith("ui:close") and len(entries) > 1)
            if act.startswith("ui:yes:"):
                b.setbackgroundcolor(RED if primary_red else ORANGE)
                b.settextcolor(0xFFFFFFFF)
            elif ask:                             # dangerous actions (ask for confirmation) -> dark red
                b.setbackgroundcolor(0xFF5A2328)
                b.settextcolor(0xFFFCA5A5)
            elif primary:
                b.setbackgroundcolor(ORANGE)
                b.settextcolor(0xFFFFFFFF)
            else:
                b.setbackgroundcolor(CARD)
                b.settextcolor(TEXT)
            self.click[b.id] = {"sheet": True, "act": act, "ask": ask, "ask2": "Continue?"}
            self.l_ids.append(b.id)
        self.sheet.setvisibility(2)
        self.l_open = True
        self.l_scroll.setscrollposition(0, 0, False)

    def close_sheet(self):
        self.sheet.setvisibility(0)
        self.l_open = False
        self.job = None

    # ---------- log
    def k_log_load(self, manual=True):
        ids = [x[0] for x in self.log_src]
        src = self.select["log"] if self.select["log"] in ids else (ids[0] if ids else "actions")
        q = ""
        try:
            q = (self.et.gettext() or "").strip()
        except Exception:
            pass
        r = self.be.call("log", src=src, n=self.select["n"], q=q, timeout=40)
        self.log_info.settext(r.get("info", ""))
        text = r.get("text", "")
        if getattr(self, "_log_tail", None) != text:
            self._log_tail = text
            self.log_text.settext(text)
            self.scroll_to(self.scroll, 10 ** 7)
        self.last["logtext"] = time.time()

    # ---------- spinner
    def k_select(self, vid, value):
        for lock, sp in self.sp.items():
            if sp.id == vid:
                lab = getattr(self, "sp_label", {}).get(lock, [])
                ids = self.sp_fill.get(lock, [])
                if value in lab:
                    new = ids[lab.index(value)]
                    if new != self.select.get(lock):
                        self.select[lock] = new
                        if lock == "agent":
                            self._fill_mode()
                        self.request_load(True)
                return
        if vid == self.sp_log.id:
            name = [x[1] for x in self.log_src]
            if value in name:
                new = self.log_src[name.index(value)][0]
                if new != self.select["log"]:
                    self.select["log"] = new
                    if self.tab == "log" and self.ready:
                        self.send("log_load", True)
        elif vid == self.sp_n.id and value in LOG_LINES:
            self.select["n"] = int(value.split()[0])
            if self.tab == "log" and self.ready:
                self.send("log_load", True)

    def k_back(self):
        if self.l_open:
            self.close_sheet()
        elif self.tab != "overview":
            self.k_tab("overview")
        else:
            self.a.finish()

    def k_resume(self):
        self.request_load(True)


def main():
    log("== Claude Manager start, pid", os.getpid(), "test" if TEST_MODE else "")
    with tg.Connection() as c:
        guard = threading.Timer(25, lambda: (log("window did not open within 25 s (Android blocks activities "
                                                 "from the background) -> exit"), os._exit(3)))
        guard.daemon = True
        guard.start()
        app = None
        for attempt in range(4):                   # sometimes Android closes a new window right away -> recreate it
            try:
                app = App(c)
                break
            except RuntimeError as e:
                log("attempts", attempt + 1, "failed:", e)
                time.sleep(0.6)
        guard.cancel()
        if app is None:
            c.toast("Failed to open the Claude Manager window", True)
            return
        log("window created, aid", app.a.aid)
        threading.Thread(target=app.worker, daemon=True).start()
        threading.Thread(target=app.ticker, daemon=True).start()
        app.request_load(True)
        for ev in c.events():
            v = ev.value if isinstance(ev.value, dict) else {}
            if v.get("aid") not in (None, app.a.aid):
                continue
            t = ev.type
            if t == tg.Event.destroy:
                if v.get("finishing", True):
                    log("window closed -> exit")
                    break
            elif t == tg.Event.click:
                app.send("click", v.get("id"))
            elif t == tg.Event.itemselected:
                app.send("select", v.get("id"), v.get("selected"))
            elif t == tg.Event.refresh:
                app.last[app.tab] = 0
                app.request_load(True)
            elif t == tg.Event.back:
                app.send("back")
            elif t in (tg.Event.pause, tg.Event.stop):
                app.active = False
            elif t in (tg.Event.resume, tg.Event.start):
                if not app.active:
                    app.active = True
                    app.send("resume")
        app.be.turn_off()
    os._exit(0)


if __name__ == "__main__":
    main()

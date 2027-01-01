<p align="center">
  <img src="docs/icon.png" width="96" alt="Claude Manager icon">
</p>

<h1 align="center">Claude Manager</h1>

<p align="center">
  Manage <b>Claude Code</b> and other AI coding agents from your phone.<br>
  A native Android app, built on Termux:GUI, for a rooted phone that runs an Ubuntu chroot.
</p>

<p align="center">
  <img alt="Android: rooted" src="https://img.shields.io/badge/Android-rooted-3DDC84?logo=android&logoColor=white">
  <img alt="GUI: Termux:GUI" src="https://img.shields.io/badge/GUI-Termux%3AGUI-000000">
  <img alt="root: KernelSU | APatch | Magisk" src="https://img.shields.io/badge/root-KernelSU%20%7C%20APatch%20%7C%20Magisk-555555">
  <img alt="Python: 3" src="https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white">
</p>

<p align="center">
  <a href="#screenshots">Screenshots</a> ·
  <a href="#features">Features</a> ·
  <a href="#requirements">Requirements</a> ·
  <a href="#install">Install</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#testing-and-debugging">Debugging</a> ·
  <a href="#uninstall">Uninstall</a>
</p>

One screen shows your sessions, agents, remote control, Claude settings and token usage, logs, and the phone
itself, with a button for every common action. `cc-toolbox-manager` belongs to the **cc-toolbox** family, alongside
`cc-toolbox-claude-session`, `cc-toolbox-vnc`, `cc-toolbox-gps` and `cc-toolbox-ping`.

## Screenshots

| Overview | Sessions | Agents |
|:---:|:---:|:---:|
| <img src="docs/screenshots/overview.png" width="260"> | <img src="docs/screenshots/sessions.png" width="260"> | <img src="docs/screenshots/agents.png" width="260"> |
| **Claude** | **System** | **Log** |
| <img src="docs/screenshots/claude.png" width="260"> | <img src="docs/screenshots/system.png" width="260"> | <img src="docs/screenshots/log.png" width="260"> |

## Features

| Tab | What you get |
|---|---|
| **Overview** | KPI cards for sessions, remote control, other agents, Claude RAM, battery and today's tokens. Warnings for low RAM or storage, a hot battery, and paused or orphaned processes. Quick actions and recent activity. |
| **Sessions** | Start a new session by picking the agent, folder and mode (local tmux, remote control, resume last). A card per running session shows status, RAM, CPU sparkline and age, with **View** (attach to its tmux pane), **Detail**, **Pause/Resume**, **Close** (SIGTERM) and **Kill** (SIGKILL). Also shows remote-control status. |
| **Agents** | Finds AI agents in the chroot and in Termux: Claude Code, Antigravity (`agy`), Gemini CLI, Codex, Aider, OpenCode, Qwen Code, Cursor Agent, Copilot CLI, Goose, Amp, Crush, Kiro, Factory Droid, Cline, Ollama and llama.cpp. Per agent: version, location, data size, log, running processes, plus buttons for new session, stop, pause, log, detail, version, update and agent-specific commands such as quota, server, remote, conversations, MCP and models. Also detects Android AI apps (Claude, ChatGPT, Gemini, Copilot, Perplexity, DeepSeek, Grok, Le Chat). |
| **Claude** | Account and plan, access-token expiry, install method. `settings.json` editor for model, effort and permission mode, with an automatic backup. A 24-hour token chart and today's usage. MCP servers, plugins, skills, hooks and memory. A `~/.claude` storage breakdown with cache cleanup and old-version cleanup. Projects. |
| **Log** | Every relevant log in one place: Claude Manager actions, Claude remote control, Antigravity, MCP, Codex, Ollama, the GUI, the backend and `dmesg`. You can filter, search and follow (live tail). |
| **System** | Battery gauge (temperature, current, voltage, health, wakelock), per-cluster CPU frequency, RAM, swap and storage. Network and remote access (Wi-Fi, mobile data, Tailscale, VNC, ADB, PulseAudio), and device, ROM and kernel info. |

Every action that can break something asks for confirmation first. Long commands such as updates show their
output live in a bottom sheet, and every action is written to `/var/log/claude-manager/actions.log`.

## Requirements

| Where | What |
|---|---|
| Phone | Rooted Android with **KernelSU**, **APatch** or **Magisk** (their busybox provides `chroot`). |
| Android apps | [Termux](https://f-droid.org/packages/com.termux/), [Termux:GUI](https://github.com/termux/termux-gui) and, for the home-screen shortcut, [Termux:Widget](https://f-droid.org/packages/com.termux.widget/). Install all of them from the same source (F-Droid or GitHub), because they must share a signature. |
| Termux | `pkg install python` and `pip install termuxgui` |
| Chroot | An Ubuntu/Debian chroot, for example `/data/local/chroot/ubuntu`, that is mounted and can see Android through `/proc/1/root`. The installer adds `python3-pil`, `tmux` and `util-linux` if they are missing. |
| Agents | Claude Code installed in the chroot (`~/.local/bin/claude`). Every other agent is optional and detected automatically. |

## Install

Run this inside the chroot, as root or as a user with passwordless `sudo`:

```bash
git clone https://github.com/richardyusan/cc-toolbox-manager.git
cd cc-toolbox-manager
bash install.sh
```

The installer finds everything it needs by itself:

- the chroot's path on the Android side, by matching the inode of `/`;
- the busybox (KernelSU → APatch → Magisk);
- the Termux uid and SELinux label (copied from the Termux home folder);
- the device codename.

It then installs:

| File | Installed to | Purpose |
|---|---|---|
| `chroot/lib/claude-manager/ccm_backend.py` | `/usr/local/lib/claude-manager/` | Backend: data collection, actions, JSON server, `attach` for the View button. |
| `chroot/lib/claude-manager/ccm_draw.py` | `/usr/local/lib/claude-manager/` | Drawing: cards, icons, charts and agent badges, rendered with Pillow. |
| `chroot/bin/claude-manager` | `/usr/local/bin/` | Opens the app on the phone screen from a terminal; `claude-manager log` shows the logs. |
| `termux/bin/claude-manager.py` | Termux `~/bin/` | The Termux:GUI app. |
| `termux/bin/claude-manager-attach` | Termux `~/bin/` | Used by the View button: a new Termux terminal attached to a session's tmux pane in the chroot. |
| `termux/bin/gui-shim/termux-am` | Termux `~/bin/gui-shim/` | Sends Termux:GUI broadcasts through the system `am` (as root), so the GUI always connects. |
| `termux/shortcuts/tasks/Claude Manager.sh` | Termux `~/.shortcuts/tasks/` | Termux:Widget shortcut. Its icon is rendered at install time to `~/.shortcuts/icons/`. |
| (generated) | Termux `~/.config/claude-manager.conf` | `CCM_ROOTFS` and `CCM_BUSYBOX` that were detected. |
| (generated) | `/etc/claude-manager.conf` | `CCM_DEVICE`, `CCM_USER` and `CCM_RC_LOG` of this phone. Edit it to override; a file from another phone is ignored. |

Open the app from the **Claude Manager** shortcut (home screen → Widgets → Termux:Widget → *Termux shortcut* →
`tasks/Claude Manager.sh`), or run `claude-manager` in the chroot.

If the installer cannot detect something, set it yourself, for example
`CCM_ROOTFS=/data/local/linux CCM_BUSYBOX=/data/adb/magisk/busybox bash install.sh`.

## Supported devices

The repository has a single `main` branch and nothing in it is tied to one phone. Differences between devices are
detected while the app runs:

| | **vayu** (Poco X3 Pro) | **beryllium** (Poco F1) | How it is detected |
|---|---|---|---|
| Root / busybox | KernelSU, `/data/adb/ksu/bin/busybox` | KernelSU, `/data/adb/ksu/bin/busybox` | first busybox that exists |
| Chroot | `/data/local/chroot/ubuntu` | `/data/local/chroot/ubuntu` | inode match of `/` (`install.sh`) |
| Claude user | a regular user with sudo | `root` | `CCM_USER`; detected from the first `/home/*/.claude`, otherwise `root` |
| claude-rc log | per device | `~/.local/state/claude-rc/` | `CCM_RC_LOG`; detected from the first log that exists |
| Termux uid / label | per device | per device | `stat` of the Termux home folder |
| Local sessions | tmux in the chroot | tmux in Termux | the tmux server that owns the session's pane |
| View button | new Termux terminal → `ccm_backend.py attach` | selects the pane in Termux tmux | same |

Other phones work the same way as long as the layout is similar: a rooted phone, a chroot and Termux.

### Optional integrations

These are used when they are present and disabled (greyed out) when they are not:

- `/root/bin/claude-sesi.py` from `cc-toolbox-claude-session`: session titles and device profile.
- KernelSU module `claude_rc` (`/data/adb/modules/claude_rc`): remote-control supervisor, wakelock, pulse and CPU saver controls.
- `/usr/local/bin/vnc` from `cc-toolbox-vnc`: VNC + Tailscale on demand.
- `~/bin/cek-hp`: the *Check phone* health summary.

## How it works

```
Termux:GUI app (Termux, python)                    chroot (root, python3 + Pillow)
┌─────────────────────────────┐   su -c busybox    ┌──────────────────────────────┐
│ claude-manager.py           │ ── chroot … ────▶  │ ccm_backend.py serve         │
│  native widgets: spinners,  │   JSON per line    │  scans /proc, ~/.claude,     │
│  text, log, bottom sheet    │ ◀─────────────────▶│  agents, battery, network…   │
│  ImageViews for cards       │   {cmd: ui|act|    │  ccm_draw.py renders cards   │
│  worker thread + timers     │    job|log|ping}   │  as PNG (cached by hash)     │
└─────────────────────────────┘                    └──────────────────────────────┘
```

- Termux:GUI cannot draw rounded or coloured cards, so the backend renders every card, icon and chart as a
  1080 px wide PNG. The GUI keeps a hash cache and receives only the images that changed.
- Native Termux:GUI widgets are used where input is needed: spinners, the filter box, log text and the
  confirmation sheet.
- The backend starts once when the app opens and exits when the GUI closes, because stdin closes. Slow work
  (folder sizes, versions, token counting) runs in a background queue and is cached in `/var/cache/claude-manager`.
- Each tab refreshes on a timer while it is visible (for example Sessions every 5 s and System every 6 s), and
  you can pull down to refresh.

## Testing and debugging

```bash
claude-manager log                                   # GUI + backend logs
sudo python3 /usr/local/lib/claude-manager/ccm_backend.py ui overview /tmp/png   # render a tab to PNG files
sudo python3 /usr/local/lib/claude-manager/ccm_backend.py act agent_scan         # run one action
sudo python3 /usr/local/lib/claude-manager/ccm_backend.py log rc 50              # read a log source
python3 chroot/lib/claude-manager/ccm_draw.py /tmp/preview                       # icon set + logo preview
```

With `CCM_TEST=1` in the environment, the app also shows above the lock screen, which is handy for
`screencap`/`input tap` tests.

Logs: Termux `~/.cache/claude-manager.log` (GUI), `~/.cache/claude-manager-backend.log` (backend stderr), and
`/var/log/claude-manager/actions.log` (actions).

## Uninstall

```bash
sudo rm -r /usr/local/lib/claude-manager /var/cache/claude-manager /var/log/claude-manager
sudo rm /usr/local/bin/claude-manager /etc/claude-manager.conf
# in Termux:
rm ~/bin/claude-manager.py ~/bin/claude-manager-attach ~/.config/claude-manager.conf \
   "$HOME/.shortcuts/tasks/Claude Manager.sh" "$HOME/.shortcuts/icons/Claude Manager.sh.png"
```

Keep `~/bin/gui-shim/termux-am` if other cc-toolbox apps use it.

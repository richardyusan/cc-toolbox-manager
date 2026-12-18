#!/data/data/com.termux/files/usr/bin/bash
# Claude Manager (Termux:GUI) — Termux:Widget shortcut. Single instance.
# PATH is spelled out: the widget environment does not always include $PREFIX/bin.
export PREFIX=/data/data/com.termux/files/usr
export HOME=/data/data/com.termux/files/home
export PATH="$HOME/bin/gui-shim:$PREFIX/bin:/system/bin"
export TMPDIR="$PREFIX/tmp"
LOG="$HOME/.cache/claude-manager.log"
mkdir -p "$HOME/.cache"
[ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 400000 ] && mv -f "$LOG" "$LOG.1"
echo "== $(date '+%F %T') start (pid $$)" >> "$LOG"
pkill -f 'bin/claude-manager.py' >> "$LOG" 2>&1
exec "$PREFIX/bin/python" "$HOME/bin/claude-manager.py" >> "$LOG" 2>&1

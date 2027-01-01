#!/bin/bash
# Install Claude Manager (cc-toolbox-manager).
# Run inside the Ubuntu chroot, as root or as a user with passwordless sudo:  bash install.sh
#
#   chroot : /usr/local/lib/claude-manager (backend + drawing), /usr/local/bin/claude-manager,
#            /etc/claude-manager.conf (settings of this phone; kept on reinstall, rebuilt on another phone)
#   Termux : ~/bin/claude-manager.py, ~/bin/claude-manager-attach, ~/bin/gui-shim/termux-am,
#            ~/.config/claude-manager.conf, Termux:Widget shortcut "Claude Manager" + icon
#
# Detected automatically (override with env vars if needed):
#   CCM_ROOTFS   chroot path as seen by Android   (e.g. /data/local/chroot/ubuntu)
#   CCM_BUSYBOX  busybox that provides `chroot`  (KernelSU / APatch / Magisk)
set -e
unset LD_PRELOAD      # a chroot library (fakehost.so) breaks Android's linker after nsenter
D=$(cd "$(dirname "$0")" && pwd)
[ "$(id -u)" = 0 ] && SUDO= || SUDO="sudo -n"
A=/proc/1/root
H=/data/data/com.termux/files/home
P=/data/data/com.termux/files/usr
LIB=/usr/local/lib/claude-manager
say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }

$SUDO true 2>/dev/null || { echo "Needs root: run as root or with passwordless sudo"; exit 1; }
$SUDO test -d $A/system || { echo "Cannot see the Android root (/proc/1/root): run this inside a chroot on rooted Android"; exit 1; }
$SUDO test -d $A$H || { echo "Termux is not installed (no $H)"; exit 1; }

# --- 1. detect the environment
ROOTFS=${CCM_ROOTFS:-$($SUDO sh -c 'me=$(stat -Lc %d:%i /)
  for c in /proc/1/root/data/local/chroot/* /proc/1/root/data/local/* /proc/1/root/data/local/*/* /proc/1/root/data/*; do
    [ -d "$c" ] && [ "$(stat -Lc %d:%i "$c" 2>/dev/null)" = "$me" ] && { echo "${c#/proc/1/root}"; exit; }
  done')}
[ -n "$ROOTFS" ] || { echo "Could not find this chroot's path on Android; set CCM_ROOTFS=/path/to/rootfs"; exit 1; }
BUSYBOX=${CCM_BUSYBOX:-}
if [ -z "$BUSYBOX" ]; then
  for b in /data/adb/ksu/bin/busybox /data/adb/ap/bin/busybox /data/adb/magisk/busybox /system/xbin/busybox; do
    $SUDO test -x "$A$b" && { BUSYBOX=$b; break; }
  done
fi
[ -n "$BUSYBOX" ] || { echo "No busybox found (KernelSU/APatch/Magisk); set CCM_BUSYBOX=/path/to/busybox"; exit 1; }
DEV=$($SUDO cat $A/vendor/build.prop $A/system/build.prop 2>/dev/null | sed -n 's/^ro.product.vendor.device=//p;s/^ro.product.device=//p' | head -1)
say "device ${DEV:-?} · chroot $ROOTFS · busybox $BUSYBOX"

# --- 2. chroot dependencies
need=()
command -v python3 >/dev/null || need+=(python3)
python3 -c "import PIL" 2>/dev/null || need+=(python3-pil)
command -v tmux >/dev/null || need+=(tmux)
command -v nsenter >/dev/null || need+=(util-linux)
if [ ${#need[@]} -gt 0 ]; then
  say "apt install ${need[*]}"
  $SUDO apt-get install -y -qq "${need[@]}" >/dev/null
fi

# --- 3. chroot side
say "installing the backend to $LIB"
$SUDO install -d -m 755 $LIB /var/log/claude-manager /var/cache/claude-manager
$SUDO install -m 644 "$D/chroot/lib/claude-manager/ccm_backend.py" "$D/chroot/lib/claude-manager/ccm_draw.py" $LIB/
$SUDO install -m 755 "$D/chroot/bin/claude-manager" /usr/local/bin/claude-manager
CFG=/etc/claude-manager.conf
NEW=$($SUDO env CCM_CONFIG=/dev/null python3 $LIB/ccm_backend.py config)
if [ -f $CFG ] && grep -qx "$(echo "$NEW" | grep '^CCM_DEVICE=')" $CFG; then
  say "keeping $CFG"
else
  [ -f $CFG ] && { warn "$CFG is from another phone, saved as $CFG.old"; $SUDO mv -f $CFG $CFG.old; }
  echo "$NEW" | $SUDO tee $CFG >/dev/null
  say "wrote $CFG: $(echo $NEW)"
fi

# --- 4. Termux side (copied from the Android mount namespace so owner + SELinux label match Termux)
say "installing the GUI into Termux"
TMP=$(mktemp -d /var/tmp/ccm-install.XXXXXX)
python3 -c "import sys; sys.path.insert(0, '$LIB'); import ccm_draw as d; d.widget_icon(256).save('$TMP/icon.png')"
cp "$D/termux/bin/claude-manager.py" "$D/termux/bin/claude-manager-attach" "$D/termux/bin/gui-shim/termux-am" \
   "$D/termux/shortcuts/tasks/Claude Manager.sh" "$TMP/"
printf 'CCM_ROOTFS=%s\nCCM_BUSYBOX=%s\n' "$ROOTFS" "$BUSYBOX" > "$TMP/claude-manager.conf"
chmod 755 "$TMP"; chmod 644 "$TMP"/*
$SUDO nsenter -t 1 -m -- /system/bin/sh -c "
set -e
H=$H; S='$ROOTFS$TMP'
T=\"\$H/.shortcuts/tasks/Claude Manager.sh\"; I=\"\$H/.shortcuts/icons/Claude Manager.sh.png\"
mkdir -p \$H/bin/gui-shim \$H/.config \$H/.shortcuts/tasks \$H/.shortcuts/icons
cp \$S/claude-manager.py \$S/claude-manager-attach \$H/bin/
cp \$S/termux-am \$H/bin/gui-shim/termux-am
cp \"\$S/Claude Manager.sh\" \"\$T\"
cp \$S/icon.png \"\$I\"
cp \$S/claude-manager.conf \$H/.config/claude-manager.conf
for f in \$H/bin \$H/bin/gui-shim \$H/.config \$H/.shortcuts \$H/.shortcuts/tasks \$H/.shortcuts/icons \
         \$H/bin/claude-manager.py \$H/bin/claude-manager-attach \$H/bin/gui-shim/termux-am \"\$T\" \"\$I\" \
         \$H/.config/claude-manager.conf; do
  chown \$(stat -c %u:%g \$H) \"\$f\"; chcon \$(stat -c %C \$H) \"\$f\" 2>/dev/null || true
done
chmod 700 \$H/bin/claude-manager.py \$H/bin/claude-manager-attach \$H/bin/gui-shim/termux-am \"\$T\"
chmod 600 \"\$I\" \$H/.config/claude-manager.conf
"
rm -f "$TMP"/*; rmdir "$TMP"

# --- 5. check what only the user can install
ok=1
$SUDO test -x $A$P/bin/python || { warn "Termux: pkg install python"; ok=0; }
$SUDO sh -c "ls -d $A$P/lib/python3*/site-packages/termuxgui" >/dev/null 2>&1 || { warn "Termux: pip install termuxgui"; ok=0; }
pk=$($SUDO nsenter -t 1 -m -- /system/bin/sh -c "pm list packages com.termux" 2>/dev/null || true)
echo "$pk" | grep -q "package:com.termux.gui$" || { warn "Install the Termux:GUI app (F-Droid, same signer as Termux)"; ok=0; }
echo "$pk" | grep -q "package:com.termux.widget$" || { warn "Install the Termux:Widget app for the home-screen shortcut (optional)"; }
[ $ok = 1 ] && say "done. Open it from the Termux:Widget shortcut \"Claude Manager\" or run: claude-manager" \
            || say "installed; finish the steps marked [!] above, then run: claude-manager"

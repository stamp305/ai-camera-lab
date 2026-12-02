#!/bin/bash
# Puts back what 1_install.command saved (the newest backup) and removes the Security files.
TARGET="${1:-/Applications/advice/ai-camera-client}"
[ -f "$TARGET/client_logic.py" ] || { read -r -p "Client folder (drag it here, then Enter): " TARGET; TARGET="$(echo "$TARGET" | sed 's/\\//g; s/ *$//')"; }
BK="$(ls -d "$TARGET"/.bak-security-* 2>/dev/null | sort | tail -1)"
[ -n "$BK" ] || { echo "No backup in $TARGET"; read -r -p "Enter to close"; exit 1; }
echo "Restoring from $BK"
for f in client_logic.py requirements.txt build_cython.py live_agent.py branch_features.py lan_probe.py; do
  if [ -e "$BK/$f" ]; then cp -p "$BK/$f" "$TARGET/$f"; else rm -f "$TARGET/$f"; fi
done
rm -rf "$TARGET/siren_setup"; [ -d "$BK/siren_setup" ] && cp -Rp "$BK/siren_setup" "$TARGET/siren_setup"
launchctl kickstart -k "gui/$(id -u)/com.advice.aicamera.client" 2>/dev/null && echo "Client restarted"
echo "Undone."
[ -n "$1" ] || read -r -p "Enter to close"

#!/bin/bash
# Security (CCTV Streaming + siren) into ONE client folder that is a git clone. Backs up first.
cd "$(dirname "$0")" || exit 1
HERE="$(pwd)"
TARGET="${1:-/Applications/advice/ai-camera-client}"
if [ ! -f "$TARGET/client_logic.py" ]; then
  read -r -p "Client folder (drag it here, then Enter): " TARGET
  TARGET="${TARGET%\"}"; TARGET="${TARGET#\"}"; TARGET="$(echo "$TARGET" | sed 's/\\//g; s/ *$//')"
fi
[ -f "$TARGET/client_logic.py" ] || { echo "No client_logic.py in: $TARGET"; read -r -p "Enter to close"; exit 1; }
[ -d "$TARGET/.git" ] || { echo "Not a git clone: this folder is only for git-clone installs."; read -r -p "Enter to close"; exit 1; }
echo "Client: $TARGET"
python3 "$HERE/files/wire_security.py" "$TARGET" --check || { echo "Not applied. Nothing was changed."; read -r -p "Enter to close"; exit 1; }
BK="$TARGET/.bak-security-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BK" || exit 1
for f in client_logic.py requirements.txt build_cython.py live_agent.py branch_features.py lan_probe.py; do
  [ -e "$TARGET/$f" ] && cp -p "$TARGET/$f" "$BK/$f"
done
[ -d "$TARGET/siren_setup" ] && cp -Rp "$TARGET/siren_setup" "$BK/siren_setup"
echo "Backup: $BK"
cp -p "$HERE/files/live_agent.py" "$HERE/files/branch_features.py" "$HERE/files/lan_probe.py" "$TARGET/"
mkdir -p "$TARGET/siren_setup" && cp -p "$HERE"/files/siren_setup/* "$TARGET/siren_setup/"
python3 "$HERE/files/wire_security.py" "$TARGET" || { echo "Wiring failed, putting the backup back"; bash "$HERE/2_undo.command" "$TARGET"; exit 1; }
python3 -m py_compile "$TARGET/client_logic.py" "$TARGET/live_agent.py" "$TARGET/branch_features.py" "$TARGET/lan_probe.py" \
  || { echo "Does not compile, putting the backup back"; bash "$HERE/2_undo.command" "$TARGET"; exit 1; }
PLIST="$HOME/Library/LaunchAgents/com.advice.aicamera.client.plist"
PY="$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$PLIST" 2>/dev/null)"
if [ -x "$PY" ]; then
  "$PY" -m pip install -q "qrcode==8.2" "tuya-device-sharing-sdk==0.2.15" "paho-mqtt==2.2.0" && echo "Siren packages ok" || echo "Siren packages NOT installed (live video still works)"
else
  echo "Python of the client not found: run  pip install qrcode==8.2 tuya-device-sharing-sdk==0.2.15 paho-mqtt==2.2.0  in its environment"
fi
ls /opt/homebrew/bin/ffmpeg /usr/local/bin/ffmpeg >/dev/null 2>&1 || echo "WARNING: no Homebrew ffmpeg (brew install ffmpeg) - live video needs it"
if launchctl print "gui/$(id -u)/com.advice.aicamera.client" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$(id -u)/com.advice.aicamera.client" && echo "Client restarted"
else
  echo "Launch agent not loaded: restart the client yourself"
fi
echo "Done. To undo: double-click 2_undo.command"
read -r -p "Enter to close"

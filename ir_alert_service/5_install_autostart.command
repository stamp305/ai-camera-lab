#!/bin/zsh
# Adds autostart_run.command to this user's Login Items: it opens in Terminal each time this user logs in.
cd "$(dirname "$0")"
target="$PWD/autostart_run.command"
chmod +x "$target"
osascript <<OSA
tell application "System Events"
  if exists login item "autostart_run.command" then delete login item "autostart_run.command"
  make login item at end with properties {path:"$target", hidden:false, name:"autostart_run.command"}
end tell
OSA
[ $? -eq 0 ] && echo "ตั้งให้เริ่มเองตอนล็อกอินแล้ว (ตรวจที่ ตั้งค่าระบบ > ทั่วไป > รายการเข้าสู่ระบบ)" || echo "ตั้งไม่สำเร็จ: เพิ่มเองที่ ตั้งค่าระบบ > ทั่วไป > รายการเข้าสู่ระบบ > + เลือกไฟล์ autostart_run.command"
read -r "?กด Enter เพื่อปิด"

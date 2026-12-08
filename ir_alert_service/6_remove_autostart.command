#!/bin/zsh
osascript -e 'tell application "System Events" to delete login item "autostart_run.command"' && echo "เอาออกจากรายการเข้าสู่ระบบแล้ว" || echo "ไม่พบรายการนี้"
read -r "?กด Enter เพื่อปิด"

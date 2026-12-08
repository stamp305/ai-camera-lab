#!/bin/zsh
# Started by the Login Item: the network may not be up yet at login, so wait for the cameras (up to 10 minutes) before the normal start.
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || { echo "ดับเบิลคลิก 1_setup.command ก่อน"; read -r "?กด Enter"; exit 1; }
for i in {1..20}; do
  .venv/bin/python ir_alert.py check && break
  echo "ยังต่อกล้องหรืออินเทอร์เน็ตไม่ได้ ลองใหม่ใน 30 วินาที ($i/20)"; sleep 30
done
echo "เริ่มเฝ้า (ห้ามปิดหน้าต่างนี้)"
exec caffeinate -i .venv/bin/python ir_alert.py run

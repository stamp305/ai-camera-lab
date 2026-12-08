#!/bin/zsh
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || { echo "ดับเบิลคลิก 1_setup.command ก่อน"; read -r "?กด Enter"; exit 1; }
.venv/bin/python ir_alert.py check || { read -r "?กด Enter เพื่อปิด"; exit 1; }
echo "เริ่มเฝ้า (ห้ามปิดหน้าต่างนี้ กด Ctrl-C เพื่อหยุด)"
exec caffeinate -i .venv/bin/python ir_alert.py run

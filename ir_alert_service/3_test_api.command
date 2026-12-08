#!/bin/zsh
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || { echo "ดับเบิลคลิก 1_setup.command ก่อน"; read -r "?กด Enter"; exit 1; }
.venv/bin/python ir_alert.py check && .venv/bin/python ir_alert.py test-api
read -r "?กด Enter เพื่อปิด"

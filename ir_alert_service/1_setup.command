#!/bin/zsh
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then echo "ไม่พบ python3 กรุณาติดตั้ง Python 3 ก่อน"; read -r "?กด Enter เพื่อปิด"; exit 1; fi
if [ ! -x .venv/bin/python ]; then
  echo "ติดตั้งไลบรารี (ครั้งแรก ต้องต่ออินเทอร์เน็ต) ..."
  python3 -m venv .venv && .venv/bin/pip install --quiet opencv-python-headless numpy || { echo "ติดตั้งไม่สำเร็จ"; read -r "?กด Enter เพื่อปิด"; exit 1; }
fi
[ -f cameras.txt ] || [ -f cameras.json ] || cp cameras.example.json cameras.json   # an older install keeps its cameras.txt
for pair in "config.example.json config.json" "device.example.env device.env"; do
  set -- ${=pair}
  [ -f "$2" ] || cp "$1" "$2"
  chmod 600 "$2"
done
echo "ติดตั้งแล้ว ขั้นต่อไป: แก้ 3 ไฟล์นี้ (กำลังเปิดให้) แล้วดับเบิลคลิก 4_start.command"
echo "  cameras.json = รายชื่อ NVR   config.json = ที่อยู่ API/เวลา/วัน   device.env = รหัสเปิดใช้งานและ Device Key ของสาขา"
open -e $( [ -f cameras.json ] && echo cameras.json || echo cameras.txt ) config.json device.env
chmod 600 cameras.json cameras.txt 2>/dev/null
read -r "?กด Enter เพื่อปิด"

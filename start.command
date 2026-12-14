#!/bin/zsh
# ดับเบิลคลิกไฟล์นี้เพื่อเปิดโปรแกรมดาวน์โหลดคลิป
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
python3 server.py

#!/bin/sh
# Linux: รันด้วย ./start.sh
cd "$(dirname "$0")"
exec python3 server.py

#!/usr/bin/env bash
set -euo pipefail

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "ffmpeg가 설치되어 있지 않습니다. Ubuntu/Debian 기준: sudo apt-get update && sudo apt-get install -y ffmpeg"
  exit 1
fi

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
exec gunicorn -c gunicorn.conf.py app:app

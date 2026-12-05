#!/usr/bin/env bash
# Linux / macOS 启动脚本：首次运行会自动创建虚拟环境并安装依赖
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
fi
[ -f .env ] || cp .env.example .env
.venv/bin/python manage.py init
exec .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"

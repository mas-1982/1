#!/bin/sh
# 云端演示启动脚本：空库时自动生成演示数据（已有数据则跳过），然后启动网页服务。
# 平台会通过 PORT 环境变量指定端口，本地默认 8000。
if [ "${DEMO_AUTOSEED:-1}" = "1" ]; then
  python manage.py seed-demo || echo "已有数据，跳过生成演示数据"
fi
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"

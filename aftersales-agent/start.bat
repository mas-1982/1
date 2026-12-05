@echo off
REM Windows 启动脚本：首次运行会自动创建虚拟环境并安装依赖
chcp 65001 >nul
cd /d %~dp0
if not exist .venv (
  python -m venv .venv
  .venv\Scripts\pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
)
if not exist .env copy .env.example .env
.venv\Scripts\python manage.py init
.venv\Scripts\uvicorn app.main:app --host 0.0.0.0 --port 8000
pause

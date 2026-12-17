@echo off
rem 行业龙头池定期更新入口（由 Windows 计划任务调用，也可手动双击运行）
setlocal
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
if exist "D:\Software\python\python.exe" (
  "D:\Software\python\python.exe" -B scripts\update_leader_pools.py >> reports\leader_update.log 2>&1
) else (
  python -B scripts\update_leader_pools.py >> reports\leader_update.log 2>&1
)

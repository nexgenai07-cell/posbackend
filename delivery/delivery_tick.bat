@echo off
rem Times out, alerts on and refunds mobile-app orders, once.
rem Windows Task Scheduler runs this EVERY MINUTE (timeouts are accurate to one run).
rem Output (counts only, never a secret) is appended to delivery_tick.log next to manage.py.
cd /d "%~dp0.."
"venv\Scripts\python.exe" manage.py delivery_tick >> "delivery_tick.log" 2>&1

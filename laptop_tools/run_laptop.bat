@echo off
REM Bat cac cong cu chay tren laptop: Bench 9001, Station 9002, Cloud 9003.
cd /d %~dp0
start "Bench ESP" python bench_ui.py --port COM15 --http 9001
start "Station" python station_ui.py --http 9002
start "Cloud" python cloud_ui.py --http 9003
timeout /t 3 >nul
start http://127.0.0.1:9001
start http://127.0.0.1:9002
start http://127.0.0.1:9003
